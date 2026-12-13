"""Sender clock and the AirPlay timing (NTP-style) responder.

During mirroring the *receiver* polls the *sender* over UDP to learn the
sender's clock; video timestamps in the mirror stream are expressed on that
same clock.  The receiver sends 32-byte requests (0x80 0xd2 ...) to the
``timingPort`` announced in SETUP and expects 32-byte replies (0x80 0xd3 ...):

    bytes  8..15  origin    = transmit time copied from the request (bytes 24..31)
    bytes 16..23  receive   = sender clock when the request arrived
    bytes 24..31  transmit  = sender clock when the reply left

All three are big-endian Q32.32 timestamps.

TWO ENCODINGS OF ONE CLOCK - getting this wrong freezes the picture.  Like Apple's
own senders, the clock simply counts time since boot.  Timing packets carry it with
the NTP 1900->1970 offset (2208988800 s) added to the seconds; the timestamps in the
video packet headers carry it *without* that offset.  The receiver removes the offset
from what it learned over the timing channel before it compares.  A video timestamp
that includes the offset therefore lies ~70 years in the receiver's future: it accepts
every frame (the connection looks perfectly healthy), shows the first one and then
holds the rest for a moment that never comes.
"""
from __future__ import annotations

import socket
import struct
import threading
import time

NTP_EPOCH_OFFSET = 2208988800  # seconds between 1900-01-01 and 1970-01-01
_NS = 1_000_000_000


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
