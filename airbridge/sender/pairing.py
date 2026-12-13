"""AirPlay 2 HomeKit (HAP) pairing for AirBridge.

Why this module exists
----------------------
On tvOS 27 (verified against an Apple TV 4K gen 3, AppleTV14,1) the receiver:

  * refuses *transient* (zero-interaction) pairing with HTTP 470
    "Connection Authorization Required"; and
  * will not even display the pairing PIN unless the sender includes an
    ``X-Apple-Client-Name`` header on ``/pair-pin-start`` and ``/pair-setup``.

So AirBridge performs a one-time *persistent* HomeKit PIN pairing: the TV shows
a 4-digit code, the user types it in, and we store the resulting long-term
credentials.  Every later connection uses pair-verify with those credentials and
needs no PIN.  This is ordinary HomeKit auth (the same pyatv uses), not FairPlay
or any content-protection scheme.

All the SRP/crypto is reused from pyatv; this module only adds the tvOS 27 header
fix (not yet released in pyatv 0.18.0) and credential persistence.
"""
from __future__ import annotations

import json
from typing import Optional, Tuple

from airbridge.sender import _pyatv_compat  # noqa: F401  (applies srptools shim)
import pyatv.protocols.airplay.auth.hap as _hapmod
from pyatv.auth.hap_pairing import PairVerifyProcedure, parse_credentials
from pyatv.protocols.airplay.auth import (
    AuthenticationType,
    pair_setup,
    verify_connection,
)
from pyatv.support.http import HttpConnection, http_connect

from airbridge import secretstore
from airbridge.paths import CRED_FILE, ensure_app_dir

APP_NAME = "AirBridge"
AIRPLAY_PORT = 7000


def install_client_name(name: str = APP_NAME) -> None:
    """Add the ``X-Apple-Client-Name`` header pyatv 0.18.0 omits.

    tvOS 27 bails out of showing the PIN ("clientName is nil") unless this header
    is present on the pair requests.  pyatv's pair-setup procedure reads the
    module-level header dict, so we extend it in place.
    """
    if _hapmod._AIRPLAY_HEADERS.get("X-Apple-Client-Name") != name:
        _hapmod._AIRPLAY_HEADERS = {
            **_hapmod._AIRPLAY_HEADERS,
            "X-Apple-Client-Name": name,
        }


# ---------------------------------------------------------------------------
# Credential persistence
# ---------------------------------------------------------------------------
def load_credentials(address: str) -> Optional[str]:
    """Return stored credentials string for a receiver address, if any."""
    if not CRED_FILE.exists():
        return None
    try:
        data = json.loads(CRED_FILE.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None
    entry = data.get(address)
    return entry.get("credentials") if entry else None


def _read_store() -> dict:
    if not CRED_FILE.exists():
        return {}
    try:
        data = json.loads(CRED_FILE.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_store(data: dict) -> None:
    ensure_app_dir()
    CRED_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")


def save_credentials(address: str, credentials: str, name: str = "",
                     password: Optional[str] = None) -> None:
    """Persist credentials (and optionally the AirPlay password) for a receiver."""
    data = _read_store()
    entry = dict(data.get(address) or {})
    entry["credentials"] = credentials
    if name:
        entry["name"] = name
    if password is not None:
        entry["password"] = secretstore.protect(password)
    data[address] = entry
    _write_store(data)


def store_password(address: str, password: Optional[str]) -> None:
    """Remember (or with ``None`` forget) the AirPlay password for a receiver.

    The password is needed on every session for HTTP digest when the Apple TV has
    "Require Password" enabled.  It is encrypted with Windows DPAPI.
    """
    data = _read_store()
    entry = dict(data.get(address) or {})
    if password is None:
        entry.pop("password", None)
    else:
        entry["password"] = secretstore.protect(password)
    data[address] = entry
    _write_store(data)


def load_password(address: str) -> Optional[str]:
    """Return the stored AirPlay password for a receiver, if any."""
    token = (_read_store().get(address) or {}).get("password")
    if not token:
        return None
    try:
        return secretstore.unprotect(token)
    except (OSError, ValueError):
        return None


def known_receivers() -> dict:
    """address -> {"name": ..., "paired": bool, "has_password": bool} for stored receivers."""
    out = {}
    for address, entry in _read_store().items():
        if isinstance(entry, dict):
            out[address] = {"name": entry.get("name", ""),
                            "paired": bool(entry.get("credentials")),
                            "has_password": bool(entry.get("password"))}
    return out


def forget_credentials(address: str) -> None:
    """Remove stored credentials for a receiver address."""
    if not CRED_FILE.exists():
        return
    try:
        data = json.loads(CRED_FILE.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return
    if address in data:
        del data[address]
        CRED_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# Pairing (one-time, interactive) and verification (every connection)
# ---------------------------------------------------------------------------
class AirPlayPairing:
    """Drive a one-time HomeKit PIN pairing with an AirPlay 2 receiver."""

    def __init__(self, address: str, name: str = APP_NAME, port: int = AIRPLAY_PORT):
        self.address = address
        self.name = name
        self.port = port
        self._http: Optional[HttpConnection] = None
        self._procedure = None

    async def begin(self) -> None:
        """Open a connection and ask the receiver to show its PIN."""
        install_client_name(self.name)
        self._http = await http_connect(self.address, self.port)
        self._procedure = pair_setup(AuthenticationType.HAP, self._http)
        await self._procedure.start_pairing()

    async def finish(self, secret: str, *, is_password: bool = False) -> str:
        """Complete pairing; return a credentials string.

        ``secret`` is either the 4-digit PIN shown on the TV or, when the TV has
        "Require Password" enabled, the AirPlay password (which then *is* the
        pairing secret - no PIN is shown).  It must be passed as text exactly as
        displayed: a PIN such as "0456" loses its leading zero as a number and
        the TV then rejects the proof with HTTP 470.
        """
        if self._procedure is None:
            raise RuntimeError("begin() must be called before finish()")
        secret = str(secret).strip()
        credentials = await self._procedure.finish_pairing("", secret, self.name)
        text = str(credentials)
        save_credentials(self.address, text, self.name,
                         password=secret if is_password else None)
        return text

    async def close(self) -> None:
        if self._http is not None:
            self._http.close()
            self._http = None


async def open_verified_connection(
    address: str,
    credentials: str,
    port: int = AIRPLAY_PORT,
) -> Tuple[HttpConnection, PairVerifyProcedure]:
    """Open an encrypted control connection using stored credentials.

    Returns the live (now encrypted) HttpConnection and the verifier, whose
    ``encryption_keys(salt, out_info, in_info)`` is used to key the event and
    data/video channels.
    """
    conn = await http_connect(address, port)
    try:
        verifier = await verify_connection(parse_credentials(credentials), conn)
    except BaseException:
        conn.close()                    # also on cancellation: never leave it half-open
        raise
    return conn, verifier
