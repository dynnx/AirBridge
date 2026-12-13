"""Keep Windows from treating AirBridge as a throttle-able background app.

A tray application has no foreground window most of the time.  Windows 11 may
then park its threads on efficiency cores (EcoQoS) and ignore timer-resolution
requests, which adds jitter to a real-time stream.  These helpers opt out.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt

_PROCESS_POWER_THROTTLING = 4
_EXECUTION_SPEED = 0x1
_IGNORE_TIMER_RESOLUTION = 0x4
_THREAD_PRIORITY_ABOVE_NORMAL = 1
_THREAD_PRIORITY_HIGHEST = 2


class _PowerThrottling(ctypes.Structure):
    _fields_ = [("Version", wt.ULONG), ("ControlMask", wt.ULONG), ("StateMask", wt.ULONG)]


def disable_power_throttling() -> bool:
    """Ask Windows never to throttle this process.  Returns True when accepted."""
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.GetCurrentProcess.restype = wt.HANDLE
        kernel32.SetProcessInformation.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
        kernel32.SetProcessInformation.restype = wt.BOOL
        process = kernel32.GetCurrentProcess()
        for mask in (_EXECUTION_SPEED | _IGNORE_TIMER_RESOLUTION, _EXECUTION_SPEED):
            state = _PowerThrottling(1, mask, 0)
            if kernel32.SetProcessInformation(process, _PROCESS_POWER_THROTTLING,
                                              ctypes.byref(state), ctypes.sizeof(state)):
                return True
    except Exception:  # noqa: BLE001  (best effort; older Windows lacks the API)
        pass
    return False


def raise_thread_priority(highest: bool = False) -> None:
    """Raise the calling thread's priority (used by the frame pump)."""
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.GetCurrentThread.restype = wt.HANDLE
        kernel32.SetThreadPriority.argtypes = [wt.HANDLE, ctypes.c_int]
        kernel32.SetThreadPriority(
            kernel32.GetCurrentThread(),
            _THREAD_PRIORITY_HIGHEST if highest else _THREAD_PRIORITY_ABOVE_NORMAL)
    except Exception:  # noqa: BLE001
        pass
