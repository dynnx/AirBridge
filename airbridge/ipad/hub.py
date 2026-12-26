"""Keeps a connection to every known iPad whose AirBridge app is open: over the cable and over Wi-Fi.

One thread with one asyncio loop.  Every iPad has its own tasks, so one that does not answer, or
sends nonsense, cannot hold up the others:

    _watch_cable    asks Apple's service which devices are attached; one _cable task per device,
                    which also pairs an iPad that is new here (its person has to say yes on it)
    _keep_up        one _wifi task per known iPad, which connects whenever there is no connection
    _watch_network  Bonjour; begun again when this PC's addresses change
    _serve          one per connection: reading, writing, silence

The cable wins: the picture moves to it at once and the Wi-Fi connection is closed a moment later.
"""
from __future__ import annotations

import asyncio
import os
import threading
import time
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, Union

from airbridge.ipad import hello as hello_mod
from airbridge.ipad import links, usb, wifi
from airbridge.ipad.channel import SECRET_LENGTH, Channel, Closed, Message, ProtocolError
from airbridge.ipad.outbox import Finished, Outbox
from airbridge.ipad.pairing import REMEMBERED, PairingAttempt
from airbridge.ipad.protocol import (END, INPUT, MAGIC_CABLE, MAGIC_WIFI, NEED_KEY, PAIR_OK, PING, REQUEST,
                                     SECRET, SECRET_STORED, SHARING, SHOWN, SILENCE, SIZE, STATE, VERSION, WIFI_PORT, pack,
                                     pack_json)
from airbridge.model import IPAD, Found
from airbridge.text import tr
from airbridge.winperf import disable_power_throttling, raise_thread_priority

CABLE, WIFI = "Cable", "Wi-Fi"               # Presence.route
PREFIX = "ipad:"
GREETING = 5.0                               # seconds the app has for its part of the opening
ASK_AGAIN = 30.0                             # after a "no" the app only listens with its pairing screen open
ANSWERING = 300.0                            # seconds the person has for "Pair with this PC?" on the iPad
POLL = 1.0                                   # ask this often which devices are on the cable
CABLE_RETRY = 0.7
QUIET = 1.0                                  # send PING after this long without anything else
FIRST_RETRY, LAST_RETRY = 0.3, 5.0           # Wi-Fi: seconds between tries, doubling
STEADY = 5.0                                 # a Wi-Fi connection that ended sooner is not begun again at once
MOVE = 1.0                                   # the Wi-Fi connection outlives the change to the cable by this
SETTLE = 0.25                                # a turning iPad reports several sizes; only the last counts
IDLE_STATE = {"live": False, "show": "extend", "touch": False, "sound": False, "title": "",
              "accepts": False}
REQUESTS = 5                                 # accepted per second and iPad


@dataclass(frozen=True)
class Presence:
    """An iPad whose app is open and connected."""
    id: str
    name: str
    model: str
    route: str
    width: int
    height: int
    fps: int
    hevc: bool
    app: str
    address: str
    old: bool = False                        # the versions do not fit: no picture; detail says what to do
    detail: str = ""
    share: int = 0                           # its app knows the clipboard and files


class Events:
    """What the hub reports, on its own thread; must return at once.  Subclass it, or Events(input=...)."""

    def __init__(self, **handlers: Callable) -> None:
        for name, handler in handlers.items():
            if not callable(getattr(Events, name, None)):
                raise TypeError(f"no such event: {name}")
            setattr(self, name, handler)

    def presence_changed(self) -> None: ...
    def request(self, id: str, value: dict) -> None: ...
    def input(self, id: str, kind: int, payload: bytes) -> None: ...
    def size(self, id: str, width: int, height: int) -> None: ...
    def paired(self, id: str, presence: Presence, secret: bytes) -> None: ...

    def share(self, id: str, message: Message) -> bool:
        """The clipboard or a file.  False = too much of it; the connection ends."""
        return True

    def share_link(self, id: str, up: bool) -> None:
        """A connection that can carry these begins or ends."""


class Stream:
    """Where an AppSender hooks in.  Called on the hub's loop."""

    def link_up(self, link: "Link") -> None: ...
    def link_down(self) -> None: ...
    def shown(self, time_us: int) -> None: ...
    def need_key(self) -> None: ...


class Link:
    """One open connection whose app has introduced itself."""

    def __init__(self, channel: Channel, route: str, presence: Presence) -> None:
        self.channel, self.route, self.presence = channel, route, presence
        self.id = presence.id
        self.outbox = Outbox()
        self.device: Optional[int] = None                # its number on the cable
        self._requests: List[float] = []

    def allow_request(self) -> bool:
        now = time.monotonic()
        self._requests = [at for at in self._requests if now - at < 1.0]
        if len(self._requests) >= REQUESTS:
            return False
        self._requests.append(now)
        return True


def _full_id(id: str) -> str:
    return id if id.startswith(PREFIX) else PREFIX + id


class Hub:
    def __init__(self, pc_id: Union[str, bytes], pc_name: str, secrets: Callable[[], Dict[str, bytes]],
                 addresses: Callable[[], Dict[str, str]], events: Events,
                 log: Callable[[str], None] = lambda message: None, *,
                 usb_service: Optional[Tuple[str, int]] = None, wifi_port: int = WIFI_PORT,
                 finder: Optional[Callable[[Callable[[List[wifi.Sighting]], None]], Any]] = None) -> None:
        self.pc_id = pc_id if isinstance(pc_id, bytes) else bytes.fromhex(pc_id)
        if len(self.pc_id) != 16:
            raise ValueError("the PC id must have 16 bytes")
        self.pc_name, self.events, self._log = pc_name, events, log
        self._read_secrets, self._read_addresses = secrets, addresses
        self._usb_service, self._wifi_port = usb_service or usb.SERVICE, wifi_port
        self._make_finder = finder or wifi.Finder
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._running = threading.Event()
        self._stopping = threading.Event()
        # read from any thread; replaced, never changed
        self._present: Tuple[Presence, ...] = ()
        self._unpaired: Tuple[Found, ...] = ()
        self._streams: Dict[str, Stream] = {}
        self._usb_general = usb.NO_DRIVER
        self._tried: Dict[str, Dict[str, float]] = {}    # codes typed for an iPad, and when; loop only
        self._reset()

    def _reset(self) -> None:
        """Everything below is only touched on the loop."""
        self._links: Dict[str, Link] = {}                # the connection in use, by device id
        self._states: Dict[str, dict] = {}
        self._cables: Dict[int, asyncio.Task] = {}
        self._cable_states: Dict[int, str] = {}
        self._strangers: Dict[int, Found] = {}           # on the cable, not paired; the iPad asks its person
        self._declined: Set[int] = set()                 # ... whose person said no: ask again much later
        self._let_go: Set[int] = set()                   # ... or were forgotten here: only when told to
        self._answers: Dict[str, List[asyncio.Future]] = {}      # PairingAttempts that wait for that answer
        self._wifis: Dict[str, asyncio.Task] = {}
        self._nudges: Dict[str, asyncio.Event] = {}      # "try Wi-Fi now"
        self._secrets: Dict[str, bytes] = {}
        self._fresh: Dict[str, bytes] = {}               # just agreed, not yet in secrets()
        self._addresses: Dict[str, str] = {}             # as remembered by the settings
        self._latest: Dict[str, str] = {}                # as learned since
        self._sightings: List[wifi.Sighting] = []
        self._forgotten: Set[str] = set()                # these apps answered that they do not know this PC
        self._holding: Set[str] = set()                  # just being paired: no connection yet
        self._sizes: Dict[str, asyncio.TimerHandle] = {}
        self._notes: Dict[str, str] = {}

    # ------------------------------------------------------------------ any thread
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stopping.clear()
        self._running.clear()
        self._thread = threading.Thread(target=self._run, name="airbridge-hub", daemon=True)
        self._thread.start()
        self._running.wait(5.0)

    def stop(self, wait: float = 4.0) -> None:
        self._stopping.set()
        self.post(lambda: self._ending.set())
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(wait)

    def present(self) -> List[Presence]:
        return list(self._present)

    def unpaired(self) -> List[Found]:
        return list(self._unpaired)

    @property
    def usb_status(self) -> str:
        states = set(dict(self._cable_states).values())
        for state in (usb.CONNECTED, usb.OLD_APP, usb.NO_APP):
            if state in states:
                return state
        return self._usb_general

    def send_state(self, id: str, state: dict) -> None:
        """Remembered, and sent again on every new connection."""
        self.post(self._set_state, _full_id(id), dict(state))

    def send_share(self, id: str, message: bytes, bulk: bool) -> None:
        """Part of a file or of the clipboard; dropped when the iPad is not there."""
        self.post(self._send_share, _full_id(id), message, bulk)

    def pair(self, found_id: str) -> PairingAttempt:
        """``found_id`` from unpaired(), or "address:192.168.1.20" for an iPad that cannot announce itself."""
        found = next((entry for entry in self._unpaired if entry.id == found_id), None)
        return PairingAttempt(self, found_id, found.name if found else "iPad", self.on_cable(found_id))

    def forget(self, id: str) -> None:
        """Also a secret that was agreed a moment ago; the connection ends once secrets() has none either."""
        self.post(self._fresh.pop, _full_id(id), None)

    def look_again(self) -> None:
        """Try every known iPad now instead of when its turn comes."""
        self.post(self._nudge_all)

    def attach(self, id: str, stream: Stream) -> None:
        self.post(self._attach, _full_id(id), stream)

    def detach(self, id: str, stream: Stream, reason: str = "stopped", text: str = "") -> None:
        self.post(self._detach, _full_id(id), stream, reason, text)

    def post(self, callback: Callable, *args) -> None:
        """Run it on the loop; dropped when the hub is not running."""
        loop = self._loop
        if loop is not None:
            try:
                loop.call_soon_threadsafe(callback, *args)
            except RuntimeError:                         # the loop has just closed
                pass

    def spawn(self, coroutine) -> Optional[Any]:
        """Run a coroutine on the loop: a concurrent Future, None when the hub is not running."""
        loop = self._loop
        if loop is not None:
            try:
                return asyncio.run_coroutine_threadsafe(coroutine, loop)
            except RuntimeError:
                pass
        coroutine.close()
        return None

    # ------------------------------------------------------------------ the hub's thread
    def _run(self) -> None:
        disable_power_throttling()
        raise_thread_priority()
        while not self._stopping.is_set():
            try:
                asyncio.run(self._main())
            except Exception as exc:  # noqa: BLE001  - must not happen; if it does, begin again
                self._log(f"iPad connections were interrupted: {type(exc).__name__}: {exc}")
            self._loop, states = None, self._states
            self._reset()
            if not self._stopping.is_set():
                self._states = states                    # nobody would send them again
            self._publish()
            self._stopping.wait(1.0)

    async def _main(self) -> None:
        self._ending = asyncio.Event()
        self._loop = asyncio.get_running_loop()
        self._running.set()
        jobs = [asyncio.create_task(job) for job in (self._watch_cable(), self._keep_up(), self._watch_network())]
        end = asyncio.create_task(self._ending.wait())
        try:
            if not self._stopping.is_set():
                done, _ = await asyncio.wait([end, *jobs], return_when=asyncio.FIRST_COMPLETED)
                for job in done - {end}:
                    job.result()                         # raises what went wrong
        finally:
            self._ending.set()
            for job in jobs:
                job.cancel()
            for id, link in self._links.items():         # a last word, then a clean end
                if id in self._streams:
                    link.outbox.put(pack_json(END, {"reason": "quit", "text": ""}))
                link.outbox.finish()
            until = time.monotonic() + 0.7
            while self._links and time.monotonic() < until:
                await asyncio.sleep(0.02)
            everything = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
            for task in everything:
                task.cancel()
            await asyncio.gather(*everything, return_exceptions=True)

    def _tell(self, event: str, *args) -> None:
        try:
            getattr(self.events, event)(*args)
        except Exception as exc:  # noqa: BLE001  - a fault there must not end the connections
            self._log(f"the event {event} failed: {type(exc).__name__}: {exc}")

    def _note(self, about: str, text: str) -> None:
        """Log a condition once, not at every try."""
        if self._notes.get(about) != text:
            self._notes[about] = text
            if text:
                self._log(text)

    def _publish(self) -> None:
        """Renew what other threads read; tell them if it differs."""
        present = tuple(link.presence for link in self._links.values())
        found: Dict[str, Found] = {}
        for seen in self._sightings:
            address = seen.places[0][0] if seen.places else ""
            id = PREFIX + (seen.app_id or f"old:{seen.name}")
            if id in self._links or (seen.app_id and self._secret(id) and id not in self._forgotten):
                continue
            detail, old = "", seen.version < VERSION or not seen.app_id
            if old:
                detail = tr("Has an older AirBridge app. Update it on the iPad.")
            elif seen.version > VERSION:
                detail = tr("Has a newer AirBridge app. Update AirBridge on this PC.")
            elif id in self._forgotten:
                detail = tr("This iPad has forgotten this PC. Pair it again.")
            found[id] = Found(id, IPAD, seen.name, address, "", detail, old=old)
        for stranger in self._strangers.values():
            if stranger.id not in self._links:
                found[stranger.id] = stranger
        if usb.OLD_APP in self._cable_states.values():
            found[PREFIX + "old:cable"] = Found(PREFIX + "old:cable", IPAD, "iPad", "", "",
                                                tr("Has an older AirBridge app. Update it on the iPad."), old=True)
        unpaired = tuple(found.values())
        if (present, unpaired) != (self._present, self._unpaired):
            self._present, self._unpaired = present, unpaired
            self._tell("presence_changed")

    # ------------------------------------------------------------------ what is known
    def _secret(self, id: str) -> Optional[bytes]:
        return self._fresh.get(id) or self._secrets.get(id)

    def places(self, id: str, every: bool = False) -> List[wifi.Place]:
        """Where this iPad may be: as announced now, and where it was last.  ``every`` = also the fixed port
        next to an announced one, in case the announcement is out of date."""
        if id.startswith("address:"):
            address = hello_mod.address(id[len("address:"):].strip())
            return [(address, self._wifi_port)] if address else []
        announced = [place for seen in self._sightings if seen.app_id and PREFIX + seen.app_id == id
                     for place in seen.places]
        # The known addresses come first: anybody can announce this id, and only so many places are tried.
        found = [(address, self._wifi_port)
                 for address in (self._latest.get(id, ""), hello_mod.address(self._addresses.get(id, "")))
                 if address and address not in [host for host, _ in announced]]          # one app, two ports: once
        found = list(dict.fromkeys(found)) + announced
        if every:
            found += [(host, self._wifi_port) for host, port in found if port != self._wifi_port]
        return found

    def adopt(self, presence: Presence, secret: bytes) -> None:
        """A new secret was agreed with this iPad (code or cable).  The connection follows after settle()."""
        self._holding.add(presence.id)
        self._fresh[presence.id] = secret
        self._forgotten.discard(presence.id)
        if presence.address:
            self._latest[presence.id] = presence.address
        self._log(f"paired with {presence.name}")
        self._tell("paired", presence.id, presence, secret)
        self._publish()

    def settle(self, id: str, but: Optional[int] = None) -> None:
        """The app has stored the secret too; connect in the ordinary way now."""
        self._holding.discard(id)
        self._begin_wifi(id)
        self._nudge(id)
        for device, stranger in list(self._strangers.items()):
            if stranger.id == id and device != but:      # it was asking over the cable, too
                self._begin_cable(device)

    def first_try(self, id: str, code: str) -> bool:
        """Note a code before it is proved.  False = it was tried lately: a failed proof can give away some of
        its bits, so it must not be used again."""
        now = time.monotonic()
        tried = {old: at for old, at in self._tried.get(id, {}).items() if now - at < REMEMBERED}
        self._tried[id] = tried
        if code in tried:
            return False
        tried[code] = now
        return True

    def on_cable(self, id: str) -> bool:
        return any(stranger.id == id for stranger in list(self._strangers.values()))

    async def ask(self, id: str) -> bool:
        """The person wants to pair an iPad that is on the cable: have it ask there, and wait for the answer."""
        answer = asyncio.get_running_loop().create_future()
        self._answers.setdefault(id, []).append(answer)
        for device, stranger in list(self._strangers.items()):
            if stranger.id == id and device in self._declined | self._let_go:
                self._begin_cable(device)
        async with asyncio.timeout(ANSWERING):
            return await answer

    def _answered(self, id: str, yes: bool) -> None:
        for answer in self._answers.pop(id, []):
            if not answer.done():
                answer.set_result(yes)

    async def _keep_up(self) -> None:
        """Follow the settings: a Wi-Fi task for each paired iPad, none for those that were forgotten."""
        while True:
            try:
                secrets = {_full_id(id): bytes(secret) for id, secret in self._read_secrets().items()
                           if secret and len(secret) == SECRET_LENGTH}
                addresses = {_full_id(id): address for id, address in self._read_addresses().items()}
            except Exception as exc:  # noqa: BLE001
                self._note("settings", f"could not read the paired iPads: {type(exc).__name__}")
                secrets, addresses = self._secrets, self._addresses
            for id in [id for id, secret in self._fresh.items() if secrets.get(id) == secret]:
                del self._fresh[id]
            changed = secrets != self._secrets
            self._secrets, self._addresses = secrets, addresses
            wanted = set(secrets) | set(self._fresh)
            for id in wanted:
                self._begin_wifi(id)
            for id in set(self._wifis) - wanted:
                self._wifis.pop(id).cancel()             # also ends its connection
                self._nudges.pop(id, None)
                self._forgotten.discard(id)
                self._states.pop(id, None)
                link = self._links.get(id)
                if link is not None and link.device is not None:
                    self._let_go.add(link.device)
                    link.outbox.finish()
            if changed:
                self._publish()
            await asyncio.sleep(0.5)

    def _begin_wifi(self, id: str) -> None:
        if id not in self._wifis or self._wifis[id].done():
            self._nudges[id] = asyncio.Event()
            self._wifis[id] = asyncio.create_task(self._wifi(id))

    def _nudge(self, id: str) -> None:
        if id in self._nudges:
            self._nudges[id].set()

    def _nudge_all(self) -> None:
        for nudge in self._nudges.values():
            nudge.set()

    # ------------------------------------------------------------------ ways in
    async def _watch_network(self) -> None:
        finder, known = None, None
        try:
            while True:
                try:
                    now = await asyncio.to_thread(links.own_addresses)
                except OSError as exc:                   # Windows cannot say now; the connections go on
                    self._note("addresses", f"could not read this PC's addresses: {exc}")
                    now = known
                if now != known:                         # joined another network, a hotspot came up ...
                    known = now
                    if finder is not None:
                        old, finder = finder, None
                        try:
                            await asyncio.to_thread(old.close)
                        except Exception as exc:  # noqa: BLE001  - its network is gone
                            self._log(f"Bonjour did not end cleanly: {type(exc).__name__}: {exc}")
                        self._seen([])
                    self._nudge_all()
                if finder is None:
                    try:
                        finder = await asyncio.to_thread(self._begin_finder)
                        self._note("bonjour", "")
                    except Exception as exc:  # noqa: BLE001  - e.g. no network at all; tried again
                        self._note("bonjour", f"cannot look for iPads on Wi-Fi now: {type(exc).__name__}: {exc}")
                await asyncio.sleep(5.0)
        finally:
            if finder is not None:
                threading.Thread(target=finder.close, daemon=True).start()       # may take seconds

    def _begin_finder(self) -> Any:
        finder = self._make_finder(lambda seen: self.post(self._seen, seen))
        if self._stopping.is_set():                      # nobody waits for it any more
            finder.close()
        return finder

    def _seen(self, sightings: List[wifi.Sighting]) -> None:
        before, self._sightings = set(self._sightings), list(sightings)
        for new in set(sightings) - before:
            self._nudge(PREFIX + new.app_id)
        self._publish()

    async def _wifi(self, id: str) -> None:
        """Connect to one iPad over Wi-Fi whenever nothing else connects it."""
        delay, nudge = FIRST_RETRY, self._nudges[id]
        while True:
            nudge.clear()
            if self._ending.is_set():
                return
            places, secret = self.places(id, every=delay > FIRST_RETRY), self._secret(id)
            if places and secret and id not in self._links and id not in self._holding:
                try:
                    link = await wifi.reach(places, lambda r, w, host: self._shake_hands(r, w, host, id, secret))
                    self._forgotten.discard(id)
                    self._note(id, "")
                    began = time.monotonic()
                    await self._serve(link)
                    if time.monotonic() - began >= STEADY:
                        delay = FIRST_RETRY
                    else:                                # an app that hangs up each time must not be stormed
                        nudge.clear()
                except wifi.NotKnown:
                    self._forgotten.add(id)
                    self._note(id, "an iPad does not know this PC any more; it must be paired again")
                    self._publish()
                except (OSError, TimeoutError, ProtocolError) as exc:
                    if isinstance(exc, wifi.WrongSecret):
                        self._forgotten.add(id)          # the cable or a code mends that
                        self._publish()
                    self._note(id, f"no connection over Wi-Fi: {type(exc).__name__}: {exc}")
                except Exception as exc:  # noqa: BLE001  - whatever one app does, the others stay
                    self._log(f"Wi-Fi connection failed: {type(exc).__name__}: {exc}")
            try:
                async with asyncio.timeout(delay):
                    await nudge.wait()
                delay = FIRST_RETRY
            except TimeoutError:
                delay = min(LAST_RETRY, delay * 2)

    async def _shake_hands(self, reader, writer, host: str, id: str, secret: bytes) -> Link:
        _, channel, message = await wifi.enter(reader, writer, self.pc_id, {id: secret}, self._hello())
        about = hello_mod.read(message)
        if PREFIX + about.id != id:
            raise ProtocolError("another iPad answered")
        self._latest[id] = host
        return Link(channel, WIFI, self.presence(about, WIFI, host))

    def _hello(self) -> bytes:
        return hello_mod.ours(self.pc_id.hex(), self.pc_name)

    async def _watch_cable(self) -> None:
        absent: Dict[int, int] = {}
        while True:
            try:
                attached = await usb.devices(self._usb_service)
                self._usb_general = usb.NO_IPAD
            except usb.UsbError:
                self._usb_general = usb.NO_DRIVER
                attached = None
            if attached is not None:
                for device in attached:
                    absent.pop(device, None)
                    if device not in self._cables or (self._cables[device].done() and device not in self._let_go):
                        self._begin_cable(device)
            for device in set(self._cables) - set(attached or ()):
                if attached is None and self._cable_states.get(device) == usb.CONNECTED:
                    continue                             # the service is busy, but the connection still works
                absent[device] = absent.get(device, 0) + 1
                if absent[device] >= 2:                  # unplugged, and not just one odd answer
                    absent.pop(device)
                    self._cables.pop(device).cancel()
                    self._cable_states.pop(device, None)
                    self._declined.discard(device)
                    self._let_go.discard(device)
                    self._strangers.pop(device, None)
                    self._publish()
            await asyncio.sleep(POLL if attached is not None else 3 * POLL)

    def _begin_cable(self, device: int) -> None:
        """Start, or start afresh, with one attached device."""
        before = self._cables.get(device)
        if before is not None:
            before.cancel()
        self._declined.discard(device)
        self._let_go.discard(device)
        self._strangers.pop(device, None)
        self._cable_states.setdefault(device, usb.NO_APP)
        self._cables[device] = asyncio.create_task(self._cable(device))

    async def _cable(self, device: int) -> None:
        """Keep one attached device connected, or have it paired."""
        while not self._ending.is_set():
            state = usb.NO_APP
            try:
                state = await self._try_cable(device)
            except (OSError, TimeoutError, usb.UsbError, ProtocolError) as exc:
                self._note(f"cable {device}", f"the cable connection failed: {type(exc).__name__}: {exc}")
            except Exception as exc:  # noqa: BLE001
                self._log(f"cable connection failed: {type(exc).__name__}: {exc}")
            self._cable_states[device] = state
            self._publish()
            if device in self._let_go:
                return                                   # until _begin_cable or replugged
            await asyncio.sleep(ASK_AGAIN if device in self._declined else 5.0 if state == usb.OLD_APP else CABLE_RETRY)

    async def _try_cable(self, device: int) -> str:
        """One connection from its beginning to its end: how things stand with this device now."""
        secrets = {**self._secrets, **self._fresh}
        if secrets:
            streams = await usb.open_app(self._usb_service, device)
            if streams is None:
                return usb.NO_APP
            link = None
            try:
                async with asyncio.timeout(GREETING):
                    id, channel, message = await wifi.enter(*streams, self.pc_id, secrets, self._hello())
                about = hello_mod.read(message)
                if PREFIX + about.id != id:
                    raise ProtocolError("another iPad answered")
                if about.address:
                    self._latest[id] = about.address
                link = Link(channel, CABLE, self.presence(about, CABLE, about.address))
                link.device = device
                self._strangers.pop(device, None)
                self._declined.discard(device)
                self._cable_states[device] = usb.CONNECTED
                await self._serve(link)
                if device not in self._let_go:
                    return usb.NO_APP
                presence = link.presence                 # forgotten on this PC
                self._strangers[device] = Found(id, IPAD, presence.name, presence.address, presence.model,
                                                tr("Not paired yet"), asking=True)
                return usb.CONNECTED
            except (wifi.NotKnown, wifi.WrongSecret):
                pass                                     # not this iPad's secrets: pair
            except (Closed, ConnectionError):
                return usb.OLD_APP if await self._is_old(device) else usb.NO_APP
            finally:
                if link is None:
                    streams[1].transport.abort()
        return await self._pair_cable(device)

    async def _pair_cable(self, device: int) -> str:
        """"ABC2": the person says yes on the iPad, then it gets a secret.  Nothing else ever happens here."""
        streams = await usb.open_app(self._usb_service, device)
        if streams is None:
            return usb.NO_APP
        channel, id, yes = Channel(*streams), "", False
        try:
            async with asyncio.timeout(GREETING):
                await channel.send(MAGIC_CABLE + self._hello())
                about = hello_mod.read(await channel.receive())
            presence = self.presence(about, CABLE, about.address)
            stranger = Found(presence.id, IPAD, about.name, about.address, about.model, presence.detail)
            if presence.old:
                self._strangers[device] = replace(stranger, old=about.version < VERSION)
                self._declined.add(device)
                return usb.OLD_APP if about.version < VERSION else usb.CONNECTED
            id = presence.id
            self._strangers[device] = replace(stranger, detail=tr("Tap Pair on the iPad"), asking=True)
            self._cable_states[device] = usb.CONNECTED
            self._publish()
            await self._await(channel, PAIR_OK, ANSWERING)
            secret = os.urandom(SECRET_LENGTH)
            await channel.send(pack(SECRET, secret))
            await self._await(channel, SECRET_STORED, GREETING)
            yes = True
            self._strangers.pop(device, None)
            self._declined.discard(device)
            self.adopt(presence, secret)
            self.settle(id, but=device)
            return usb.CONNECTED
        except (OSError, TimeoutError, ProtocolError) as exc:
            if not id:
                if not isinstance(exc, (Closed, ConnectionError)):
                    raise
                if device not in self._declined and await self._is_old(device):
                    return usb.OLD_APP
                self._declined.add(device)               # its person said no earlier
                return usb.CONNECTED
            self._declined.add(device)
            self._strangers[device] = replace(self._strangers[device], detail=tr("Not paired yet"))
            return usb.CONNECTED
        finally:
            if yes:
                channel.close()
            else:
                channel.abort()
            if id:
                self._answered(id, yes)

    async def _await(self, channel: Channel, kind: int, patience: float) -> None:
        """Until the app sends this one message.  Before that it may only say that it is still there."""
        async with asyncio.timeout(patience):
            while (got := (await channel.receive()).kind) != kind:
                if got != PING:
                    raise ProtocolError("not allowed while pairing")

    async def _is_old(self, device: int) -> bool:
        """AirBridge 1.x takes our first bytes for a message of impossible length and hangs up after 16 of them;
        version 2 waits for the rest.  Not with "ABC2": an app whose person said no closes that one at once."""
        streams = await usb.open_app(self._usb_service, device)
        if streams is None:
            return False
        reader, writer = streams
        try:
            writer.write((MAGIC_WIFI + self.pc_id)[:16])
            async with asyncio.timeout(1.0):
                return await reader.read(1) == b""
        except ConnectionError:
            return True
        except TimeoutError:
            return False
        finally:
            writer.transport.abort()

    def presence(self, about: hello_mod.Hello, route: str, address: str) -> Presence:
        detail = ("" if about.version == VERSION else tr("Update AirBridge on the iPad.")
                  if about.version < VERSION else tr("Update AirBridge on this PC."))
        return Presence(PREFIX + about.id, about.name, about.model, route, about.width, about.height, about.fps,
                        about.hevc, about.app, address, bool(detail), detail, about.share)

    # ------------------------------------------------------------------ one connection
    async def _serve(self, link: Link) -> None:
        """Until either side ends it."""
        jobs = [asyncio.create_task(self._write(link)), asyncio.create_task(self._read(link))]
        why = "closed"
        clean = False
        try:
            if not self._register(link):
                return
            done, _ = await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
            for job in done:
                error = job.exception()
                if isinstance(error, Finished):
                    clean = True
                elif isinstance(error, TimeoutError):
                    why = "silent for too long"
                elif error is not None and not isinstance(error, Closed):
                    why = f"{type(error).__name__}: {error}"
        finally:
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
            if clean:
                link.channel.close()                     # what was sent still arrives
            else:
                link.channel.abort()
            self._unregister(link, why)

    async def _write(self, link: Link) -> None:
        while True:
            message = await link.outbox.next(QUIET)
            async with asyncio.timeout(SILENCE):
                await link.channel.send(message)

    async def _read(self, link: Link) -> None:
        count = 0
        while True:
            async with asyncio.timeout(SILENCE):
                message = await link.channel.receive()
            self._handle(link, message)
            count += 1
            if count % 32 == 0:                          # a flood of messages must not starve the pictures
                await asyncio.sleep(0)

    def _handle(self, link: Link, message: Message) -> None:
        kind, id = message.kind, link.id
        if kind == PING or link.presence.old:
            return
        stream = self._streams.get(id) if self._links.get(id) is link else None
        if kind in INPUT:
            self._tell("input", id, kind, message.payload)
        elif kind in SHARING:
            if link.presence.share and self._links.get(id) is link and not self._offer_event(id, message):
                raise ProtocolError("more of a file than agreed")
        elif kind == SHOWN:
            if stream is not None:
                stream.shown(message.time_us)
        elif kind == NEED_KEY:
            if stream is not None:
                stream.need_key()
        elif kind == REQUEST:
            value = message.json()
            if value.get("action") in ("start", "stop", "set") and link.allow_request():
                request = {"action": value["action"]}
                if isinstance(value.get("sound"), bool):
                    request["sound"] = value["sound"]
                self._tell("request", id, request)
        elif kind == SIZE:
            value = message.json()
            width, height = (hello_mod.whole(value.get(side), hello_mod.SMALLEST, hello_mod.LARGEST, 0)
                             for side in ("width", "height"))
            if width and height:
                if id in self._sizes:
                    self._sizes.pop(id).cancel()
                self._sizes[id] = self._loop.call_later(SETTLE, self._resize, id, width, height)

    def _offer_event(self, id: str, message: Message) -> bool:
        try:
            return self.events.share(id, message) is not False
        except Exception as exc:  # noqa: BLE001
            self._log(f"the event share failed: {type(exc).__name__}: {exc}")
            return True

    def _resize(self, id: str, width: int, height: int) -> None:
        self._sizes.pop(id, None)
        link = self._links.get(id)
        if link is not None and (link.presence.width, link.presence.height) != (width, height):
            link.presence = replace(link.presence, width=width, height=height)
            self._publish()
            self._tell("size", id, width, height)

    def _register(self, link: Link) -> bool:
        """Make this the connection in use.  False if there is a better one."""
        before = self._links.get(link.id)
        if before is not None and before.route == CABLE and link.route == WIFI:
            return False
        self._links[link.id] = link
        if before is not None and before.presence.share:
            self._tell("share_link", link.id, False)     # a transfer does not move to the new connection
        if link.presence.share and not link.presence.old:
            self._tell("share_link", link.id, True)
        link.outbox.put(pack_json(STATE, self._states.get(link.id, IDLE_STATE)))
        self._log(f"{link.presence.name} connected ({link.route})")
        stream = self._streams.get(link.id)
        if stream is not None and not link.presence.old:
            stream.link_up(link)                         # begins with the format and a key frame
        if before is not None:
            before.outbox.clear_video()
            if before.route == link.route:               # the old one is dead, only nobody had noticed
                before.outbox.finish()
            else:
                self._loop.call_later(MOVE, self._retire, before, link, 10)
        self._publish()
        return True

    def _retire(self, before: Link, link: Link, patience: int) -> None:
        """End the connection that the picture has left, once the new one has shown a key frame.

        Until then the app keeps the last picture on its glass.
        """
        live = link.id in self._streams and not link.presence.old
        if live and link.outbox.needs_key and patience and self._links.get(link.id) is link:
            self._loop.call_later(0.2, self._retire, before, link, patience - 1)
            return
        if live:
            before.outbox.put(pack_json(END, {"reason": "replaced", "text": ""}))
        before.outbox.finish()

    def _unregister(self, link: Link, why: str) -> None:
        if self._links.get(link.id) is not link:
            return
        del self._links[link.id]
        if link.presence.share:
            self._tell("share_link", link.id, False)
        self._log(f"{link.presence.name} left ({link.route}: {why})")
        stream = self._streams.get(link.id)
        if stream is not None and not link.presence.old:
            stream.link_down()
        self._nudge(link.id)
        self._publish()

    # ------------------------------------------------------------------ pictures
    def _set_state(self, id: str, state: dict) -> None:
        self._states[id] = state
        link = self._links.get(id)
        if link is not None:
            link.outbox.put(pack_json(STATE, state))

    def _send_share(self, id: str, message: bytes, bulk: bool) -> None:
        link = self._links.get(id)
        if link is not None and link.presence.share and not link.presence.old:
            (link.outbox.put_bulk if bulk else link.outbox.put)(message)

    def _attach(self, id: str, stream: Stream) -> None:
        before, self._streams[id] = self._streams.get(id), stream
        if before is not None and before is not stream:
            before.link_down()
        link = self._links.get(id)
        if link is not None and not link.presence.old:
            stream.link_up(link)

    def _detach(self, id: str, stream: Stream, reason: str, text: str) -> None:
        if self._streams.get(id) is not stream:
            return
        del self._streams[id]
        stream.link_down()                               # no frame may follow the END
        link = self._links.get(id)
        if link is not None and not link.presence.old:
            link.outbox.clear_video()
            link.outbox.put(pack_json(END, {"reason": reason, "text": text}))
