"""AirPlay 2 screen-mirroring session: control plane (sender side).

Sequence, verified live against an Apple TV 4K (tvOS 27):

    pair-verify with stored HomeKit credentials     -> encrypted control channel
    GET    /info                                    -> features (does it run its own clock?)
    SETUP  {isScreenMirroringSession, timing...}    -> eventPort, the receiver's clock
           (answered with HTTP digest when the TV has "Require Password" on)
    connect the event channel
    SETUP  {streams: [{type: 110, streamConnectionID, latencyMs}]}   -> dataPort
    (with sound: another SETUP before that one, type 96 - see audio.py)
    connect the data port; RECORD, unless the receiver said "skipRecord"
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

from airbridge.sender import audio
from airbridge.sender.pairing import open_verified_connection
from airbridge.sender.timing import (DEFAULT_LEAD_MS, ReceiverClock, SenderClock, Timeline,
                                     TimingResponder)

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


class ReceiverClockUnavailable(SessionError):
    """The receiver advertises its own clock but did not hand it out; use ours instead."""


@dataclass
class SenderIdentity:
    """How this PC introduces itself to the receiver."""

    device_id: str = "02:00:00:00:00:01"
    name: str = "AirBridge"
    model: str = "Windows"
    os_build: str = "13F69"
    source_version: str = "980.71.1"      # the AirPlay protocol generation we speak


def supports_receiver_clock(info: Dict[str, Any]) -> bool:
    """True if this receiver lets senders stamp video on its own ("PTP") clock.

    ``info`` is its GET /info dictionary: feature bit 41, from AirPlay 354.54.6 on (377.40.x
    advertises it without a working implementation).
    """
    try:
        features = int(info.get("features") or 0)
    except (TypeError, ValueError):
        return False
    version = tuple(int(part) for part in re.findall(r"\d+", str(info.get("sourceVersion") or ""))[:3])
    return bool(features >> 41 & 1) and version >= (354, 54, 6) and version[:2] != (377, 40)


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
                 lead_ms: float = DEFAULT_LEAD_MS, own_clock: bool = False,
                 sound: bool = False, log: Optional[Callable[[str], None]] = None,
                 on_event: Optional[Callable[[Dict[str, Any]], None]] = None) -> None:
        """``lead_ms``: how far ahead frames are due on the TV (that is the visible delay).
        ``own_clock``: use this PC's clock even if the receiver offers its own.
        ``sound``: ask for a sound stream too.  ``sound_asked`` tells whether it came to that,
        ``sound`` is the stream if the receiver agreed."""
        self._want_sound = sound
        self.sound_asked = False
        self.sound: Optional[audio.SoundStream] = None
        self.lead_ms = float(lead_ms)
        self.own_clock = own_clock
        self.timeline = Timeline(self.lead_ms)
        self.receiver_info: Dict[str, Any] = {}
        self.skip_record = False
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
        self.stage = "idle"            # connect -> setup -> stream -> ready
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

        self._enter("setup")
        self.receiver_info = await self.get_info()
        receiver_clock = not self.own_clock and supports_receiver_clock(self.receiver_info)
        ident = self.identity
        body: Dict[str, Any] = {
            "deviceID": ident.device_id,
            "macAddress": ident.device_id,
            "sessionUUID": str(uuid.uuid4()).upper(),
            "sourceVersion": ident.source_version,
            "model": ident.model,
            "name": ident.name,
            "osBuildVersion": ident.os_build,
            "isScreenMirroringSession": True,
            "updateSessionRequest": False,
        }
        if receiver_clock:
            peer = {"ID": str(uuid.uuid4()).upper(), "DeviceType": 0,
                    "SupportsClockPortMatchingOverride": True, "Addresses": [self.conn.local_ip]}
            body.update(timingProtocol="PTP", timingPeerInfo=peer, timingPeerList=[peer])
        else:
            self.timing = TimingResponder(self.clock, self.conn.local_ip)
            self.timing.start()
            body.update(timingProtocol="NTP", timingPort=self.timing.port)
        resp = await self.request("SETUP", body=body)
        received_ns = self.clock.now_ns()
        if resp.code != 200:
            raise SessionError(f"session setup was refused ({resp.code} {resp.message})")
        self.setup_info = _plist(resp)
        self.skip_record = bool(self.setup_info.get("skipRecord"))
        self.event_port = int(self.setup_info.get("eventPort") or 0)
        if receiver_clock:
            self._adopt_receiver_clock(resp, received_ns)

        if self.event_port:
            # Read/write infos are swapped: this channel is "owned" by the receiver.
            transport, protocol = await setup_channel(
                _EventChannel, self.verifier, self.conn.remote_ip, self.event_port,
                EVENTS_SALT, EVENTS_READ_INFO, EVENTS_WRITE_INFO)
            protocol.sink = self._handle_event  # type: ignore[attr-defined]
            self._event_transport = transport

        # A receiver using OUR clock answers this request only after it has synchronised with
        # it (its timing requests to ``timingPort`` must reach us - see timing.py).  If they
        # are dropped, e.g. by a firewall, it waits ~30 s and accepts nothing else meanwhile.
        self._enter("stream")
        if self._want_sound:
            await self._ask_for_sound()
        resp = await self.request("SETUP", body={"streams": [{
            "type": STREAM_TYPE_SCREEN,
            "streamConnectionID": self.stream_connection_id,
            "latencyMs": int(round(self.lead_ms)),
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
        whose = "the receiver's clock" if self.timeline.receiver_clock else "this PC's clock"
        self._log(f"mirror session negotiated (data port {self.data_port}, {whose}, "
                  f"{self.lead_ms:.0f} ms ahead)")

    async def start(self) -> None:
        """Tell the receiver to play; call once the video connection is open."""
        if self.skip_record:              # it already started the session at SETUP
            return
        resp = await self.request("RECORD")
        if resp.code != 200:
            raise SessionError(f"RECORD was refused ({resp.code} {resp.message})")

    async def _ask_for_sound(self) -> None:
        """A receiver that says no gets the picture alone."""
        if not audio.takes_sound(self.receiver_info):
            self._log("no sound: the receiver does not list the format")
            return
        try:
            sound = audio.SoundStream(self.conn.local_ip, self.conn.remote_ip, self.clock)
        except OSError as exc:
            self._log(f"no sound: {type(exc).__name__}: {exc}")
            return
        try:
            self.sound_asked = True
            resp = await self.request("SETUP", body={"streams": [audio.describe(
                self.receiver_info, sound.key, sound.control_port, self.lead_ms)]})
            data_port, control_port = audio.ports(_plist(resp)) if resp.code == 200 else (0, 0)
            if not data_port or not control_port:
                self._log(f"no sound: the receiver answered {resp.code} {resp.message}, "
                          f"ports {data_port} and {control_port}")
                return
            sound.start(data_port, control_port, self.timeline)
            self.sound, sound = sound, None
            self._log(f"sound negotiated (ports {data_port} and {control_port})")
        finally:
            if sound is not None:
                sound.close()

    # ------------------------------------------------------------------ receiver clock
    def _adopt_receiver_clock(self, resp: HttpResponse, received_ns: int) -> None:
        peer = self.setup_info.get("timingPeerInfo")
        clock_id = peer.get("ClockID") if isinstance(peer, dict) else None
        if not clock_id:
            raise ReceiverClockUnavailable("the receiver did not identify its clock")
        clock = ReceiverClock(clock_id)
        if not clock.observe(resp.headers, received_ns):
            raise ReceiverClockUnavailable("the receiver did not say what time it is")
        self.timeline = Timeline(self.lead_ms, clock)

    def _handle_event(self, event: Dict[str, Any]) -> None:
        body = event.get("body")
        if isinstance(body, dict) and body.get("type") == "updateTimingPeerInfo":
            # the receiver moved to another clock identity; the time itself carries on
            peer, clock = body.get("value"), self.timeline.receiver_clock
            if clock is not None and isinstance(peer, dict) and peer.get("ClockID"):
                clock.clock_id = int(peer["ClockID"]) & 0xFFFFFFFFFFFFFFFF
        if self._on_event is not None:
            self._on_event(event)

    def stream_keys(self) -> Tuple[bytes, bytes]:
        """(output_key, input_key) for the screen stream, derived from pair-verify."""
        if self.verifier is None:
            raise SessionError("not connected")
        return self.verifier.encryption_keys(
            DATASTREAM_SALT + str(self.stream_connection_id),
            DATASTREAM_OUTPUT_INFO, DATASTREAM_INPUT_INFO)

    # ------------------------------------------------------------------ runtime
    async def feedback(self) -> Tuple[int, Dict[str, Any]]:
        """Keep-alive (it also tells us the receiver's time); returns (status, decoded body)."""
        resp = await self.request("POST", uri="/feedback")
        clock = self.timeline.receiver_clock
        if clock is not None:
            clock.observe(resp.headers, self.clock.now_ns())
        return resp.code, _plist(resp)

    async def get_info(self) -> Dict[str, Any]:
        resp = await self.request("GET", uri="/info")
        return _plist(resp) if resp.code == 200 else {}

    # ------------------------------------------------------------------ teardown
    async def _teardown(self) -> None:
        kinds = [STREAM_TYPE_SCREEN] + ([audio.STREAM_TYPE_SOUND] if self.sound is not None else [])
        await self.rtsp.exchange("TEARDOWN", allow_error=True,
                                 body={"streams": [{"type": kind} for kind in kinds]})
        await self.rtsp.exchange("TEARDOWN", allow_error=True)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.sound is not None:
            self.sound.close()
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
