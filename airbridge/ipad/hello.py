"""What an app says about itself, checked: nothing of it can be trusted to be well formed."""
from __future__ import annotations

import ipaddress
import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from airbridge import __version__
from airbridge.ipad.channel import Message, ProtocolError
from airbridge.ipad.protocol import HELLO, SHARE, VERSION, pack_json

_ID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
SMALLEST, LARGEST = 64, 8192         # pixels

MODELS = {
    "iPad7,5 iPad7,6": "iPad (6th gen)", "iPad7,11 iPad7,12": "iPad (7th gen)",
    "iPad11,6 iPad11,7": "iPad (8th gen)", "iPad12,1 iPad12,2": "iPad (9th gen)",
    "iPad13,18 iPad13,19": "iPad (10th gen)", "iPad15,7 iPad15,8": "iPad (A16)",
    "iPad11,1 iPad11,2": "iPad mini (5th gen)", "iPad14,1 iPad14,2": "iPad mini (6th gen)",
    "iPad16,1 iPad16,2": "iPad mini (A17 Pro)",
    "iPad11,3 iPad11,4": "iPad Air (3rd gen)", "iPad13,1 iPad13,2": "iPad Air (4th gen)",
    "iPad13,16 iPad13,17": "iPad Air (5th gen)", "iPad14,8 iPad14,9": "iPad Air 11 (M2)",
    "iPad14,10 iPad14,11": "iPad Air 13 (M2)", "iPad15,3 iPad15,4": "iPad Air 11 (M3)",
    "iPad15,5 iPad15,6": "iPad Air 13 (M3)",
    "iPad8,1 iPad8,2 iPad8,3 iPad8,4": "iPad Pro 11 (1st gen)",
    "iPad8,9 iPad8,10": "iPad Pro 11 (2nd gen)",
    "iPad13,4 iPad13,5 iPad13,6 iPad13,7": "iPad Pro 11 (3rd gen)",
    "iPad14,3 iPad14,4": "iPad Pro 11 (4th gen)", "iPad16,3 iPad16,4": "iPad Pro 11 (M4)",
    "iPad8,5 iPad8,6 iPad8,7 iPad8,8": "iPad Pro 12.9 (3rd gen)",
    "iPad8,11 iPad8,12": "iPad Pro 12.9 (4th gen)",
    "iPad13,8 iPad13,9 iPad13,10 iPad13,11": "iPad Pro 12.9 (5th gen)",
    "iPad14,5 iPad14,6": "iPad Pro 12.9 (6th gen)", "iPad16,5 iPad16,6": "iPad Pro 13 (M4)",
}
_MODEL = {code: name for codes, name in MODELS.items() for code in codes.split()}


def clean(text: Any, longest: int = 64) -> str:
    """One harmless line."""
    if not isinstance(text, str):
        return ""
    visible = "".join(c if unicodedata.category(c)[0] != "C" else " " for c in text[:4 * longest])
    return " ".join(visible.split())[:longest].strip()


def app_id(text: Any) -> str:
    """The id in its usual form, "" if it is not one."""
    text = text.lower() if isinstance(text, str) else ""
    return text if _ID.fullmatch(text) else ""


def whole(value: Any, low: int, high: int, otherwise: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return otherwise
    return value if low <= value <= high else otherwise


def address(text: Any) -> str:
    """An IPv4 address that a device can have, else ""."""
    try:
        parsed = ipaddress.IPv4Address(text) if isinstance(text, str) else None
    except ValueError:
        parsed = None
    if parsed is None or parsed.is_multicast or parsed.is_unspecified or parsed.is_reserved:
        return ""
    return str(parsed)


@dataclass(frozen=True)
class Hello:
    version: int
    id: str
    name: str
    model: str
    width: int                               # 0 = it did not say
    height: int
    fps: int
    hevc: bool
    app: str
    address: str
    share: int = 0                           # can take part in the clipboard and files


def read(message: Message) -> Hello:
    if message.kind != HELLO:
        raise ProtocolError("the app did not introduce itself")
    value = message.json()
    version, identity = whole(value.get("v"), 1, 999, 0), app_id(value.get("id"))
    if not version or not identity:
        raise ProtocolError("the app introduced itself wrongly")
    code = clean(value.get("model"), 32)
    return Hello(
        version, identity, clean(value.get("name")) or "iPad", _MODEL.get(code, "iPad"),
        whole(value.get("width"), SMALLEST, LARGEST, 0), whole(value.get("height"), SMALLEST, LARGEST, 0),
        whole(value.get("fps"), 24, 240, 60), value.get("hevc") is True, clean(value.get("app"), 16),
        address(value.get("address")), whole(value.get("share"), 0, 99, 0))


def ours(pc_id: str, pc_name: str) -> bytes:
    return pack_json(HELLO, {"v": VERSION, "app": __version__, "id": pc_id, "name": clean(pc_name) or "PC",
                             "share": SHARE})
