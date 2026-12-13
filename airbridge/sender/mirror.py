"""AirPlay screen-mirroring data channel (stream type 110), sender side.

Wire format, verified packet-by-packet against an Apple TV 4K on tvOS 27 (a wrong
key, nonce layout or AAD makes the receiver close the connection at exactly the
offending packet):

    128-byte header, always in the clear
        0..3    body size, uint32 LE (for video frames this includes the 16-byte tag)
        4       opcode: 0 = video frame, 1 = video config
        5       0x10 on key frames
        6..7    0x16 0x01 (H.264) / 0x1e 0x01 (HEVC) on config packets
        8..15   when the picture is due, uint64 LE, Q32.32 seconds (see timing.py: whose
                clock, how far ahead, and WITHOUT the 1900->1970 offset that NTP-style
                timing packets add).  None of this can be checked from the sender: the
                receiver accepts every packet and the picture simply freezes.
        16..63  picture size as float32 LE (config packets)
        40..47  identity of the clock the timestamp is on, uint64 LE (frames; 0 = ours)

    config body   the avcC / hvcC record, in the clear
    frame body    length-prefixed NAL units sealed with ChaCha20-Poly1305
                    key    HKDF-SHA512 of the HomeKit pair-verify secret with salt
                           "DataStream-Salt<streamConnectionID>" and info
                           "DataStream-Output-Encryption-Key"
                    nonce  32 zero bits + 64-bit little-endian frame counter (from 0)
                    AAD    the 128-byte header
                  the 16-byte tag follows the ciphertext

Once a second an empty packet (opcode 2, byte 6 = 0x1e, nothing else) keeps the channel
alive; it is not sealed and does not count as a frame.

This is the session's own HomeKit-derived transport security; no FairPlay.
"""
from __future__ import annotations

import socket
import struct
import threading
import time
from typing import Optional

from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

HEADER_LEN = 128
TAG_LEN = 16
OP_VIDEO = 0
OP_CONFIG = 1
OP_HEARTBEAT = 2
FLAG_KEYFRAME = 0x10
CODEC_H264 = 0x16
CODEC_HEVC = 0x1E

_HEAD = struct.Struct("<IBBBBQ")       # size, opcode, flags, option0, option1, timestamp


class MirrorStreamError(Exception):
    """The video connection failed (receiver closed it, or the network stalled)."""


def strip_parameter_sets(au: "bytes | memoryview", hevc: bool = False) -> bytes:
    """Reduce a length-prefixed access unit to the NAL units that carry picture data.

    Parameter sets travel in the config packet and timing in the packet header, so
    parameter sets, delimiters and SEI are dropped.  Returns the input unchanged when
    there is nothing to remove.
    """
    view = memoryview(au)
    size = len(view)
    pos = 0
    keep: list[tuple[int, int]] = []
    dropped = False
    while pos + 4 <= size:
        nal_len = int.from_bytes(view[pos:pos + 4], "big")
        end = pos + 4 + nal_len
        if nal_len <= 0 or end > size:
            break
        first = view[pos + 4]
        if hevc:
            nal_type = (first >> 1) & 0x3F
            drop = nal_type >= 32                    # VPS, SPS, PPS, AUD, SEI ... (not slices)
        else:
            nal_type = first & 0x1F
            drop = nal_type >= 6                     # SEI, SPS, PPS, AUD ... (not slices)
        if drop:
            dropped = True
        else:
            keep.append((pos, end))
        pos = end
    if not dropped:
        return bytes(view)
    return b"".join(bytes(view[a:b]) for a, b in keep)


class MirrorStream:
    """Owns the TCP video connection and seals/sends mirror packets."""

    def __init__(self, host: str, port: int, key: bytes, *, local_addr: Optional[str] = None,
                 connect_timeout: float = 5.0, send_timeout: float = 4.0,
                 sndbuf: int = 192 * 1024) -> None:
        if len(key) != 32:
            raise ValueError("stream key must be 32 bytes")
        self._aead = ChaCha20Poly1305(key)
        self._counter = 0
        self._lock = threading.Lock()
        src = (local_addr, 0) if local_addr else None
        try:
            self.sock = socket.create_connection((host, port), timeout=connect_timeout,
                                                 source_address=src)
        except OSError as exc:
            raise MirrorStreamError(f"could not open the video connection ({exc})") from exc
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        try:
            # A small send buffer keeps stale video from piling up locally when the
            # link is slower than the encoder: back-pressure reaches the capture
            # pipeline within a few frames instead of growing latency.
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, int(sndbuf))
        except OSError:
            pass
        self.sock.settimeout(send_timeout)
        self.closed = False
        self.frames_sent = 0
        self.bytes_sent = 0
        self.last_send_seconds = 0.0

    # ------------------------------------------------------------------ sending
    def _send(self, data: bytes) -> None:
        if self.closed:
            raise MirrorStreamError("video connection is closed")
        started = time.perf_counter()
        try:
            self.sock.sendall(data)
        except OSError as exc:
            self.closed = True
            raise MirrorStreamError(f"video connection lost ({exc})") from exc
        self.last_send_seconds = time.perf_counter() - started
        self.bytes_sent += len(data)

    def send_config(self, codec_data: bytes, width: int, height: int, hevc: bool, ts64: int) -> None:
        """Send the avcC/hvcC record with the picture geometry (not encrypted)."""
        header = bytearray(HEADER_LEN)
        _HEAD.pack_into(header, 0, len(codec_data), OP_CONFIG, 0,
                        CODEC_HEVC if hevc else CODEC_H264, 0x01, ts64 & 0xFFFFFFFFFFFFFFFF)
        w, h = float(width), float(height)
        struct.pack_into("<ff", header, 16, w, h)
        struct.pack_into("<ffffff", header, 40, w, h, 0.0, 0.0, w, h)
        with self._lock:
            self._send(bytes(header) + codec_data)

    def send_heartbeat(self) -> None:
        """Keep the channel alive (once a second; carries nothing)."""
        header = bytearray(HEADER_LEN)
        _HEAD.pack_into(header, 0, 0, OP_HEARTBEAT, 0, CODEC_HEVC, 0, 0)
        with self._lock:
            self._send(bytes(header))

    def send_frame(self, access_unit: bytes, keyframe: bool, ts64: int, clock_id: int = 0) -> None:
        """Seal and send one access unit of length-prefixed NAL units."""
        header = bytearray(HEADER_LEN)
        _HEAD.pack_into(header, 0, len(access_unit) + TAG_LEN, OP_VIDEO,
                        FLAG_KEYFRAME if keyframe else 0, 0, 0, ts64 & 0xFFFFFFFFFFFFFFFF)
        struct.pack_into("<Q", header, 40, clock_id & 0xFFFFFFFFFFFFFFFF)
        head = bytes(header)
        with self._lock:
            nonce = b"\x00\x00\x00\x00" + self._counter.to_bytes(8, "little")
            sealed = self._aead.encrypt(nonce, access_unit, head)
            self._counter += 1
            self._send(head + sealed)
            self.frames_sent += 1

    # ------------------------------------------------------------------ teardown
    def close(self) -> None:
        self.closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass
