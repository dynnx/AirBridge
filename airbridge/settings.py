"""Preferences and known devices, stored as JSON in the per-user AirBridge folder."""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import socket
import threading
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Dict, List, Optional

from airbridge import model
from airbridge.model import Device
from airbridge.paths import APP_DIR, CRED_FILE, ensure_app_dir
from airbridge.secretstore import protect, unprotect

log = logging.getLogger("airbridge")

SETTINGS_FILE = APP_DIR / "settings.json"
VERSION = 2

DELAYS = {"low": 40, "normal": 75, "smooth": 150}      # ms from capture to the TV showing it
THEMES = ("system", "light", "dark")
SCALES = (0, 100, 125, 150, 175, 200, 225, 250, 300)   # Windows scaling in %, 0 = automatic
HOTKEYS = {                                            # not Ctrl+Alt alone: AltGr types with that
    "connect_last": "Ctrl+Alt+Shift+A",
    "pause": "Ctrl+Alt+Shift+P",
    "stop_all": "Ctrl+Alt+Shift+S",
    "send_window": "Ctrl+Alt+Shift+W",
}

# what a Device field may be; anything else in the file or from the window is refused
CHOICES: Dict[str, tuple] = {
    "kind": (model.IPAD, model.TV, model.BROWSER),
    "show": (model.EXTEND, model.MIRROR, model.WINDOW),
    "picture": (model.BALANCED, model.FAST, model.SHARP, model.CUSTOM),
    "max_height": (1080, 0, 720, 1440, 2160),
    "fps": (60, 30, 120),
    "delay": ("normal", "low", "smooth"),
    "scale": SCALES,
}
RANGES = {"bitrate_mbps": (2, 80), "width": (0, 16384), "height": (0, 16384), "refresh": (24, 500)}

_saving = threading.Lock()
_copy_first = ""                         # the file could not be read or copied yet: nothing may replace it


def _new_device_id() -> str:
    raw = bytearray(secrets.token_bytes(6))
    raw[0] = (raw[0] | 0x02) & 0xFE          # locally administered, unicast
    return ":".join(f"{b:02X}" for b in raw)


@dataclass
class AppSettings:
    devices: List[Device] = field(default_factory=list)
    pc_id: str = field(default_factory=lambda: secrets.token_hex(16))      # how iPads recognise this PC
    pc_name: str = field(default_factory=lambda: socket.gethostname() or "PC")
    last_device: str = ""                # id of the device connected last
    auto_connect: bool = True
    check_updates: bool = True
    browser_enabled: bool = False        # the Safari page
    theme: str = "system"
    language: str = ""                   # "" = as Windows
    encoder: str = ""                    # encoders.Encoder.id, "" = automatic
    hotkeys: Dict[str, str] = field(default_factory=lambda: dict(HOTKEYS))
    show_cursor: bool = True
    adaptive_bitrate: bool = True
    first_run_done: bool = False
    tray_hint_shown: bool = False
    device_id: str = field(default_factory=_new_device_id)      # how Apple TVs recognise this PC
    sender_name: str = "AirBridge"
    ipad_key: str = field(default_factory=lambda: secrets.token_urlsafe(12))   # opens the Safari page
    version: int = VERSION


# --------------------------------------------------------------------------- checking values
def check_field(name: str, value: Any) -> Any:
    """``value`` as Device.``name`` may hold it.  Raises ValueError when it makes no sense."""
    if name == "position":
        if value is None:
            return None
        x, y = value
        return [max(-65536, min(65536, int(x))), max(-65536, min(65536, int(y)))]
    kinds = {f.name: f.type for f in fields(Device)}
    if name not in kinds:
        raise ValueError(f"a device has no {name!r}")
    kind = kinds[name]
    if kind == "bool":
        if not isinstance(value, bool):
            raise ValueError(f"{name} must be True or False")
        return value
    if kind == "str":
        if not isinstance(value, str):
            raise ValueError(f"{name} must be text")
    else:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{name} must be a number")
        value = int(value)
    if name in CHOICES and value not in CHOICES[name]:
        raise ValueError(f"{name} cannot be {value!r}")
    if name in RANGES:
        low, high = RANGES[name]
        value = max(low, min(high, value))
    return value


def _device(data: Any) -> Optional[Device]:
    """A device from the file; unusable fields get their default, an unusable device is dropped."""
    if not isinstance(data, dict):
        return None
    good = {}
    for name in (f.name for f in fields(Device)):
        if name in data:
            try:
                good[name] = check_field(name, data[name])
            except (ValueError, TypeError, OverflowError):
                log.warning("settings: ignored %s of a device", name)
    if not good.get("id") or "kind" not in good:
        return None
    good.setdefault("name", "")
    return Device(**good)


def _app_settings(data: Dict[str, Any]) -> AppSettings:
    app = AppSettings()
    for item in fields(AppSettings):
        name, value = item.name, data.get(item.name)
        if name in ("devices", "hotkeys", "version") or value is None:
            continue
        if type(value) is type(getattr(app, name)):
            setattr(app, name, value)
    if app.theme not in THEMES:
        app.theme = "system"
    if not re.fullmatch(r"[0-9a-f]{32}", app.pc_id):
        app.pc_id = secrets.token_hex(16)
    if not app.device_id:
        app.device_id = _new_device_id()
    if not app.ipad_key:
        app.ipad_key = secrets.token_urlsafe(12)
    hotkeys = data.get("hotkeys")
    if isinstance(hotkeys, dict):
        app.hotkeys.update({k: v for k, v in hotkeys.items() if k in HOTKEYS and isinstance(v, str)})
    devices = data.get("devices")
    seen = set()
    for entry in devices if isinstance(devices, list) else []:
        device = _device(entry)
        if device is not None and device.id not in seen:
            seen.add(device.id)
            app.devices.append(device)
    return app


# --------------------------------------------------------------------------- from 1.x
def _paired_tvs() -> Dict[str, dict]:
    try:
        data = json.loads(CRED_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {address: entry for address, entry in data.items()
            if isinstance(entry, dict) and entry.get("credentials")}


def _migrate(old: Dict[str, Any]) -> AppSettings:
    """Take over a 1.x file: one set of choices for everything, TVs known by their address."""
    app = _app_settings(old)
    names = old.get("receiver_names") if isinstance(old.get("receiver_names"), dict) else {}
    last = old.get("last_host")
    choices: Dict[str, Any] = {"picture": model.FAST}
    if (old.get("resolution", "1080p"), old.get("fps", 60), old.get("bitrate_mbps", 20),
            old.get("quality", "speed")) != ("1080p", 60, 20, "speed"):
        choices = {"picture": model.CUSTOM, "fps": old.get("fps", 60),
                   "max_height": 720 if old.get("resolution") == "720p" else 1080,
                   "bitrate_mbps": old.get("bitrate_mbps", 20)}
    for address, entry in _paired_tvs().items():
        stored = entry.get("name", "")                   # 1.x stored its own name here
        name = names.get(address) or (old.get("last_name") if address == last else "") or (
            stored if stored != "AirBridge" else "") or "Apple TV"
        extend = address == last and old.get("mode") == "extend"
        device = _device({
            "id": f"tv:{address}", "kind": model.TV, "name": name, "address": address, "auto": False,
            "show": model.EXTEND if extend else model.MIRROR, "monitor": old.get("monitor_device", ""),
            "delay": old.get("delay", "normal"), "width": 1920, "height": 1080, **choices})
        if device is not None:
            app.devices.append(device)
            if address == last:
                app.last_device = device.id
    app.first_run_done = bool(app.devices)
    return app


# --------------------------------------------------------------------------- the file
def _keep_copy(name: str) -> None:
    """Until this has worked, save() refuses to replace the file."""
    global _copy_first
    _copy_first = name
    try:
        shutil.copy2(SETTINGS_FILE, SETTINGS_FILE.with_name(name))
        _copy_first = ""
    except FileNotFoundError:
        _copy_first = ""
    except OSError as exc:
        log.warning("settings: could not keep a copy (%s)", exc)


def load() -> AppSettings:
    text = None
    for attempt in range(10):
        try:
            text = SETTINGS_FILE.read_text(encoding="utf-8")
            break
        except FileNotFoundError:
            break
        except (OSError, UnicodeDecodeError):      # busy (a virus scanner), or not text at all
            time.sleep(0.05 * attempt)
    data: Any = None
    if text is not None:
        try:
            data = json.loads(text)
        except ValueError:
            pass
    if not isinstance(data, dict):
        if SETTINGS_FILE.exists():
            log.warning("settings: the file is damaged; starting with new settings")
            _keep_copy("settings.damaged.json")
        app = _migrate({})                         # paired TVs are in a file of their own
    elif "version" not in data:
        _keep_copy("settings.1x.json")
        app = _migrate(data)
    else:
        app = _app_settings(data)
        if asdict(app) == data:
            return app
    try:
        save(app)                                  # the ids made just now must stay the same
    except OSError as exc:
        log.warning("settings: could not be saved (%s)", exc)
    return app


def save(settings: AppSettings) -> None:
    """Write the whole file or nothing: a crash or power cut never leaves half of it."""
    if _copy_first:
        _keep_copy(_copy_first)
        if _copy_first:
            raise OSError("the settings file is in use and could not be kept")
    write(json.dumps(asdict(settings), indent=2))


def write(text: str, target: Optional[Path] = None) -> None:
    target = target or SETTINGS_FILE
    with _saving:
        ensure_app_dir()
        temporary = target.with_name(target.name + ".new")
        with open(temporary, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(10):
            try:
                os.replace(temporary, target)
                return
            except PermissionError:                # somebody is reading it this very moment
                if attempt == 9:
                    raise
                time.sleep(0.03)


# --------------------------------------------------------------------------- secrets
def seal(secret: bytes) -> str:
    """An iPad's secret as Device.secret holds it (only this Windows user can open it)."""
    return protect(secret.hex())


def unseal(token: str) -> bytes:
    """Reverse of seal(); empty when there is none or another user stored it."""
    try:
        secret = bytes.fromhex(unprotect(token)) if token else b""
    except (OSError, ValueError):
        return b""
    return secret if len(secret) == 32 else b""
