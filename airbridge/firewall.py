"""Windows Firewall helper, for older receivers only.

Current receivers run the session on their own clock and never send anything back, so
AirBridge needs no firewall opening with them (see sender/timing.py).  Receivers without
a clock of their own send timing requests to a UDP port on this PC, from a different
port every session.  Windows Firewall drops such unsolicited packets for programs it has
no rule for; the receiver then waits for the clock and the session never starts.  This
module lets AirBridge add the rule when that happens.

The rule is as narrow as it can be while still working on any kind of network:
inbound UDP, to this program only, from the local subnet only.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import subprocess
import sys
from pathlib import Path

RULE_NAME = "AirBridge"


def program_path() -> str:
    """The executable Windows sees for this process (python.exe when run from source)."""
    executable = Path(sys.executable)
    base = getattr(sys, "_base_executable", None)       # a venv's python.exe re-launches the base one
    if not getattr(sys, "frozen", False) and base and Path(base).exists():
        executable = Path(base)
    return str(executable)


def rule_commands(program: str) -> str:
    """The (cmd.exe) command line that replaces this program's firewall rules with ours."""
    netsh = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "netsh.exe")
    return (
        # earlier rules for the program go first: a "block" left by a dismissed prompt would win
        f'"{netsh}" advfirewall firewall delete rule name=all program="{program}" & '
        f'"{netsh}" advfirewall firewall add rule name="{RULE_NAME}" dir=in action=allow '
        f'program="{program}" protocol=udp remoteip=localsubnet profile=any enable=yes'
    )


def rule_exists() -> bool:
    """True if a firewall rule with our name is present (needs no special rights)."""
    netsh = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "netsh.exe")
    try:
        done = subprocess.run(
            [netsh, "advfirewall", "firewall", "show", "rule", f"name={RULE_NAME}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
            creationflags=0x08000000, timeout=20)          # CREATE_NO_WINDOW
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


class _ShellExecuteInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD), ("fMask", wt.ULONG), ("hwnd", wt.HWND), ("lpVerb", wt.LPCWSTR),
        ("lpFile", wt.LPCWSTR), ("lpParameters", wt.LPCWSTR), ("lpDirectory", wt.LPCWSTR),
        ("nShow", ctypes.c_int), ("hInstApp", wt.HINSTANCE), ("lpIDList", ctypes.c_void_p),
        ("lpClass", wt.LPCWSTR), ("hkeyClass", wt.HKEY), ("dwHotKey", wt.DWORD),
        ("hIcon", wt.HANDLE), ("hProcess", wt.HANDLE),
    ]


def allow_through_firewall(timeout_ms: int = 60000) -> bool:
    """Add the inbound rule for this program; Windows asks for administrator permission.

    Returns True when the rule was added, False when permission was declined or it failed.
    """
    system32 = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
    info = _ShellExecuteInfo()
    info.cbSize = ctypes.sizeof(_ShellExecuteInfo)
    info.fMask = 0x00000040                     # SEE_MASK_NOCLOSEPROCESS
    info.lpVerb = "runas"
    info.lpFile = os.path.join(system32, "cmd.exe")
    info.lpParameters = f'/c "{rule_commands(program_path())}"'
    info.nShow = 0                              # SW_HIDE
    shell32 = ctypes.windll.shell32
    kernel32 = ctypes.windll.kernel32
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(_ShellExecuteInfo)]
    shell32.ShellExecuteExW.restype = wt.BOOL
    if not shell32.ShellExecuteExW(ctypes.byref(info)) or not info.hProcess:
        return False                            # declined, or elevation is not possible
    kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    kernel32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    kernel32.WaitForSingleObject(info.hProcess, timeout_ms)
    kernel32.CloseHandle(info.hProcess)
    return rule_exists()
