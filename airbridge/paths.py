"""Filesystem locations used by AirBridge.

User data (pairing, settings, log) normally lives in ``%LOCALAPPDATA%\\AirBridge``.

Portable mode: if a folder named ``data`` exists next to the application, AirBridge
keeps everything in there instead.  Besides making a copy of the app self-contained,
this gives one location that looks the same from every process context - Windows
redirects ``AppData`` for packaged (MSIX) apps, so a tool running inside such an app
and the same tool started from the desktop would otherwise see different files.
``AIRBRIDGE_HOME`` overrides both.
"""
import os
import sys
from pathlib import Path

APP_NAME = "AirBridge"

if getattr(sys, "frozen", False):                 # bundled build: folder of the .exe
    PROJECT_ROOT = Path(sys.executable).resolve().parent
else:
    PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _app_dir() -> Path:
    override = os.environ.get("AIRBRIDGE_HOME")
    if override:
        return Path(override)
    portable = PROJECT_ROOT / "data"
    if portable.is_dir():
        return portable
    return Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / APP_NAME


APP_DIR = _app_dir()

# Stored HomeKit pairing credentials (one entry per receiver address).
CRED_FILE = APP_DIR / "credentials.json"


def _first_existing(*candidates: Path) -> Path:
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return candidates[0]


# The native capture helper: next to the app in a bundled build, in native/build from source.
NATIVE_HELPER = _first_existing(
    PROJECT_ROOT / "runtime" / "bin" / "airbridge-capture.exe",
    PROJECT_ROOT / "native" / "build" / "airbridge-capture.exe",
)


def received_folder() -> Path:
    """Where files from an iPad go: a folder of their own in Downloads, wherever the person has moved that."""
    downloads = Path.home() / "Downloads"
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as key:
                value, _ = winreg.QueryValueEx(key, "{374DE290-123F-4565-9164-39C4925E467B}")
            moved = Path(os.path.expandvars(value))
            downloads = moved if moved.is_absolute() else downloads
        except (OSError, TypeError, ValueError):
            pass
    return downloads / APP_NAME


def ensure_app_dir() -> Path:
    """Create the user-data directory if needed."""
    APP_DIR.mkdir(parents=True, exist_ok=True)
    return APP_DIR
