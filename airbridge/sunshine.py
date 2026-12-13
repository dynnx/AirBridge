"""Extend over Moonlight: let Sunshine send AirBridge's extra screen.

AirPlay shows every frame at a scheduled moment (40-150 ms after capture).  Moonlight, a
game-streaming client, shows it as soon as it is decoded; its PC half is Sunshine
(https://github.com/LizardByte/Sunshine).  AirBridge only supplies the extra screen.

Sunshine sends the screen named by ``output_name`` in its sunshine.conf, and falls back to
the main screen when that one is not there.  So this is a one-time setting: while the extra
screen is plugged in Moonlight shows it, otherwise Moonlight works as it always did.

``output_name`` is an id that Sunshine's display library derives from the monitor's EDID and
hardware path; ``device_id`` computes the same id for a given ``\\\\.\\DISPLAYn``.

Sunshine's folder is writable by administrators only.  ``point_at`` therefore starts this
program once more with administrator rights (Windows asks) to change that one line and
restart the Sunshine service; see ``apply_output``.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import hashlib
import os
import re
import subprocess
import sys
import time
import uuid
import winreg
from pathlib import Path
from typing import Optional, Set

SERVICE = "SunshineService"
APPLY_FLAG = "--sunshine-output"
EXTRA_SCREEN_HARDWARE = "PSCCDD0"        # how Windows names the virtual display (see vdisplay.py)
DEFAULT_PORT = 47989
_ID = re.compile(r"\{[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}\}", re.IGNORECASE)
_SETTING = re.compile(r"^\s*output_name\s*=\s*(.*?)\s*$", re.MULTILINE)


class SunshineError(Exception):
    """Raised with a user-presentable message."""


# --------------------------------------------------------------------------- installation
def folder() -> Optional[Path]:
    """Sunshine's installation folder, or None when it is not installed as a service."""
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            rf"SYSTEM\CurrentControlSet\Services\{SERVICE}") as key:
            image = os.path.expandvars(str(winreg.QueryValueEx(key, "ImagePath")[0]))
    except OSError:
        return None
    match = re.match(r'\s*"([^"]+)"|\s*(\S+)', image)
    if not match:
        return None
    for candidate in Path(match.group(1) or match.group(2)).parents:
        if (candidate / "sunshine.exe").exists():
            return candidate
    return None


def installed() -> bool:
    return folder() is not None


def _config_text(base: Path) -> str:
    try:
        return (base / "config" / "sunshine.conf").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def configured_output() -> str:
    """The screen id Sunshine is set to send ("" = the main screen)."""
    base = folder()
    match = _SETTING.search(_config_text(base)) if base else None
    return match.group(1) if match else ""


# --------------------------------------------------------------------------- screen ids
class _DisplayDevice(ctypes.Structure):
    _fields_ = [("cb", wt.DWORD), ("DeviceName", wt.WCHAR * 32), ("DeviceString", wt.WCHAR * 128),
                ("StateFlags", wt.DWORD), ("DeviceID", wt.WCHAR * 128), ("DeviceKey", wt.WCHAR * 128)]


def _instance_id(display: str) -> str:
    """Hardware path of the monitor on ``\\\\.\\DISPLAYn``: DISPLAY\\ACI27EC\\5&4FD2DE4&5&UID4352."""
    device = _DisplayDevice()
    device.cb = ctypes.sizeof(_DisplayDevice)
    interface_name = 0x1                                  # EDD_GET_DEVICE_INTERFACE_NAME
    user32 = ctypes.WinDLL("user32")                      # private: displays.py types the shared one
    if not user32.EnumDisplayDevicesW(wt.LPCWSTR(display), wt.DWORD(0), ctypes.byref(device),
                                      wt.DWORD(interface_name)):
        raise SunshineError("Windows did not describe the extra screen")
    parts = device.DeviceID.lstrip("\\?").split("#")      # \\?\DISPLAY#ACI27EC#5&4fd2de4&5&UID4352#{...}
    if len(parts) < 3:
        raise SunshineError("Windows did not describe the extra screen")
    return "\\".join(parts[:3]).upper()


def _edid(instance_id: str) -> bytes:
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            rf"SYSTEM\CurrentControlSet\Enum\{instance_id}\Device Parameters") as key:
            return bytes(winreg.QueryValueEx(key, "EDID")[0])
    except OSError:
        return b""


def make_device_id(instance_id: str, edid: bytes) -> str:
    """Sunshine's id: a name-based UUID of the EDID and the stable parts of the hardware path."""
    pieces = instance_id.upper().split("&")               # [...\5, 4FD2DE4, 5, UID4352]; [2] is a counter
    if len(pieces) < 4:
        raise SunshineError("unexpected hardware path for the extra screen")
    stable = "&".join(pieces[:2]) + "&" + "&".join(pieces[3:]) + "\0"     # it keeps the terminator
    digest = hashlib.sha1(bytes(16) + edid + stable.encode("utf-16-le")).digest()   # null namespace
    return "{" + str(uuid.UUID(bytes=digest[:16], version=5)) + "}"


def device_id(display: str) -> str:
    """The id Sunshine uses for the monitor on ``\\\\.\\DISPLAYn``."""
    instance_id = _instance_id(display)
    return make_device_id(instance_id, _edid(instance_id))


def ready() -> bool:
    """True if Sunshine is already set to send AirBridge's extra screen (plugged in or not)."""
    output = configured_output().lower()
    if not output:
        return False
    displays = rf"SYSTEM\CurrentControlSet\Enum\DISPLAY\{EXTRA_SCREEN_HARDWARE}"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, displays) as key:
            instances = [winreg.EnumKey(key, i) for i in range(winreg.QueryInfoKey(key)[0])]
    except OSError:
        return False
    for instance in instances:
        instance_id = rf"DISPLAY\{EXTRA_SCREEN_HARDWARE}\{instance}"
        try:
            if make_device_id(instance_id, _edid(instance_id)) == output:
                return True
        except SunshineError:
            continue
    return False


# --------------------------------------------------------------------------- running sessions
def _video_port() -> int:
    base = folder()
    match = re.search(r"^\s*port\s*=\s*(\d+)\s*$", _config_text(base), re.MULTILINE) if base else None
    return (int(match.group(1)) if match else DEFAULT_PORT) + 9


def _local_udp_ports() -> Set[int]:
    ports: Set[int] = set()
    table = ctypes.WinDLL("iphlpapi").GetExtendedUdpTable
    for family, row, port_at in ((2, 8, 4), (23, 24, 20)):            # IPv4, IPv6: row size, port offset
        size = wt.DWORD(0)
        table(None, ctypes.byref(size), False, family, 0, 0)
        buffer = ctypes.create_string_buffer(max(size.value, 4) + 4096)
        size = wt.DWORD(len(buffer))
        if table(buffer, ctypes.byref(size), False, family, 0, 0) != 0:
            continue
        raw = buffer.raw
        for index in range(int.from_bytes(raw[:4], "little")):
            at = 4 + index * row + port_at
            ports.add(int.from_bytes(raw[at:at + 2], "big"))
    return ports


def streaming() -> bool:
    """True while a Moonlight device is connected (Sunshine opens its video port only then)."""
    return _video_port() in _local_udp_ports()


# --------------------------------------------------------------------------- changing the setting
def with_output(config: str, output: str) -> str:
    """``config`` with output_name set to ``output`` ("" removes it); everything else is kept."""
    kept = [line for line in config.splitlines() if not _SETTING.match(line)]
    if output:
        kept.append(f"output_name = {output}")
    return "\n".join(kept) + ("\n" if kept else "")


def apply_output(output: str) -> int:
    """Runs with administrator rights: set output_name and restart Sunshine.  Returns an exit code.

    Deliberately narrow: it accepts nothing but a screen id (or ""), and finds Sunshine through
    the service registration, which only administrators can change.
    """
    if output and not _ID.fullmatch(output):
        return 2
    base = folder()
    if base is None:
        return 3
    target = base / "config" / "sunshine.conf"
    try:
        target.write_text(with_output(_config_text(base), output.lower()), encoding="utf-8", newline="\n")
    except OSError:
        return 4
    net = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "net.exe")
    quiet = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                 creationflags=0x08000000, timeout=60)                # CREATE_NO_WINDOW
    subprocess.run([net, "stop", SERVICE], **quiet)
    return 0 if subprocess.run([net, "start", SERVICE], **quiet).returncode == 0 else 5


def point_at(output: str, timeout: float = 90.0) -> bool:
    """Have Sunshine send the screen ``output``; Windows asks for administrator permission.

    Returns True once the setting is in place and Sunshine is back up.
    """
    from airbridge.elevate import run_elevated

    if getattr(sys, "frozen", False):
        program, arguments = sys.executable, [APPLY_FLAG, output]
    else:
        launcher = Path(__file__).resolve().parents[1] / "AirBridge.pyw"
        program = str(Path(sys.executable).with_name("pythonw.exe"))
        arguments = [str(launcher), APPLY_FLAG, output]
    if run_elevated(program, arguments, timeout) != 0:
        return False
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline and not _listening(_video_port() - 9):
        time.sleep(0.3)                                   # it tries out the encoders before listening
    return configured_output().lower() == output.lower()


def _listening(port: int) -> bool:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.5)
        return probe.connect_ex(("127.0.0.1", port)) == 0
