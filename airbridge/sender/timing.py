"""When should the receiver show a frame?  Clocks and presentation times for mirroring.

Every video packet says when its picture is due.  Two things have to be right, and the
receiver complains about neither - the picture just freezes or stutters:

WHOSE CLOCK.  Current receivers (AirPlay feature 41, "PTP") run their own network clock and
take video stamped on *that* timeline.  Each of their RTSP responses says what time it is
over there, so nothing has to be sent back to this PC: ``ReceiverClock``.  Older receivers
ask the sender for its time over UDP instead: ``SenderClock`` + ``TimingResponder`` (below).

HOW FAR AHEAD.  A frame must reach the receiver *before* it is due.  Stamped with its bare
capture time it is late by definition, so ``Timeline`` adds a small lead.  That lead is
also the delay you see on the TV; the receiver is told about it as ``latencyMs``.

The older, NTP-style exchange
-----------------------------
During mirroring the *receiver* polls the *sender* over UDP to learn the
sender's clock; video timestamps in the mirror stream are expressed on that
same clock.  The receiver sends 32-byte requests (0x80 0xd2 ...) to the
``timingPort`` announced in SETUP and expects 32-byte replies (0x80 0xd3 ...):

    bytes  8..15  origin    = transmit time copied from the request (bytes 24..31)
    bytes 16..23  receive   = sender clock when the request arrived
    bytes 24..31  transmit  = sender clock when the reply left

All three are big-endian Q32.32 timestamps.

TWO ENCODINGS OF ONE CLOCK - getting this wrong freezes the picture.  The clock
simply counts time since boot.  Timing packets carry it with the NTP 1900->1970
offset (2208988800 s) added to the seconds; the timestamps in the
video packet headers carry it *without* that offset.  The receiver removes the offset
from what it learned over the timing channel before it compares.  A video timestamp
that includes the offset therefore lies ~70 years in the receiver's future: it accepts
every frame (the connection looks perfectly healthy), shows the first one and then
holds the rest for a moment that never comes.
"""
from __future__ import annotations

import collections
import socket
import struct
import threading
import time
from typing import Deque, Mapping, Optional

NTP_EPOCH_OFFSET = 2208988800  # seconds between 1900-01-01 and 1970-01-01
DEFAULT_LEAD_MS = 75.0         # how far ahead of its capture a frame is due on the TV
_NS = 1_000_000_000
_U64 = 0xFFFFFFFFFFFFFFFF


def _make_qpc_ns():
    """Return a function giving QueryPerformanceCounter time in nanoseconds.

    The native capture helper stamps frames on this very clock, so capture times
    can be mapped onto the sender clock exactly.
    """
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        freq = ctypes.c_int64()
        kernel32.QueryPerformanceFrequency(ctypes.byref(freq))
        frequency = freq.value
        if frequency <= 0:
            raise OSError("no performance counter")
        query = kernel32.QueryPerformanceCounter

        def qpc_ns() -> int:
            ticks = ctypes.c_int64()
            query(ctypes.byref(ticks))
            return ticks.value * _NS // frequency

        qpc_ns()
        return qpc_ns
    except Exception:  # noqa: BLE001  (non-Windows / exotic hosts)
        return time.perf_counter_ns


qpc_ns = _make_qpc_ns()


class SenderClock:
    """The sender's clock: nanoseconds since boot, straight from the performance counter.

    It is monotonic - system time adjustments can never make stream timestamps jump
    (which would stall the receiver's renderer) - and it is the clock the capture
    helper stamps frames with, so capture times need no conversion.
    """

    def now_ns(self) -> int:
        return qpc_ns()

    def from_qpc(self, qpc_value_ns: int) -> int:
        """Map a QueryPerformanceCounter time (ns) onto this clock (they are the same)."""
        return qpc_value_ns

    @staticmethod
    def to_ntp64(ns: int) -> int:
        """Timing-packet form: Q32.32 with the 1900->1970 offset added to the seconds."""
        sec, rem = divmod(ns, _NS)
        return (((sec + NTP_EPOCH_OFFSET) & 0xFFFFFFFF) << 32) | ((rem << 32) // _NS)

    @staticmethod
    def to_stream64(ns: int) -> int:
        """Video-header form: Q32.32 *without* the offset (see the module docstring)."""
        sec, rem = divmod(ns, _NS)
        return ((sec & 0xFFFFFFFF) << 32) | ((rem << 32) // _NS)


class ReceiverClock:
    """The receiver's clock, learned from the headers of its RTSP responses.

        X-Apple-RequestReceivedTimestamp   receiver time (ms since it booted) when our
                                           request arrived
        X-Apple-ProcessingTime             ms it then took to answer

    Their sum is the receiver's time when it sent the response.  By the time we read that,
    a network delay has passed, so every sample is a little *behind* and never ahead: the
    largest offset among the recent ones is the most accurate.
    """

    SAMPLES = 16        # one per /feedback (every 2 s), so clock drift ages out in ~30 s

    def __init__(self, clock_id: int) -> None:
        self.clock_id = int(clock_id) & _U64      # plists carry it as a signed integer
        self.offset_ns: Optional[int] = None      # receiver clock minus SenderClock
        self._offsets: Deque[int] = collections.deque(maxlen=self.SAMPLES)

    def observe(self, headers: Mapping[str, str], received_ns: int) -> bool:
        """Learn from one response read at ``received_ns`` (SenderClock time)."""
        lowered = {str(name).lower(): value for name, value in headers.items()}
        try:
            milliseconds = int(lowered["x-apple-requestreceivedtimestamp"])
            milliseconds += int(lowered.get("x-apple-processingtime") or 0)
        except (KeyError, TypeError, ValueError):
            return False
        self._offsets.append(milliseconds * 1_000_000 - received_ns)
        self.offset_ns = max(self._offsets)
        return True


class Timeline:
    """Turns capture times into the presentation timestamps of video packets."""

    def __init__(self, lead_ms: float = DEFAULT_LEAD_MS,
                 receiver_clock: Optional[ReceiverClock] = None) -> None:
        self.lead_ns = int(lead_ms * 1_000_000)
        self.receiver_clock = receiver_clock
        self._last = 0

    @property
    def clock_id(self) -> int:
        """Identity of the clock the timestamps are on; 0 = the sender's (NTP-style)."""
        return self.receiver_clock.clock_id if self.receiver_clock is not None else 0

    def stamp(self, capture_ns: int) -> int:
        """Header timestamp for a frame captured at ``capture_ns``; strictly increasing."""
        due_ns = capture_ns + self.lead_ns
        if self.receiver_clock is not None:
            due_ns += self.receiver_clock.offset_ns or 0
        self._last = max(self._last + 1, SenderClock.to_stream64(due_ns))
        return self._last


class TimingResponder:
    """UDP responder answering the receiver's timing requests."""

    def __init__(self, clock: SenderClock, bind_ip: str = "0.0.0.0") -> None:
        self.clock = clock
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((bind_ip, 0))
        self.sock.settimeout(0.5)
        self.port = self.sock.getsockname()[1]
        self.requests = 0
        self._running = False
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._running = True
        self._thread = threading.Thread(target=self._run, name="airplay-timing", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        try:
            self.sock.close()
        except OSError:
            pass
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=1.0)

    def _run(self) -> None:
        pack = struct.pack
        while self._running:
            try:
                data, addr = self.sock.recvfrom(256)
            except socket.timeout:
                continue
            except OSError:
                break
            received = self.clock.now_ns()
            if len(data) < 32 or (data[1] & 0x7F) != 0x52:
                continue
            reply = (b"\x80\xd3" + data[2:4] + b"\x00\x00\x00\x00" + data[24:32]
                     + pack(">Q", self.clock.to_ntp64(received))
                     + pack(">Q", self.clock.to_ntp64(self.clock.now_ns())))
            try:
                self.sock.sendto(reply, addr)
                self.requests += 1
            except OSError:
                break
