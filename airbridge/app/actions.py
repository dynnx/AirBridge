"""What the global shortcuts do, and the few things pages may ask of the running app."""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
from typing import Callable, Dict, List, Optional, Tuple

from airbridge.model import CONNECTING, ERROR, EXTEND, IPAD, LIVE, PAUSED, READY, WINDOW, DeviceView
from airbridge.text import tr

log = logging.getLogger("airbridge")

HOTKEYS = ("connect_last", "pause", "stop_all", "send_window")      # in the order the settings show them


def hotkey_title(action: str) -> str:
    return {
        "connect_last": tr("Connect the last device"),
        "pause": tr("Pause everything, or continue"),
        "stop_all": tr("Disconnect everything"),
        "send_window": tr("Move this window to the iPad, or back"),
    }.get(action, action)


class AppHooks:
    """Filled in by main(); without it (tests, screenshots) the hooks do nothing."""

    set_hotkeys: Callable[[Dict[str, str]], List[str]] = staticmethod(lambda hotkeys: [])   # -> refused
    quit: Callable[[], None] = staticmethod(lambda: None)
    restart: Optional[Callable[[], None]] = None
    update_found: Callable[[object], None] = staticmethod(lambda update: None)


hooks = AppHooks()


# --------------------------------------------------------------------------- which device is meant
def last_device(views: List[DeviceView], last_id: str = "") -> Optional[DeviceView]:
    """The device "connect the last device" means: the one used last, else the first that is ready."""
    usable = [view for view in views if view.state in (READY, ERROR)]
    return next((view for view in usable if view.id == last_id),
                next((view for view in usable if view.state == READY), None))


def window_target(views: List[DeviceView]) -> Tuple[Optional[DeviceView], bool]:
    """(device, move): move = its extra screen is there, so the window itself can go to it."""
    for view in views:
        if view.state in (LIVE, PAUSED) and view.device.show == EXTEND and view.rect:
            return view, True
    ipads = [view for view in views if view.device.kind == IPAD]
    for state in (LIVE, CONNECTING, READY):
        for view in ipads:
            if view.state == state:
                return view, False
    return None, False


# --------------------------------------------------------------------------- moving a window
def foreground_window() -> int:
    user32 = ctypes.WinDLL("user32")
    user32.GetForegroundWindow.restype = wt.HWND
    return int(user32.GetForegroundWindow() or 0)


def moved(window: Tuple[int, int, int, int], source: Tuple[int, int, int, int],
          target: Tuple[int, int, int, int]) -> Tuple[int, int, int, int]:
    """The window's place on ``target``: as far in as it was on ``source``, and never larger."""
    x, y, width, height = window
    width, height = min(width, target[2]), min(height, target[3])

    def along(offset: int, room_before: int, room_after: int) -> int:
        share = max(0.0, min(1.0, offset / room_before)) if room_before > 0 else 0.5
        return round(share * max(0, room_after))

    return (target[0] + along(x - source[0], source[2] - window[2], target[2] - width),
            target[1] + along(y - source[1], source[3] - window[3], target[3] - height), width, height)


class _MonitorInfo(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", wt.RECT), ("rcWork", wt.RECT), ("dwFlags", wt.DWORD)]


def _box(rect: wt.RECT) -> Tuple[int, int, int, int]:
    return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top


def move_window(handle: int, screen: Tuple[int, int, int, int]) -> bool:
    """Put a window on ``screen``; from there it goes back to the main display."""
    user32 = ctypes.WinDLL("user32")
    user32.MonitorFromWindow.restype = user32.MonitorFromPoint.restype = wt.HANDLE
    user32.MonitorFromPoint.argtypes = [wt.POINT, wt.DWORD]
    user32.GetMonitorInfoW.argtypes = [wt.HANDLE, ctypes.POINTER(_MonitorInfo)]
    user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND] + [ctypes.c_int] * 4 + [wt.UINT]
    window = wt.HWND(handle)
    rect = wt.RECT()
    if not handle or not user32.GetWindowRect(window, ctypes.byref(rect)):
        return False

    def info(monitor) -> Tuple[Tuple[int, int, int, int], Tuple[int, int, int, int]]:
        data = _MonitorInfo(cbSize=ctypes.sizeof(_MonitorInfo))
        user32.GetMonitorInfoW(monitor, ctypes.byref(data))
        return _box(data.rcMonitor), _box(data.rcWork)

    here, here_work = info(user32.MonitorFromWindow(window, 2))                 # the nearest display
    if here == tuple(screen):
        point = wt.POINT(0, 0)                                                  # the main display
    else:
        point = wt.POINT(screen[0] + screen[2] // 2, screen[1] + screen[3] // 2)
    _, target = info(user32.MonitorFromPoint(point, 2))
    maximised = bool(user32.IsZoomed(window))
    if maximised:                                                               # moves only when restored
        user32.ShowWindow(window, 9)
        user32.GetWindowRect(window, ctypes.byref(rect))
    x, y, width, height = moved(_box(rect), here_work, target)
    done = bool(user32.SetWindowPos(window, None, x, y, width, height, 0x0004 | 0x0010))   # NOZORDER|NOACTIVATE
    if maximised:
        user32.ShowWindow(window, 3)
    return done


# --------------------------------------------------------------------------- doing it
def run_hotkey(manager, action: str, window: int = 0, last_id: str = "") -> str:
    """Do what a shortcut asks for.  Returns a sentence when there is something to tell, else ""."""
    views = manager.views()
    if action == "connect_last":
        device = last_device(views, last_id)
        if device is None:
            return "" if any(view.active for view in views) else tr("No device is ready to connect.")
        manager.connect(device.id)
    elif action == "pause":
        if manager.paused or any(view.active for view in views):
            manager.pause_all(not manager.paused)
    elif action == "stop_all":
        manager.stop_all()
    elif action == "send_window":
        device, move = window_target(views)
        if device is None:
            return tr("No iPad is ready to take the window.")
        if move:
            return "" if move_window(window, device.rect) else tr("This window can't be moved.")
        from airbridge import windows
        info = next((item for item in windows.list_windows() if item.handle == window), None)
        if info is None:
            return tr("This window can't be shown on the iPad.")
        manager.update(device.id, show=WINDOW, window=info.key)
        if not device.active:
            manager.connect(device.id)
    return ""
