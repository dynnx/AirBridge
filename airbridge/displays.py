"""Monitor enumeration and display-mode helpers (Win32 via ctypes)."""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
from dataclasses import dataclass
from typing import List, Optional, Tuple

ENUM_CURRENT_SETTINGS = -1
MONITORINFOF_PRIMARY = 0x1
DM_PELSWIDTH = 0x00080000
DM_PELSHEIGHT = 0x00100000
DM_DISPLAYFREQUENCY = 0x00400000
CDS_UPDATEREGISTRY = 0x00000001
DISP_CHANGE_SUCCESSFUL = 0
SDC_TOPOLOGY_EXTEND = 0x00000004
SDC_APPLY = 0x00000080


class MONITORINFOEXW(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", wt.RECT), ("rcWork", wt.RECT),
                ("dwFlags", wt.DWORD), ("szDevice", wt.WCHAR * 32)]


class DEVMODEW(ctypes.Structure):
    _fields_ = [
        ("dmDeviceName", wt.WCHAR * 32),
        ("dmSpecVersion", wt.WORD), ("dmDriverVersion", wt.WORD),
        ("dmSize", wt.WORD), ("dmDriverExtra", wt.WORD),
        ("dmFields", wt.DWORD),
        ("dmPositionX", wt.LONG), ("dmPositionY", wt.LONG),
        ("dmDisplayOrientation", wt.DWORD), ("dmDisplayFixedOutput", wt.DWORD),
        ("dmColor", wt.SHORT), ("dmDuplex", wt.SHORT), ("dmYResolution", wt.SHORT),
        ("dmTTOption", wt.SHORT), ("dmCollate", wt.SHORT),
        ("dmFormName", wt.WCHAR * 32),
        ("dmLogPixels", wt.WORD),
        ("dmBitsPerPel", wt.DWORD), ("dmPelsWidth", wt.DWORD), ("dmPelsHeight", wt.DWORD),
        ("dmDisplayFlags", wt.DWORD), ("dmDisplayFrequency", wt.DWORD),
        ("dmICMMethod", wt.DWORD), ("dmICMIntent", wt.DWORD), ("dmMediaType", wt.DWORD),
        ("dmDitherType", wt.DWORD), ("dmReserved1", wt.DWORD), ("dmReserved2", wt.DWORD),
        ("dmPanningWidth", wt.DWORD), ("dmPanningHeight", wt.DWORD),
    ]


class DISPLAY_DEVICEW(ctypes.Structure):
    _fields_ = [("cb", wt.DWORD), ("DeviceName", wt.WCHAR * 32), ("DeviceString", wt.WCHAR * 128),
                ("StateFlags", wt.DWORD), ("DeviceID", wt.WCHAR * 128), ("DeviceKey", wt.WCHAR * 128)]


@dataclass
class Monitor:
    handle: int            # HMONITOR
    device: str            # e.g. \\.\DISPLAY1
    x: int
    y: int
    width: int             # physical pixels
    height: int
    refresh: int
    primary: bool
    name: str = ""         # monitor description
    device_id: str = ""

    @property
    def label(self) -> str:
        number = "".join(ch for ch in self.device if ch.isdigit()) or "?"
        suffix = " (main)" if self.primary else ""
        return f"Display {number} \u2014 {self.width}\u00d7{self.height}{suffix}"


def _user32():
    user32 = ctypes.windll.user32
    user32.GetMonitorInfoW.argtypes = [wt.HMONITOR, ctypes.POINTER(MONITORINFOEXW)]
    user32.GetMonitorInfoW.restype = wt.BOOL
    user32.EnumDisplaySettingsW.argtypes = [wt.LPCWSTR, wt.DWORD, ctypes.POINTER(DEVMODEW)]
    user32.EnumDisplaySettingsW.restype = wt.BOOL
    user32.EnumDisplayDevicesW.argtypes = [wt.LPCWSTR, wt.DWORD, ctypes.POINTER(DISPLAY_DEVICEW), wt.DWORD]
    user32.EnumDisplayDevicesW.restype = wt.BOOL
    user32.ChangeDisplaySettingsExW.argtypes = [wt.LPCWSTR, ctypes.POINTER(DEVMODEW), wt.HWND,
                                                wt.DWORD, wt.LPVOID]
    user32.ChangeDisplaySettingsExW.restype = wt.LONG
    return user32


def list_monitors() -> List[Monitor]:
    """All monitors that are part of the desktop, with their true pixel sizes."""
    user32 = _user32()
    found: List[Monitor] = []
    proc_type = ctypes.WINFUNCTYPE(wt.BOOL, wt.HMONITOR, wt.HDC, ctypes.POINTER(wt.RECT), wt.LPARAM)

    def callback(hmon, _hdc, _rect, _lparam):
        info = MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(MONITORINFOEXW)
        if not user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            return True
        width = info.rcMonitor.right - info.rcMonitor.left
        height = info.rcMonitor.bottom - info.rcMonitor.top
        x, y, refresh = info.rcMonitor.left, info.rcMonitor.top, 60
        mode = DEVMODEW()
        mode.dmSize = ctypes.sizeof(DEVMODEW)
        if user32.EnumDisplaySettingsW(info.szDevice, ENUM_CURRENT_SETTINGS & 0xFFFFFFFF, ctypes.byref(mode)):
            width, height = int(mode.dmPelsWidth), int(mode.dmPelsHeight)
            x, y = int(mode.dmPositionX), int(mode.dmPositionY)
            refresh = int(mode.dmDisplayFrequency) or 60
        name = device_id = ""
        dd = DISPLAY_DEVICEW()
        dd.cb = ctypes.sizeof(DISPLAY_DEVICEW)
        if user32.EnumDisplayDevicesW(info.szDevice, 0, ctypes.byref(dd), 0):
            name, device_id = dd.DeviceString, dd.DeviceID
        found.append(Monitor(handle=int(hmon or 0), device=info.szDevice, x=x, y=y, width=width,
                             height=height, refresh=refresh,
                             primary=bool(info.dwFlags & MONITORINFOF_PRIMARY),
                             name=name, device_id=device_id))
        return True

    user32.EnumDisplayMonitors(None, None, proc_type(callback), 0)
    found.sort(key=lambda m: (not m.primary, m.device))
    return found


def find_monitor(device: str) -> Optional[Monitor]:
    for monitor in list_monitors():
        if monitor.device.lower() == device.lower():
            return monitor
    return None


def side_of_primary(device: str) -> str:
    """Where a monitor sits relative to the primary one: right | left | above | below | ''."""
    monitors = list_monitors()
    target = next((m for m in monitors if m.device.lower() == device.lower()), None)
    primary = next((m for m in monitors if m.primary), None)
    if target is None or primary is None or target is primary:
        return ""
    if target.x >= primary.x + primary.width:
        return "right"
    if target.x + target.width <= primary.x:
        return "left"
    if target.y + target.height <= primary.y:
        return "above"
    if target.y >= primary.y + primary.height:
        return "below"
    return ""


def set_mode(device: str, width: int, height: int, refresh: int = 60) -> bool:
    """Switch a display to the given mode.  Returns True on success."""
    user32 = _user32()
    mode = DEVMODEW()
    mode.dmSize = ctypes.sizeof(DEVMODEW)
    if not user32.EnumDisplaySettingsW(device, ENUM_CURRENT_SETTINGS & 0xFFFFFFFF, ctypes.byref(mode)):
        return False
    mode.dmPelsWidth = int(width)
    mode.dmPelsHeight = int(height)
    mode.dmDisplayFrequency = int(refresh)
    mode.dmFields = DM_PELSWIDTH | DM_PELSHEIGHT | DM_DISPLAYFREQUENCY
    result = user32.ChangeDisplaySettingsExW(device, ctypes.byref(mode), None, CDS_UPDATEREGISTRY, None)
    return result == DISP_CHANGE_SUCCESSFUL


def extend_desktop() -> bool:
    """Ask Windows to use the 'Extend' topology (every display its own desktop area)."""
    user32 = ctypes.windll.user32
    try:
        return user32.SetDisplayConfig(0, None, 0, None, SDC_TOPOLOGY_EXTEND | SDC_APPLY) == 0
    except Exception:  # noqa: BLE001
        return False


class _BitmapInfoHeader(ctypes.Structure):
    _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
                ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG),
                ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD)]


def grab_thumbnail(x: int, y: int, width: int, height: int, out_width: int = 760):
    """Small screenshot of a desktop region: returns (bgra_bytes, out_w, out_h) or None.

    The scaling happens inside one GDI call, during which Python's interpreter lock
    is released - so taking a preview can never hold up the frame pump.
    """
    if width <= 0 or height <= 0:
        return None
    out_width = min(out_width, width)
    out_height = max(1, out_width * height // width)
    user32, gdi32 = ctypes.windll.user32, ctypes.windll.gdi32
    user32.GetDC.restype = ctypes.c_void_p
    user32.GetDC.argtypes = [ctypes.c_void_p]
    user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    gdi32.CreateCompatibleDC.restype = ctypes.c_void_p
    gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
    gdi32.CreateDIBSection.restype = ctypes.c_void_p
    gdi32.CreateDIBSection.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wt.UINT,
                                       ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p, wt.DWORD]
    gdi32.SelectObject.restype = ctypes.c_void_p
    gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    gdi32.SetStretchBltMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
    gdi32.StretchBlt.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                 ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                 wt.DWORD]
    gdi32.StretchBlt.restype = wt.BOOL
    gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
    gdi32.DeleteDC.argtypes = [ctypes.c_void_p]

    screen_dc = user32.GetDC(None)
    if not screen_dc:
        return None
    memory_dc = gdi32.CreateCompatibleDC(screen_dc)
    header = _BitmapInfoHeader(ctypes.sizeof(_BitmapInfoHeader), out_width, -out_height, 1, 32, 0,
                               0, 0, 0, 0, 0)
    bits = ctypes.c_void_p()
    bitmap = gdi32.CreateDIBSection(memory_dc, ctypes.byref(header), 0, ctypes.byref(bits), None, 0)
    result = None
    if bitmap and bits:
        previous = gdi32.SelectObject(memory_dc, bitmap)
        gdi32.SetStretchBltMode(memory_dc, 4)                      # HALFTONE: smooth downscale
        if gdi32.StretchBlt(memory_dc, 0, 0, out_width, out_height, screen_dc, int(x), int(y),
                            int(width), int(height), 0x00CC0020):  # SRCCOPY
            result = (ctypes.string_at(bits, out_width * out_height * 4), out_width, out_height)
        gdi32.SelectObject(memory_dc, previous)
    if bitmap:
        gdi32.DeleteObject(bitmap)
    gdi32.DeleteDC(memory_dc)
    user32.ReleaseDC(None, screen_dc)
    return result


def fit_size(src_w: int, src_h: int, max_w: int, max_h: int) -> Tuple[int, int]:
    """Largest even-sized picture with the source's aspect ratio inside max_w x max_h."""
    if src_w <= 0 or src_h <= 0:
        return max_w, max_h
    scale = min(max_w / src_w, max_h / src_h, 1.0)
    width = max(2, int(round(src_w * scale)) // 2 * 2)
    height = max(2, int(round(src_h * scale)) // 2 * 2)
    return width, height
