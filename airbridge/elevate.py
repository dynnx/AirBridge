"""Run one command with administrator rights; Windows asks the user for permission."""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import subprocess
from typing import Optional, Sequence, Union


class _ShellExecuteInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD), ("fMask", wt.ULONG), ("hwnd", wt.HWND), ("lpVerb", wt.LPCWSTR),
        ("lpFile", wt.LPCWSTR), ("lpParameters", wt.LPCWSTR), ("lpDirectory", wt.LPCWSTR),
        ("nShow", ctypes.c_int), ("hInstApp", wt.HINSTANCE), ("lpIDList", ctypes.c_void_p),
        ("lpClass", wt.LPCWSTR), ("hkeyClass", wt.HKEY), ("dwHotKey", wt.DWORD),
        ("hIcon", wt.HANDLE), ("hProcess", wt.HANDLE),
    ]


def run_elevated(program: str, arguments: Union[str, Sequence[str]],
                 timeout: float = 60.0) -> Optional[int]:
    """Start ``program`` elevated and hidden and wait for it.

    ``arguments`` is a list, or a ready-made command line.  Returns the exit code, or None
    when permission was declined or the program did not finish in time.
    """
    info = _ShellExecuteInfo()
    info.cbSize = ctypes.sizeof(_ShellExecuteInfo)
    info.fMask = 0x00000040                     # SEE_MASK_NOCLOSEPROCESS
    info.lpVerb = "runas"
    info.lpFile = program
    info.lpParameters = arguments if isinstance(arguments, str) else subprocess.list2cmdline(arguments)
    info.nShow = 0                              # SW_HIDE
    shell32, kernel32 = ctypes.WinDLL("shell32"), ctypes.WinDLL("kernel32")
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(_ShellExecuteInfo)]
    shell32.ShellExecuteExW.restype = wt.BOOL
    if not shell32.ShellExecuteExW(ctypes.byref(info)) or not info.hProcess:
        return None                             # declined, or elevation is not possible
    kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    kernel32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    try:
        if kernel32.WaitForSingleObject(info.hProcess, int(timeout * 1000)) != 0:
            return None                         # still running
        code = wt.DWORD(0)
        kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(code))
        return int(code.value)
    finally:
        kernel32.CloseHandle(info.hProcess)
