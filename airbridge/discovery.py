"""Find AirPlay receivers on the local network (mDNS via pyatv)."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Iterable, List, Optional

import pyatv
from pyatv.const import Protocol

FLAG_PIN_REQUIRED = 0x8
FLAG_PASSWORD_REQUIRED = 0x80
FLAG_ONE_TIME_PAIRING = 0x200
FEATURE_SCREEN = 1 << 7


@dataclass
class Receiver:
    name: str
    address: str
    description: str = ""          # e.g. "Apple TV 4K (gen 3), tvOS 27.2.1"
    status_flags: int = 0
    features: int = 0
    port: int = 7000

    @property
    def requires_password(self) -> bool:
        """The TV has "Require Password" on: the password is the pairing secret."""
        return bool(self.status_flags & FLAG_PASSWORD_REQUIRED)

    @property
    def supports_mirroring(self) -> bool:
        return self.features == 0 or bool(self.features & FEATURE_SCREEN)


def _parse_features(text: str) -> int:
    try:
        if "," in text:
            low, high = text.split(",", 1)
            return (int(high, 16) << 32) | int(low, 16)
        return int(text, 16)
    except (ValueError, AttributeError):
        return 0


def _parse_flags(text: str) -> int:
    try:
        return int(text, 16)
    except (ValueError, TypeError):
        return 0


async def scan_async(timeout: float = 4.0, hosts: Optional[Iterable[str]] = None) -> List[Receiver]:
    loop = asyncio.get_running_loop()
    kwargs = {"timeout": timeout}
    if hosts:
        kwargs["hosts"] = list(hosts)
    confs = await pyatv.scan(loop, **kwargs)
    receivers: List[Receiver] = []
    for conf in confs:
        service = conf.get_service(Protocol.AirPlay)
        if service is None:
            continue
        props = service.properties
        receivers.append(Receiver(
            name=conf.name,
            address=str(conf.address),
            description=str(conf.device_info),
            status_flags=_parse_flags(props.get("flags", props.get("sf", "0x0"))),
            features=_parse_features(props.get("features", props.get("ft", "0x0"))),
            port=service.port or 7000,
        ))
    return receivers


def scan(timeout: float = 4.0, known_hosts: Optional[Iterable[str]] = None) -> List[Receiver]:
    """Blocking scan: multicast discovery plus a direct query of already-known hosts."""

    async def run() -> List[Receiver]:
        tasks = [scan_async(timeout)]
        hosts = [h for h in (known_hosts or []) if h]
        if hosts:
            tasks.append(scan_async(min(timeout, 3.0), hosts))
        results = await asyncio.gather(*tasks, return_exceptions=True)
        merged = {}
        for result in results:
            if isinstance(result, Exception):
                continue
            for receiver in result:
                merged[receiver.address] = receiver
        return sorted(merged.values(), key=lambda r: r.name.lower())

    return asyncio.run(run())
