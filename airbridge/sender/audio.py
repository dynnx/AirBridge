"""The PC's sound for an Apple TV that shows its picture.  EXPERIMENTAL: see docs/PROTOCOL.md.

Never heard on a real Apple TV yet.  What is known comes from public descriptions of the protocol; the
tests check it against a stand-in receiver.  So the rule everywhere: whatever goes wrong here, the
picture goes on without sound.

Sound travels in small UDP packets of 352 samples.  Each has a position (its RTP time, counted in
samples), and once a second a sync packet on a second port says which position is to be heard at which
time of the clock the picture uses as well (see timing.py).  A sound recorded at T is heard at T + lead,
exactly when the picture of T is shown: this is what keeps the two together.

    pack_alac    352 samples as an uncompressed ALAC block (that form of ALAC needs no encoder)
    Track        recorded pieces -> blocks with a position; follows the clock of the sound card
    SoundStream  seals and sends the blocks, sends the sync packets, repeats what the TV has missed
"""
from __future__ import annotations

import array
import secrets
import socket
import struct
import sys
import threading
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Tuple

from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

from airbridge.sender.timing import SenderClock, Timeline

STREAM_TYPE_SOUND = 96
RATE = 44100
BLOCK = 352                      # samples in one packet, 8 ms
FRAME = 4                        # bytes in one sample: left and right, 16 bits each
ALAC = 0x40000                   # "44.1 kHz, 16 bit, stereo ALAC" in the receiver's lists of formats
HISTORY = 256                    # packets kept for repeating, about 2 s
SYNC_EVERY = 1.0                 # seconds
MAX_GAP = RATE                   # a longer hole in the recording is not filled with silence
JITTER = RATE * 3 // 100         # recording times wobble; only more than this is a hole
_NS = 1_000_000_000
_U32 = 0xFFFFFFFF


# --------------------------------------------------------------------------- asking for the stream
def takes_sound(info: Dict[str, Any]) -> bool:
    """Whether the receiver's /info leaves room for our format.  One that says nothing gets the benefit."""
    formats = info.get("supportedFormats")
    mask = formats.get("screenStream") if isinstance(formats, dict) else None
    return not isinstance(mask, int) or bool(mask & ALAC)


def describe(info: Dict[str, Any], key: bytes, control_port: int, lead_ms: float) -> Dict[str, Any]:
    """The entry for "streams" in SETUP."""
    stream: Dict[str, Any] = {
        "type": STREAM_TYPE_SOUND, "ct": 2, "spf": BLOCK, "sr": RATE, "audioFormat": ALAC,
        "audioMode": "default", "usingScreen": True, "shk": key,
        "streamConnectionID": secrets.randbits(62) | 1,
        "latencyMin": 0, "latencyMax": int(lead_ms * RATE / 1000),
    }
    try:
        connections = bool(int(info.get("features") or 0) >> 59 & 1)
    except (TypeError, ValueError):
        connections = False
    if connections:                      # newer receivers have the ports in here
        stream.update(isMedia=False, supportsDynamicStreamID=True, streamConnections={
            "streamConnectionTypeRTP": {"streamConnectionKeyUseStreamEncryptionKey": True},
            "streamConnectionTypeRTCP": {"streamConnectionKeyPort": control_port}})
    else:
        stream["controlPort"] = control_port
    return stream


def ports(reply: Dict[str, Any]) -> Tuple[int, int]:
    """(data port, control port) out of the answer; 0 = not given."""
    for stream in reply.get("streams") or []:
        if not isinstance(stream, dict) or stream.get("type") != STREAM_TYPE_SOUND:
            continue
        found = [stream.get("dataPort"), stream.get("controlPort")]
        connections = stream.get("streamConnections")
        if isinstance(connections, dict):
            for index, name in enumerate(("streamConnectionTypeRTP", "streamConnectionTypeRTCP")):
                part = connections.get(name)
                if isinstance(part, dict):
                    found[index] = part.get("streamConnectionKeyPort") or found[index]
        data, control = (p if isinstance(p, int) and 0 < p < 65536 else 0 for p in found)
        return data, control
    return 0, 0


# --------------------------------------------------------------------------- samples
def pack_alac(pcm: bytes) -> bytes:
    """``BLOCK`` samples, 16-bit little endian, as one uncompressed ALAC block."""
    samples = array.array("h")
    samples.frombytes(pcm)
    if sys.byteorder == "little":
        samples.byteswap()
    count = len(pcm) // FRAME
    # 3 bits "a pair of channels", 4 + 12 bits zero, 1 bit "size follows", 2 bits zero, 1 bit "not
    # compressed", 32 bits number of samples; then the samples, and 3 bits "end"
    head = (1 << 52) | (0b1001 << 32) | count
    bits = 55 + len(pcm) * 8 + 3
    size = (bits + 7) // 8
    value = (((head << (len(pcm) * 8)) | int.from_bytes(samples.tobytes(), "big")) << 3) | 0b111
    return (value << (size * 8 - bits)).to_bytes(size, "big")


class Track:
    """Recorded pieces in, blocks of 352 samples with their position out.

    The recording times say when a sample was heard on this PC.  They wobble by some milliseconds, and
    the sound card's 44100 samples a second are never exactly that on the PC's clock.  So the line
    "position -> time" follows the recording times slowly, and only a real hole moves the position.
    """

    FOLLOW = 256                 # pieces of 10 ms: the line catches up within a few seconds

    def __init__(self, first: Optional[int] = None) -> None:
        self.first = secrets.randbits(32) if first is None else first      # RTP time of sample 0
        self.taken = 0                                    # samples up to the end of the buffer
        self._start_ns: Optional[float] = None            # when sample 0 was recorded
        self._rest = b""

    def add(self, captured_ns: int, pcm: bytes) -> List[Tuple[int, bytes]]:
        """``captured_ns``: when the first sample of ``pcm`` was recorded."""
        pcm = pcm[:len(pcm) // FRAME * FRAME]
        if not pcm:
            return []
        blocks: List[Tuple[int, bytes]] = []
        if self._start_ns is None:
            self._start_ns = float(captured_ns)
        error_ns = captured_ns - (self._start_ns + self.taken * _NS / RATE)
        off = int(error_ns * RATE / _NS)
        if off > MAX_GAP:                                 # nothing played for a while: go on later
            filled = -len(self._rest) % (BLOCK * FRAME)
            blocks += self._cut(b"\0" * filled)
            self.taken += off - filled // FRAME
        elif off > JITTER:
            pcm = b"\0" * (off * FRAME) + pcm
        elif off < -JITTER:                               # recorded twice, or the clock was set back
            pcm = pcm[-off * FRAME:]
        else:
            self._start_ns += error_ns / self.FOLLOW
        return blocks + self._cut(pcm)

    def _cut(self, pcm: bytes) -> List[Tuple[int, bytes]]:
        data = self._rest + pcm
        position = self.taken - len(self._rest) // FRAME
        self.taken += len(pcm) // FRAME
        size = BLOCK * FRAME
        end = len(data) // size * size
        self._rest = data[end:]
        return [((self.first + position + at // FRAME) & _U32, data[at:at + size])
                for at in range(0, end, size)]

    def position(self, time_ns: int) -> Optional[int]:
        """RTP time of what was recorded at ``time_ns``; None before the first piece."""
        if self._start_ns is None:
            return None
        return (self.first + int((time_ns - self._start_ns) * RATE / _NS)) & _U32


# --------------------------------------------------------------------------- packets
def sync_packet(position: int, now_ns: int, timeline: Timeline, first: bool) -> bytes:
    """"``position`` is to be heard now", on the clock the picture is stamped on."""
    clock = timeline.receiver_clock
    if clock is not None:
        return struct.pack(">BBHIQIQ", 0x90 if first else 0x80, 0xD7, 4, position,
                           (now_ns + (clock.offset_ns or 0)) & 0xFFFFFFFFFFFFFFFF, position, clock.clock_id)
    return struct.pack(">BBHIQI", 0x90 if first else 0x80, 0xD4, 7, position,
                       SenderClock.to_ntp64(now_ns), position)


class SoundStream:
    """Two UDP sockets: sealed sound on one, sync packets and repeats on the other."""

    def __init__(self, local_ip: str, remote_ip: str, clock: SenderClock) -> None:
        self.remote_ip, self.clock = remote_ip, clock
        self.key = secrets.token_bytes(32)
        self.track = Track()
        self.sent = self.repeated = self.failed = 0
        self._seal = ChaCha20Poly1305(self.key)
        self._counter = 0
        self._sequence = 1
        self._kept: "OrderedDict[int, bytes]" = OrderedDict()
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._timeline: Optional[Timeline] = None
        self._thread: Optional[threading.Thread] = None
        self._data_port = self._control_port = 0
        self._data = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._control = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            self._data.bind((local_ip, 0))
            self._data.setblocking(False)            # a full buffer loses a packet, it never waits
            self._control.bind((local_ip, 0))
            self._control.settimeout(0.1)
        except OSError:
            self.close()
            raise
        self.control_port = self._control.getsockname()[1]

    def start(self, data_port: int, control_port: int, timeline: Timeline) -> None:
        self._data_port, self._control_port, self._timeline = data_port, control_port, timeline
        self._thread = threading.Thread(target=self._run, name="airplay-sound", daemon=True)
        self._thread.start()

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    def close(self) -> None:
        self._closed.set()
        for sock in (self._data, self._control):
            try:
                sock.close()
            except OSError:
                pass
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(1.0)

    # ------------------------------------------------------------------ sound
    def send(self, captured_ns: int, pcm: bytes) -> None:
        """Called for every recorded piece, always from the same thread."""
        with self._lock:
            packets = [self._pack(position, block) for position, block in self.track.add(captured_ns, pcm)]
        for packet in packets:
            self._send(self._data, packet, self._data_port)

    def _pack(self, position: int, block: bytes) -> bytes:
        head = struct.pack(">BBHII", 0x80, 0x60, self._sequence, position, 0)
        nonce = struct.pack("<Q", self._counter)
        packet = head + self._seal.encrypt(b"\0\0\0\0" + nonce, pack_alac(block), head[4:12]) + nonce
        self._kept[self._sequence] = packet
        if len(self._kept) > HISTORY:
            self._kept.popitem(last=False)
        self._sequence = (self._sequence + 1) & 0xFFFF
        self._counter += 1
        return packet

    def _send(self, sock: socket.socket, packet: bytes, port: int) -> None:
        try:
            sock.sendto(packet, (self.remote_ip, port))
            self.sent += sock is self._data
        except (OSError, ValueError):                # a lost packet; whether the TV is gone, the picture knows
            self.failed += 1

    # ------------------------------------------------------------------ control thread
    def _run(self) -> None:
        last: Optional[int] = None
        while not self._closed.is_set():
            now = self.clock.now_ns()
            if (last is None or now - last >= SYNC_EVERY * _NS) and self._sync(now, last is None):
                last = now
            try:
                data, sender = self._control.recvfrom(256)
            except socket.timeout:
                continue
            except ConnectionResetError:             # Windows: the TV has closed that port
                continue
            except OSError:
                break
            if sender[0] == self.remote_ip:
                self._repeat(data)

    def _sync(self, now_ns: int, first: bool) -> bool:
        with self._lock:
            position = self.track.position(now_ns - self._timeline.lead_ns)
        if position is None:
            return False
        self._send(self._control, sync_packet(position, now_ns, self._timeline, first), self._control_port)
        return True

    def _repeat(self, request: bytes) -> None:
        """The TV has missed packets."""
        if len(request) < 8 or request[1] & 0x7F != 0x55:
            return
        missing, count = struct.unpack(">HH", request[4:8])
        for number in range(missing, missing + min(count, HISTORY)):
            number &= 0xFFFF
            with self._lock:
                packet = self._kept.get(number)
            answer = b"\x80\xd6" + request[2:4]
            answer += packet if packet is not None else struct.pack(">HH", number, 0)
            self._send(self._control, answer, self._control_port)
            self.repeated += packet is not None
