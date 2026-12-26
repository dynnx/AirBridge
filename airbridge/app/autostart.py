"""Start with Windows: one value in the user's own Run key."""
from __future__ import annotations

import sys
import winreg
from pathlib import Path

from airbridge.paths import PROJECT_ROOT

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "AirBridge"
TRAY_FLAG = "--tray"                                   # started with Windows: no window


def launch_command() -> str:
    if getattr(sys, "frozen", False):                  # installed build: the app's own .exe
        return f'"{sys.executable}" {TRAY_FLAG}'
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if not pythonw.exists():
        pythonw = Path(sys.executable)
    return f'"{pythonw}" "{PROJECT_ROOT / "AirBridge.pyw"}" {TRAY_FLAG}'


def enabled() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.QueryValueEx(key, RUN_VALUE)
            return True
    except OSError:
        return False


def set_enabled(on: bool) -> None:
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
        if on:
            winreg.SetValueEx(key, RUN_VALUE, 0, winreg.REG_SZ, launch_command())
        else:
            try:
                winreg.DeleteValue(key, RUN_VALUE)
            except OSError:
                pass
