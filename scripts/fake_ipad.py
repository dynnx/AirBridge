"""A stand-in for the AirBridge app on an iPad, in Python: for tests, and for trying the PC side without one.

    .venv\\Scripts\\python.exe scripts\\fake_ipad.py [--name "Fake iPad"] [--pair] [--announce] [--save out.h264]

It behaves as ipad-app/ does: a cable door (behind a pretend Apple service, see FakeUsb), a Wi-Fi door,
pairing with a code, HELLO, SHOWN, NEED_KEY, REQUEST, input, rotation; and, for tests, it can misbehave.
Ports are random unless given.  Tell AirBridge about the pretend service with AIRBRIDGE_USB=127.0.0.1:<port>.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import plistlib
import struct
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from airbridge.ipad import pairing  # noqa: E402
from airbridge.ipad import protocol as p  # noqa: E402
from airbridge.ipad.channel import (Channel, Closed, Message, ProtocolError, derive, exchange,  # noqa: E402
                                     public_key)


class Loop:
    """An event loop on its own thread; plain functions for the test's thread."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self._thread.start()

    def call(self, coroutine, wait: float = 5.0):
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result(wait)

    def close(self) -> None:
        async def finish():
            tasks = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        if self.loop.is_running():
            self.call(finish())
            self.loop.call_soon_threadsafe(self.loop.stop)
            self._thread.join(3)
            self.loop.close()


class Connection:
    """One PC on one way in, as the app sees it."""

    def __init__(self, channel: Channel, cable: bool) -> None:
        self.channel, self.cable = channel, cable
        self.pc_id = ""
        self.kinds: List[int] = []               # every message type that came, in order
        self.open = True
        self.lock = asyncio.Lock()

    async def send(self, message: bytes) -> None:
        async with self.lock:
            await self.channel.send(message)


class FakeIpad:
    """All methods may be called from any thread.  ``pcs``: PC id (hex) -> secret, as in the app's keychain."""

    def __init__(self, loop: Loop, name: str = "Fake iPad", *, app_id: str = "", model: str = "iPad15,7",
                 width: int = 2360, height: int = 1640, fps: int = 60, hevc: bool = True, version: int = 2,
                 old: bool = False, address: str = "", pcs: Optional[Dict[str, bytes]] = None,
                 log: Callable[[str], None] = lambda text: None) -> None:
        self.loop, self.name, self.model = loop, name, model
        self.id = app_id or str(uuid.uuid4())
        self.width, self.height, self.fps, self.hevc = width, height, fps, hevc
        self.version = version
        self.old = old                           # behaves like AirBridge 1.3, which hangs up on a version 2 PC
        self.address = address
        self.share = 1                           # 0 = an app from before the clipboard and files
        self.accepts = False                     # the person's switch in the app
        self.answers = True                      # False = never confirms what comes
        self.pc_shares = 0                       # what the PC said in its HELLO
        self.received: Dict[int, dict] = {}      # number -> the offer, with "data"
        self.cancelled: Dict[int, str] = {}      # number -> reason
        self.confirmed: Dict[int, int] = {}      # number -> bytes that the PC has
        self.pcs: Dict[str, bytes] = dict(pcs or {})
        self.log = log
        # ways to misbehave
        self.pings = True
        self.silent = False                      # never says HELLO
        self.reading_pause = 0.0                 # seconds between messages: a slow network
        self.garbage: Optional[bytes] = None     # raw bytes instead of HELLO
        # what happened
        self.connections: List[Connection] = []
        self.arrivals = 0                        # connections accepted, also those that came to nothing
        self.states: List[dict] = []
        self.ends: List[dict] = []
        self.sound_bytes = 0
        self.pc_names: Dict[str, str] = {}
        self.problems: List[str] = []            # what a real decoder would choke on
        # the picture, as the app keeps it: it belongs to the connection that sent the last CONFIG
        self.config: Optional[Tuple[int, int, int, int]] = None
        self.configs = self.frames = self.keys = 0
        self.source: Optional[Connection] = None
        self.source_id = ""
        self.paused = False
        self.waiting_for_key = True
        self.last_shown = 0
        self.save = None
        # pairing
        self.pairing_open = False
        self.code: Optional[str] = None          # what it shows now
        self.next_code: Optional[str] = None     # else a random one
        self.failed = 0
        self.rounds = 0                          # commitments that a PC has sent
        self.pc_keys: List[bytes] = []           # the public keys that PCs and this app used, in turn
        self.confirm: Optional[bool] = True      # cable: the answer to "Pair with <PC name>?"; None = no answer yet
        self.asked = 0
        self.declined: set = set()               # PC ids; until unplugged
        # ways to cheat while pairing
        self.believes: Optional[str] = None      # goes through the rounds with this code, not the one shown
        self.careless = False                    # does not hang up when the PC is wrong
        self.skip_rounds = False                 # claims to be paired without them
        self.public: Optional[bytes] = None      # answers with this public key; b"" = the PC's own
        self._server: Optional[asyncio.Server] = None
        self.port = 0

    # ------------------------------------------------------------------ the person at the iPad
    def listen(self, port: int = 0, host: str = "127.0.0.1") -> Tuple[str, int]:
        async def begin():
            self._server = await asyncio.start_server(self._wifi, host, port)
            return self._server.sockets[0].getsockname()[:2]
        address = self.loop.call(begin())
        self.port = address[1]
        return address

    def leave(self) -> None:
        """The app is closed or in the background: iPadOS closes its sockets."""
        async def end():
            if self._server is not None:
                self._server.close()
                self._server = None
            for connection in list(self.connections):
                connection.channel.abort()
        self.loop.call(end())

    @property
    def open(self) -> List[Connection]:
        return [connection for connection in self.connections if connection.open and connection.pc_id]

    def _best(self) -> Optional[Connection]:
        if self.source is not None and self.source.open:
            return self.source
        ready = self.open
        return next((c for c in reversed(ready) if c.cable), ready[-1] if ready else None)

    def send(self, message: bytes) -> bool:
        best = self._best()
        if best is None:
            return False
        try:
            self.loop.call(best.send(message))
        except OSError:                          # the PC has just hung up
            return False
        return True

    def request(self, action: str, sound: Optional[bool] = None) -> bool:
        return self.send(p.pack_json(p.REQUEST, {"action": action, **({} if sound is None else {"sound": sound})}))

    def rotate(self) -> None:
        self.width, self.height = self.height, self.width
        self.send(p.pack_json(p.SIZE, {"width": self.width, "height": self.height}))

    def touch(self, *fingers: Tuple[int, int, int, int]) -> None:
        self.send(p.pack(p.TOUCH, bytes([len(fingers)]) + b"".join(struct.pack("<BBHH", *f) for f in fingers)))

    def key(self, usage: int, down: bool) -> None:
        self.send(p.pack(p.KEY, struct.pack("<HB", usage, down)))

    def type(self, text: str) -> None:
        self.send(p.pack(p.TEXT, text.encode("utf-8")))

    def need_key(self) -> None:
        self.waiting_for_key = True
        self.send(p.pack(p.NEED_KEY))

    def forget(self, pc_id: str) -> None:
        self.pcs.pop(pc_id, None)

    # ------------------------------------------------------------------ ways in
    async def cable(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await self._accept(reader, writer, True)

    async def _wifi(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await self._accept(reader, writer, False)

    async def _accept(self, reader, writer, cable: bool) -> None:
        self.arrivals += 1
        try:
            if self.old:                         # wants 16 bytes on the cable, 36 on Wi-Fi, and does not like them
                await reader.readexactly(16 if cable else 36)
                return
            magic = await reader.readexactly(4)
            if magic == p.MAGIC_WIFI:
                await self._known(reader, writer, cable)
            elif magic == p.MAGIC_CABLE and cable:
                await self._ask(Channel(reader, writer))
            elif magic == p.MAGIC_PAIR and not cable:
                await self._pair(reader, writer, await reader.readexactly(32))
        except (OSError, asyncio.IncompleteReadError, ProtocolError) as exc:
            self.log(f"connection refused: {type(exc).__name__}: {exc}")
        finally:
            writer.close()

    async def _known(self, reader, writer, cable: bool) -> None:
        hello = await reader.readexactly(48)
        pc_id, theirs = hello[:16].hex(), hello[16:]
        secret = self.pcs.get(pc_id)
        if self.silent:
            await asyncio.sleep(3600)
        if secret is None:
            writer.write(b"\x00")
            await writer.drain()
            return
        private = os.urandom(32)
        ours = public_key(private)
        self.pc_keys += [theirs, ours]
        writer.write(b"\x01" + ours)
        to_app, to_pc = derive(exchange(private, theirs), secret, theirs, ours)
        await self._talk(Connection(Channel(reader, writer, to_pc, to_app, largest=p.MAX_MESSAGE), cable), pc_id)

    async def _ask(self, channel: Channel) -> None:
        """Pairing over the cable: "Pair with <PC name>?"."""
        if self.silent:
            await asyncio.sleep(3600)
        connection = Connection(channel, True)
        await self._introduce(connection, None)
        if connection.pc_id in self.declined and not self.pairing_open:
            return
        await connection.send(self._hello())
        self.asked += 1
        pings = asyncio.create_task(self._ping(connection))
        try:
            while self.confirm is None:
                await asyncio.sleep(0.02)
            if not self.confirm:
                self.declined.add(connection.pc_id)
                return
            await connection.send(p.pack(p.PAIR_OK))
            while (message := await channel.receive()).kind != p.SECRET:
                if message.kind != p.PING:
                    self.problems.append(f"message {message.kind} while pairing")
            self.pcs[connection.pc_id] = message.payload
            await connection.send(p.pack(p.SECRET_STORED))
        finally:
            pings.cancel()

    def _hello(self) -> bytes:
        return self.garbage or p.pack_json(p.HELLO, {
            "v": self.version, "app": "2.2.0", "id": self.id, "name": self.name, "model": self.model,
            "width": self.width, "height": self.height, "fps": self.fps, "hevc": self.hevc,
            "address": self.address, **({"share": self.share} if self.share else {})})

    async def _introduce(self, connection: Connection, expected: Optional[str]) -> None:
        message = await connection.channel.receive()
        if message.kind != p.HELLO:
            raise ProtocolError("the PC did not introduce itself")
        about = message.json()
        if expected is not None and about["id"] != expected:
            raise ProtocolError("another PC")
        connection.pc_id = about["id"]
        self.pc_names[connection.pc_id] = about["name"]
        self.pc_shares = about.get("share", 0)

    async def _talk(self, connection: Connection, expected: str) -> None:
        self.connections.append(connection)
        jobs = []
        try:
            await connection.send(self._hello())
            await self._introduce(connection, expected)
            if self.share and self.pc_shares:
                await connection.send(p.pack_json(p.ACCEPTS, {"on": self.accepts}))
            jobs = [asyncio.create_task(self._ping(connection)), asyncio.create_task(self._read(connection))]
            done, _ = await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
            for job in done:
                job.result()
        except (OSError, TimeoutError, ProtocolError) as exc:
            if not isinstance(exc, (Closed, OSError)):
                self.log(f"connection ended: {exc}")
        finally:
            connection.open = False
            for job in jobs:
                job.cancel()
            if self.source is connection:
                self.source, self.waiting_for_key = None, True
            connection.channel.abort()

    async def _ping(self, connection: Connection) -> None:
        while True:
            await asyncio.sleep(1.0)
            if self.pings:
                await connection.send(p.pack(p.PING))

    async def _read(self, connection: Connection) -> None:
        while True:
            async with asyncio.timeout(p.SILENCE):
                message = await connection.channel.receive()
            connection.kinds.append(message.kind)
            await self._handle(connection, message)
            if self.reading_pause:
                await asyncio.sleep(self.reading_pause)

    async def _handle(self, connection: Connection, message: Message) -> None:
        kind = message.kind
        if kind == p.STATE:
            self.states.append(message.json())
        elif kind == p.CONFIG:
            before = self.source
            if before is not None and before.open and before.pc_id != connection.pc_id:
                await before.send(p.pack_json(p.REQUEST, {"action": "stop"}))
            if connection.pc_id not in self.pcs:
                self.problems.append("a picture from a PC that is not paired")
            self.source, self.source_id = connection, connection.pc_id
            self.config = struct.unpack_from("<HHHH", message.payload)
            self.configs += 1
            self.waiting_for_key, self.paused = True, False
            self.log(f"picture {self.config} from {self.pc_names.get(connection.pc_id)}")
        elif kind == p.FRAME:
            await self._show(connection, message)
        elif kind == p.AUDIO:
            self.sound_bytes += len(message.payload)
        elif kind in p.SHARING:
            await self._share(connection, message)
        elif kind == p.END:
            end = message.json()
            self.ends.append(end)
            if connection is self.source:
                self.waiting_for_key = True
                if end["reason"] == "paused":
                    self.paused = True
                else:
                    self.source = None
            self.log(f"end of the picture: {end}")

    # ------------------------------------------------------------------ clipboard and files
    def accept(self, on: bool) -> None:
        self.accepts = on
        self.send(p.pack_json(p.ACCEPTS, {"on": on}))

    def offer(self, number: int, kind: str, size: int, name: str = "") -> None:
        self.send(p.pack_json(p.OFFER, {"id": number, "kind": kind, "size": size, "name": name}))

    def give(self, number: int, kind: str, data: bytes, name: str = "", wait: float = 5.0) -> bool:
        """The whole way, as the app does it.  False = the PC did not want it."""
        self.offer(number, kind, len(data), name)
        sent, end = 0, time.monotonic() + wait
        while time.monotonic() < end and number not in self.cancelled:
            got = self.confirmed.get(number)
            if got == len(data):
                return True
            if got is not None and sent < len(data) and sent - got < 128 << 10:
                self.piece(number, data[sent:sent + (32 << 10)])
                sent += 32 << 10
            else:
                time.sleep(0.002)
        return False

    def piece(self, number: int, data: bytes) -> None:
        self.send(p.pack(p.CHUNK, struct.pack("<I", number) + data))

    async def _share(self, connection: Connection, message: Message) -> None:
        if not self.share:
            self.problems.append("the clipboard or a file for an app that does not know them")
        elif message.kind == p.OFFER:
            offer = {**message.json(), "data": b""}
            if not self.accepts:
                await connection.send(p.pack_json(p.CANCEL, {"id": offer["id"], "reason": "off"}))
                return
            self.received[offer["id"]] = offer
            if self.answers:
                await connection.send(p.pack(p.GOT, struct.pack("<IQ", offer["id"], 0)))
        elif message.kind == p.CHUNK:
            number, = struct.unpack_from("<I", message.payload)
            offer = self.received.get(number)
            if offer is not None:
                offer["data"] += message.payload[4:]
                if self.answers:
                    await connection.send(p.pack(p.GOT, struct.pack("<IQ", number, len(offer["data"]))))
        elif message.kind == p.GOT:
            number, got = struct.unpack("<IQ", message.payload)
            self.confirmed[number] = got
        elif message.kind == p.CANCEL:
            value = message.json()
            self.cancelled[value["id"]] = value["reason"]

    async def _show(self, connection: Connection, message: Message) -> None:
        if connection is not self.source:
            self.problems.append("a frame from a connection that does not own the picture")
            return
        key = bool(message.flags & p.FLAG_KEY)
        if self.waiting_for_key and not key:
            self.problems.append("a frame that needs earlier ones")
            return
        self.waiting_for_key = self.paused = False
        self.frames += 1
        self.keys += key
        if self.save is not None:
            self.save.write(message.payload)
        if message.time_us >= self.last_shown + 95_000 or message.time_us < self.last_shown:
            self.last_shown = message.time_us
            await connection.send(p.pack(p.SHOWN, time_us=message.time_us))

    # ------------------------------------------------------------------ pairing
    async def _pair(self, reader, writer, theirs: bytes) -> None:
        if not self.pairing_open or self.code is not None:
            writer.write(b"\x00")
            await writer.drain()
            return
        private = os.urandom(32)
        ours = public_key(private)
        self.pc_keys += [theirs, ours]
        self.code = self.next_code or f"{int.from_bytes(os.urandom(8), 'big') % 1_000_000:06d}"
        self.log(f"code {self.code[:3]} {self.code[3:]}")
        proved = False
        try:
            writer.write(b"\x01" + (ours if self.public is None else self.public or theirs))
            keys = pairing.agree(private, theirs, theirs, ours)
            connection = Connection(Channel(reader, writer, keys.to_pc, keys.to_app), False)
            if self.skip_rounds:
                await connection.send(self._hello())
                await connection.send(p.pack(p.PAIR_OK))
                await reader.read(1000)
                return
            for number, bit in enumerate(pairing.bits(self.believes or self.code)):
                nonce = os.urandom(32)
                async with asyncio.timeout(180 if number == 0 else 10):
                    settled = await reader.readexactly(32)
                    self.rounds += 1
                    writer.write(pairing.commitment(nonce, b"app", theirs, ours, number, bit))
                    shown = await reader.readexactly(32)
                if settled != pairing.commitment(shown, b"pc", theirs, ours, number, bit) and not self.careless:
                    return
                writer.write(nonce)
            proved = True
            await connection.send(self._hello())
            await self._introduce(connection, None)
            await connection.send(p.pack(p.PAIR_OK))
            async with asyncio.timeout(10):
                while (await connection.channel.receive()).kind != p.PAIR_OK:
                    pass
            self.pcs[connection.pc_id] = keys.secret
            self.pairing_open = False
            self.log(f"paired with {self.pc_names[connection.pc_id]}")
        finally:
            self.code = None
            self.failed += not proved
            if self.failed >= 5:
                self.pairing_open = False


class FakeUsb:
    """Apple's service with any number of devices on the cable: device number -> FakeIpad (None = app closed)."""

    def __init__(self, loop: Loop, devices: Optional[Dict[int, Optional[FakeIpad]]] = None, port: int = 0) -> None:
        self.loop, self.devices = loop, dict(devices or {})
        self.asked: List[dict] = []
        self._tunnels: Dict[int, List[asyncio.StreamWriter]] = {}

        async def begin():
            self._server = await asyncio.start_server(self._serve, "127.0.0.1", port)
            return self._server.sockets[0].getsockname()[:2]
        self.address = loop.call(begin())

    def plug(self, device: int, ipad: Optional[FakeIpad]) -> None:
        self.devices[device] = ipad

    def unplug(self, device: int) -> None:
        async def pull():
            for writer in self._tunnels.pop(device, []):
                writer.transport.abort()
        ipad = self.devices.pop(device, None)
        if ipad is not None:
            ipad.declined.clear()
        self.loop.call(pull())

    def close(self) -> None:
        async def end():
            self._server.close()
        self.loop.call(end())

    async def _serve(self, reader, writer) -> None:
        try:
            size, version, kind, tag = struct.unpack("<IIII", await reader.readexactly(16))
            request = plistlib.loads(await reader.readexactly(size - 16))
            self.asked.append(request)
            ipad = None
            if request["MessageType"] == "ListDevices":
                over_wifi = [{"DeviceID": 90, "Properties": {"ConnectionType": "Network"}}]
                answer = {"DeviceList": over_wifi + [
                    {"DeviceID": device, "Properties": {"ConnectionType": "USB"}} for device in self.devices]}
            else:
                assert request["PortNumber"] == 0xC2BA                   # 47810 in network byte order
                ipad = self.devices.get(request["DeviceID"])
                answer = {"MessageType": "Result", "Number": 0 if ipad else 3}
            body = plistlib.dumps(answer)
            writer.write(struct.pack("<IIII", len(body) + 16, version, kind, tag) + body)
            await writer.drain()
            if ipad is not None:
                self._tunnels.setdefault(request["DeviceID"], []).append(writer)
                await ipad.cable(reader, writer)
        except (OSError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--name", default="Fake iPad")
    parser.add_argument("--size", default="2360x1640")
    parser.add_argument("--fps", type=int, default=60)
    parser.add_argument("--id", default="11111111-2222-3333-4444-555555555555")
    parser.add_argument("--port", type=int, default=0, help="Wi-Fi door; 0 = any")
    parser.add_argument("--usb-port", type=int, default=0, help="pretend Apple service; 0 = any")
    parser.add_argument("--no-cable", action="store_true")
    parser.add_argument("--host", default="127.0.0.1", help="0.0.0.0 to be reached from other PCs")
    parser.add_argument("--announce", action="store_true", help="with Bonjour: every AirBridge around sees it")
    parser.add_argument("--pair", action="store_true", help="open the pairing screen")
    parser.add_argument("--start", action="store_true", help="ask for the picture as soon as a PC is there")
    parser.add_argument("--rotate", type=float, default=0, help="turn every so many seconds")
    parser.add_argument("--save", type=Path, help="write the frames there (4-byte NAL lengths)")
    parser.add_argument("--secs", type=float, default=0, help="0 = until Ctrl+C")
    args = parser.parse_args()
    width, height = map(int, args.size.split("x"))
    loop = Loop()
    ipad = FakeIpad(loop, args.name, app_id=args.id, width=width, height=height, fps=args.fps,
                    log=lambda text: print(text, flush=True))
    ipad.pairing_open = args.pair
    address = ipad.listen(args.port, args.host)
    print(f"Wi-Fi door {address[0]}:{address[1]}", flush=True)
    if not args.no_cable:
        usb = FakeUsb(loop, {7: ipad}, args.usb_port)
        print(f"cable: set AIRBRIDGE_USB={usb.address[0]}:{usb.address[1]}", flush=True)
    if args.save:
        ipad.save = args.save.open("wb")
    announcer = None
    if args.announce:
        import socket

        from zeroconf import ServiceInfo, Zeroconf

        from airbridge.ipad.links import current_links
        places = ["127.0.0.1"] if args.host == "127.0.0.1" else [link.address for link in current_links()]
        announcer = Zeroconf()
        announcer.register_service(ServiceInfo(
            p.SERVICE, f"{args.name}.{p.SERVICE}", address[1], addresses=[socket.inet_aton(a) for a in places],
            properties={"id": ipad.id, "v": "2"}))
    began, asked, turned, seen = time.monotonic(), False, time.monotonic(), 0
    try:
        while not args.secs or time.monotonic() - began < args.secs:
            time.sleep(1)
            if args.start and not asked and ipad.request("start"):
                asked = True
            if args.rotate and time.monotonic() - turned > args.rotate:
                turned = time.monotonic()
                ipad.rotate()
            if ipad.frames != seen:
                print(f"{ipad.frames - seen} frames, {ipad.keys} key frames so far, sound {ipad.sound_bytes} bytes, "
                      f"problems {ipad.problems[-3:]}", flush=True)
                seen = ipad.frames
    except KeyboardInterrupt:
        pass
    finally:
        if announcer is not None:
            announcer.close()
        if ipad.save is not None:
            ipad.save.close()
        loop.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
