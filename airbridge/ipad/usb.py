"""Reach the AirBridge app on an iPad through the USB cable.

Apple's driver package ("Apple Devices" or iTunes) runs a small service on 127.0.0.1:27015
that opens TCP connections to attached devices: the PC connects, the iPad app listens.
Each request is a 16-byte header (length, version 1, type 8, tag) and an XML property list.
After a successful "Connect" the same socket carries the app's data and nothing else.
"""
from __future__ import annotations

import asyncio
import os
import plistlib
import socket
import struct
from typing import List, Optional, Tuple

from airbridge.ipad.protocol import CABLE_PORT

def _service() -> Tuple[str, int]:
    """Apple's own, or a pretend one on this PC (scripts/fake_ipad.py)."""
    port = os.environ.get("AIRBRIDGE_USB", "").rpartition(":")[2]
    return ("127.0.0.1", int(port) if port.isdigit() and int(port) < 65536 else 27015)


SERVICE = _service()
ANSWER = 3.0                         # seconds the service may take for an answer
Streams = Tuple[asyncio.StreamReader, asyncio.StreamWriter]

# what stands between this PC and the picture on the iPad
NO_DRIVER, NO_IPAD, NO_APP, OLD_APP, CONNECTED = "no-driver", "no-ipad", "no-app", "old-app", "connected"


class UsbError(Exception):
    """The service is not there or answered something unusable."""


async def _open(service: Tuple[str, int]) -> Streams:
    # on this PC it answers at once or not at all, and Windows takes 2 s to say "not at all"
    try:
        async with asyncio.timeout(0.5):
            return await asyncio.open_connection(*service)
    except (OSError, TimeoutError) as exc:
        raise UsbError("the Apple service is not running") from exc


async def _ask(streams: Streams, message: dict) -> dict:
    reader, writer = streams
    body = plistlib.dumps({"ClientVersionString": "AirBridge", "ProgName": "AirBridge", **message})
    try:
        async with asyncio.timeout(ANSWER):
            writer.write(struct.pack("<IIII", len(body) + 16, 1, 8, 1) + body)
            size, _, _, _ = struct.unpack("<IIII", await reader.readexactly(16))
            if not 16 <= size <= 1 << 20:
                raise UsbError("unexpected answer from the Apple service")
            answer = plistlib.loads(await reader.readexactly(size - 16))
    except (OSError, TimeoutError, asyncio.IncompleteReadError) as exc:
        raise UsbError("no answer from the Apple service") from exc
    except UsbError:
        raise
    except Exception as exc:  # noqa: BLE001  - plistlib raises whatever its XML parser does
        raise UsbError("unexpected answer from the Apple service") from exc
    if not isinstance(answer, dict):
        raise UsbError("unexpected answer from the Apple service")
    return answer


async def devices(service: Tuple[str, int]) -> List[int]:
    """The numbers of the devices at the end of a cable (not those the service sees over Wi-Fi)."""
    streams = await _open(service)
    try:
        entries = (await _ask(streams, {"MessageType": "ListDevices"})).get("DeviceList")
    finally:
        streams[1].close()
    found = []
    for entry in entries if isinstance(entries, list) else []:
        properties = entry.get("Properties") if isinstance(entry, dict) else None
        kind = properties.get("ConnectionType", "USB") if isinstance(properties, dict) else "USB"
        if kind == "USB" and isinstance(entry, dict) and isinstance(entry.get("DeviceID"), int):
            found.append(entry["DeviceID"])
    return found


async def open_app(service: Tuple[str, int], device: int) -> Optional[Streams]:
    """A connection to the app on one device; None if no app listens there."""
    streams = await _open(service)
    try:
        answer = await _ask(streams, {"MessageType": "Connect", "DeviceID": device,
                                      "PortNumber": socket.htons(CABLE_PORT)})
    except BaseException:
        streams[1].close()
        raise
    if answer.get("Number") == 0:
        return streams
    streams[1].close()
    return None
