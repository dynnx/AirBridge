"""Remember the Apple TV's AirPlay password (encrypted with Windows DPAPI).

    python scripts/set_password.py 192.168.1.50 <password>
    python scripts/set_password.py 192.168.1.50 --forget

Only needed when the TV has "Require Password" switched on.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from airbridge.sender.pairing import load_password, store_password  # noqa: E402


def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    host, value = sys.argv[1], sys.argv[2]
    if value == "--forget":
        store_password(host, None)
        print(f"Forgot the AirPlay password for {host}.")
        return 0
    store_password(host, value)
    ok = load_password(host) == value
    print(f"AirPlay password for {host} stored (DPAPI-encrypted): round-trip {'OK' if ok else 'FAILED'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
