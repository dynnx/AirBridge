"""The picture (and sound) for one iPad: capture -> encoder -> the connection the hub has for it.

    Picture       runs the capture while somebody watches, keeps the bitrate within what the link can take
    AppSender     gives it to an iPad through the hub; survives lost connections and cable <-> Wi-Fi

Threads per sender: "pump" reads frames (blocking), "helm" does everything else that can block (starting
over, commands to the capture helper, reports), so that the hub's loop, which serves all iPads, never waits.
"""
from __future__ import annotations

import struct
import threading
import time
from typing import Any, Callable, List, Optional, Tuple

from airbridge.capture import REC_AUDIO, REC_LOG, REC_VCODEC, REC_VIDEO, VideoConfig, parse_video_config, vbv_kbit
from airbridge.ipad.channel import TAG
from airbridge.ipad.hub import Hub, Link, Stream
from airbridge.ipad.outbox import video_limit
from airbridge.ipad.protocol import AUDIO, CODEC_H264, CODEC_HEVC, CONFIG, FLAG_KEY, FRAME, HEADER, MAX_MESSAGE, pack
from airbridge.sender.streamer import StreamSettings, StreamStats
from airbridge.sender.timing import qpc_ns
from airbridge.winperf import raise_thread_priority

LINGER = 2.0                 # keep capturing this long after the last screen left (reconnects, page reloads)
KEY_PAUSE = 0.25             # at least this long between two requests for a key frame
RESTARTS, RESTART_SPAN = 3, 30.0         # a capture that ended (display changes do that) is started again
LARGEST_FRAME = MAX_MESSAGE - HEADER.size - TAG

OpenCapture = Callable[[], Any]          # -> not started; the methods of capture.CaptureProcess


def pack_config(config: VideoConfig) -> bytes:
    fps = min(65535, max(1, round(config.fps_n / config.fps_d)))
    return pack(CONFIG, struct.pack("<HHHH", config.width, config.height, fps,
                                    CODEC_HEVC if config.hevc else CODEC_H264) + config.codec_data)


class Picture:
    """Callbacks: ``on_config(VideoConfig)`` and ``on_frame(message, key)`` on the pump thread,
    ``on_tick()`` a few times a second and ``on_end(error or None)`` once, on the helm thread."""

    def __init__(self, settings: StreamSettings, open_capture: OpenCapture, *,
                 on_config: Callable[[VideoConfig], None], on_frame: Callable[[bytes, bool], None],
                 on_tick: Callable[[], None], on_end: Callable[[Optional[str]], None],
                 log: Callable[[str], None]) -> None:
        self.settings, self._open = settings, open_capture
        self._on_config, self._on_frame, self._on_tick, self._on_end = on_config, on_frame, on_tick, on_end
        self._log = log
        self.config: Optional[VideoConfig] = None
        self.encoder = ""                    # as the capture names it, if it does
        self.error: Optional[str] = None
        self._lock = threading.Lock()
        self._halting, self._halted = threading.Lock(), None
        self._stop = threading.Event()
        self._poke = threading.Event()       # wakes the helm
        self._watch = threading.Event()      # wakes the pump
        self._wanted, self._last_wanted = False, -1e9
        self._generation = 0
        self._capture: Optional[Tuple[int, Any]] = None
        self._key_wanted, self._key_asked = False, 0.0
        self._ends: List[float] = []
        self._kbps = self._target = int(settings.bitrate_kbps)
        self._behind, self._bitrate_changed = False, 0.0
        self._frames = self._bytes = self._total = 0
        self._counted = time.monotonic()
        self._threads: List[threading.Thread] = []

    # ------------------------------------------------------------------ any thread, at once
    def start(self) -> None:
        self._threads = [threading.Thread(target=self._pump, name="airbridge-pump", daemon=True),
                         threading.Thread(target=self._helm, name="airbridge-helm", daemon=True)]
        for thread in self._threads:
            thread.start()

    def want(self, wanted: bool) -> None:
        """Whether somebody is watching."""
        if self._wanted and not wanted:
            self._last_wanted = time.monotonic()
        self._wanted = wanted
        self._watch.set()
        self._poke.set()

    def need_key(self) -> None:
        self._key_wanted = True
        self._poke.set()

    def fell_behind(self) -> None:
        self._behind = True
        self.need_key()

    def reconfigure(self, settings: StreamSettings, open_capture: OpenCapture) -> None:
        with self._lock:
            self.settings, self._open = settings, open_capture
            self._kbps = self._target = int(settings.bitrate_kbps)
            self._behind = False
            self._generation += 1
            self._ends.clear()
        self._watch.set()
        self._poke.set()

    def halt(self) -> None:
        self._stop.set()
        self._watch.set()
        self._poke.set()

    def join(self, wait: float) -> None:
        until = time.monotonic() + wait
        for thread in self._threads:
            if thread is not threading.current_thread() and thread.is_alive():
                thread.join(max(0.0, until - time.monotonic()))

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    def stats(self, delay_ms: float) -> StreamStats:
        """Since the last call."""
        now = time.monotonic()
        with self._lock:
            frames, size, elapsed = self._frames, self._bytes, max(0.001, now - self._counted)
            self._frames = self._bytes = 0
            self._counted = now
        config = self.config
        return StreamStats(fps=frames / elapsed, bitrate_kbps=size * 8 / 1000 / elapsed, latency_ms=delay_ms,
                           frames_total=self._total, encoder_bitrate_kbps=self._kbps,
                           width=config.width if config else 0, height=config.height if config else 0)

    # ------------------------------------------------------------------ helm
    def _active(self) -> bool:
        return self._wanted or time.monotonic() - self._last_wanted < LINGER

    def _outdated(self, generation: int) -> bool:
        return self._stop.is_set() or generation != self._generation or not self._active()

    def _helm(self) -> None:
        try:
            while not self._stop.is_set() and self.error is None:
                self._poke.wait(0.2)
                self._poke.clear()
                running = self._capture
                if running is not None:
                    generation, capture = running
                    if self._outdated(generation):
                        self._halt(capture)              # also lets go of the pump
                    elif self._key_wanted and time.monotonic() - self._key_asked >= KEY_PAUSE:
                        self._key_wanted, self._key_asked = False, time.monotonic()
                        capture.request_keyframe()
                self._on_tick()
        except Exception as exc:  # noqa: BLE001
            self.error = self.error or f"{type(exc).__name__}: {exc}"
        error, self._wanted = self.error, False
        self.halt()
        running = self._capture
        if running is not None:
            self._halt(running[1])
        self._threads[0].join(3.0)
        self._on_end(error)

    def _halt(self, capture: Any) -> None:
        """Pump and helm may both want this; it happens once, and is over when either goes on."""
        with self._halting:
            if capture is self._halted:
                return
            self._halted = capture
            try:
                capture.stop()
            except Exception as exc:  # noqa: BLE001
                self._log(f"the capture did not stop cleanly: {type(exc).__name__}: {exc}")

    # ------------------------------------------------------------------ pump
    def _pump(self) -> None:
        raise_thread_priority()
        try:
            while not self._stop.is_set():
                if self._active():
                    self._run_capture()
                else:
                    self._watch.wait(0.5)
                    self._watch.clear()
        except Exception as exc:  # noqa: BLE001
            self.error = str(exc) or type(exc).__name__
            self._poke.set()

    def _run_capture(self) -> None:
        with self._lock:
            generation, open_capture, settings = self._generation, self._open, self.settings
        capture = open_capture()
        started, reason = False, ""
        try:
            capture.start()
            self._capture = (generation, capture)
            self._poke.set()                             # it may have become outdated meanwhile
            if self._kbps < self._target:
                capture.set_bitrate(self._kbps, vbv_kbit(self._kbps, settings.fps))
            while not self._outdated(generation):
                try:
                    record = capture.read_record()
                except Exception:  # noqa: BLE001  - pulled away while reading
                    if self._outdated(generation):
                        return
                    raise
                if record is None:
                    break
                if record.type == REC_VIDEO:
                    if len(record.payload) > LARGEST_FRAME:
                        continue
                    started = True
                    self._on_frame(pack(FRAME, record.payload, record.ts_ns // 1000,
                                        FLAG_KEY if record.keyframe else 0), record.keyframe)
                    with self._lock:
                        self._frames += 1
                        self._bytes += len(record.payload)
                        self._total += 1
                    self._adapt(capture, settings)
                elif record.type == REC_VCODEC:
                    self.config = parse_video_config(record)
                    self.encoder = str(getattr(capture, "encoder", "") or "")
                    self._on_config(self.config)
                elif record.type == REC_LOG:
                    text = record.payload.decode("utf-8", "replace")
                    if text.startswith(("ERROR", "WARNING")):
                        reason = text
                        self._log(f"capture: {text}")
        finally:
            self._capture = self.config = None
            self._halt(capture)
        if self._outdated(generation):
            return
        now = time.monotonic()
        self._ends = [at for at in self._ends if now - at < RESTART_SPAN] + [now]
        if not started or len(self._ends) > RESTARTS:
            raise RuntimeError(f"The picture stopped: {reason or 'the encoder ended'}")
        self._log("the capture ended; starting it again")
        self._stop.wait(0.3)

    def _adapt(self, capture: Any, settings: StreamSettings) -> None:
        """Lower the bitrate when a screen fell behind; raise it again once the link is calm."""
        now = time.monotonic()
        behind, since = self._behind, now - self._bitrate_changed
        if not settings.adaptive_bitrate or since < 1.0:
            return
        self._behind = False
        kbps = self._kbps
        if behind:
            kbps = max(min(int(settings.min_bitrate_kbps), self._target), int(kbps * 0.75))
        elif kbps < self._target and since >= 4.0:
            kbps = min(self._target, int(kbps * 1.15) + 1)
        if kbps == self._kbps:
            return
        if behind:
            self._log(f"network is behind; bitrate -> {kbps} kbit/s")
        self._kbps, self._bitrate_changed = kbps, now
        capture.set_bitrate(kbps, vbv_kbit(kbps, settings.fps))


class Delay:
    """Capture to "shown" as reported by the screen, on this PC's clock alone."""

    def __init__(self) -> None:
        self.ms = 0.0

    def reset(self) -> None:
        self.ms = 0.0

    def note(self, time_us: int) -> None:
        delay = qpc_ns() / 1e6 - time_us / 1e3
        if 0 <= delay < 60_000:
            self.ms = delay if not self.ms else 0.7 * self.ms + 0.3 * delay


class AppSender(Stream):
    """States: "waiting" (no app connected), "streaming", "stopped", "error"."""

    def __init__(self, hub: Hub, device_id: str, settings: StreamSettings, open_capture: OpenCapture, *,
                 open_audio: Optional[OpenCapture] = None,
                 on_state: Optional[Callable[[str, Optional[str]], None]] = None,
                 on_stats: Optional[Callable[[StreamStats], None]] = None,
                 log: Optional[Callable[[str], None]] = None) -> None:
        self.hub, self.device_id = hub, device_id
        self._on_state, self._on_stats = on_state, on_stats
        self._log = log or (lambda message: None)
        self.state = "idle"
        self._delay = Delay()
        self._link: Optional[Link] = None                # hub's loop; others only look whether there is one
        self._config: Optional[bytes] = None             # hub's loop
        self._limit = video_limit(settings.fps)
        self._reported = time.monotonic()
        self._last_word = ("stopped", "")
        self._open_audio, self._sound = open_audio, False
        self._audio: Optional[Any] = None
        self._audio_wake = threading.Event()
        self._picture = Picture(settings, open_capture, on_config=self._configured, on_frame=self._frame,
                                on_tick=self._tick, on_end=self._ended, log=self._log)

    @property
    def settings(self) -> StreamSettings:
        return self._picture.settings

    @property
    def encoder(self) -> str:
        return self._picture.encoder

    @property
    def codec(self) -> str:
        config = self._picture.config
        return "" if config is None else "HEVC" if config.hevc else "H.264"

    # ------------------------------------------------------------------ any thread
    def start(self) -> None:
        self._set_state("waiting")
        self._picture.start()
        if self._open_audio is not None:
            threading.Thread(target=self._listen, name="airbridge-sound", daemon=True).start()
        self.hub.attach(self.device_id, self)

    def stop(self, wait: float = 6.0, reason: str = "stopped", text: str = "") -> None:
        """``reason`` is what the app is told: "stopped", "paused" or "quit"."""
        self._last_word = (reason, text)
        self.hub.detach(self.device_id, self, reason, text)
        self._picture.halt()
        self._halt_sound()
        self._picture.join(wait)

    def reconfigure(self, settings: StreamSettings, open_capture: OpenCapture) -> None:
        """Go on with another size, rate or source, without ending the connection."""
        self._limit = video_limit(settings.fps)
        self._picture.reconfigure(settings, open_capture)

    def set_sound(self, on: bool) -> None:
        self._sound = on
        self._audio_wake.set()
        if not on:
            self._halt_sound()

    # ------------------------------------------------------------------ helm thread
    def _set_state(self, state: str, error: Optional[str] = None) -> None:
        if state == self.state:
            return
        self.state = state
        if self._on_state is not None:
            self._on_state(state, error)

    def _tick(self) -> None:
        link = self._link
        if self._picture.stopping:
            return
        if link is None:
            self._set_state("waiting")
        elif self._picture.config is not None:           # else it is only starting over
            self._set_state("streaming")
        if link is not None:
            missing = link.outbox.key_missing_since
            if missing is not None and time.monotonic() - missing > 0.4:
                self._picture.need_key()                 # the one asked for has not come, or did not fit
        now = time.monotonic()
        if now - self._reported >= 1.0:
            self._reported = now
            stats = self._picture.stats(self._delay.ms)
            if self.state == "streaming" and self._on_stats is not None:
                self._on_stats(stats)

    def _ended(self, error: Optional[str]) -> None:
        self.hub.detach(self.device_id, self, *(("stopped", error) if error else self._last_word))
        self._halt_sound()
        self._set_state("error" if error else "stopped", error)

    # ------------------------------------------------------------------ pump thread -> hub's loop
    def _configured(self, config: VideoConfig) -> None:
        self.hub.post(self._send_config, pack_config(config))

    def _frame(self, message: bytes, key: bool) -> None:
        self.hub.post(self._send_frame, message, key)

    def _send_config(self, message: bytes) -> None:
        self._config = message
        if self._link is not None:
            self._link.outbox.configure(message, self._limit)

    def _send_frame(self, message: bytes, key: bool) -> None:
        if self._link is not None and not self._link.outbox.push(message, key):
            self._picture.fell_behind()

    def _send_sound(self, message: bytes) -> None:
        if self._link is not None and not self._link.outbox.needs_key:       # sound without a picture is no use
            self._link.outbox.push_sound(message)

    # ------------------------------------------------------------------ called by the hub on its loop
    def link_up(self, link: Link) -> None:
        self._link = link
        self._delay.reset()
        if self._config is not None and self._picture.config is not None:
            link.outbox.configure(self._config, self._limit)
            self._picture.need_key()
        self._picture.want(True)
        self._audio_wake.set()

    def link_down(self) -> None:
        self._link = None
        self._picture.want(False)

    def shown(self, time_us: int) -> None:
        self._delay.note(time_us)

    def need_key(self) -> None:
        self._picture.need_key()

    # ------------------------------------------------------------------ sound
    def _sound_wanted(self) -> bool:
        return self._sound and self._link is not None and not self._picture.stopping

    def _halt_sound(self) -> None:
        self._audio_wake.set()
        audio = self._audio
        if audio is not None:
            try:
                audio.stop()
            except Exception:  # noqa: BLE001  - it is on its way out anyway
                pass

    def _listen(self) -> None:
        """What this PC plays.  A fault here never touches the picture."""
        complained = False
        while not self._picture.stopping:
            if not self._sound_wanted():
                self._audio_wake.wait(0.5)
                self._audio_wake.clear()
                continue
            try:
                audio = self._open_audio()
                audio.start()
                self._audio = audio
                try:
                    while self._sound_wanted():
                        record = audio.read_record()
                        if record is None:
                            break
                        if record.type == REC_AUDIO and record.payload and len(record.payload) % 4 == 0:
                            self.hub.post(self._send_sound, pack(AUDIO, record.payload, record.ts_ns // 1000))
                finally:
                    self._audio = None
                    audio.stop()
            except Exception as exc:  # noqa: BLE001
                if not complained and self._sound_wanted():
                    complained = True
                    self._log(f"no sound: {type(exc).__name__}: {exc}")
            if self._sound_wanted():                     # it ended by itself, e.g. another output was chosen
                self._audio_wake.wait(1.0)
                self._audio_wake.clear()
