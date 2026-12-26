"""Numbers and message packing shared with the AirBridge app.  Described in docs/APP-PROTOCOL.md."""
from __future__ import annotations

import json
import struct

VERSION = 2
CABLE_PORT, WIFI_PORT = 47810, 47811
SERVICE = "_airbridge._tcp.local."
MAGIC_CABLE, MAGIC_WIFI, MAGIC_PAIR = b"ABC2", b"ABW2", b"ABP2"
HEADER = struct.Struct("<IBBHQ")            # payload length, type, flags, 0, time
MAX_MESSAGE = 16 << 20
SILENCE = 6.0                               # seconds without a message before a connection is dead

# from the PC (PING, HELLO and PAIR_OK from both)
CONFIG, FRAME, PING, AUDIO, END, HELLO, SECRET, PAIR_OK, STATE = 1, 2, 3, 5, 7, 16, 17, 18, 19
# from the app
SHOWN, NEED_KEY, SECRET_STORED, REQUEST, TOUCH, PEN, POINTER, SCROLL, KEY, TEXT, SIZE = range(32, 43)
# the clipboard and files, both ways and only if both sides said "share" in their HELLO
OFFER, GOT, CHUNK, CANCEL, ACCEPTS = range(48, 53)
SHARING = frozenset((OFFER, GOT, CHUNK, CANCEL, ACCEPTS))
SHARE = 1                                   # HELLO: {"share": 1}
INPUT = frozenset((TOUCH, PEN, POINTER, SCROLL, KEY, TEXT))

FLAG_KEY = 1
CODEC_H264, CODEC_HEVC = 0, 1


def pack(kind: int, payload: bytes = b"", time_us: int = 0, flags: int = 0) -> bytes:
    return HEADER.pack(len(payload), kind, flags, 0, time_us) + payload


def pack_json(kind: int, value: dict) -> bytes:
    # "replace": a window title may hold half a UTF-16 pair, which has no UTF-8 form
    return pack(kind, json.dumps(value, ensure_ascii=False).encode("utf-8", "replace"))
