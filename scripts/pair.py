"""Pair AirBridge with an Apple TV from the command line (the app does this too).

    python scripts/pair.py 192.168.1.50              # type the 4-digit code shown on the TV
    python scripts/pair.py 192.168.1.50 --password   # TV has "Require Password" on
    python scripts/pair.py 192.168.1.50 --verify     # just check the stored pairing

Pairing is one-time: the long-term credentials are stored and reused afterwards.
This is ordinary HomeKit pairing (same as pyatv), not FairPlay.
"""
import argparse
import asyncio
import getpass
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from airbridge.sender.pairing import (  # noqa: E402
    AirPlayPairing,
    load_credentials,
    open_verified_connection,
)
from pyatv.support.rtsp import RtspSession  # noqa: E402


async def verify(address: str) -> int:
    credentials = load_credentials(address)
    if not credentials:
        print(f"No stored pairing for {address}.")
        return 2
    conn, _verifier = await open_verified_connection(address, credentials)
    try:
        info = await RtspSession(conn).info()
        print(f"Pairing OK: encrypted channel up, {info.get('name')!r} ({info.get('model')!r}).")
    finally:
        conn.close()
    return 0


async def main() -> int:
    ap = argparse.ArgumentParser(description="Pair AirBridge with an Apple TV.")
    ap.add_argument("host", help="Apple TV IP address, e.g. 192.168.1.50")
    ap.add_argument("--name", default="AirBridge", help="name shown on the TV")
    ap.add_argument("--password", action="store_true",
                    help="the TV requires its AirPlay password (no code is shown)")
    ap.add_argument("--verify", action="store_true", help="only verify the stored pairing")
    args = ap.parse_args()

    if args.verify:
        return await verify(args.host)

    pairing = AirPlayPairing(args.host, name=args.name)
    print(f"Contacting {args.host}...")
    try:
        await pairing.begin()
        if args.password:
            secret = getpass.getpass("AirPlay password of the TV: ")
        else:
            secret = input("4-digit code shown on the TV (keep leading zeros): ").strip()
        await pairing.finish(secret, is_password=args.password)
    except Exception as exc:  # noqa: BLE001
        print(f"Pairing failed: {exc}")
        if "470" in str(exc):
            print("The code/password was not accepted. If the TV shows no code, it probably has\n"
                  "\"Require Password\" enabled - run again with --password.")
        return 1
    finally:
        await pairing.close()
    print("Paired. Credentials stored.")
    return await verify(args.host)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
