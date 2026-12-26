"""Find AirBridge apps in the same network and connect to them.

The app announces itself (Bonjour, ``_airbridge._tcp``) while it is open.  iPadOS allows that only
with the Local Network permission, but accepting connections needs none; so each iPad's last address
is tried as well.  Formats: docs/APP-PROTOCOL.md.
"""
from __future__ import annotations

import asyncio
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Awaitable, Callable, Dict, Iterable, List, Optional, Tuple, TypeVar

from zeroconf import IPVersion, ServiceBrowser, Zeroconf

from airbridge.ipad.channel import (Channel, Message, ProtocolError, derive, exchange, public_key, read_exactly,
                                     read_record)
from airbridge.ipad.protocol import MAGIC_WIFI, SERVICE

Place = Tuple[str, int]
Result = TypeVar("Result")
CONNECT, HANDSHAKE = 2.5, 3.0        # seconds
MAX_PLACES = 6                       # per iPad
MAX_NAMES = 64                       # announcements that are followed; anybody can make them up


class NotKnown(Exception):
    """The app answered that it does not know this PC (or is not in pairing mode)."""


class WrongSecret(ProtocolError):
    """The app knows this PC, but not by a secret that this PC has."""


@dataclass(frozen=True)
class Sighting:
    """An app that announces itself.  Everything here can be made up by anybody in the network."""
    name: str
    app_id: str                              # "" = the app is older than 2.0
    version: int
    places: Tuple[Place, ...]


async def answer(reader: asyncio.StreamReader) -> bytes:
    """The app's first answer: a yes with its public key, or a no."""
    verdict = await read_exactly(reader, 1)
    if verdict == b"\x00":
        raise NotKnown
    if verdict != b"\x01":
        raise ProtocolError("unexpected answer")
    return await read_exactly(reader, 32)


async def enter(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, pc_id: bytes,
                secrets: Dict[str, bytes], hello: bytes) -> Tuple[str, Channel, Message]:
    """Begin an ordinary connection ("ABW2"): (whose secret fits, the channel, the app's HELLO).

    Over the cable nobody says which iPad it is, so there are several secrets to try; the app's HELLO
    comes at once and opens with the right one only.
    """
    private = os.urandom(32)
    ours = public_key(private)
    writer.write(MAGIC_WIFI + pc_id + ours)
    theirs = await answer(reader)
    shared = exchange(private, theirs)
    channels = {id: Channel(reader, writer, *derive(shared, secret, ours, theirs)) for id, secret in secrets.items()}
    if len(channels) == 1:
        await next(iter(channels.values())).send(hello)          # no need to wait
    length, record = await read_record(reader)
    for id, channel in channels.items():
        try:
            message = channel.open_record(length, record)
        except ProtocolError:
            continue
        if len(channels) > 1:
            await channel.send(hello)
        return id, channel, message
    raise WrongSecret("the app has another secret")


def _discard(task: "asyncio.Task") -> None:
    if not task.cancelled() and task.exception() is None:
        task.result()[1].transport.abort()


async def reach(places: Iterable[Place],
                handshake: Callable[[asyncio.StreamReader, asyncio.StreamWriter, str], Awaitable[Result]]) -> Result:
    """Try all places at once; shake hands with one at a time, so that the app sees one PC only once.

    The result of the first handshake that works, else the most telling error.
    """
    dials = {asyncio.create_task(asyncio.open_connection(host, port)): host
             for host, port in list(dict.fromkeys(places))[:MAX_PLACES]}
    waiting, unused = set(dials), set(dials)
    failure: Exception = OSError("no address is known")
    until = time.monotonic() + CONNECT
    try:
        while waiting:
            done, waiting = await asyncio.wait(waiting, timeout=max(0.0, until - time.monotonic()),
                                               return_when=asyncio.FIRST_COMPLETED)
            if not done:
                if isinstance(failure, OSError):
                    failure = TimeoutError("no answer")
                break
            for dial in done:
                if dial.exception() is not None:
                    continue
                unused.discard(dial)
                reader, writer = dial.result()
                try:
                    async with asyncio.timeout(HANDSHAKE):
                        return await handshake(reader, writer, dials[dial])
                except (OSError, TimeoutError, ProtocolError, NotKnown) as exc:
                    writer.transport.abort()
                    if not isinstance(failure, NotKnown):
                        failure = exc
                except BaseException:
                    writer.transport.abort()
                    raise
        raise failure
    finally:
        for dial in unused:
            dial.cancel()
            dial.add_done_callback(_discard)


class Finder:
    """Follows the announcements.  ``on_change`` gets all of them, on any thread, after each change."""

    def __init__(self, on_change: Callable[[List[Sighting]], None]) -> None:
        self._on_change = on_change
        self._lock = threading.Lock()
        self._seen: Dict[str, Optional[Sighting]] = {}
        self._closed = threading.Event()
        # several, so that one iPad that does not answer cannot hold up the others
        self._workers = ThreadPoolExecutor(4, thread_name_prefix="airbridge-bonjour")
        self._zeroconf = Zeroconf(ip_version=IPVersion.V4Only)
        self._browser = ServiceBrowser(self._zeroconf, SERVICE, self)

    def add_service(self, _zeroconf, _kind, name: str) -> None:
        with self._lock:
            if self._closed.is_set() or (name not in self._seen and len(self._seen) >= MAX_NAMES):
                return
            self._seen.setdefault(name, None)
        try:
            self._workers.submit(self._resolve, name)
        except RuntimeError:                     # closing
            pass

    update_service = add_service

    def remove_service(self, _zeroconf, _kind, name: str) -> None:
        with self._lock:
            self._seen.pop(name, None)
        self._tell()

    def _resolve(self, name: str) -> None:
        for _ in range(3):
            info = None
            try:
                info = self._zeroconf.get_service_info(SERVICE, name, 1500)
            except Exception:  # noqa: BLE001  - closing, or an announcement zeroconf cannot digest
                pass
            if info is not None and info.port:
                break
            if self._closed.wait(1.0):
                return
        else:
            return
        found = sighting(name, info.port, info.parsed_addresses(IPVersion.V4Only), info.properties)
        with self._lock:
            if self._closed.is_set() or name not in self._seen:       # gone again meanwhile
                return
            self._seen[name] = found
        self._tell()

    def _tell(self) -> None:
        with self._lock:
            if self._closed.is_set():
                return
            found = [entry for entry in self._seen.values() if entry is not None]
        self._on_change(found)

    def close(self) -> None:
        self._closed.set()
        self._workers.shutdown(wait=False, cancel_futures=True)
        self._zeroconf.close()


def sighting(name: str, port: int, addresses: Iterable[str], properties: Dict[bytes, Optional[bytes]]) -> Sighting:
    from airbridge.ipad.hello import app_id, clean
    title = clean(name[:-len(SERVICE) - 1] if name.endswith("." + SERVICE) else name) or "iPad"
    try:
        version = int((properties.get(b"v") or b"1")[:3])
    except ValueError:
        version = 1
    identity = app_id((properties.get(b"id") or b"")[:64].decode("ascii", "replace"))
    return Sighting(title, identity, version, tuple((address, port) for address in list(addresses)[:4]))
