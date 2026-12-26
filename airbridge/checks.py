"""Check my setup: what this PC and its devices need, in plain words, each with one clear fix."""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import re
import subprocess
import winreg
from typing import Callable, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

import ifaddr

from airbridge import __version__
from airbridge.ipad.links import APPLE_USB, VIRTUAL
from airbridge.model import (BROWSER, ERR_FIREWALL, ERR_UPDATE, EXTEND, IPAD, OFFLINE, TV, Check, DeviceView)
from airbridge.text import tr

RELEASES = "https://github.com/dynnx/AirBridge/releases/latest"
APPLE_DEVICES = "https://apps.microsoft.com/detail/9np83lwlpz9k"
GRAPHICS_DRIVERS = {
    "nvidia": "https://www.nvidia.com/drivers",
    "amd": "https://www.amd.com/support",
    "radeon": "https://www.amd.com/support",
    "intel": "https://www.intel.com/content/www/us/en/support/detect.html",
}
# networks phones make for their hotspot: iPhone, Android (newer ones choose any address)
HOTSPOTS = [ipaddress.ip_network(net) for net in ("172.20.10.0/28", "192.168.43.0/24")]
_DISPLAY_CLASS = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"

log = logging.getLogger("airbridge.checks")


# --------------------------------------------------------------------------- looking at this PC
def graphics_cards() -> List[Tuple[str, str]]:
    """(name, driver version) of the graphics cards Windows has a driver for."""
    cards = []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _DISPLAY_CLASS) as root:
            for index in range(winreg.QueryInfoKey(root)[0]):
                name = winreg.EnumKey(root, index)
                if not re.fullmatch(r"\d{4}", name):
                    continue
                try:
                    with winreg.OpenKey(root, name) as key:
                        card = (str(winreg.QueryValueEx(key, "DriverDesc")[0]),
                                str(winreg.QueryValueEx(key, "DriverVersion")[0]))
                except OSError:
                    continue
                if card not in cards:
                    cards.append(card)
    except OSError:
        pass
    return cards


def pc_networks() -> List[ipaddress.IPv4Interface]:
    """This PC's addresses in real home networks (no VPN, no virtual machines, no iPad cable)."""
    found = []
    for adapter in ifaddr.get_adapters():
        name = adapter.nice_name.lower()
        if APPLE_USB in name or any(word in name for word in VIRTUAL):
            continue
        for ip in adapter.ips:
            if ip.is_IPv4:
                address = ipaddress.ip_interface(f"{ip.ip}/{ip.network_prefix}")
                if not (address.is_loopback or address.is_link_local):
                    found.append(address)
    return found


def network_name() -> str:
    """What Windows calls the network this PC is on (for Wi-Fi usually its name), "" if unknown."""
    powershell = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell",
                              "v1.0", "powershell.exe")
    script = ("[Console]::OutputEncoding = [Text.Encoding]::UTF8; "
              "(Get-NetConnectionProfile | ? { $_.IPv4Connectivity -eq 'Internet' }).Name")
    try:
        done = subprocess.run([powershell, "-NoProfile", "-Command", script], capture_output=True,
                              stdin=subprocess.DEVNULL, creationflags=0x08000000, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    names = [line.strip() for line in done.stdout.decode("utf-8", "replace").splitlines() if line.strip()]
    return names[0] if len(names) == 1 else ""           # several: naming one could be the wrong one


def _address(text: str) -> Optional[ipaddress.IPv4Address]:
    try:
        return ipaddress.IPv4Address(text)
    except ValueError:
        return None


def on_hotspot(address: Optional[ipaddress.IPv4Address]) -> bool:
    return address is not None and any(address in net for net in HOTSPOTS)


# --------------------------------------------------------------------------- the lines
def _graphics() -> Check:
    from airbridge import encoders

    title = tr("Graphics card")
    found = encoders.available()
    if found and found[0].id != "software":
        text = tr("{name} video encoder ready.", name=found[0].name)
        return Check("graphics", title, True, text)
    names = " ".join(name for name, _ in graphics_cards()).lower()
    link = next((url for word, url in GRAPHICS_DRIVERS.items() if word in names), "")
    label, fix = (tr("Get the driver"), "url:" + link) if link else ("", "")
    if found:
        return Check("graphics", title, None, tr(
            "Works, but the processor does all the work, so it is slower. "
            "A newer driver for your graphics card may help."), label, fix)
    return Check("graphics", title, False, tr(
        "This PC can't make a video picture right now. Install the newest driver for your graphics card, "
        "then restart the PC."), label, fix)


def _driver(views: Sequence[DeviceView]) -> Check:
    from airbridge import vdisplay

    title = tr("Display driver")
    if vdisplay.driver_installed():
        return Check("driver", title, True, tr("Installed. Extra screens work."))
    needed = any(view.device.show == EXTEND and view.device.kind != BROWSER for view in views)
    return Check("driver", title, False if needed else None, tr(
        "An extra screen needs a small free driver from Parsec. Showing the same picture works without it."),
        tr("Install"), "driver")


def _names(views: Iterable[DeviceView]) -> str:
    return ", ".join(view.device.name for view in views)


def _network(views: Sequence[DeviceView], networks: Sequence[ipaddress.IPv4Interface],
             name: Callable[[], str]) -> Check:
    """Are the devices where this PC can see them?

    The case we really had: the iPad was on a phone's hotspot.  Then neither side sees the other,
    and all there is to go by is the address the iPad gave last (over the cable it is a fresh one).
    """
    title = tr("Network")

    def check(ok: Optional[bool], text: str) -> Check:
        return Check("network", title, ok, text)

    def join_ours() -> str:
        ours = name()
        if ours:
            return tr("Join the network this PC is on (\"{network}\") in its Wi-Fi settings, "
                      "or plug in the cable.", network=ours)
        return tr("Join the same Wi-Fi as this PC in its Wi-Fi settings, or plug in the cable.")

    devices = [view for view in views if view.device.kind in (IPAD, TV)]
    if not networks:
        if any(view.route == "Cable" for view in devices):
            return check(None, tr("This PC is not on a network. The cable works without one."))
        return check(False, tr("This PC is not on a network. "
                               "Connect it to your Wi-Fi or plug in a network cable."))

    def elsewhere(view: DeviceView) -> bool:
        address = _address(view.device.address)
        return address is not None and not any(address in mine.network for mine in networks)

    offline = [view for view in devices if view.state == OFFLINE]
    lost = [view for view in offline if elsewhere(view)]
    lost_ipads = [view for view in lost if view.device.kind == IPAD]
    if lost_ipads:
        if any(on_hotspot(_address(view.device.address)) for view in lost_ipads):
            return check(False, tr("{names}: not on this PC's network, "
                                   "but on a phone's hotspot when last seen.",
                                   names=_names(lost_ipads)) + " " + join_ours())
        return check(False, tr("{names}: on another network than this PC when last seen, "
                               "maybe a guest Wi-Fi or a phone's hotspot.",
                               names=_names(lost_ipads)) + " " + join_ours())
    if lost:
        return check(False, tr("{names}: on another network than this PC when last seen. "
                               "Connect both to the same network.", names=_names(lost)))
    if any(on_hotspot(mine.ip) for mine in networks) and offline:
        return check(False, tr("This PC is on a phone's hotspot and can't see {names}. "
                               "Connect both to the same Wi-Fi.", names=_names(offline)))
    # works over the cable, but would not without it: say so before somebody unplugs it
    cable = [view for view in devices if view.route == "Cable" and elsewhere(view)]
    if cable:
        where = (tr("{names}: works by cable, but its Wi-Fi is a phone's hotspot.", names=_names(cable))
                 if any(on_hotspot(_address(view.device.address)) for view in cable)
                 else tr("{names}: works by cable, but is on another Wi-Fi than this PC.",
                         names=_names(cable)))
        return check(None, where + " " + tr("To use it without the cable, join the same Wi-Fi as this PC."))
    ipads = [view for view in offline if view.device.kind == IPAD]
    if ipads:
        return check(None, tr("Can't see {names}. Open AirBridge on it. If it is open already:",
                              names=_names(ipads)) + " " + join_ours())
    if offline:
        return check(None, tr("Can't see {names}. Turn it on and connect it to the same network as this PC.",
                              names=_names(offline)))
    if not devices:
        return check(True, tr("This PC is on a network. Devices need to be on the same one."))
    return check(True, tr("All your devices answer."))


def _firewall(views: Sequence[DeviceView], browser: bool) -> Check:
    from airbridge import firewall

    title = tr("Firewall")
    blocked = [view for view in views if view.error_kind == ERR_FIREWALL]
    if blocked:
        return Check("firewall", title, False, tr(
            "Windows Firewall keeps {names} from answering. Allow AirBridge, then choose Yes when Windows asks.",
            names=_names(blocked)), tr("Allow"), "firewall")
    if not browser:
        return Check("firewall", title, True, tr(
            "Nothing to allow: this PC calls your devices, not the other way."))
    if firewall.ipad_allowed():
        return Check("firewall", title, True, tr("Safari on your iPad may open the AirBridge page."))
    return Check("firewall", title, False, tr(
        "Windows Firewall keeps Safari on your iPad from opening the AirBridge page. "
        "Allow AirBridge, then choose Yes when Windows asks."), tr("Allow"), "firewall")


def cable_status(service: Optional[Tuple[str, int]] = None) -> str:
    """no-driver, no-ipad or ipad.  Only asks Apple's service, never disturbs the app's connection."""
    from airbridge.ipad import usb

    try:
        return "ipad" if asyncio.run(usb.devices(service or usb.SERVICE)) else usb.NO_IPAD
    except (OSError, usb.UsbError):
        return usb.NO_DRIVER


def _cable(views: Sequence[DeviceView]) -> Check:
    title = tr("Cable")
    connected = [view for view in views if view.route == "Cable"]
    if connected:
        return Check("cable", title, True, tr("Connected by cable: {names}.", names=_names(connected)))
    status = cable_status()
    if status == "no-driver":
        return Check("cable", title, None, tr(
            "Only needed for the cable: Apple's free \"Apple Devices\" app is missing or not running. "
            "Wi-Fi works without it."), tr("Get Apple Devices"), "url:" + APPLE_DEVICES)
    if status == "no-ipad":
        return Check("cable", title, True, tr("Ready. No iPad is plugged in right now."))
    return Check("cable", title, None, tr(
        "An iPad is plugged in, but AirBridge on it does not answer. Unlock it, tap Trust if it asks, "
        "and open AirBridge."))


def _versions(views: Sequence[DeviceView], found: Iterable) -> Check:
    title = tr("Versions")
    old = [view for view in views if view.error_kind == ERR_UPDATE]
    if old:
        text = old[0].detail or tr(
            "{names}: update AirBridge there and on this PC, so that both match.", names=_names(old))
        return Check("versions", title, False, text, tr("Open the download page"), "url:" + RELEASES)
    older = [item for item in found if item.kind == IPAD and item.old]
    if older:
        return Check("versions", title, False, tr(
            "{names}: has an older AirBridge app. Install the new one on it.",
            names=", ".join(item.name for item in older)), tr("Open the download page"), "url:" + RELEASES)
    return Check("versions", title, True, tr("AirBridge {version} on this PC. No device needs an update.",
                                             version=__version__))


def run(manager) -> Iterator[Check]:
    """The lines one after the other, always the same six.  Takes seconds: not for the UI thread."""
    views = list(manager.views())
    browser = bool(getattr(manager.app, "browser_enabled", False))
    steps: Dict[str, Tuple[str, Callable[[], Check]]] = {
        "graphics": (tr("Graphics card"), _graphics),
        "driver": (tr("Display driver"), lambda: _driver(views)),
        "network": (tr("Network"), lambda: _network(views, pc_networks(), network_name)),
        "firewall": (tr("Firewall"), lambda: _firewall(views, browser)),
        "cable": (tr("Cable"), lambda: _cable(views)),
        "versions": (tr("Versions"), lambda: _versions(views, manager.found())),
    }
    for name, (title, step) in steps.items():
        try:
            yield step()
        except Exception as exc:  # noqa: BLE001 - one broken check must not hide the others
            log.warning("check %s failed (%s)", name, type(exc).__name__)
            yield Check(name, title, None, tr("This could not be checked."))
