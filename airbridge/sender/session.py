"""AirPlay 2 screen-mirroring session: control plane (sender side).

Sequence, verified live against an Apple TV 4K (tvOS 27):

    pair-verify with stored HomeKit credentials     -> encrypted control channel
    SETUP  {isScreenMirroringSession, timingPort}   -> eventPort
           (answered with HTTP digest when the TV has "Require Password" on)
    connect the event channel
    RECORD
    SETUP  {streams: [{type: 110, streamConnectionID}]}   -> dataPort
    ... video over the data port (see mirror.py); POST /feedback every 2 s ...
    TEARDOWN

Everything here is ordinary HomeKit-authenticated AirPlay 2 (the same building
blocks pyatv uses for audio); no FairPlay is involved.
"""
from __future__ import annotations

import asyncio
import logging
import plistlib
import re
import secrets
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple

from airbridge.sender import _pyatv_compat  # noqa: F401  (srptools shim)
from pyatv.auth.hap_channel import setup_channel
from pyatv.auth.hap_pairing import PairVerifyProcedure
from pyatv.protocols.airplay.channels import BaseEventChannel, EventChannel
from pyatv.support.http import HttpConnection, HttpResponse
from pyatv.support.rtsp import DigestInfo, RtspSession

from airbridge.sender.pairing import open_verified_connection
from airbridge.sender.timing import SenderClock, TimingResponder

# pyatv warns (with the raw body) about replies that arrive after we stopped waiting for them
logging.getLogger("pyatv.support.http").setLevel(logging.ERROR)

EVENTS_SALT = "Events-Salt"
EVENTS_WRITE_INFO = "Events-Write-Encryption-Key"
EVENTS_READ_INFO = "Events-Read-Encryption-Key"
DATASTREAM_SALT = "DataStream-Salt"          # + decimal streamConnectionID
DATASTREAM_OUTPUT_INFO = "DataStream-Output-Encryption-Key"
DATASTREAM_INPUT_INFO = "DataStream-Input-Encryption-Key"

STREAM_TYPE_SCREEN = 110


class SessionError(Exception):
    """Raised with a user-presentable message when a session cannot be set up."""


class PasswordRequired(SessionError):
    """The receiver demands the AirPlay password and none (or a wrong one) was given."""


@dataclass
class SenderIdentity:
    """How this PC introduces itself to the receiver."""

    device_id: str = "A1:B2:C3:D4:E5:F6"
    name: str = "AirBridge"
    model: str = "MacBookPro18,3"
    os_name: str = "Mac OS X"
    os_version: str = "14.5"
    os_build: str = "23F79"
    source_version: str = "775.3.1"


def _plist(resp: HttpResponse) -> Dict[str, Any]:
    body = resp.body
    if isinstance(body, str):
        body = body.encode("utf-8", "ignore")
    if not body:
        return {}
    try:
        value = plistlib.loads(body)
    except Exception:  # noqa: BLE001
        return {}
    return value if isinstance(value, dict) else {}


class _EventChannel(EventChannel):
    """Event channel that also reports what the receiver sends to a callback."""

    sink: Optional[Callable[[Dict[str, Any]], None]] = None

    def parse_request(self, data):  # type: ignore[override]
        request, raw, rest = BaseEventChannel.parse_request(data)
        if request is not None and self.sink is not None:
            try:
                body: Any = request.body
                if isinstance(body, (bytes, bytearray)) and bytes(body[:6]) == b"bplist":
                    body = plistlib.loads(bytes(body))
                self.sink({"method": request.method, "path": request.path,
                           "headers": dict(request.headers), "body": body})
            except Exception:  # noqa: BLE001  (diagnostics must never break the channel)
                pass
        return request, raw, rest


class MirrorControl:
    """Owns the RTSP control connection, timing responder and event channel."""

    def __init__(self, host: str, credentials: str, password: Optional[str] = None, *,
                 identity: Optional[SenderIdentity] = None, port: int = 7000,
                 log: Optional[Callable[[str], None]] = None,
                 on_event: Optional[Callable[[Dict[str, Any]], None]] = None) -> None:
        self.host = host
        self.port = port
        self.credentials = credentials
        self.password = password
        self.identity = identity or SenderIdentity()
        self._log = log or (lambda msg: None)
        self._on_event = on_event
        self.stream_connection_id = secrets.randbits(62) | 1
        self.conn: Optional[HttpConnection] = None
        self.verifier: Optional[PairVerifyProcedure] = None
        self.rtsp: Optional[RtspSession] = None
        self.clock = SenderClock()
        self.timing: Optional[TimingResponder] = None
        self.event_port = 0
        self.data_port = 0
        self.setup_info: Dict[str, Any] = {}
        self.stage = "idle"            # connect -> setup -> record -> stream -> ready
        self.stage_since = time.monotonic()
        self._event_transport = None
        self._closed = False

    def _enter(self, stage: str) -> None:
        self.stage, self.stage_since = stage, time.monotonic()

    # ------------------------------------------------------------------ requests
    def _apply_digest(self, resp: HttpResponse) -> bool:
        if self.password is None or self.rtsp is None:
            return False
        challenge = next((v for k, v in resp.headers.items() if k.lower() == "www-authenticate"), None)
        if not challenge:
            return False
        realm = re.search(r'realm="([^"]*)"', challenge)
        nonce = re.search(r'nonce="([^"]*)"', challenge)
        self.rtsp.digest_info = DigestInfo(
            "AirPlay", realm.group(1) if realm else "airplay", self.password,
            nonce.group(1) if nonce else "",
        )
        return True

    async def request(self, method: str, **kwargs) -> HttpResponse:
        """RTSP exchange that transparently answers a digest challenge."""
        if self.rtsp is None:
            raise SessionError("not connected")
        resp = await self.rtsp.exchange(method, allow_error=True, **kwargs)
        if resp.code == 401:
            if not self._apply_digest(resp):
                raise PasswordRequired("this Apple TV requires its AirPlay password")
            resp = await self.rtsp.exchange(method, allow_error=True, **kwargs)
            if resp.code == 401:
                raise PasswordRequired("the AirPlay password was not accepted")
        return resp

    # ------------------------------------------------------------------ setup
    async def open(self) -> None:
        """Connect, authenticate and negotiate the screen stream.  Sets ``data_port``."""
        try:
            await self._open()
        except BaseException:
            await self.close()
            raise

    async def _open(self) -> None:
        self._enter("connect")
        while True:
            try:
                self.conn, self.verifier = await open_verified_connection(
                    self.host, self.credentials, self.port)
                break
            except TimeoutError:
                # Unreachable, or it took the connection without answering - which is what a
                # receiver does while it winds down an earlier session.  Keep knocking; the
                # caller decides how long to wait (it cancels us).
                self._log("the receiver is not answering yet; trying again")
                await asyncio.sleep(0.5)
            except Exception as exc:  # noqa: BLE001
                raise SessionError(f"could not connect to {self.host} ({exc})") from exc
        self.rtsp = RtspSession(self.conn)
        self.timing = TimingResponder(self.clock, self.conn.local_ip)
        self.timing.start()

        self._enter("setup")
        ident = self.identity
        resp = await self.request("SETUP", body={
            "deviceID": ident.device_id,
            "macAddress": ident.device_id,
            "sessionUUID": str(uuid.uuid4()).upper(),
            "sourceVersion": ident.source_version,
            "model": ident.model,
            "name": ident.name,
            "osName": ident.os_name,
            "osVersion": ident.os_version,
            "osBuildVersion": ident.os_build,
            "isScreenMirroringSession": True,
            "timingPort": self.timing.port,
            "timingProtocol": "NTP",
        })
        if resp.code != 200:
            raise SessionError(f"session setup was refused ({resp.code} {resp.message})")
        self.setup_info = _plist(resp)
        self.event_port = int(self.setup_info.get("eventPort") or 0)

        if self.event_port:
            # Read/write infos are swapped: this channel is "owned" by the receiver.
            transport, protocol = await setup_channel(
                _EventChannel, self.verifier, self.conn.remote_ip, self.event_port,
                EVENTS_SALT, EVENTS_READ_INFO, EVENTS_WRITE_INFO)
            protocol.sink = self._on_event  # type: ignore[attr-defined]
            self._event_transport = transport

        self._enter("record")
        resp = await self.request("RECORD")
        if resp.code != 200:
            raise SessionError(f"RECORD was refused ({resp.code} {resp.message})")

        # The receiver answers this request only after it has synchronised with our clock
        # (its timing requests to ``timingPort`` must reach us - see timing.py).  If they are
        # dropped, e.g. by a firewall, it waits ~30 s and accepts nothing else meanwhile.
        self._enter("stream")
        resp = await self.request("SETUP", body={"streams": [{
            "type": STREAM_TYPE_SCREEN,
            "streamConnectionID": self.stream_connection_id,
            "timestampInfo": [{"name": n} for n in ("SubSu", "BePxT", "AfPxT", "BefEn", "EmEnc")],
        }]})
        if resp.code != 200:
            raise SessionError(f"screen stream setup was refused ({resp.code} {resp.message})")
        for stream in _plist(resp).get("streams", []) or []:
            if isinstance(stream, dict) and stream.get("type") == STREAM_TYPE_SCREEN:
                self.data_port = int(stream.get("dataPort") or 0)
        if not self.data_port:
            raise SessionError("the receiver did not open a screen-mirroring data port")
        self._enter("ready")
        self._log(f"mirror session negotiated (data port {self.data_port})")

    def stream_keys(self) -> Tuple[bytes, bytes]:
        """(output_key, input_key) for the screen stream, derived from pair-verify."""
        if self.verifier is None:
            raise SessionError("not connected")
        return self.verifier.encryption_keys(
            DATASTREAM_SALT + str(self.stream_connection_id),
            DATASTREAM_OUTPUT_INFO, DATASTREAM_INPUT_INFO)

    # ------------------------------------------------------------------ runtime
    async def feedback(self) -> Tuple[int, Dict[str, Any]]:
        """Keep-alive; returns (status code, decoded body)."""
        resp = await self.request("POST", uri="/feedback")
        return resp.code, _plist(resp)

    async def get_info(self) -> Dict[str, Any]:
        resp = await self.request("GET", uri="/info")
        return _plist(resp) if resp.code == 200 else {}

    # ------------------------------------------------------------------ teardown
    async def _teardown(self) -> None:
        await self.rtsp.exchange("TEARDOWN", allow_error=True,
                                 body={"streams": [{"type": STREAM_TYPE_SCREEN}]})
        await self.rtsp.exchange("TEARDOWN", allow_error=True)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.rtsp is not None and self.conn is not None:
            try:
                # bounded: a receiver that stopped answering must not hold up shutdown
                await asyncio.wait_for(self._teardown(), timeout=1.0)
            except Exception:  # noqa: BLE001  (best effort on the way out)
                pass
        if self._event_transport is not None:
            try:
                self._event_transport.close()
            except Exception:  # noqa: BLE001
                pass
            self._event_transport = None
        if self.timing is not None:
            self.timing.stop()
            self.timing = None
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:  # noqa: BLE001
                pass
            self.conn = None
