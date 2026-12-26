"""The windows a person can share: open programs, as the taskbar shows them."""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import difflib
import functools
import ntpath
import os
from typing import List, Optional, Tuple

from airbridge.model import WindowInfo

Rect = Tuple[int, int, int, int]                 # x, y, width, height in physical pixels

_GWL_STYLE, _GWL_EXSTYLE, _GW_OWNER = -16, -20, 4
_WS_CHILD = 0x40000000
_WS_EX_TOOLWINDOW, _WS_EX_APPWINDOW, _WS_EX_NOACTIVATE = 0x00000080, 0x00040000, 0x08000000
_DWMWA_EXTENDED_FRAME_BOUNDS, _DWMWA_CLOAKED = 9, 14
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

_SHELL_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd",
                  "Windows.UI.Core.CoreWindow", "XamlExplorerHostIslandWindow"}
_STORE_APP_HOST = "applicationframehost.exe"     # owns the frame of every Store app
_OWN_PROGRAMS = {"airbridge.exe", "airbridge-capture.exe"}
_SMALLEST = 80                                   # helper windows of a few pixels are no use to anybody

_ENUM_PROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)


@functools.lru_cache(maxsize=1)
def _api():
    user32, dwmapi, kernel32 = (ctypes.WinDLL(name) for name in ("user32", "dwmapi", "kernel32"))
    user32.EnumWindows.argtypes = [_ENUM_PROC, wt.LPARAM]
    user32.EnumChildWindows.argtypes = [wt.HWND, _ENUM_PROC, wt.LPARAM]
    for name in ("IsWindow", "IsWindowVisible", "IsIconic"):
        getattr(user32, name).argtypes = [wt.HWND]
    user32.GetWindow.argtypes, user32.GetWindow.restype = [wt.HWND, wt.UINT], wt.HWND
    user32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
    user32.GetWindowTextW.argtypes = user32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    user32.GetWindowThreadProcessId.restype = wt.DWORD
    dwmapi.DwmGetWindowAttribute.argtypes = [wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD]
    kernel32.OpenProcess.argtypes, kernel32.OpenProcess.restype = [wt.DWORD, wt.BOOL, wt.DWORD], wt.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    return user32, dwmapi, kernel32


def _process_id(handle: int) -> int:
    process = wt.DWORD(0)
    _api()[0].GetWindowThreadProcessId(handle, ctypes.byref(process))
    return int(process.value)


def _program(process: int) -> str:
    """File name of a process ("notepad.exe"), "" when Windows does not tell."""
    kernel32 = _api()[2]
    opened = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, process)
    if not opened:
        return ""
    try:
        size = wt.DWORD(1024)
        path = ctypes.create_unicode_buffer(size.value)
        if not kernel32.QueryFullProcessImageNameW(opened, 0, path, ctypes.byref(size)):
            return ""
        return ntpath.basename(path.value)
    finally:
        kernel32.CloseHandle(opened)


def _store_app(handle: int, host: int) -> str:
    """The program drawing inside a Store app's frame."""
    found: List[int] = []

    def visit(child, _):
        process = _process_id(child)
        if process and process != host:
            found.append(process)
            return False
        return True

    _api()[0].EnumChildWindows(handle, _ENUM_PROC(visit), 0)
    return _program(found[0]) if found else ""


def _text(function, handle: int) -> str:
    buffer = ctypes.create_unicode_buffer(512)
    function(handle, buffer, len(buffer))
    return buffer.value


def _cloaked(handle: int) -> bool:
    """Hidden by Windows although "visible": suspended Store apps, other virtual desktops."""
    value = wt.DWORD(0)
    failed = _api()[1].DwmGetWindowAttribute(handle, _DWMWA_CLOAKED, ctypes.byref(value),
                                             ctypes.sizeof(value))
    return not failed and value.value != 0


def _is_app_window(style: int, extended: int, owned: bool) -> bool:
    """The rule by which the taskbar shows a window."""
    if style & _WS_CHILD or extended & _WS_EX_TOOLWINDOW:
        return False
    return bool(extended & _WS_EX_APPWINDOW) or not (owned or extended & _WS_EX_NOACTIVATE)


def _describe(handle: int) -> Optional[WindowInfo]:
    user32 = _api()[0]
    if not user32.IsWindowVisible(handle) or user32.IsIconic(handle):
        return None                               # a minimised window has no picture to send
    if not _is_app_window(user32.GetWindowLongW(handle, _GWL_STYLE),
                          user32.GetWindowLongW(handle, _GWL_EXSTYLE),
                          bool(user32.GetWindow(handle, _GW_OWNER))):
        return None
    process = _process_id(handle)
    # Before asking for the title: that would send a message to our own, maybe busy, window.
    if process == os.getpid() or _cloaked(handle) or _text(user32.GetClassNameW, handle) in _SHELL_CLASSES:
        return None
    title = _text(user32.GetWindowTextW, handle).strip()
    rect = window_rect(handle)
    if not title or rect is None or rect[2] < _SMALLEST or rect[3] < _SMALLEST:
        return None
    program = _program(process)
    if program.lower() == _STORE_APP_HOST:
        program = _store_app(handle, process) or program
    if program.lower() in _OWN_PROGRAMS:
        return None
    return WindowInfo(int(handle), title, program, *rect)


def stands_alone(handle: int) -> bool:
    """A window with its own place in the taskbar, or a part of Windows' desktop: no menu, no dialog."""
    return _text(_api()[0].GetClassNameW, handle) in _SHELL_CLASSES or _describe(handle) is not None


def list_windows() -> List[WindowInfo]:
    """Windows that can be shared, the one used last first."""
    handles: List[int] = []

    def visit(handle, _):
        handles.append(int(handle))
        return True

    _api()[0].EnumWindows(_ENUM_PROC(visit), 0)
    found = (_describe(handle) for handle in handles)
    return [window for window in found if window is not None]


def window_rect(handle: int) -> Optional[Rect]:
    """What one sees of a window, without its invisible borders; None if closed or minimised."""
    user32, dwmapi, _ = _api()
    if not user32.IsWindow(handle) or user32.IsIconic(handle):
        return None
    rect = wt.RECT()
    if (dwmapi.DwmGetWindowAttribute(handle, _DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(rect),
                                     ctypes.sizeof(rect))
            and not user32.GetWindowRect(handle, ctypes.byref(rect))):
        return None
    width, height = rect.right - rect.left, rect.bottom - rect.top
    return (rect.left, rect.top, width, height) if width > 0 and height > 0 else None


def is_open(handle: int) -> bool:
    """True while the window exists, also when it is minimised."""
    return bool(handle) and bool(_api()[0].IsWindow(handle))


def find_window(key: str) -> Optional[WindowInfo]:
    """The window chosen earlier ("program.exe|title"), also when its title changed a little.

    None when it is not clear which one is meant: never show somebody the wrong window.
    """
    program, separator, title = key.partition("|")
    if not separator or not program:
        return None
    same = [window for window in list_windows() if window.program.lower() == program.lower()]
    exact = [window for window in same if window.title == title]
    if exact:
        return exact[0]
    if len(same) == 1:
        return same[0]
    ranked = sorted(((difflib.SequenceMatcher(None, title, window.title).ratio(), -index)
                     for index, window in enumerate(same)), reverse=True)
    if ranked and ranked[0][0] >= 0.6 and (len(ranked) == 1 or ranked[0][0] - ranked[1][0] >= 0.1):
        return same[-ranked[0][1]]
    return None
