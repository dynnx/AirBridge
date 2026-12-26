"""Windows Firewall helper, for the Safari page and older receivers.

The AirBridge app on an iPad is called by this PC, which needs no rule.  Only the page for Safari
(off unless the person turns it on) is opened from outside and needs one (TCP, two ports).

Current AirPlay receivers run the session on their own clock and never send anything back, so
AirBridge needs no firewall opening with them (see sender/timing.py).  Receivers without
a clock of their own send timing requests to a UDP port on this PC, from a different
port every session.  Windows Firewall drops such unsolicited packets for programs it has
no rule for; the receiver then waits for the clock and the session never starts.  This
module lets AirBridge add the rule when that happens.

The rules are as narrow as they can be while still working on any kind of network:
inbound, to this program only, from the local subnet only.
"""
from __future__ import annotations

import os
import subprocess
import sys
import winreg
from pathlib import Path
from typing import Iterable, Optional, Tuple

from airbridge.elevate import run_elevated
from airbridge.ipad import HTTP_PORT, HTTPS_PORT

RULE_NAME = "AirBridge"
IPAD_RULE_NAME = "AirBridge iPad"
_RULES_KEY = (r"SYSTEM\CurrentControlSet\Services\SharedAccess\Parameters\FirewallPolicy"
              r"\FirewallRules")


def program_path() -> str:
    """The executable Windows sees for this process (python.exe when run from source)."""
    executable = Path(sys.executable)
    base = getattr(sys, "_base_executable", None)       # a venv's python.exe re-launches the base one
    if not getattr(sys, "frozen", False) and base and Path(base).exists():
        executable = Path(base)
    return str(executable)


def rule_commands(program: str, browser: bool = False) -> str:
    """The (cmd.exe) command line that replaces this program's firewall rules with ours.

    The rule for the Safari page is only added with ``browser``, and goes away without it.
    """
    netsh = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "netsh.exe")
    add = f'"{netsh}" advfirewall firewall add rule name='
    commands = [
        # earlier rules for the program go first: a "block" left by a dismissed prompt would win
        f'"{netsh}" advfirewall firewall delete rule name=all program="{program}"',
        f'{add}"{RULE_NAME}" dir=in action=allow program="{program}" protocol=udp '
        f'remoteip=localsubnet profile=any enable=yes',
    ]
    if browser:
        commands.append(
            f'{add}"{IPAD_RULE_NAME}" dir=in action=allow program="{program}" protocol=tcp '
            f'localport={HTTP_PORT}-{HTTPS_PORT} remoteip=localsubnet profile=any enable=yes')
    return " & ".join(commands)


def rule_exists(name: str = RULE_NAME) -> bool:
    """True if a rule with this name is present (needs no special rights)."""
    netsh = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "netsh.exe")
    try:
        done = subprocess.run(
            [netsh, "advfirewall", "firewall", "show", "rule", f"name={name}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
            creationflags=0x08000000, timeout=20)          # CREATE_NO_WINDOW
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def _browser_enabled() -> bool:
    from airbridge import settings
    return bool(getattr(settings.load(), "browser_enabled", False))


def allow_through_firewall(timeout: float = 60.0, browser: Optional[bool] = None) -> bool:
    """Add the inbound rules for this program; Windows asks for administrator permission.

    ``browser``: also for the Safari page; None = if it is turned on in the settings.
    Returns True when they were added, False when permission was declined or it failed.
    """
    if browser is None:
        browser = _browser_enabled()
    cmd = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "cmd.exe")
    if run_elevated(cmd, f'/d /c "{rule_commands(program_path(), browser)}"', timeout) is None:
        return False
    return rule_exists() and (not browser or rule_exists(IPAD_RULE_NAME))


def inbound_tcp(rules: Iterable[str], program: str) -> Tuple[set, set]:
    """Network profiles in which stored firewall rules (allow, block) TCP to ``program``.

    The rules are the ``v2.33|Action=Allow|Active=TRUE|Dir=In|Protocol=6|...`` strings that
    Windows keeps in the registry; unlike netsh's output they are the same in every language.
    """
    found = {"Allow": set(), "Block": set()}
    for rule in rules:
        parts = [part.partition("=") for part in str(rule).split("|")]
        values = {name: value for name, _, value in parts}
        app = os.path.expandvars(values.get("App", ""))
        if (app.lower() != program.lower() or values.get("Active") != "TRUE" or values.get("Dir") != "In"
                or values.get("Protocol", "6") != "6" or values.get("Action") not in found):
            continue
        ports = [value for name, _, value in parts if name.startswith("LPort")]
        if ports and f"{HTTP_PORT}-{HTTPS_PORT}" not in ports:
            continue                                         # about some other port
        profiles = {value for name, _, value in parts if name == "Profile"}
        found[values["Action"]] |= profiles or {"Domain", "Private", "Public"}
    return found["Allow"], found["Block"]


def _active_profiles() -> set:
    """Kinds of network this PC is connected to right now."""
    powershell = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell",
                              "v1.0", "powershell.exe")
    try:
        done = subprocess.run(
            [powershell, "-NoProfile", "-Command", "Get-NetConnectionProfile | % { [int]$_.NetworkCategory }"],
            capture_output=True, stdin=subprocess.DEVNULL, creationflags=0x08000000, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return set()
    names = {b"0": "Public", b"1": "Private", b"2": "Domain"}
    return {names[word] for word in done.stdout.split() if word in names}


def ipad_allowed() -> bool:
    """True if Windows Firewall lets Safari on an iPad open the page of this very program."""
    rules = []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _RULES_KEY) as key:
            for index in range(winreg.QueryInfoKey(key)[1]):
                rules.append(winreg.EnumValue(key, index)[1])
    except OSError:
        return False
    allow, block = inbound_tcp(rules, program_path())
    if not block and len(allow) == 3:
        return True
    active = _active_profiles()
    return bool(active) and active <= allow and not active & block
