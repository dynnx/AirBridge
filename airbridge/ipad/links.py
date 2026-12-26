"""Which addresses of this PC an iPad can open, over Wi-Fi/LAN and over the USB cable.

Over USB, Windows sees an iPad as a network adapter ("Apple Mobile Device Ethernet") only
while the iPad's Personal Hotspot is on and Apple's driver is installed.  The iPad is then
172.20.10.1 and this PC gets another address in 172.20.10.0/28.
"""
from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass
from typing import Iterable, List, Optional, Tuple

import ifaddr

APPLE_USB = "apple mobile device ethernet"
# adapters an iPad on the same network cannot reach
VIRTUAL = ("tailscale", "wireguard", "hyper-v", "vethernet", "virtualbox", "vmware", "wsl", "zerotier",
           "openvpn", "tap-windows", "loopback", "docker")


@dataclass(frozen=True)
class Link:
    address: str
    usb: bool


def classify(adapters: Iterable[Tuple[str, Iterable[str]]], default: str = "") -> List[Link]:
    """Usable addresses, best first.  ``adapters`` = (adapter description, IPv4 addresses)."""
    links = []
    for name, addresses in adapters:
        lowered = name.lower()
        if any(word in lowered for word in VIRTUAL):
            continue
        for text in addresses:
            address = ipaddress.ip_address(text)
            if address.is_loopback or address.is_link_local or not address.is_private:
                continue
            links.append(Link(text, APPLE_USB in lowered))
    return sorted(links, key=lambda link: link.address != default)


def _default_address() -> str:
    """The address used for outgoing traffic (connecting a UDP socket sends nothing)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))
            return probe.getsockname()[0]
        except OSError:
            return ""


def current_links() -> List[Link]:
    adapters = [(adapter.nice_name, [ip.ip for ip in adapter.ips if ip.is_IPv4])
                for adapter in ifaddr.get_adapters()]
    return classify(adapters, _default_address())


def pick(links: Iterable[Link], usb: bool) -> Optional[Link]:
    return next((link for link in links if link.usb == usb), None)


def own_addresses() -> Tuple[str, ...]:
    """Every IPv4 address of this PC, to notice that it joined another network."""
    return tuple(sorted({ip.ip for adapter in ifaddr.get_adapters() for ip in adapter.ips if ip.is_IPv4}))
