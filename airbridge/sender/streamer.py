"""Capture -> GPU encode -> AirPlay mirror: the complete sender behind start()/stop().

Threads:
    sender thread   asyncio loop: control channel, /feedback keep-alive, supervision
    pump thread     blocking: read encoded frames from the capture helper, seal, send
    timing thread   answers the receiver's clock requests (see timing.py)
    sound thread    only when asked for: what this PC plays, for the TV (experimental, see audio.py)

Latency design: nothing is queued in Python.  The pump forwards each frame the
moment the encoder emits it; if the network cannot keep up, back-pressure travels
through the (small) socket buffer and the helper's 4-frame queue straight to the
capture source, which then simply grabs a newer desktop image - so delay stays
bounded instead of growing - and the bitrate is lowered until the link is calm.
(When several devices show the same picture, ``open_capture`` hands out a share of one
helper and a slow receiver skips to the next key frame instead: see airbridge/pool.py.)
"""
from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Protocol

from airbridge.capture import (
    REC_AUDIO,
    REC_LOG,
    REC_VCODEC,
    REC_VIDEO,
    CaptureProcess,
    VideoConfig,
    parse_video_config,
    screen_pipeline,
    test_pipeline,
    vbv_kbit,
)
from airbridge.sender.audio import SoundStream
from airbridge.sender.mirror import MirrorStream, MirrorStreamError, strip_parameter_sets
from airbridge.sender.pairing import load_credentials, load_password
from airbridge.sender.session import (MirrorControl, PasswordRequired, ReceiverClockUnavailable,
                                      SenderIdentity, SessionError)
from airbridge.sender.timing import DEFAULT_LEAD_MS, SenderClock, Timeline
from airbridge.winperf import disable_power_throttling, raise_thread_priority


# Session negotiation normally takes ~0.1 s.  These bound the unusual cases:
CONNECT_TIMEOUT = 40.0    # reaching the receiver; one that is finishing a stalled session
                          # accepts nothing new for up to ~30 s
SLOW_CONNECT = 3.0        # after this long, tell the UI we are waiting on the receiver
CLOCK_TIMEOUT = 4.0       # (receivers using our clock) no request heard -> something drops them
SOUND_TRIAL = 10.0        # a session with sound that ends sooner is tried again without
STREAM_TIMEOUT = 12.0     # the receiver heard our clock but still did not open the stream

FIREWALL_MESSAGE = ("Windows Firewall is blocking AirBridge: the TV's clock requests "
                    "cannot reach this PC")


NO_ENCODER_MESSAGE = "no graphics card that can encode video was found on this PC"
CLOSED_MESSAGE = "the Apple TV closed the connection"          # by a person there, usually: do not insist
SILENT_MESSAGE = "the Apple TV stopped responding"


def _quietly(call: Callable[[], None]) -> None:
    try:
        call()
    except Exception:  # noqa: BLE001  - it is on its way out anyway
        pass


class CaptureLike(Protocol):
    """What a sender needs from a CaptureProcess, or from a share of one (pool.Subscription)."""
    def start(self) -> None: ...
    def read_record(self) -> Any: ...
    def request_keyframe(self) -> None: ...
    def set_bitrate(self, kbps: int, vbv: Optional[int] = None) -> None: ...
    def stop(self) -> None: ...


@dataclass
class StreamSettings:
    width: int = 1920
    height: int = 1080
    fps: int = 60
    bitrate_kbps: int = 20000
    hevc: bool = False
    keyframe_interval_s: float = 4.0      # 0 = key frames only on demand
    quality: str = "speed"                # encoder preset: speed | balanced | quality
    show_cursor: bool = True
    adaptive_bitrate: bool = True
    min_bitrate_kbps: int = 3000
    lead_ms: float = DEFAULT_LEAD_MS      # delay on the TV: frames are due this long after capture
    own_clock: bool = False               # diagnostics: never use the receiver's clock
    sound: bool = False                   # experimental: the PC's sound as well


@dataclass
class Source:
    kind: str = "screen"                  # "screen" or "test"
    monitor_index: int = 0
    monitor_handle: Optional[int] = None


@dataclass
class StreamStats:
    fps: float = 0.0
    bitrate_kbps: float = 0.0
    latency_ms: float = 0.0               # capture -> handed to the network (this PC)
    frames_total: int = 0
    encoder_bitrate_kbps: int = 0
    width: int = 0
    height: int = 0
    seconds: float = 0.0
    sound: str = ""                       # "on", "refused" by the receiver, "" = not asked for


class MirrorSender:
    """Mirror a monitor (or a test pattern) to an AirPlay receiver."""

    def __init__(self, host: str, settings: Optional[StreamSettings] = None,
                 source: Optional[Source] = None, *,
                 open_capture: Optional[Callable[[], CaptureLike]] = None,
                 open_audio: Optional[Callable[[], Any]] = None,
                 identity: Optional[SenderIdentity] = None,
                 on_state: Optional[Callable[[str, Optional[str]], None]] = None,
                 on_stats: Optional[Callable[[StreamStats], None]] = None,
                 log: Optional[Callable[[str], None]] = None) -> None:
        self.host = host
        self.settings = settings or StreamSettings()
        self.source = source or Source()
        self.identity = identity or SenderIdentity()
        self._open_capture = open_capture or (lambda: CaptureProcess(self._pipeline()))
        self._open_audio = open_audio
        self._audio: Optional[Any] = None
        self._sound = ""
        self._on_state = on_state
        self._on_stats = on_stats
        self._log = log or (lambda msg: None)
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self.state = "idle"
        self.error: Optional[str] = None
        self._capture: Optional[CaptureLike] = None
        self._video: Optional[VideoConfig] = None
        self._pump_error: Optional[str] = None
        self._helper_log = ""
        self._lock = threading.Lock()
        self._win_frames = 0
        self._win_bytes = 0
        self._win_latency_ns = 0
        self._frames_total = 0
        self._encoder_kbps = self.settings.bitrate_kbps
        self._started_at = 0.0
        self.events: list = []

    # ------------------------------------------------------------------ public
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self.error = None
        self._pump_error = None
        self._thread = threading.Thread(target=self._run, name="airbridge-sender", daemon=True)
        self._thread.start()

    def stop(self, wait: float = 6.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(wait)

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def request_keyframe(self) -> None:
        capture = self._capture
        if capture is not None:
            capture.request_keyframe()

    def set_bitrate(self, kbps: int) -> None:
        """Another bitrate for a running picture, without a new session."""
        self.settings.bitrate_kbps = int(kbps)           # the pump notices with the next frame

    # ------------------------------------------------------------------ internals
    def _set_state(self, state: str, error: Optional[str] = None) -> None:
        self.state = state
        if error:
            self.error = error
        self._notify(state, error)

    def _notify(self, state: str, error: Optional[str] = None) -> None:
        """Report to the owner.  Besides the states, "waiting" = still connecting, receiver slow."""
        if self._on_state:
            try:
                self._on_state(state, error)
            except Exception:  # noqa: BLE001
                pass

    def _run(self) -> None:
        disable_power_throttling()
        try:
            asyncio.run(self._main())
            self._set_state("stopped")
        except (SessionError, MirrorStreamError) as exc:
            self._log(f"session ended: {exc}")
            self._set_state("error", str(exc))
        except Exception as exc:  # noqa: BLE001
            self._log(f"unexpected failure: {type(exc).__name__}: {exc}")
            self._set_state("error", f"{type(exc).__name__}: {exc}")

    def _pipeline(self) -> str:
        s = self.settings
        gop = int(round(s.fps * s.keyframe_interval_s)) if s.keyframe_interval_s > 0 else -1
        if self.source.kind == "test":
            return test_pipeline(s.width, s.height, s.fps, s.bitrate_kbps, s.hevc,
                                 gop if gop > 0 else s.fps * 4)
        return screen_pipeline(self.source.monitor_index, s.width, s.height, s.fps,
                               s.bitrate_kbps, s.hevc, gop, s.show_cursor,
                               self.source.monitor_handle, s.quality)

    def _handle_event(self, event: Dict[str, Any]) -> None:
        if len(self.events) < 200:
            self.events.append(event)
        text = repr(event.get("body"))[:300]
        self._log(f"event from receiver: {event.get('method')} {event.get('path')} {text}")
        if "keyframe" in text.lower() or "idr" in text.lower():
            self.request_keyframe()

    async def _main(self) -> None:
        credentials = load_credentials(self.host)
        if not credentials:
            raise SessionError("this Apple TV is not paired yet")
        self._set_state("connecting")
        if self.settings.sound and self._open_audio is not None:
            if await self._session(credentials, True):
                return
            self._sound = "refused"
            self._log("trying again without sound")
        await self._session(credentials, False)

    async def _session(self, credentials: str, sound: bool) -> bool:
        """One session until stop().  False: it did not work with sound, and may do so without."""
        capture: Optional[CaptureLike] = None
        stream: Optional[MirrorStream] = None
        listener: Optional[threading.Thread] = None
        pump: Optional[threading.Thread] = None
        control = self._new_control(credentials, self.settings.own_clock, sound)
        self._pump_error = None
        streaming_since = 0.0
        try:
            try:
                opened = await self._open_session(control)
            except ReceiverClockUnavailable as exc:
                self._log(f"{exc}; using this PC's clock instead")
                control = self._new_control(credentials, True, sound)
                opened = await self._open_session(control)
            if not opened:
                return True                                 # stop() while still connecting
            out_key, _ = control.stream_keys()
            stream = MirrorStream(self.host, control.data_port, out_key,
                                  local_addr=control.conn.local_ip)
            await control.start()
            capture = self._open_capture()
            try:
                await asyncio.to_thread(capture.start)      # may have to try the encoders first
            except Exception as exc:  # noqa: BLE001
                if type(exc).__name__ == "NoEncoder":
                    raise SessionError(NO_ENCODER_MESSAGE) from exc
                raise SessionError(f"screen capture could not start ({exc})") from exc
            self._capture = capture
            self._started_at = time.monotonic()
            pump = threading.Thread(target=self._pump,
                                    args=(capture, stream, control.clock, control.timeline),
                                    name="airbridge-pump", daemon=True)
            pump.start()
            if control.sound is not None:
                listener = threading.Thread(target=self._listen, args=(control.sound, control.clock),
                                            name="airbridge-sound", daemon=True)
                listener.start()
            if sound:
                self._sound = "on" if control.sound is not None else "refused"
            streaming_since = time.monotonic()
            self._set_state("streaming")
            await self._supervise(control, pump)
            return True
        except Exception as exc:  # noqa: BLE001
            # Sound may be the reason, whatever the message says; the picture must not suffer from it.
            early = not streaming_since or time.monotonic() - streaming_since < SOUND_TRIAL
            if not control.sound_asked or not early or self._stop.is_set() \
                    or isinstance(exc, PasswordRequired):
                raise
            self._log(f"a session with sound did not work: {type(exc).__name__}: {exc}")
            return False
        finally:
            self._capture = None
            if control.sound is not None:
                control.sound.close()                       # also the sign for the listener to end
            audio = self._audio
            if audio is not None:
                await asyncio.to_thread(_quietly, audio.stop)
            if capture is not None:
                capture.stop()
            if stream is not None:
                stream.close()
            await control.close()
            if pump is not None:                            # its last words must not end the session after this one
                await asyncio.to_thread(pump.join, 2.0)

    def _new_control(self, credentials: str, own_clock: bool, sound: bool = False) -> MirrorControl:
        return MirrorControl(self.host, credentials, load_password(self.host),
                             identity=self.identity, lead_ms=self.settings.lead_ms,
                             own_clock=own_clock, sound=sound, log=self._log, on_event=self._handle_event)

    async def _open_session(self, control: MirrorControl) -> bool:
        """Negotiate the session, staying responsive to stop().  False if stop() was called."""
        task = asyncio.ensure_future(control.open())
        started = time.monotonic()
        told_waiting = False
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=0.1)
                if done:
                    task.result()                           # re-raises what open() raised
                    return True
                if self._stop.is_set():
                    return False
                now = time.monotonic()
                if control.stage == "stream":
                    # This step is answered only once the receiver has read our clock.  If not
                    # one of its requests arrived, something on this PC is dropping them.
                    waited = now - control.stage_since
                    timing = control.timing
                    if waited > CLOCK_TIMEOUT and timing is not None and timing.requests == 0:
                        raise SessionError(FIREWALL_MESSAGE)
                    if waited > STREAM_TIMEOUT:
                        raise SessionError("the Apple TV did not open the video stream")
                elif now - started > CONNECT_TIMEOUT:
                    raise SessionError("the Apple TV did not respond (is it on, and on this network?)")
                elif not told_waiting and now - started > SLOW_CONNECT:
                    told_waiting = True
                    self._notify("waiting")
        finally:
            if not task.done():
                task.cancel()
                try:
                    await task                              # lets open() close the connection
                except BaseException:  # noqa: BLE001  (the cancellation itself)
                    pass

    async def _supervise(self, control: MirrorControl, pump: threading.Thread) -> None:
        last_stats = time.monotonic()
        last_feedback = 0.0                                 # i.e. send the first one right away
        failures = 0
        while not self._stop.is_set():
            await asyncio.sleep(0.1)
            if self._stop.is_set():
                break
            if self._pump_error:
                raise SessionError(self._pump_error)
            if not pump.is_alive():
                raise SessionError(self._pump_error or "the capture pipeline stopped")
            now = time.monotonic()
            if now - last_feedback >= 2.0:
                last_feedback = now
                try:
                    code, _ = await control.feedback()
                    failures = 0 if code == 200 else failures + 1
                except SessionError:
                    raise
                except Exception:  # noqa: BLE001
                    failures += 1
                if failures >= 3:
                    raise SessionError(SILENT_MESSAGE)
            if now - last_stats >= 1.0:
                self._emit_stats(now - last_stats)
                last_stats = now

    def _emit_stats(self, elapsed: float) -> None:
        with self._lock:
            frames, size, latency = self._win_frames, self._win_bytes, self._win_latency_ns
            self._win_frames = self._win_bytes = self._win_latency_ns = 0
            total = self._frames_total
        video = self._video
        stats = StreamStats(
            fps=frames / elapsed if elapsed > 0 else 0.0,
            bitrate_kbps=size * 8 / 1000 / elapsed if elapsed > 0 else 0.0,
            latency_ms=(latency / frames / 1e6) if frames else 0.0,
            frames_total=total,
            encoder_bitrate_kbps=self._encoder_kbps,
            width=video.width if video else 0,
            height=video.height if video else 0,
            seconds=time.monotonic() - self._started_at,
            sound=self._sound,
        )
        if self._on_stats:
            try:
                self._on_stats(stats)
            except Exception:  # noqa: BLE001
                pass

    def _listen(self, sound: SoundStream, clock: SenderClock) -> None:
        """What this PC plays, for the TV.  A fault here never touches the picture."""
        complained = False
        while not self._stop.is_set() and not sound.closed:
            try:
                audio = self._open_audio()
                self._audio = audio
                try:
                    audio.start()
                    while not self._stop.is_set() and not sound.closed:
                        record = audio.read_record()
                        if record is None:
                            break
                        if record.type == REC_AUDIO:
                            sound.send(clock.from_qpc(record.ts_ns), record.payload)
                finally:
                    self._audio = None
                    audio.stop()
            except Exception as exc:  # noqa: BLE001
                if not complained:
                    complained = True
                    self._log(f"no sound: {type(exc).__name__}: {exc}")
            if not sound.closed:                         # it ended by itself, e.g. another output was chosen
                self._stop.wait(1.0)

    def _pump(self, capture: CaptureLike, stream: MirrorStream, clock,
              timeline: Timeline) -> None:
        raise_thread_priority()
        s = self.settings
        config: Optional[VideoConfig] = None
        need_config = False
        target = current = int(s.bitrate_kbps)
        blocked = 0.0
        window = calm_since = heartbeat = time.monotonic()
        try:
            capture.set_bitrate(current, vbv_kbit(current, s.fps))      # it may have changed while connecting
            while not self._stop.is_set():
                rec = capture.read_record()
                if rec is None:
                    if not self._stop.is_set():
                        detail = self._helper_log or "the encoder pipeline ended"
                        if "nvd3d11h26" in detail or "nvcodec" in detail.lower():
                            self._pump_error = NO_ENCODER_MESSAGE
                        else:
                            self._pump_error = f"screen capture stopped ({detail})"
                    return
                if rec.type == REC_VIDEO:
                    if config is None:
                        continue
                    capture_ns = clock.from_qpc(rec.ts_ns)
                    ts64 = timeline.stamp(capture_ns)         # when the TV shows it: see timing.py
                    if need_config:
                        stream.send_config(config.codec_data, config.width, config.height,
                                           config.hevc, ts64)
                        need_config = False
                    stream.send_frame(strip_parameter_sets(rec.payload, rec.hevc),
                                      rec.keyframe, ts64, timeline.clock_id)
                    with self._lock:
                        self._win_frames += 1
                        self._win_bytes += len(rec.payload)
                        self._win_latency_ns += max(0, clock.now_ns() - capture_ns)
                        self._frames_total += 1

                    now = time.monotonic()
                    if target != s.bitrate_kbps:                    # set_bitrate()
                        target = current = self._encoder_kbps = int(s.bitrate_kbps)
                        capture.set_bitrate(current, vbv_kbit(current, s.fps))
                    if s.adaptive_bitrate and stream.last_send_seconds > 0.004:
                        blocked += stream.last_send_seconds
                    if now - heartbeat >= 1.0:
                        stream.send_heartbeat()
                        heartbeat = now
                    if s.adaptive_bitrate:
                        if now - window >= 1.0:
                            if blocked > 0.15:
                                current = max(int(s.min_bitrate_kbps), int(current * 0.75))
                                capture.set_bitrate(current, vbv_kbit(current, s.fps))
                                calm_since = now
                                self._log(f"network is behind; bitrate -> {current} kbit/s")
                            elif current < target and now - calm_since >= 4.0:
                                current = min(target, int(current * 1.15) + 1)
                                capture.set_bitrate(current, vbv_kbit(current, s.fps))
                                calm_since = now
                            self._encoder_kbps = current
                            blocked = 0.0
                            window = now
                elif rec.type == REC_VCODEC:
                    config = parse_video_config(rec)
                    self._video = config
                    need_config = True
                elif rec.type == REC_LOG:
                    text = rec.payload.decode("utf-8", "replace")
                    self._helper_log = text
                    if text.startswith(("ERROR", "WARNING")):
                        self._log(f"capture: {text}")
        except MirrorStreamError as exc:
            if not self._stop.is_set():
                self._log(f"video connection ended: {exc}")
                late = isinstance(exc.__cause__, TimeoutError) or "timed out" in str(exc)
                self._pump_error = SILENT_MESSAGE if late else CLOSED_MESSAGE
        except Exception as exc:  # noqa: BLE001
            self._pump_error = f"{type(exc).__name__}: {exc}"
