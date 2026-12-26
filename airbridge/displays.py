"""Monitors: list them, change their mode, position and scaling (Win32 via ctypes).

Changing a mode can give a monitor another HMONITOR, so look it up again (find_monitor)
before using ``handle`` after a change.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import functools
import re
from dataclasses import dataclass
from typing import Dict, List, Mapping, Optional, Set, Tuple

ENUM_CURRENT_SETTINGS = -1
MONITORINFOF_PRIMARY = 0x1
DM_POSITION = 0x00000020
DM_DISPLAYORIENTATION = 0x00000080
DM_PELSWIDTH = 0x00080000
DM_PELSHEIGHT = 0x00100000
DM_DISPLAYFREQUENCY = 0x00400000
CDS_UPDATEREGISTRY = 0x00000001
CDS_NORESET = 0x10000000
EDD_GET_DEVICE_INTERFACE_NAME = 0x1
DISP_CHANGE_SUCCESSFUL = 0
SDC_TOPOLOGY_EXTEND = 0x00000004
SDC_APPLY = 0x00000080
LANDSCAPE, PORTRAIT = 0, 1                       # DMDO_DEFAULT, DMDO_90

VIRTUAL_HARDWARE = "PSCCDD0"                     # how Windows names the virtual driver's monitors
SCALES = (100, 125, 150, 175, 200, 225, 250, 300, 350, 400, 450, 500)      # the steps Windows knows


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
    path: str = ""         # device interface; unlike ``device`` never reused for another connector

    @property
    def virtual(self) -> bool:
        return VIRTUAL_HARDWARE in self.device_id.upper() or VIRTUAL_HARDWARE in self.path.upper()

    @property
    def connector(self) -> int:
        """Number of the connector it is plugged into, -1 when unknown."""
        match = re.search(r"UID(\d+)", self.path, re.IGNORECASE)
        return int(match.group(1)) if match else -1

    @property
    def label(self) -> str:
        number = "".join(ch for ch in self.device if ch.isdigit()) or "?"
        suffix = " (main)" if self.primary else ""
        return f"Display {number} \u2014 {self.width}\u00d7{self.height}{suffix}"


@functools.lru_cache(maxsize=1)
def _user32():
    user32 = ctypes.WinDLL("user32")              # private: other modules type the shared one
    user32.GetMonitorInfoW.argtypes = [wt.HMONITOR, ctypes.POINTER(MONITORINFOEXW)]
    user32.GetMonitorInfoW.restype = wt.BOOL
    user32.EnumDisplaySettingsW.argtypes = [wt.LPCWSTR, wt.DWORD, ctypes.POINTER(DEVMODEW)]
    user32.EnumDisplaySettingsW.restype = wt.BOOL
    user32.EnumDisplayDevicesW.argtypes = [wt.LPCWSTR, wt.DWORD, ctypes.POINTER(DISPLAY_DEVICEW), wt.DWORD]
    user32.EnumDisplayDevicesW.restype = wt.BOOL
    user32.ChangeDisplaySettingsExW.argtypes = [wt.LPCWSTR, ctypes.POINTER(DEVMODEW), wt.HWND,
                                                wt.DWORD, wt.LPVOID]
    user32.ChangeDisplaySettingsExW.restype = wt.LONG
    user32.GetDisplayConfigBufferSizes.argtypes = [wt.UINT, ctypes.POINTER(wt.UINT), ctypes.POINTER(wt.UINT)]
    user32.QueryDisplayConfig.argtypes = [wt.UINT, ctypes.POINTER(wt.UINT), ctypes.c_void_p,
                                          ctypes.POINTER(wt.UINT), ctypes.c_void_p, ctypes.c_void_p]
    user32.DisplayConfigGetDeviceInfo.argtypes = [ctypes.c_void_p]
    user32.DisplayConfigSetDeviceInfo.argtypes = [ctypes.c_void_p]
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
        name = device_id = path = ""
        dd = DISPLAY_DEVICEW()
        dd.cb = ctypes.sizeof(DISPLAY_DEVICEW)
        if user32.EnumDisplayDevicesW(info.szDevice, 0, ctypes.byref(dd), 0):
            name, device_id = dd.DeviceString, dd.DeviceID
        if user32.EnumDisplayDevicesW(info.szDevice, 0, ctypes.byref(dd), EDD_GET_DEVICE_INTERFACE_NAME):
            path = dd.DeviceID
        found.append(Monitor(handle=int(hmon or 0), device=info.szDevice, x=x, y=y, width=width,
                             height=height, refresh=refresh,
                             primary=bool(info.dwFlags & MONITORINFOF_PRIMARY),
                             name=name, device_id=device_id, path=path))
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


def _current_mode(device: str) -> Optional[DEVMODEW]:
    mode = DEVMODEW()
    mode.dmSize = ctypes.sizeof(DEVMODEW)
    if _user32().EnumDisplaySettingsW(device, ENUM_CURRENT_SETTINGS & 0xFFFFFFFF, ctypes.byref(mode)):
        return mode
    return None


def list_modes(device: str) -> Set[Tuple[int, int, int]]:
    """(width, height, refresh) of every mode a display offers, as if it were not turned."""
    current = _current_mode(device)
    turned = current is not None and current.dmDisplayOrientation % 2 == 1
    found: Set[Tuple[int, int, int]] = set()
    mode = DEVMODEW()
    mode.dmSize = ctypes.sizeof(DEVMODEW)
    index = 0
    while _user32().EnumDisplaySettingsW(device, index, ctypes.byref(mode)):
        width, height = int(mode.dmPelsWidth), int(mode.dmPelsHeight)
        found.add((height, width, int(mode.dmDisplayFrequency)) if turned
                  else (width, height, int(mode.dmDisplayFrequency)))
        index += 1
    return found


def set_mode(device: str, width: int, height: int, refresh: int = 60,
             orientation: Optional[int] = None) -> bool:
    """Switch a display to the given mode.  Returns True on success.

    With ``orientation`` PORTRAIT the picture is turned; width and height are those of the
    turned desktop (1640 x 2360).  None leaves the orientation alone.
    """
    mode = _current_mode(device)
    if mode is None:
        return False
    mode.dmPelsWidth = int(width)
    mode.dmPelsHeight = int(height)
    mode.dmDisplayFrequency = int(refresh)
    mode.dmFields = DM_PELSWIDTH | DM_PELSHEIGHT | DM_DISPLAYFREQUENCY
    if orientation is not None:
        mode.dmDisplayOrientation = int(orientation)
        mode.dmFields |= DM_DISPLAYORIENTATION
    result = _user32().ChangeDisplaySettingsExW(device, ctypes.byref(mode), None, CDS_UPDATEREGISTRY, None)
    return result == DISP_CHANGE_SUCCESSFUL


# --------------------------------------------------------------------------- arrangement
def positions() -> Dict[str, Tuple[int, int]]:
    """Top left corner of every monitor; the main display is at 0, 0."""
    return {monitor.device: (monitor.x, monitor.y) for monitor in list_monitors()}


def arrange(wanted: Mapping[str, Tuple[int, int]]) -> bool:
    """Move several monitors in one go.  True when Windows accepted the arrangement.

    The main display always stays at 0, 0: if ``wanted`` puts it elsewhere, the others are
    taken relative to it.  Windows allows neither gaps nor overlaps and shifts monitors until
    they touch, so ask positions() where they really are.
    """
    monitors = {monitor.device.lower(): monitor for monitor in list_monitors()}
    places = {device.lower(): (int(x), int(y)) for device, (x, y) in wanted.items()}
    if any(device not in monitors for device in places):
        return False
    main = next((device for device, monitor in monitors.items() if monitor.primary), "")
    off_x, off_y = places.pop(main, (0, 0))
    moves = {device: (x - off_x, y - off_y) for device, (x, y) in places.items()}
    moves = {device: place for device, place in moves.items()
             if place != (monitors[device].x, monitors[device].y)}
    if not moves:
        return True
    user32 = _user32()
    accepted = True
    for device, (x, y) in moves.items():
        mode = DEVMODEW()
        mode.dmSize = ctypes.sizeof(DEVMODEW)
        mode.dmFields = DM_POSITION
        mode.dmPositionX, mode.dmPositionY = x, y
        accepted &= user32.ChangeDisplaySettingsExW(
            monitors[device].device, ctypes.byref(mode), None, CDS_UPDATEREGISTRY | CDS_NORESET,
            None) == DISP_CHANGE_SUCCESSFUL
    # Even after a refusal: what was noted above must not wait for somebody else's next change.
    return user32.ChangeDisplaySettingsExW(None, None, None, 0, None) == DISP_CHANGE_SUCCESSFUL and accepted


def set_position(device: str, x: int, y: int) -> bool:
    """Move one monitor (see arrange).  The main display cannot be moved: it is 0, 0."""
    monitor = find_monitor(device)
    if monitor is None or monitor.primary:
        return False
    return arrange({device: (x, y)})


# --------------------------------------------------------------------------- scaling
# Windows' own settings page uses these two requests; they are not documented, so every
# failure here only means "cannot be changed".  Values are steps counted from the
# scaling Windows recommends for the monitor.
_GET_SOURCE_NAME, _GET_SCALE, _SET_SCALE = 1, -3, -4


class _LUID(ctypes.Structure):
    _fields_ = [("LowPart", wt.DWORD), ("HighPart", wt.LONG)]


class _InfoHeader(ctypes.Structure):
    _fields_ = [("type", ctypes.c_int32), ("size", ctypes.c_uint32), ("adapterId", _LUID),
                ("id", ctypes.c_uint32)]


class _SourceName(ctypes.Structure):
    _fields_ = [("header", _InfoHeader), ("viewGdiDeviceName", wt.WCHAR * 32)]


class _ScaleGet(ctypes.Structure):
    _fields_ = [("header", _InfoHeader), ("minimum", ctypes.c_int32), ("current", ctypes.c_int32),
                ("maximum", ctypes.c_int32)]


class _ScaleSet(ctypes.Structure):
    _fields_ = [("header", _InfoHeader), ("wanted", ctypes.c_int32)]


class _PathInfo(ctypes.Structure):               # DISPLAYCONFIG_PATH_INFO; only the source matters
    _fields_ = [("adapterId", _LUID), ("sourceId", ctypes.c_uint32), ("rest", ctypes.c_uint32 * 15)]


class _ModeInfo(ctypes.Structure):               # DISPLAYCONFIG_MODE_INFO
    _fields_ = [("rest", ctypes.c_uint64 * 8)]


def _header(kind: int, structure, adapter: _LUID, source: int) -> _InfoHeader:
    return _InfoHeader(kind, ctypes.sizeof(structure), adapter, source)


def _scale_info(device: str) -> Optional[_ScaleGet]:
    user32 = _user32()
    path_count, mode_count = wt.UINT(0), wt.UINT(0)
    only_active = 2
    if user32.GetDisplayConfigBufferSizes(only_active, ctypes.byref(path_count), ctypes.byref(mode_count)):
        return None
    paths, modes = (_PathInfo * path_count.value)(), (_ModeInfo * mode_count.value)()
    if user32.QueryDisplayConfig(only_active, ctypes.byref(path_count), paths,
                                 ctypes.byref(mode_count), modes, None):
        return None
    for path in paths[:path_count.value]:
        name = _SourceName(_header(_GET_SOURCE_NAME, _SourceName, path.adapterId, path.sourceId))
        if (user32.DisplayConfigGetDeviceInfo(ctypes.byref(name))
                or name.viewGdiDeviceName.lower() != device.lower()):
            continue
        info = _ScaleGet(_header(_GET_SCALE, _ScaleGet, path.adapterId, path.sourceId))
        if user32.DisplayConfigGetDeviceInfo(ctypes.byref(info)):
            return None
        # A later Windows might answer something else: believe only what makes sense.
        if not (-len(SCALES) < info.minimum <= 0 <= info.maximum
                and info.maximum - info.minimum < len(SCALES)):
            return None
        return info
    return None


def get_scale(device: str) -> int:
    """Windows' scaling of a monitor in percent, 0 when it cannot be read."""
    try:
        info = _scale_info(device)
    except (OSError, AttributeError):
        return 0
    if info is None:
        return 0
    return SCALES[min(max(info.current, info.minimum), info.maximum) - info.minimum]


def set_scale(device: str, percent: int) -> bool:
    """Set a monitor's scaling to the nearest step it allows; 0 = what suits its size.

    True when the monitor has that scaling afterwards.
    """
    if percent <= 0:
        monitor = find_monitor(device)
        if monitor is None:
            return False
        percent = automatic_scale(monitor.width, monitor.height)
    try:
        info = _scale_info(device)
        if info is None:
            return False
        allowed = SCALES[:info.maximum - info.minimum + 1]
        step = min(range(len(allowed)), key=lambda i: abs(allowed[i] - percent))
        if get_scale(device) == allowed[step]:
            return True
        change = _ScaleSet(_header(_SET_SCALE, _ScaleSet, info.header.adapterId, info.header.id),
                           step + info.minimum)
        if _user32().DisplayConfigSetDeviceInfo(ctypes.byref(change)):
            return False
        return get_scale(device) == allowed[step]
    except (OSError, AttributeError):
        return False


def automatic_scale(width: int, height: int) -> int:
    """Scaling that keeps text readable on a tablet with this many pixels."""
    short = min(width, height)
    if short < 1200:
        return 100
    if short < 1400:
        return 150
    return 175 if short < 1800 else 200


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
