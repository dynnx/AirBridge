"""Read-only capability probe for an AirPlay receiver.

This performs NO authentication and NO content-protection handshake.  It only
reads what the device publishes about itself: the mDNS TXT records and the
unauthenticated ``/info`` plist.  Used to learn which pairing / encryption
schemes the target advertises before we build the sender on top.

    python scripts/probe_info.py 192.168.1.50
"""
import asyncio
import plistlib
import pprint
import socket
import sys

import pyatv


def rtsp_get_info(host: str, port: int = 7000, timeout: float = 5.0) -> dict:
    """Issue a bare ``GET /info`` and return the parsed plist (capability read)."""
    req = (
        f"GET /info RTSP/1.0\r\n"
        f"CSeq: 0\r\n"
        f"User-Agent: AirPlay/665.13.1\r\n"
        f"Connection: close\r\n"
        f"\r\n"
    ).encode()
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(req)
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
        head, _, rest = buf.partition(b"\r\n\r\n")
        headers = {}
        status = head.split(b"\r\n", 1)[0].decode(errors="replace")
        for line in head.split(b"\r\n")[1:]:
            if b":" in line:
                k, v = line.split(b":", 1)
                headers[k.strip().decode().lower()] = v.strip().decode()
        length = int(headers.get("content-length", "0"))
        body = rest
        while len(body) < length:
            chunk = sock.recv(4096)
            if not chunk:
                break
            body += chunk
    result = {"status": status, "headers": headers}
    if body[:6] == b"bplist":
        result["plist"] = plistlib.loads(body, fmt=plistlib.FMT_BINARY)
    elif body.strip().startswith(b"<?xml"):
        result["plist"] = plistlib.loads(body)
    else:
        result["raw_len"] = len(body)
    return result


async def scan(host: str) -> None:
    loop = asyncio.get_event_loop()
    print(f"== mDNS scan {host} ==")
    atvs = await pyatv.scan(loop, hosts=[host], timeout=5)
    for atv in atvs:
        print(f"name={atv.name!r} address={atv.address} id={atv.identifier}")
        print(f"device_info: {atv.device_info}")
        for svc in atv.services:
            print(f"  service {svc.protocol} port={svc.port} enabled={svc.enabled}")
            props = {k: v for k, v in sorted(svc.properties.items())}
            pprint.pprint(props, indent=4, width=120)


def decode_features(val) -> None:
    try:
        if isinstance(val, str):
            if "," in val:  # e.g. "0x445F8A00,0x1C340"
                lo, hi = val.split(",")
                num = (int(hi, 16) << 32) | int(lo, 16)
            else:
                num = int(val, 16)
        else:
            num = int(val)
    except Exception as exc:  # noqa: BLE001
        print(f"  (could not decode features {val!r}: {exc})")
        return
    bits = {
        7: "Screen mirroring (video)",
        9: "Audio",
        14: "MFiSoftAirPlay",
        19: "Audio redundancy",
        20: "FPSAPv2.5 (AuthType4 / FairPlay)",
        26: "RSA_SAP / HKP pairing",
        27: "CoreUtils pairing+encryption (HAP)",
        30: "HomeKit pairing (HAP transient)",
        38: "CoreUtils transient pairing",
        40: "HKP/BufferedAudio",
        46: "HKP/SupportsCoreUtilsPairingAndEncryption",
    }
    print(f"  features = {num:#018x}")
    for bit, name in bits.items():
        print(f"    bit {bit:>2}: {'YES' if (num >> bit) & 1 else ' . '}  {name}")


def main() -> None:
    if len(sys.argv) < 2:
        print(__doc__)
        return
    host = sys.argv[1]
    asyncio.run(scan(host))
    print(f"\n== GET /info {host}:7000 ==")
    try:
        info = rtsp_get_info(host)
    except Exception as exc:  # noqa: BLE001
        print(f"GET /info failed: {exc!r}")
        return
    print("status:", info.get("status"))
    plist = info.get("plist")
    if not plist:
        print("headers:", info.get("headers"))
        print("no plist body (raw_len=%s)" % info.get("raw_len"))
        return
    interesting = [
        "model", "srcvers", "protovers", "deviceID", "macAddress", "name",
        "features", "statusFlags", "pw", "pi", "psi", "vv", "sourceVersion",
        "keepAliveLowPower", "keepAliveSendStatsAsBody", "initialVolume",
    ]
    print("-- selected /info keys --")
    for key in interesting:
        if key in plist:
            print(f"  {key}: {plist[key]!r}")
    if "features" in plist:
        decode_features(plist["features"])
    # capability string lists some firmwares expose
    for key in ("qualifier", "audioFormats", "displays", "txtAirPlay"):
        if key in plist:
            print(f"  [{key}] present")
    print("\n-- all /info keys --")
    print(", ".join(sorted(plist.keys())))


if __name__ == "__main__":
    main()
