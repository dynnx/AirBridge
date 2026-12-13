"""User preferences (stored as JSON in the per-user AirBridge folder)."""
from __future__ import annotations

import json
import secrets
from dataclasses import asdict, dataclass, field, fields
from typing import Dict

from airbridge.paths import APP_DIR, ensure_app_dir

SETTINGS_FILE = APP_DIR / "settings.json"

RESOLUTIONS = {            # label -> maximum picture size
    "720p": (1280, 720),
    "1080p": (1920, 1080),
}
FRAME_RATES = (30, 60)
QUALITIES = {"speed": "Fastest (lowest delay)", "balanced": "Balanced", "quality": "Sharpest"}
DELAYS = {"low": 40, "normal": 75, "smooth": 150}      # ms from capture to the TV showing it
EXTEND_VIA = ("airplay", "moonlight")
EXTRA_SCREENS = {          # Extend over Moonlight: size of the extra screen (the driver's modes)
    "1080p": (1920, 1080),
    "1440p": (2560, 1440),
    "4K": (3840, 2160),
}
EXTRA_REFRESH = (60, 144)


def _new_device_id() -> str:
    raw = bytearray(secrets.token_bytes(6))
    raw[0] = (raw[0] | 0x02) & 0xFE          # locally administered, unicast
    return ":".join(f"{b:02X}" for b in raw)


@dataclass
class AppSettings:
    last_host: str = ""
    last_name: str = ""
    mode: str = "mirror"                 # mirror | extend
    monitor_device: str = ""             # \\.\DISPLAYn to mirror ("" = main display)
    resolution: str = "1080p"
    fps: int = 60
    bitrate_mbps: int = 20
    quality: str = "speed"
    delay: str = "normal"
    extend_via: str = "airplay"          # how Extend reaches the TV: airplay | moonlight
    extra_resolution: str = "1080p"
    extra_refresh: int = 60
    show_cursor: bool = True
    adaptive_bitrate: bool = True
    device_id: str = field(default_factory=_new_device_id)
    sender_name: str = "AirBridge"
    manual_hosts: list = field(default_factory=list)
    receiver_names: Dict[str, str] = field(default_factory=dict)
    tray_hint_shown: bool = False

    def max_size(self):
        return RESOLUTIONS.get(self.resolution, RESOLUTIONS["1080p"])


def load() -> AppSettings:
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    known = {f.name for f in fields(AppSettings)}
    settings = AppSettings(**{k: v for k, v in data.items() if k in known})
    if settings.resolution not in RESOLUTIONS:
        settings.resolution = "1080p"
    if settings.fps not in FRAME_RATES:
        settings.fps = 60
    if settings.quality not in QUALITIES:
        settings.quality = "speed"
    if settings.delay not in DELAYS:
        settings.delay = "normal"
    if settings.extend_via not in EXTEND_VIA:
        settings.extend_via = "airplay"
    if settings.extra_resolution not in EXTRA_SCREENS:
        settings.extra_resolution = "1080p"
    if settings.extra_refresh not in EXTRA_REFRESH:
        settings.extra_refresh = 60
    settings.bitrate_mbps = max(2, min(80, int(settings.bitrate_mbps)))
    if not SETTINGS_FILE.exists():
        save(settings)                   # persist the generated device id
    return settings


def save(settings: AppSettings) -> None:
    ensure_app_dir()
    SETTINGS_FILE.write_text(json.dumps(asdict(settings), indent=2), encoding="utf-8")
