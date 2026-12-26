"""Pair with an iPad over Wi-Fi: it shows a 6-digit code, the person types it on the PC.

Both sides then prove to each other, one bit at a time, that they know the code, without telling it;
somebody in the middle has one guess in a million per code.  Formats: docs/APP-PROTOCOL.md, "ABP2".
An iPad on the cable needs no code: its person is asked there (hub._pair_cable).
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, List, Optional

from airbridge.ipad import hello as hello_mod
from airbridge.ipad import wifi
from airbridge.ipad.channel import Channel, Closed, ProtocolError, exchange, hkdf, public_key, read_exactly
from airbridge.ipad.protocol import MAGIC_PAIR, PAIR_OK, pack
from airbridge.text import tr

if TYPE_CHECKING:
    from airbridge.ipad.hub import Hub

ROUNDS = 20                          # one bit of the code in each
TRIES = 3
PATIENCE = 120.0                     # seconds for opening the pairing screen on the iPad
REMEMBERED = 600.0                   # seconds during which a code that was tried is not tried again
TYPING = 185.0                       # seconds for typing the code; the iPad waits for 180
PROVING = 10.0                       # seconds for each of the steps after that


@dataclass(frozen=True)
class PairingKeys:
    secret: bytes = field(repr=False)
    to_app: bytes = field(repr=False)
    to_pc: bytes = field(repr=False)


def commitment(nonce: bytes, side: bytes, pc_public: bytes, app_public: bytes, number: int, bit: int) -> bytes:
    """One side ("pc" or "app") settles for one bit of the code without telling it yet."""
    return hmac.new(nonce, b"ABP2 " + side + pc_public + app_public + bytes((number, bit)), hashlib.sha256).digest()


def bits(code: str) -> List[int]:
    return [int(code) >> number & 1 for number in range(ROUNDS)]


def agree(private: bytes, other_public: bytes, pc_public: bytes, app_public: bytes) -> PairingKeys:
    """What both sides have once the code was proved."""
    shared, salt = exchange(private, other_public), hashlib.sha256(MAGIC_PAIR + pc_public + app_public).digest()
    return PairingKeys(hkdf(shared, salt, "airbridge 2 pair secret"),
                       hkdf(shared, salt, "airbridge 2 pair pc to app"),
                       hkdf(shared, salt, "airbridge 2 pair app to pc"))


class _Failed(Exception):
    """The text is for the person."""


class _WrongCode(Exception):
    pass


class PairingAttempt:
    """Pairing with one iPad, at most TRIES codes.  The callbacks come on the hub's thread:

    ``on_ready()``           the iPad shows a code now; comes again for each new code
    ``on_wrong(tries_left)`` the code did not match; the iPad will show a new one.  Also for a code that was
                             tried before: that costs no try, and on_ready() follows for the code still shown
    ``on_done(ok, text)``    once, unless the attempt is cancelled
    With ``by_cable`` there is no code: the person answers on the iPad and only on_done comes.
    """

    def __init__(self, hub: "Hub", found_id: str, name: str, by_cable: bool = False) -> None:
        self.name, self.by_cable = name, by_cable
        self._hub, self._id = hub, found_id
        self._on_ready: Callable[[], None] = lambda: None
        self._on_wrong: Callable[[int], None] = lambda left: None
        self._on_done: Callable[[bool, str], None] = lambda ok, text: None
        self._lock = threading.Lock()
        self._job: Optional[Any] = None
        self._typed: Optional[asyncio.Future] = None     # the code from the person, while the iPad shows one
        self._over = False

    # ------------------------------------------------------------------ any thread
    def start(self, on_ready: Callable[[], None], on_done: Callable[[bool, str], None],
              on_wrong: Optional[Callable[[int], None]] = None) -> None:
        self._on_ready, self._on_done = on_ready, on_done
        self._on_wrong = on_wrong or self._on_wrong
        self._job = self._hub.spawn(self._run())
        if self._job is None:
            self._finish(False, tr("AirBridge is not ready yet. Try again."))

    def submit(self, code: str) -> bool:
        """Have the code checked; on_done or on_wrong tells the result.  False = that is not a code, or the
        iPad does not show one now."""
        digits = "".join(c for c in code if c in "0123456789")
        with self._lock:
            typed, self._typed = (self._typed, None) if len(digits) == 6 else (None, self._typed)
        if typed is None:
            return False
        self._hub.post(lambda: typed.done() or typed.set_result(digits))
        return True

    def cancel(self) -> None:
        with self._lock:
            self._over = True
            self._typed = None
        if self._job is not None:
            self._job.cancel()

    # ------------------------------------------------------------------ the hub's loop
    def _finish(self, ok: bool, text: str) -> None:
        with self._lock:
            if self._over:
                return
            self._over = True
            self._typed = None
        self._on_done(ok, text)

    async def _run(self) -> None:
        try:
            if self._hub.on_cable(self._id):
                self.by_cable = True
                if not await self._hub.ask(self._id):
                    raise _Failed(tr("Pairing was not confirmed on the iPad."))
                return self._finish(True, "")
            for left in reversed(range(TRIES)):
                try:
                    await self._attempt(left + 1)
                    return self._finish(True, "")
                except _WrongCode:
                    if left:
                        self._on_wrong(left)
            raise _Failed(tr("That code did not match. Look at the iPad and try again."))
        except _Failed as exc:
            self._finish(False, str(exc))
        except (OSError, TimeoutError, ProtocolError):
            self._finish(False, tr("The iPad ended the pairing. Try again."))
        except Exception as exc:  # noqa: BLE001
            self._finish(False, f"{type(exc).__name__}: {exc}")

    async def _attempt(self, tries: int) -> None:
        """One code.  ``tries`` = how many are left, this one included."""
        reader, writer, private, ours, theirs, host = await self._meet()
        first = asyncio.create_task(read_exactly(reader, 32))    # also notices when the iPad gives up
        try:
            until = time.monotonic() + TYPING
            while not self._hub.first_try(self._id, code := await self._code(first, until)):
                self._on_wrong(tries)
            async with asyncio.timeout(PROVING):
                await self._prove(reader, writer, first, ours, theirs, code)
            keys = agree(private, theirs, ours, theirs)
            async with asyncio.timeout(PROVING):
                await self._exchange(Channel(reader, writer, keys.to_app, keys.to_pc), keys, host)
        finally:
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)
            writer.close()

    async def _meet(self):
        """Wait until the iPad shows a code."""
        until, tries = time.monotonic() + PATIENCE, 0
        while True:
            found = next((entry for entry in self._hub.unpaired() if entry.id == self._id), None)
            if found is not None and found.old:
                raise _Failed(found.detail)
            reached = True
            try:
                return await wifi.reach(self._hub.places(self._id, every=tries > 0), self._knock)
            except (wifi.NotKnown, ProtocolError):       # there, but its pairing screen is not open yet
                pass
            except (OSError, TimeoutError):
                reached = False
            tries += 1
            if time.monotonic() > until:
                raise _Failed(tr("Open AirBridge on the iPad, choose to add a PC there, then try again.") if reached
                              else tr("The iPad does not answer. Is it on the same Wi-Fi as this PC?"))
            await asyncio.sleep(0.5)

    async def _knock(self, reader, writer, host: str):
        private = os.urandom(32)
        ours = public_key(private)
        writer.write(MAGIC_PAIR + ours)
        theirs = await wifi.answer(reader)
        exchange(private, theirs)                        # refuses unusable keys before anybody types
        return reader, writer, private, ours, theirs, host

    async def _code(self, first: asyncio.Task, until: float) -> str:
        """What the person types."""
        typed = asyncio.get_running_loop().create_future()
        with self._lock:
            self._typed = None if self._over else typed
        self._on_ready()
        await asyncio.wait((typed, first), timeout=max(0.0, until - time.monotonic()),
                           return_when=asyncio.FIRST_COMPLETED)
        with self._lock:
            self._typed = None
        if first.done() and first.exception() is None:
            raise ProtocolError("the app was too early")
        if not typed.done() or first.done():
            raise _Failed(tr("The iPad closed its pairing screen. Try again."))
        return typed.result()

    @staticmethod
    async def _prove(reader, writer, first: asyncio.Task, ours: bytes, theirs: bytes, code: str) -> None:
        """Each side settles for a bit, then both show theirs.  Whoever is wrong learns nothing more."""
        try:
            for number, bit in enumerate(bits(code)):
                nonce = os.urandom(32)
                writer.write(commitment(nonce, b"pc", ours, theirs, number, bit))
                settled = await (first if number == 0 else read_exactly(reader, 32))
                writer.write(nonce)
                shown = await read_exactly(reader, 32)
                if not hmac.compare_digest(settled, commitment(shown, b"app", ours, theirs, number, bit)):
                    raise _WrongCode
        except (Closed, ConnectionError) as exc:         # the app hangs up at the first wrong bit
            raise _WrongCode from exc

    async def _exchange(self, channel: Channel, keys: PairingKeys, host: str) -> None:
        await channel.send(hello_mod.ours(self._hub.pc_id.hex(), self._hub.pc_name))
        about = hello_mod.read(await channel.receive())
        if self._id.startswith("ipad:") and self._id != "ipad:" + about.id:
            raise ProtocolError("another iPad answered")
        presence = self._hub.presence(about, "Wi-Fi", host)
        if presence.old:
            raise _Failed(presence.detail)
        self.name = about.name
        while (await channel.receive()).kind != PAIR_OK:
            pass
        self._hub.adopt(presence, keys.secret)
        try:
            await channel.send(pack(PAIR_OK))
            try:                                         # the app stores it and closes; then all is settled
                async with asyncio.timeout(1.0):
                    while True:
                        await channel.receive()
            except (TimeoutError, ProtocolError):
                pass
        finally:
            self._hub.settle(presence.id)
