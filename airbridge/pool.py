"""One capture helper per picture, shared by every device that shows the same one.

There is no thread in here.  Whichever subscriber asks for a record while none is waiting for it
reads the helper itself and hands copies of the reference to the others ("leader and followers").
With one subscriber that is exactly CaptureProcess.read_record(): no queue, no thread change, and
a sender that cannot get rid of a frame holds back the helper as before (see sender/streamer.py).

With several, the quickest one sets the pace.  A slow one has a short queue; when it is full, what
is in it is thrown away and the subscriber continues at the next key frame, so it never disturbs
the others and never shows an old picture.

A helper that dies without a word (a driver's fault) is started again under its readers, who only see a new
format and a key frame.  If its encoder is to be avoided from then on, the new one has another (encoders.py).
"""
from __future__ import annotations

import inspect
import logging
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Deque, Dict, List, Optional, Union

from airbridge import capture as capture_mod
from airbridge.capture import REC_AUDIO, REC_LOG, REC_VCODEC, REC_VIDEO, Record, vbv_kbit

log = logging.getLogger("airbridge")

KEYFRAME_INTERVAL = 4.0        # seconds; key frames in between are made on demand
KEYFRAME_GAP = 0.25            # at most one request in this time, however many ask
AUDIO_QUEUE = 10               # records of 10 ms
REVIVALS = 3                   # new starts of a helper that died ...
REVIVAL_SPAN = 60.0            # ... within this time; then the picture ends


@dataclass(frozen=True)
class StreamSpec:
    """Everything that makes a picture; equal specs are one and the same picture."""
    kind: str = "screen"                     # "screen" | "window" | "test"
    monitor_handle: int = 0
    window_handle: int = 0
    width: int = 1920
    height: int = 1080
    fps: int = 60
    hevc: bool = False
    quality: str = "speed"                   # speed | balanced | quality
    show_cursor: bool = True
    encoder: str = ""                        # encoders.Encoder.id, "" = the best one


AUDIO = "audio"                              # the key of the helper that records this PC's sound
AUDIO_TV = "audio for a TV"                  # the same at the 44.1 kHz an Apple TV takes


def choose_encoder(hevc: bool, encoder_id: str = "", monitor_handle: int = 0) -> Optional[Any]:
    """The encoder for a picture.  Raises encoders.NoEncoder when this PC has none."""
    try:
        from airbridge import encoders
    except ImportError:                      # without that module: NVENC, as before
        return None
    return encoders.choose(hevc, encoder_id, monitor_handle or None)


def _note_crash(kind: str) -> None:
    try:
        from airbridge import encoders
    except ImportError:
        return
    encoders.crashed_in_use(kind)


def build_pipeline(spec: StreamSpec, bitrate_kbps: int, encoder: Optional[Any]) -> str:
    gop = int(round(spec.fps * KEYFRAME_INTERVAL))
    extra: Dict[str, Any] = {"encoder": encoder} if encoder is not None else {}
    if spec.kind == "test":
        if "encoder" not in inspect.signature(capture_mod.test_pipeline).parameters:
            extra = {}
        return capture_mod.test_pipeline(spec.width, spec.height, spec.fps, bitrate_kbps, spec.hevc,
                                         gop, **extra)
    if spec.kind == "window":
        extra["window_handle"] = spec.window_handle
    return capture_mod.screen_pipeline(0, spec.width, spec.height, spec.fps, bitrate_kbps, spec.hevc, gop,
                                       spec.show_cursor, spec.monitor_handle or None, spec.quality, **extra)


class _Helper:
    """A running capture process and those who read it."""

    def __init__(self, key: Union[StreamSpec, str], revive: Callable[["_Helper"], bool] = lambda helper: False) -> None:
        self.key = key
        self._revive = revive
        self.deaths: List[float] = []        # when it had to be started again
        self.process: Any = None
        self.error: Optional[BaseException] = None           # why it could not start
        self.encoder = ""                    # name, once started
        self.starting = threading.Lock()     # held while the process starts or stops
        self.changed = threading.Condition()  # guards everything below
        self.subscribers: List[Subscription] = []
        self.reading = False                 # somebody is reading the process right now
        self.ended = False                   # nothing more will come
        self.config: Optional[Record] = None
        self.bitrate = 0                     # what the encoder was told last
        self.last_key_request = 0.0

    def _wish(self) -> int:
        return min((s.wish for s in self.subscribers), default=0)

    # ------------------------------------------------------------------ joining and leaving
    def join(self, subscriber: "Subscription") -> bool:
        with self.changed:
            if self.ended:
                return False
            subscriber.need_key = True
            if self.config is not None:
                subscriber.queue.append(self.config)
            self.subscribers.append(subscriber)
            return True

    def leave(self, subscriber: "Subscription") -> bool:
        """True when that was the last one."""
        with self.changed:
            if subscriber in self.subscribers:
                self.subscribers.remove(subscriber)
            subscriber.queue.clear()
            last = not self.subscribers
            if last:
                self.ended = True
            self.changed.notify_all()
            return last

    # ------------------------------------------------------------------ reading
    def next(self, subscriber: "Subscription") -> Optional[Record]:
        while True:
            with self.changed:
                while True:
                    if subscriber.closed:
                        return None
                    if subscriber.queue:
                        return subscriber.queue.popleft()
                    if self.ended:
                        return None
                    if subscriber.need_key and self.config is not None:
                        self.request_keyframe()      # it is new, or was too slow and can go on now
                    if not self.reading:
                        self.reading = True
                        break
                    self.changed.wait(1.0)
            record = None
            try:
                record = self.process.read_record()
            except Exception as exc:  # noqa: BLE001  (stopped while reading)
                if not self.ended:
                    log.warning("capture: reading failed (%s: %s)", type(exc).__name__, exc)
            if record is None and not self.ended and self._revive(self):
                with self.changed:
                    self.reading = False
                    for other in self.subscribers:
                        other.need_key = True        # what it had cannot be continued
                    self.changed.notify_all()
                self.apply_bitrate()
                continue
            with self.changed:
                self.reading = False
                if record is None:
                    self.ended = True
                    self.changed.notify_all()
                    continue
                mine = self._hand_out(record, subscriber)
                if len(self.subscribers) > 1 or subscriber.closed:
                    self.changed.notify_all()
                if mine and not subscriber.closed:
                    return record

    def _hand_out(self, record: Record, reader: "Subscription") -> bool:
        """Queue the record for the others; True when the reader itself is to have it."""
        if record.type == REC_VCODEC:
            self.config = record
        mine = False
        for subscriber in self.subscribers:
            if record.type == REC_VIDEO:
                if subscriber.need_key:
                    if not record.keyframe:
                        continue
                    subscriber.need_key = False
            if subscriber is reader:         # its queue is empty, or it would not be reading
                mine = True
                continue
            subscriber.push(record)
        return mine

    # ------------------------------------------------------------------ commands
    def request_keyframe(self) -> None:
        now = time.monotonic()
        with self.changed:
            if self.ended or now - self.last_key_request < KEYFRAME_GAP:
                return
            if self.process is not None:
                self.last_key_request = now
                self.process.request_keyframe()

    def apply_bitrate(self, vbv: Optional[int] = None, vbv_for: int = 0) -> None:
        """Tell the encoder the lowest wish; ``vbv`` is used only if that is ``vbv_for``."""
        with self.changed:
            wish = self._wish()
            process = self.process
            if self.ended or process is None or wish == 0 or wish == self.bitrate:
                return
            self.bitrate = wish
            fps = self.key.fps if isinstance(self.key, StreamSpec) else 0
            process.set_bitrate(wish, vbv if vbv and wish == vbv_for else vbv_kbit(wish, fps or 60))


class Subscription:
    """Looks like a CaptureProcess to a sender."""

    def __init__(self, pool: "CapturePool", key: Union[StreamSpec, str], bitrate_kbps: int) -> None:
        self._pool, self.key = pool, key
        self.wish = int(bitrate_kbps)
        fps = key.fps if isinstance(key, StreamSpec) else 0
        self.limit = max(4, fps // 10) if fps else AUDIO_QUEUE      # about 0.1 s
        self.queue: Deque[Record] = deque()
        self.need_key = True
        self.closed = False
        self._helper: Optional[_Helper] = None

    def push(self, record: Record) -> None:
        """Called with the helper's lock held."""
        if len(self.queue) >= self.limit and record.type in (REC_VIDEO, REC_AUDIO):
            if record.type == REC_AUDIO:
                self.queue.popleft()
            else:
                keep = [r for r in self.queue if r.type == REC_VCODEC][-1:]
                self.queue.clear()
                self.queue.extend(keep)
                if not record.keyframe:
                    self.need_key = True
                    return
        elif record.type == REC_LOG and len(self.queue) >= 4 * self.limit:
            return
        self.queue.append(record)

    # ------------------------------------------------------------------ as CaptureProcess
    def start(self) -> None:
        if self._helper is not None or self.closed:
            return
        self._pool._attach(self)

    def read_record(self) -> Optional[Record]:
        """Blocking read of the next record; None when the helper has ended or after stop()."""
        helper = self._helper
        return helper.next(self) if helper is not None else None

    def request_keyframe(self) -> None:
        if self._helper is not None:
            self._helper.request_keyframe()

    def set_bitrate(self, kbps: int, vbv: Optional[int] = None) -> None:
        """What this device can take.  The picture gets the lowest wish of all who show it."""
        self.wish = int(kbps)
        if self._helper is not None:
            self._helper.apply_bitrate(vbv, self.wish)

    @property
    def running(self) -> bool:
        helper = self._helper
        return (helper is not None and not self.closed and not helper.ended
                and bool(getattr(helper.process, "running", False)))

    @property
    def bitrate_kbps(self) -> int:
        return self._helper.bitrate if self._helper is not None else self.wish

    @property
    def encoder(self) -> str:
        return self._helper.encoder if self._helper is not None else ""

    def stop(self) -> None:
        """Harmless when repeated, and from any thread; a read_record() in progress returns None."""
        self.closed = True
        helper = self._helper
        if helper is not None:
            self._pool._detach(helper, self)


class CapturePool:
    """``launch(key, bitrate) -> (process, encoder name)`` is replaced in tests."""

    def __init__(self, launch: Optional[Callable[[Union[StreamSpec, str], int], Any]] = None) -> None:
        self._launch = launch or self._launch_helper
        self._lock = threading.Lock()                       # taken before a helper's lock, never after
        self._helpers: Dict[Union[StreamSpec, str], _Helper] = {}
        self._encoders: Dict[Union[StreamSpec, str], str] = {}
        self.deaths = 0                                     # helpers that died by themselves

    def open(self, spec: StreamSpec, bitrate_kbps: int) -> Subscription:
        return Subscription(self, spec, bitrate_kbps)

    def open_audio(self) -> Subscription:
        """This PC's sound: one more helper process, only while somebody listens."""
        return Subscription(self, AUDIO, 0)

    def open_tv_audio(self) -> Subscription:
        return Subscription(self, AUDIO_TV, 0)

    def encoder_name(self, spec: Optional[StreamSpec]) -> str:
        """"NVIDIA", "AMD" ... for a picture that is or was sent, "" when not known."""
        return self._encoders.get(spec, "") if spec is not None else ""

    @property
    def running(self) -> int:
        """Number of helper processes."""
        with self._lock:
            return len(self._helpers)

    def close(self) -> None:
        """End every helper, whoever still reads it."""
        with self._lock:
            helpers = list(self._helpers.values())
            self._helpers.clear()
        for helper in helpers:
            with helper.changed:
                helper.ended = True
                helper.changed.notify_all()
            self._stop(helper)

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _launch_helper(key: Union[StreamSpec, str], bitrate_kbps: int) -> Any:
        if key in (AUDIO, AUDIO_TV):
            rate = 44100 if key == AUDIO_TV else 48000
            process, name = capture_mod.CaptureProcess(capture_mod.audio_pipeline(rate)), ""
        else:
            assert isinstance(key, StreamSpec)
            encoder = choose_encoder(key.hevc, key.encoder, key.monitor_handle)
            process = capture_mod.CaptureProcess(build_pipeline(key, bitrate_kbps, encoder))
            name = encoder.name if encoder is not None else "NVIDIA"
            process.kind = encoder.id if encoder is not None else "nvenc"
        process.start()
        return process, name

    def _revive(self, helper: _Helper) -> bool:
        """Start a helper again that died by itself.  Called by the one who reads it."""
        process = helper.process
        died = getattr(process, "died", None)
        if died is None or not died():
            return False
        self.deaths += 1
        kind = getattr(process, "kind", "")
        log.warning("capture: the helper ended by itself (exit code %s)", getattr(process, "exit_code", None))
        if getattr(process, "crashed", False):
            _note_crash(kind)
        now = time.monotonic()
        helper.deaths = [at for at in helper.deaths if now - at < REVIVAL_SPAN] + [now]
        if len(helper.deaths) > REVIVALS:
            return False
        process.stop()
        with helper.changed:
            bitrate = helper._wish() or helper.bitrate
        try:
            fresh, name = self._launch(helper.key, bitrate)      # may take seconds, so nobody has to wait for it
        except Exception as exc:  # noqa: BLE001  (its readers are told by the end of the picture)
            log.warning("capture: it could not be started again (%s: %s)", type(exc).__name__, exc)
            return False
        with helper.starting, helper.changed:
            if not helper.ended:                     # else _stop() has been here already
                helper.process, helper.encoder, helper.bitrate = fresh, name, bitrate
                self._encoders[helper.key] = name
                return True
        fresh.stop()
        return False

    def _attach(self, subscriber: Subscription) -> None:
        with self._lock:
            helper = self._helpers.get(subscriber.key)
            if helper is None or not helper.join(subscriber):
                helper = self._helpers[subscriber.key] = _Helper(subscriber.key, self._revive)
                helper.join(subscriber)
        try:
            with helper.starting:
                if helper.process is None and not helper.ended:
                    helper.bitrate = helper._wish() or subscriber.wish
                    helper.process, helper.encoder = self._launch(helper.key, helper.bitrate)
                    self._encoders[helper.key] = helper.encoder
                if helper.error is not None:         # it failed for the one who came first
                    raise helper.error
        except BaseException as exc:
            helper.error = exc
            with helper.changed:
                helper.ended = True
                helper.changed.notify_all()
            self._detach(helper, subscriber)
            raise
        helper.apply_bitrate()
        subscriber._helper = helper
        if subscriber.closed:                        # stop() came while it was starting
            self._detach(helper, subscriber)

    def _detach(self, helper: _Helper, subscriber: Subscription) -> None:
        with self._lock:
            last = helper.leave(subscriber)
            if last and self._helpers.get(helper.key) is helper:
                del self._helpers[helper.key]
        if last:
            self._stop(helper)
        else:
            helper.apply_bitrate()

    @staticmethod
    def _stop(helper: _Helper) -> None:
        with helper.starting:
            process = helper.process
            if process is not None:
                try:
                    process.stop()
                except Exception:  # noqa: BLE001
                    log.exception("capture: the helper could not be stopped")
