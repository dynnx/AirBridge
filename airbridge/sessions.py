"""Every device and what it shows: start, stop, change and repair pictures (no Qt in here).

Threads:
    one worker per busy device   all slow work of that device, one step after the other: plug in its
                                 extra screen, start, change and stop its sender.  It compares what is
                                 wanted with what is there until both agree, then ends.
    airbridge-devices            the only thread that calls the window and tells iPads their state;
                                 also looks after reconnects, moved screens and closed windows.

Nothing slow and no callback happens while ``self._lock`` is held, and it is always the innermost
of our locks.  ``Run.epoch`` changes whenever a person (or auto-connect) starts or stops a device;
work begun for an earlier epoch notices and undoes itself.  ``Run.token`` belongs to one sender;
reports of an earlier one are ignored.
"""
from __future__ import annotations

import logging
import struct
import threading
import time
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, List, Optional, Tuple

from airbridge import model
from airbridge import settings as settings_mod
from airbridge.displays import fit_size
from airbridge.ipad.protocol import KEY, PEN, POINTER, SCROLL, TEXT, TOUCH
from airbridge.model import (BROWSER, CONNECTING, ERROR, EXTEND, IPAD, LIVE, MIRROR, OFFLINE, PAUSED, READY,
                             TV, WINDOW, Device, DeviceView, Found, History, Stats)
from airbridge.pool import CapturePool, StreamSpec
from airbridge.sender.streamer import (CLOSED_MESSAGE, FIREWALL_MESSAGE, NO_ENCODER_MESSAGE, SILENT_MESSAGE,
                                       StreamSettings)
from airbridge.settings import DELAYS, AppSettings
from airbridge.text import tr
from airbridge.vdisplay import DriverMissing, NoLongerWanted, VirtualDisplayError, mode_possible

log = logging.getLogger("airbridge")

Rect = Tuple[int, int, int, int]             # x, y, width, height in physical pixels

MAX_PICTURES, MAX_DEVICES = 4, 8
LONGEST_SIDE = 4096              # of an H.264 picture that every encoder and decoder takes
AWAY = 20.0                      # an iPad's screen stays this long after its app was closed ...
REOPENED = 8.0                   # ... and an app that was away this long was really opened again
SETTLE = 0.35                    # wait until an iPad has finished turning
RETRIES = (1.0, 4.0, 10.0)       # seconds before the 1st, 2nd and 3rd new try; then it is an error
STEADY = 60.0                    # a picture that ran this long has earned new tries
RESCAN = 90.0
GONE_TICKS = 5                   # a screen may vanish for moments (lock screen, Win+P)


class Problem(Exception):
    """Something the person should read; ``retry``: it may well work again in a moment."""

    def __init__(self, text: str, kind: str = "", retry: bool = False) -> None:
        super().__init__(text)
        self.text, self.kind, self.retry = text, kind, retry


def explain(error: Any, name: str) -> Problem:
    """A plain sentence for whatever went wrong."""
    if isinstance(error, Problem):
        return error
    text = str(error) or type(error).__name__
    low = text.lower()
    if isinstance(error, DriverMissing):
        return Problem(tr("The extra screen needs a free display driver that is not installed yet."),
                       model.ERR_DRIVER)
    if isinstance(error, VirtualDisplayError):
        return Problem(tr("Windows could not add the extra screen. Try again, or restart the PC."))
    if type(error).__name__ == "NoEncoder" or text == NO_ENCODER_MESSAGE or "video encoder" in low:
        return Problem(tr("This PC has no graphics card that AirBridge can use to send a picture."),
                       model.ERR_ENCODER)
    if "password" in low:
        return Problem(tr("{name} asks for a password.", name=name), model.ERR_PASSWORD)
    if "not paired" in low or "authenticat" in low or " 470" in low:
        return Problem(tr("{name} has to be paired with this PC first.", name=name), model.ERR_UNPAIRED)
    if text == FIREWALL_MESSAGE or "firewall" in low:
        return Problem(tr("Windows Firewall keeps {name} from reaching this PC.", name=name),
                       model.ERR_FIREWALL)
    if text == CLOSED_MESSAGE:
        return Problem(tr("{name} ended the picture.", name=name))
    if text == SILENT_MESSAGE:
        return Problem(tr("{name} does not answer any more.", name=name), model.ERR_NETWORK, retry=True)
    if any(part in low for part in ("did not respond", "could not connect", "did not open",
                                    "video connection", "timed out", "unreachable")):
        return Problem(tr("{name} does not answer. Is it on, and in the same network as this PC?", name=name),
                       model.ERR_NETWORK, retry=True)
    if any(part in low for part in ("screen capture", "capture pipeline", "encoder pipeline", "encoder ended",
                                    "picture stopped")):
        return Problem(tr("The picture of the screen stopped."), retry=True)
    return Problem(tr("Something went wrong: {text}", text=text), retry=True)


# --------------------------------------------------------------------------- what to send
@dataclass(frozen=True)
class Source:
    """What a device is to show, as it is on the desktop now."""
    kind: str                                # "screen" | "window"
    handle: int                              # HMONITOR or HWND
    width: int
    height: int
    device: str = ""                         # \\.\DISPLAYn
    rect: Optional[Rect] = None
    title: str = ""


@dataclass(frozen=True)
class Plan:
    spec: StreamSpec
    bitrate_kbps: int
    adaptive: bool = True
    lead_ms: float = 0.0                     # TV only
    sound: bool = False                      # TV only: part of its session, an iPad's comes and goes freely

    def settings(self) -> StreamSettings:
        s = StreamSettings(width=self.spec.width, height=self.spec.height, fps=self.spec.fps,
                           bitrate_kbps=self.bitrate_kbps, hevc=self.spec.hevc, quality=self.spec.quality,
                           show_cursor=self.spec.show_cursor, adaptive_bitrate=self.adaptive)
        if self.lead_ms:
            s.lead_ms = self.lead_ms
        s.sound = self.sound
        return s


def even(value: float) -> int:
    return max(2, int(value) // 2 * 2)


def screen_size(device: Device) -> Tuple[int, int, int]:
    """Width, height and refresh rate of a device's extra screen."""
    if device.kind != IPAD:
        return 1920, 1080, 60
    width, height = (device.width, device.height) if device.width and device.height else (2360, 1640)
    return even(width), even(height), 120 if device.refresh >= 120 else 60


def make_plan(device: Device, source: Source, app: AppSettings, encoder: Any = None) -> Plan:
    """Size, rate and quality from the device's "picture" choice; ``encoder``: encoders.Encoder."""
    lines, fps, mbps, quality, hevc = {
        model.FAST: (1080, min(120, max(60, device.refresh)), 20, "speed", False),
        model.BALANCED: (0, 60, 30, "speed", False),
        model.SHARP: (0, 60, 50, "quality", True),
    }.get(device.picture, (device.max_height, device.fps, device.bitrate_mbps, "balanced", False))
    if device.kind == IPAD:
        width, height = screen_size(device)[:2]             # never more pixels than the device has
        fps = min(fps, max(60, device.refresh))
        hevc = hevc and device.hevc and bool(getattr(encoder, "hevc", False))
    else:
        width, height, fps, hevc = 1920, 1080, min(60, fps), False
    if encoder is not None:
        fps = min(fps, getattr(encoder, "max_fps", 0) or fps)
    width, height = fit_size(source.width, source.height, min(width, LONGEST_SIDE), min(height, LONGEST_SIDE))
    if lines and min(width, height) > lines:                # "lines" = the shorter side, also held upright
        scale = lines / min(width, height)
        width, height = even(round(width * scale)), even(round(height * scale))
    spec = StreamSpec(kind=source.kind, monitor_handle=source.handle if source.kind == "screen" else 0,
                      window_handle=source.handle if source.kind == "window" else 0, width=width,
                      height=height, fps=fps, hevc=hevc, quality=quality,
                      show_cursor=app.show_cursor, encoder=app.encoder)
    return Plan(spec, mbps * 1000, app.adaptive_bitrate,
                float(DELAYS.get(device.delay, DELAYS["normal"])) if device.kind == TV else 0.0,
                device.kind == TV and device.sound)


# --------------------------------------------------------------------------- touching a shared window
class WindowInput:
    """Turns places on the picture into places in the shared window, and lets nothing else through.

    The picture has black bars when the window has another shape.  A finger, pen or button that goes
    down on a bar, or where another program covers the window, is ignored until it is lifted;
    one that began inside is held at the window's edge.  Keys count only while the window has the focus.
    """

    def __init__(self, handle: int, covers: Callable[[int, int], bool], focused: Callable[[], bool]) -> None:
        self.handle = handle
        self._covers, self._focused = covers, focused     # is our window at this point? is it in front?
        self._lock = threading.Lock()
        self._inside: set = set()                         # fingers and "pen" / "pointer" that began inside
        self._outside: set = set()

    def reset(self) -> None:
        with self._lock:
            self._inside.clear()
            self._outside.clear()

    def _place(self, x: int, y: int, window: Rect, width: int, height: int) -> Tuple[int, int, bool]:
        """Position in the window (0..65535, held at its edge) and whether it really was inside."""
        scale = min(width / window[2], height / window[3])
        shown_w, shown_h = window[2] * scale, window[3] * scale
        across = (x / 65535 * width - (width - shown_w) / 2) / shown_w
        down = (y / 65535 * height - (height - shown_h) / 2) / shown_h
        inside = -0.001 <= across <= 1.001 and -0.001 <= down <= 1.001
        across, down = min(1.0, max(0.0, across)), min(1.0, max(0.0, down))
        if inside:
            inside = self._covers(window[0] + min(window[2] - 1, int(across * window[2])),
                                  window[1] + min(window[3] - 1, int(down * window[3])))
        return round(across * 65535), round(down * 65535), inside

    def _accept(self, who: Any, pressed: bool, inside: bool) -> bool:
        """Whether a contact counts, from where it began."""
        if not pressed:
            began = who in self._inside
            self._inside.discard(who)
            self._outside.discard(who)
            return began or inside
        if who not in self._inside and who not in self._outside:
            (self._inside if inside else self._outside).add(who)
        return who in self._inside

    def translate(self, kind: int, payload: bytes, window: Rect, width: int, height: int) -> Optional[bytes]:
        """The message for the injector (whose rectangle is the window), None = drop it."""
        if min(window[2], window[3], width, height) <= 0:
            return None
        try:
            with self._lock:
                return self._translate(kind, payload, window, width, height)
        except (struct.error, IndexError):
            return None

    def _translate(self, kind: int, payload: bytes, window: Rect, width: int, height: int) -> Optional[bytes]:
        if kind == TOUCH:
            fingers, held, listed = [], any(who not in ("pen", "pointer") for who in self._inside), set()
            for index in range(payload[0]):
                finger, phase, x, y = struct.unpack_from("<BBHH", payload, 1 + 6 * index)
                x, y, inside = self._place(x, y, window, width, height)
                listed.add(finger)
                if phase >= 2:                            # lifted: only if we let it go down
                    known = finger in self._inside
                    self._accept(finger, False, False)
                    if known:
                        fingers.append(struct.pack("<BBHH", finger, phase, x, y))
                elif self._accept(finger, True, inside):
                    fingers.append(struct.pack("<BBHH", finger, phase, x, y))
            for who in (self._inside, self._outside):       # lifted without a word
                who -= {finger for finger in who if finger not in ("pen", "pointer") and finger not in listed}
            return bytes([len(fingers)]) + b"".join(fingers) if fingers or held else None
        if kind == PEN:
            phase, buttons, x, y, *rest = struct.unpack_from("<BBHHHbb", payload)
            x, y, inside = self._place(x, y, window, width, height)
            known = "pen" in self._inside
            counts = self._accept("pen", phase in (0, 1), inside)
            if not counts or (phase == 2 and not known):
                phase, rest = 4, [0, 0, 0]                # as if it had left the glass
            return struct.pack("<BBHHHbb", phase, buttons, x, y, *rest)
        if kind == POINTER:
            buttons, _, x, y = struct.unpack_from("<BBHH", payload)
            x, y, inside = self._place(x, y, window, width, height)
            counts = self._accept("pointer", buttons != 0, inside)
            return struct.pack("<BBHH", buttons, 0, x, y) if counts else None
        if kind == SCROLL:
            dx, dy, x, y = struct.unpack_from("<hhHH", payload)
            x, y, inside = self._place(x, y, window, width, height)
            return struct.pack("<hhHH", dx, dy, x, y) if inside else None
        if kind == KEY:
            return payload if payload[2] == 0 or self._focused() else None      # letting go is always fine
        if kind == TEXT:
            return payload if self._focused() else None
        return None


# --------------------------------------------------------------------------- the outside world
class Parts:
    """Everything that touches the PC, the network or a device; tests put their own in place."""

    def pool(self) -> CapturePool:
        return CapturePool()

    def hub(self, **arguments) -> Any:
        from airbridge.ipad.hub import Hub
        return Hub(**arguments)

    def app_sender(self, hub, device_id, settings, open_capture, **arguments) -> Any:
        from airbridge.ipad.sender import AppSender
        return AppSender(hub, device_id, settings, open_capture, **arguments)

    def tv_sender(self, address: str, app: AppSettings, settings, open_capture, **callbacks) -> Any:
        from airbridge.sender.session import SenderIdentity
        from airbridge.sender.streamer import MirrorSender
        return MirrorSender(address, settings, open_capture=open_capture,
                            identity=SenderIdentity(device_id=app.device_id, name=app.sender_name),
                            **callbacks)

    def browser_sender(self, app: AppSettings, settings, open_capture, **callbacks) -> Any:
        from airbridge.ipad.server import BrowserSender
        from airbridge.paths import APP_DIR
        return BrowserSender(settings, open_capture, key=app.ipad_key, cert_file=APP_DIR / "ipad-page.pem",
                             addresses=tuple(self.addresses()), **callbacks)

    def addresses(self) -> List[str]:
        from airbridge.ipad import links
        return [link.address for link in links.current_links()]

    def share(self, **arguments) -> Any:
        from airbridge.ipad.share import Share
        from airbridge.paths import received_folder
        return Share(folder=received_folder, **arguments)

    def injector(self, rect, log) -> Any:
        from airbridge.control import Injector
        return Injector(rect, log)

    def encoder(self, hevc: bool, encoder_id: str, monitor_handle: int = 0) -> Any:
        """The encoder to use, None when that is not known.  Raises NoEncoder."""
        try:
            from airbridge import encoders
        except ImportError:
            return None
        try:
            return encoders.choose(hevc, encoder_id, monitor_handle or None)
        except encoders.NoEncoder:
            if not hevc:
                raise
        return encoders.choose(False, encoder_id, monitor_handle or None)

    def virtual_display(self) -> Any:
        from airbridge.vdisplay import VirtualDisplay
        return VirtualDisplay()

    def screens_in_use(self) -> bool:
        from airbridge import vdisplay
        return vdisplay.screens_in_use()

    def modes_missing(self, modes) -> list:
        from airbridge import vdisplay
        return vdisplay.modes_missing(modes)

    def add_modes(self, modes) -> bool:
        from airbridge import vdisplay
        return vdisplay.add_modes(modes)

    def monitors(self) -> list:
        from airbridge.displays import list_monitors
        return list_monitors()

    def set_position(self, device: str, x: int, y: int) -> bool:
        from airbridge import displays
        return displays.set_position(device, x, y)

    def set_scale(self, device: str, percent: int) -> bool:
        from airbridge import displays
        return displays.set_scale(device, percent)

    def find_window(self, key: str) -> Any:
        from airbridge import windows
        return windows.find_window(key)

    def window_rect(self, handle: int) -> Optional[Rect]:
        from airbridge import windows
        return windows.window_rect(handle)

    def window_open(self, handle: int) -> bool:
        from airbridge import windows
        return windows.is_open(handle)

    def window_at(self, handle: int, x: int, y: int) -> bool:
        """True when the program of window ``handle`` is what one would touch at this point."""
        import ctypes.wintypes as wt
        user32 = _user32()
        return _same_program(user32, handle, user32.WindowFromPoint(wt.POINT(x, y)))

    def window_focused(self, handle: int) -> bool:
        user32 = _user32()
        return _same_program(user32, handle, user32.GetForegroundWindow())

    def scan(self, known: List[str]) -> list:
        from airbridge import discovery
        return discovery.scan(known_hosts=known)

    def tv_paired(self, address: str) -> bool:
        from airbridge.sender.pairing import load_credentials
        return bool(load_credentials(address))

    def forget_tv(self, address: str) -> None:
        from airbridge.sender.pairing import forget_credentials
        forget_credentials(address)


def _user32() -> Any:
    import ctypes
    import ctypes.wintypes as wt
    user32 = ctypes.WinDLL("user32")
    user32.WindowFromPoint.argtypes, user32.WindowFromPoint.restype = [wt.POINT], wt.HWND
    user32.GetForegroundWindow.restype = wt.HWND
    user32.GetAncestor.argtypes, user32.GetAncestor.restype = [wt.HWND, wt.UINT], wt.HWND
    user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    return user32


def _same_program(user32: Any, ours: int, other: Optional[int]) -> bool:
    """The window itself, or a menu or dialog of the same program, but not its other windows.

    All Store apps' frames belong to one process, and so do the taskbar and every Explorer window.
    """
    import ctypes
    import ctypes.wintypes as wt
    from airbridge import windows
    if not other:
        return False
    root = user32.GetAncestor(other, 2) or other         # GA_ROOT; also right for Store apps' frames
    if root == ours:
        return True
    ids = []
    for handle in (ours, other):
        process = wt.DWORD(0)
        user32.GetWindowThreadProcessId(handle, ctypes.byref(process))
        ids.append(process.value)
    return bool(ids[0]) and ids[0] == ids[1] and not windows.stands_alone(root)


# --------------------------------------------------------------------------- one device
class Run:
    """What is going on with one device.  Fields are guarded by the manager's lock; the objects that do
    the work (sender, display, injector) are started and stopped only by the device's worker."""

    def __init__(self, device_id: str) -> None:
        self.id = device_id
        self.thread: Optional[threading.Thread] = None
        self.seq = 0                         # changes with everything the worker should look at
        # what is wanted
        self.wanted = False
        self.epoch = 0
        self.paused = False
        self.hold = False                    # stopped by a person, or given up: no auto-connect
        self.auto_due = False                # its app was just opened
        self.asked_here = False              # connected by the person at this PC, who can answer Windows
        # what is shown
        self.state = CONNECTING              # counts only while wanted
        self.detail = ""
        self.history = History()             # since it was connected; stays readable afterwards
        self.stats_at = 0.0
        self.error: Optional[Problem] = None
        self.route = ""
        self.stats = Stats()
        self.kbps = 0                        # what the encoder makes at the moment
        self.live_since = 0.0                # since the person connected it ...
        self.steady_since = 0.0              # ... and since the last interruption
        # what is there
        self.token: Optional[object] = None
        self.sender: Any = None
        self.broken = False                  # the sender ended by itself
        self.renew = False                   # it was switched off and on again before the worker noticed
        self.failure: Any = None             # why, until the worker has dealt with it
        self.failures = 0
        self.retry_at = 0.0
        self.plan: Optional[Plan] = None
        self.no_sound = False                # a TV: its sessions with sound ended early, so it gets the picture alone
        self.picture: Any = None             # counts towards MAX_PICTURES
        self.source: Optional[Source] = None
        self.window = ""                     # Device.window the source was found with
        self.sound: Optional[bool] = None
        self.injector: Any = None
        self.window_input: Optional[WindowInput] = None
        self.display: Any = None
        self.size: Tuple[int, int, int] = (0, 0, 0)          # asked for the extra screen
        self.changed_at = -100.0                             # the picture was changed under its sender
        self.placed: Optional[Tuple[int, int]] = None        # where it was after we put it there
        self.position: Optional[List[int]] = None            # Device.position / scale last applied
        self.scale = -1
        self.missing = 0
        self.changed_ticks = 0
        # iPad app
        self.presence: Any = None
        self.unknown = False                 # its app says that it is not paired with this PC
        self.away_since: Optional[float] = None
        self.new_size: Optional[Tuple[int, int]] = None
        self.size_at = 0.0
        self.told: Optional[dict] = None                     # STATE sent last
        self.shared: Optional[Tuple[bool, bool]] = None      # what Share was told last


class _HubEvents:
    """hub.Events: called on the hub's threads, so everything here returns at once."""

    def __init__(self, manager: "DeviceManager") -> None:
        self._manager = manager

    def presence_changed(self) -> None:
        self._manager._look_at_presence()

    def request(self, device_id: str, message: dict) -> None:
        self._manager._request(device_id, message)

    def input(self, device_id: str, kind: int, payload: bytes) -> None:
        self._manager._input(device_id, kind, payload)

    def size(self, device_id: str, width: int, height: int) -> None:
        self._manager._size(device_id, width, height)

    def paired(self, device_id: str, presence: Any, secret: bytes) -> None:
        self._manager._paired(device_id, presence, secret)

    def share(self, device_id: str, message: Any) -> bool:
        return self._manager.share.message(device_id, message)

    def share_link(self, device_id: str, up: bool) -> None:
        self._manager.share.link(device_id, up)


class DeviceManager:
    def __init__(self, app: AppSettings, on_change: Callable[[], None] = lambda: None,
                 on_message: Callable[[str], None] = lambda text: None, *,
                 parts: Optional[Parts] = None) -> None:
        self.app = app
        self._on_change, self._on_message = on_change, on_message
        self._parts = parts or Parts()
        self._pool = self._parts.pool()
        self._lock = threading.RLock()
        self._saving = threading.Lock()      # so that an older copy is never written over a newer one
        self._screens = threading.Lock()     # held while one extra screen comes, goes or changes its size
        self._runs: Dict[str, Run] = {}
        self._closing = False
        self._hub: Any = None
        self._secrets: Dict[str, bytes] = {d.id: settings_mod.unseal(d.secret)
                                         for d in app.devices if d.secret}
        self._tvs: Dict[str, Any] = {}       # address -> discovery.Receiver, from the last look around
        self._tv_paired: Dict[str, bool] = {}
        self._sizes_refused = False          # Windows' question about new screen sizes was answered with No
        self._addresses: List[str] = []
        self.scanning = False
        self._next_scan = 0.0
        # for the "airbridge-devices" thread
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._changed = self._presence_due = self._unsaved = False
        self._messages: List[str] = []
        self._arrived: Dict[str, List[str]] = {}             # names of files from iPads, to be told together
        self.on_clipboard: Callable[[str, bytes], None] = lambda kind, data: None    # "text" | "image" from an iPad
        self.share = self._parts.share(send=self._send_share, clip=self._clip_came, arrived=self._file_came,
                                       changed=self._notify, log=lambda message: log.info("%s", message))

    # ================================================================== asked by the window
    def start_services(self) -> None:
        """Begin looking for devices and connect those that are ready."""
        for device in list(self.app.devices):
            if device.kind == IPAD:
                self._match_sharing(device.id)
        with self._lock:
            if self._thread is not None or self._closing:
                return
            self._thread = threading.Thread(target=self._watch, name="airbridge-devices", daemon=True)
            self._thread.start()
        try:
            hub = self._parts.hub(pc_id=self.app.pc_id, pc_name=self.app.pc_name, secrets=self._hub_secrets,
                                  addresses=self._hub_addresses, events=_HubEvents(self),
                                  log=lambda message: log.info("%s", message))
            hub.start()
            with self._lock:
                self._hub = hub
        except Exception:  # noqa: BLE001
            log.exception("the connection to iPads could not be set up")
            self._message(tr("AirBridge can't look for iPads right now. Restart it to try again."))
        self._look_at_presence()
        if any(d.kind == TV for d in self.app.devices):
            self.rescan()
        if self.app.browser_enabled:
            self._enable_browser(True)

    def shutdown(self, wait: float = 12.0) -> None:
        """Stop everything and unplug every extra screen; returns when that is done."""
        with self._lock:
            self._closing = True
            for run in self._runs.values():
                self._end(run)
            workers = [run.thread for run in self._runs.values() if run.thread is not None]
        deadline = time.monotonic() + wait
        for worker in workers:
            if worker is not threading.current_thread():
                worker.join(max(0.1, deadline - time.monotonic()))
        hub, self._hub = self._hub, None
        if hub is not None:
            try:
                hub.stop()
            except Exception:  # noqa: BLE001
                log.exception("the connection to iPads did not end properly")
        self.share.close()
        self._wake.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(3.0)
        self._pool.close()
        self._save()

    def views(self) -> List[DeviceView]:
        with self._lock:
            return [self._view(device) for device in self.app.devices
                    if device.kind != BROWSER or self.app.browser_enabled]

    def view(self, device_id: str) -> Optional[DeviceView]:
        with self._lock:
            device = self._device(device_id)
            return self._view(device) if device is not None else None

    def found(self) -> List[Found]:
        """Devices in reach that have not been added."""
        hub = self._hub
        try:
            ipads = list(hub.unpaired()) if hub is not None else []
        except Exception:  # noqa: BLE001
            log.exception("asking for new iPads failed")
            ipads = []
        with self._lock:
            known = {device.id for device in self.app.devices}
            tvs = [Found(f"tv:{r.address}", TV, r.name, r.address, _tv_model(r)) for r in self._tvs.values()
                   if getattr(r, "supports_mirroring", True)]
        # The hub lists a known iPad only when that one has forgotten this PC: it can be paired again.
        return ipads + [item for item in tvs if item.id not in known]

    def rescan(self) -> None:
        """Look for Apple TVs now (iPads announce themselves)."""
        with self._lock:
            if self.scanning or self._closing:
                return
            self.scanning = True
            self._next_scan = time.monotonic() + RESCAN
            known = [device.address for device in self.app.devices if device.kind == TV and device.address]
        self._notify()
        threading.Thread(target=self._scan, args=(known,), name="airbridge-scan", daemon=True).start()

    def connect(self, device_id: str) -> None:
        self._connect(device_id, here=True)

    def disconnect(self, device_id: str) -> None:
        with self._lock:
            run = self._runs.get(device_id)
            if run is None:
                return
            run.hold, run.error, injector = True, None, run.injector
            self._end(run)
        self._let_go(run, injector)                  # at once; the worker may be busy
        self._notify()

    def stop_all(self) -> None:
        with self._lock:
            active = [run.id for run in self._runs.values() if run.wanted]
        for device_id in active:
            self.disconnect(device_id)

    @property
    def paused(self) -> bool:
        with self._lock:
            return any(run.wanted and run.paused for run in self._runs.values())

    def pause_all(self, on: bool) -> None:
        """Stop sending pictures but keep the extra screens and everything on them."""
        held = []
        with self._lock:
            for run in self._runs.values():
                if run.wanted and run.paused != on:
                    run.paused = on
                    held.append((run, run.injector))
                    run.failures, run.retry_at = 0, 0.0
                    if not on:
                        run.state, run.detail, run.renew = CONNECTING, "", True
                    self._kick(run)
        for run, injector in held:
            self._let_go(run, injector)
        self._notify()

    def update(self, device_id: str, **changes) -> None:
        """Change a device's own choices; a running picture follows, and restarts only if it must."""
        if {"id", "kind", "secret"} & set(changes):
            raise ValueError("a device keeps its id, kind and secret")
        good = {name: settings_mod.check_field(name, value) for name, value in changes.items()}
        with self._lock:
            device = self._device(device_id)
            if device is None or all(getattr(device, name) == value for name, value in good.items()):
                return
            self._put(replace(device, **good))
            run = self._runs.get(device_id)
            if run is not None and "sound" in good and good["sound"] != device.sound:
                run.no_sound = False                 # switched off and on, it gets another chance, however quickly
            if run is not None and run.wanted:
                self._kick(run)
            injector = run.injector if run is not None and good.get("touch") is False else None
        if run is not None:
            self._let_go(run, injector)
        if device.kind == IPAD:
            self._match_sharing(device_id)
        self._notify(save=True)

    def forget(self, device_id: str) -> None:
        if device_id == BROWSER:
            self.update_app(browser_enabled=False)
            return
        self.disconnect(device_id)
        with self._lock:
            device = self._device(device_id)
            if device is None:
                return
            self.app.devices = [d for d in self.app.devices if d.id != device_id]
            self._secrets.pop(device_id, None)
            self._arrived.pop(device_id, None)
            self.share.forget(device_id)
            run = self._runs.get(device_id)
            if run is not None:
                run.shared = None
            if run is not None and run.thread is None:
                del self._runs[device_id]                    # otherwise its worker does it at the end
        if device.kind == TV:
            self._tv_paired.pop(device.address, None)
            try:
                self._parts.forget_tv(device.address)
            except OSError:
                log.exception("the pairing with a TV could not be removed")
        else:
            forget = getattr(self._hub, "forget", None)      # drops an open connection, if the hub can
            if forget is not None:
                forget(device_id)
        self._save()
        self._notify()

    # ---- clipboard and files
    def send_files(self, device_id: str, paths: List[str]) -> None:
        self.share.send_files(device_id, paths)

    def cancel_transfer(self, device_id: str, number: int) -> None:
        self.share.cancel(device_id, number)

    def clear_transfers(self, device_id: str) -> None:
        self.share.clear(device_id)

    def _clipboard_goes_to(self) -> List[str]:
        with self._lock:
            return [d.id for d in self.app.devices if d.kind == IPAD and d.share_out and d.id in self._runs
                    and self._runs[d.id].wanted and self._runs[d.id].state == LIVE and not self._runs[d.id].paused]

    def wants_clipboard(self) -> bool:
        """Whether something that is copied now goes anywhere: only then is the clipboard read at all."""
        return bool(self._clipboard_goes_to())

    def copied(self, kind: str, make: Callable[[], bytes]) -> None:
        """Something was copied on this PC.  ``make`` gives UTF-8 text or a PNG, on another thread."""
        for device_id in self._clipboard_goes_to():
            self.share.send_clip(device_id, kind, make)

    def _send_share(self, device_id: str, message: bytes, bulk: bool) -> None:
        hub = self._hub
        if hub is not None:
            hub.send_share(device_id, message, bulk)

    def _clip_came(self, device_id: str, kind: str, data: bytes) -> None:
        with self._lock:
            device = self._device(device_id)
            allowed = device is not None and device.share_in
        if allowed:
            self.on_clipboard(kind, data)

    def _file_came(self, device_id: str, path: Any) -> None:
        with self._lock:
            self._arrived.setdefault(device_id, []).append(path.name)

    def _match_sharing(self, device_id: str) -> None:
        """Tell the Share about the switches, before anything else can happen with this iPad."""
        with self._lock:
            device, run = self._device(device_id), self._run(device_id)
            wanted = (device.share_out, device.share_in) if device is not None else (False, False)
            if run.shared == wanted:
                return
            run.shared = wanted
            self.share.allow(device_id, *wanted)

    def pair_ipad(self, found_id: str) -> Any:
        if self._hub is None:
            raise RuntimeError("the connection to iPads is not running")
        return self._hub.pair(found_id)

    def add_tv(self, address: str, name: str, model: str = "") -> None:      # noqa: A002
        """A TV that has just been paired (its credentials are stored already)."""
        device_id = f"tv:{address}"
        self._check_paired(address)
        with self._lock:
            device = self._device(device_id)
            if device is None:
                self._put(Device(device_id, TV, name or "Apple TV", model, address, show=MIRROR, auto=False,
                                 width=1920, height=1080))
            else:
                self._put(replace(device, name=name or device.name, model=model or device.model))
            self._run(device_id).error = None
        self._save()
        self._notify()

    def update_app(self, **changes) -> None:
        known = AppSettings.__dataclass_fields__
        for name in changes:
            if name not in known or name in ("devices", "version"):
                raise ValueError(f"no setting {name!r}")
        with self._lock:
            before = {name: getattr(self.app, name) for name in changes}
            for name, value in changes.items():
                setattr(self.app, name, value)
            if any(before[name] != changes[name] for name in ("encoder", "show_cursor", "adaptive_bitrate")
                   if name in changes):
                for run in self._runs.values():
                    if run.wanted:
                        self._kick(run)
        if "browser_enabled" in changes and before["browser_enabled"] != changes["browser_enabled"]:
            self._enable_browser(bool(changes["browser_enabled"]))
        self._notify(save=True)

    def browser_info(self) -> Optional[Dict[str, str]]:
        """What to open in Safari; None while the page is off or the PC is in no network."""
        with self._lock:
            if not self.app.browser_enabled or not self._addresses:
                return None
            run = self._runs.get(BROWSER)
            code = str(getattr(run.sender, "code", "") or "") if run is not None else ""
            address = f"{self._addresses[0]}:{_browser_port()}"
            return {"url": f"http://{address}/?k={self.app.ipad_key}", "address": address, "code": code}

    def network_load(self) -> Tuple[float, str]:
        """Mbit/s going out now, and a sentence when that is more than the network takes."""
        with self._lock:
            live = [run for run in self._runs.values()
                    if run.wanted and run.state == LIVE and run.plan is not None]
            sending = sum(run.stats.mbps for run in live)
            on_air = [run for run in live if run.route != "Cable"]
            planned = sum(run.plan.bitrate_kbps for run in on_air) / 1000
            slowed = [run for run in on_air if run.kbps and run.kbps < 0.6 * run.plan.bitrate_kbps]
            slowed_names = ", ".join(self._name(run.id) for run in slowed)
        if slowed_names:
            return sending, tr("The network is too slow for {names}. Choose \"Fastest\", or use the cable.",
                               names=slowed_names)
        if planned > 100:
            return sending, tr("These pictures need up to {mbps} Mbit/s together. If one stutters, choose "
                               "\"Fastest\" or use the cable.", mbps=round(planned))
        return sending, ""

    # ================================================================== small helpers (lock held)
    def _device(self, device_id: str) -> Optional[Device]:
        return next((d for d in self.app.devices if d.id == device_id), None)

    def _name(self, device_id: str) -> str:
        device = self._device(device_id)
        return device.name if device is not None else device_id

    def _put(self, device: Device) -> None:
        """Replace a device (or add it).  Views hold the old object, so it is never changed itself."""
        devices = list(self.app.devices)
        for index, old in enumerate(devices):
            if old.id == device.id:
                devices[index] = device
                break
        else:
            devices.append(device)
        self.app.devices = devices

    def _run(self, device_id: str) -> Run:
        run = self._runs.get(device_id)
        if run is None:
            run = self._runs[device_id] = Run(device_id)
        return run

    def _kick(self, run: Run) -> None:
        """Have the worker look again."""
        run.seq += 1
        if run.thread is None:
            run.thread = threading.Thread(target=self._work, args=(run,), name=f"airbridge-{run.id}",
                                          daemon=True)
            run.thread.start()

    def _end(self, run: Run) -> None:
        run.epoch += 1
        run.wanted = run.paused = run.auto_due = False
        run.retry_at, run.failure = 0.0, None
        self._kick(run)

    def _wanted(self, run: Run, epoch: int) -> bool:
        with self._lock:
            return run.wanted and run.epoch == epoch and not self._closing

    def _view(self, device: Device) -> DeviceView:
        run = self._runs.get(device.id)
        paired = (bool(device.secret) if device.kind == IPAD else
                  device.kind != TV or self._tv_paired.get(device.address, True))
        view = DeviceView(device, paired=paired)
        if run is not None and run.history.seconds:
            view.history = replace(run.history)
        presence = run.presence if run is not None else None
        view.can_share = bool(getattr(presence, "share", 0)) and not getattr(presence, "old", False)
        view.transfers = self.share.view(device.id) if device.kind == IPAD else ()
        if run is not None and run.wanted:
            view.state, view.detail, view.route = run.state, run.detail, run.route
            view.stats, view.live_since = run.stats, run.live_since
            if run.source is not None:
                view.screen = run.source.device
                view.rect = run.source.rect if device.show == EXTEND and run.display is not None else None
        elif presence is not None and getattr(presence, "old", False):
            view.state, view.error_kind = ERROR, model.ERR_UPDATE
            view.detail = tr("The AirBridge app on it is too old. Install the new one.")
        elif run is not None and run.unknown:
            view.state, view.error_kind, view.paired = ERROR, model.ERR_UNPAIRED, False
            view.detail = tr("This iPad has forgotten this PC. Pair it again.")
        elif run is not None and run.error is not None:
            view.state, view.detail, view.error_kind = ERROR, run.error.text, run.error.kind
        elif device.kind == IPAD:
            view.state = READY if presence is not None else OFFLINE
            view.detail = "" if presence is not None else tr("Open AirBridge on the iPad.")
        elif device.kind == TV:
            view.state = READY if device.address in self._tvs else OFFLINE
            if view.state == OFFLINE:
                view.detail = (tr("Looking for it...") if self.scanning
                               else tr("Not found. Is it switched on?"))
        else:
            view.state = READY
        if presence is not None and not view.route:
            view.route = presence.route
        return view

    def _notify(self, save: bool = False) -> None:
        with self._lock:                             # _tell_window reads and clears it in two steps
            self._changed = True
            if save:
                self._unsaved = True
        self._wake.set()

    def _message(self, text: str) -> None:
        with self._lock:
            self._messages.append(text)
        self._wake.set()

    def _save(self) -> None:
        with self._saving:
            with self._lock:
                self._unsaved = False
                snapshot = replace(self.app)         # devices are replaced, never changed
            try:
                settings_mod.save(snapshot)
            except OSError:
                log.exception("the settings could not be saved")

    # ================================================================== starting and stopping
    def _connect(self, device_id: str, here: bool, automatic: bool = False) -> None:
        with self._lock:
            device = self._device(device_id)
            unseen = device_id not in self._runs or self._runs[device_id].presence is None
        if device is not None and device.kind == TV:
            self._check_paired(device.address)
        elif device is not None and device.kind == IPAD and unseen:
            self._presence_due = True                # it may have come this very moment
            self._read_presence()
        with self._lock:
            device = self._device(device_id)
            if device is None or self._closing:
                return
            run = self._run(device_id)
            if automatic and (run.wanted or run.hold):
                return                               # the person was quicker
            if run.wanted:
                if run.paused:
                    run.paused, run.state, run.detail, run.renew = False, CONNECTING, "", True
                    self._kick(run)
                elif run.retry_at:
                    run.retry_at = 0.0
                    self._kick(run)
            else:
                run.error = self._obstacle(device, run)
                if run.error is None:
                    run.epoch += 1
                    run.wanted, run.asked_here = True, here
                    run.hold = run.paused = run.auto_due = False
                    run.state, run.detail, run.renew = CONNECTING, "", True
                    run.route = self._route(device, run)
                    run.stats, run.kbps, run.live_since = Stats(), 0, 0.0
                    run.history, run.stats_at = History(), 0.0
                    run.failures, run.retry_at, run.failure = 0, 0.0, None
                    self.app.last_device = device_id
                    self._kick(run)
        self._notify(save=True)

    def _obstacle(self, device: Device, run: Run) -> Optional[Problem]:
        """Why a device cannot be connected at all, before anything is tried."""
        if device.kind == IPAD:
            if run.presence is None:
                return Problem(tr("Open AirBridge on {name} first.", name=device.name), model.ERR_NETWORK)
            if getattr(run.presence, "old", False):
                return Problem(tr("The AirBridge app on it is too old. Install the new one."),
                               model.ERR_UPDATE)
        elif device.kind == TV and not self._tv_paired.get(device.address, True):
            return Problem(tr("{name} has to be paired with this PC first.", name=device.name),
                           model.ERR_UNPAIRED)
        if sum(other.wanted for other in self._runs.values()) >= MAX_DEVICES:
            return Problem(tr("{count} devices can be connected at once. Disconnect one first.",
                              count=MAX_DEVICES))
        return None

    @staticmethod
    def _route(device: Device, run: Run) -> str:
        if device.kind == IPAD:
            return run.presence.route if run.presence is not None else run.route
        return "AirPlay" if device.kind == TV else "Safari"

    def _enable_browser(self, on: bool) -> None:
        if not on:
            self.disconnect(BROWSER)
            return
        with self._lock:
            if self._device(BROWSER) is None:
                self._put(Device(BROWSER, BROWSER, tr("Safari page"), show=MIRROR, picture=model.FAST))
            if self._thread is None:
                return                               # start_services() connects it
        try:
            self._addresses = self._parts.addresses()
        except OSError:
            log.exception("could not read this PC's addresses")
        self._connect(BROWSER, here=False)

    # ================================================================== a device's worker
    def _work(self, run: Run) -> None:
        while True:
            with self._lock:
                seq, epoch = run.seq, run.epoch
                device = self._device(run.id)
                wanted = run.wanted and not self._closing and device is not None
                failure, run.failure = run.failure, None
                renew, run.renew = run.renew, False
                paused = run.paused
                waiting = bool(run.retry_at) and not paused
            try:
                if not wanted:
                    self._tear_down(run)
                elif renew and not paused and run.sender is not None:
                    self._drop_sender(run)           # its state was reported to the time before
                    continue
                elif failure is not None and not paused:
                    self._failed(run, epoch, device, failure)
                    continue
                elif not waiting:
                    self._apply(run, epoch, device, paused)
            except NoLongerWanted:
                continue                             # epoch or wanted changed: look again
            except Exception as exc:  # noqa: BLE001
                if not isinstance(exc, (Problem, VirtualDisplayError)):
                    log.exception("%s: could not start or change the picture", run.id)
                if wanted:
                    self._failed(run, epoch, device, exc)
                    continue
            with self._lock:
                if run.seq == seq:
                    run.thread = None
                    if self._device(run.id) is None and self._runs.get(run.id) is run:
                        del self._runs[run.id]
                    break
        self._notify()

    def _failed(self, run: Run, epoch: int, device: Device, error: Any) -> None:
        """Decide whether to try again by itself, and how the person hears about it."""
        problem = explain(error, device.name)
        log.warning("%s: %s", run.id, error)
        plan = run.plan
        self._drop_sender(run)
        with self._lock:
            if run.epoch != epoch or not run.wanted:
                return
            now = time.monotonic()
            if (plan is not None and plan.sound and run.live_since > 0 and run.steady_since > 0
                    and now - run.steady_since < STEADY and problem.kind != model.ERR_ENCODER):
                # Sound may be why, whatever the TV says, even that somebody there ended it.  Once more without.
                run.no_sound = problem.retry = True
            if now - run.changed_at < 3.0 and problem.retry:
                run.changed_at = -100.0              # its screen changed size under it: just start again
                self._kick(run)
                return
            again = (problem.retry and run.failures < len(RETRIES)
                     and (device.kind != TV or run.live_since > 0))
            if again:
                run.retry_at = now + RETRIES[run.failures]
                run.failures += 1
                run.state, run.detail = CONNECTING, tr("{problem} Trying again...", problem=problem.text)
                self._kick(run)
            else:
                run.error, run.hold = problem, True
                self._end(run)
        self._notify()

    def _apply(self, run: Run, epoch: int, device: Device, paused: bool) -> None:
        """Make what is there match what the device should show."""
        if paused:
            self._drop_injector(run)
            self._drop_sender(run, reason="paused")
            self._state(run, epoch, PAUSED, "")
            return
        if run.broken:
            self._drop_sender(run)
        if device.show == EXTEND:
            self._reserve(run, ("extend", run.id))
            self._send(run, epoch, device, self._extra_screen(run, epoch, device))
        else:
            # First the picture, then the extra screen it showed: the device never sees nothing.
            self._send(run, epoch, device, self._other_source(run, device))
            self._drop_display(run)
        self._match_injector(run, device)

    def _state(self, run: Run, epoch: int, state: str, detail: str) -> None:
        with self._lock:
            if run.epoch != epoch or not run.wanted:
                return
            run.state, run.detail = state, detail
        self._notify()

    def _reserve(self, run: Run, picture: Any) -> None:
        """Count a picture before anything is built for it.  Raises when there are too many."""
        with self._lock:
            others = {other.picture for other in self._runs.values()
                      if other is not run and other.picture is not None}
            if picture not in others and len(others) >= MAX_PICTURES:
                raise Problem(tr("{count} different pictures can be sent at once. Let two devices show the "
                                 "same, or disconnect one.", count=MAX_PICTURES))
            run.picture = picture

    # ------------------------------------------------------------------ where the picture comes from
    def _extra_screen(self, run: Run, epoch: int, device: Device) -> Source:
        size = screen_size(device)
        if run.display is None:
            self._state(run, epoch, CONNECTING, tr("Adding the extra screen..."))
            self._learn_sizes(run, epoch, size)
        with self._screens:
            if run.display is not None and run.size != size:
                run.changed_at = time.monotonic()
                try:
                    run.display.resize(*size)        # windows on it stay on it
                    run.scale, run.placed = -1, None
                except Exception:  # noqa: BLE001
                    log.exception("%s: changing the extra screen's size failed; making a new one", run.id)
                    self._unplug(run)
                run.size = size
                run.changed_at = time.monotonic()
            if run.display is None:
                display = self._parts.virtual_display()
                display.create(*size, wanted=lambda: self._wanted(run, epoch))
                with self._lock:
                    run.display, run.size, run.missing = display, size, 0
                    run.scale, run.position, run.placed = -1, None, None
            monitor = self._place(run, device)
        with self._lock:                             # the size it really got, not the one asked for
            run.source = Source("screen", monitor.handle, monitor.width, monitor.height, monitor.device,
                                (monitor.x, monitor.y, monitor.width, monitor.height), tr("Extra screen"))
            return run.source

    def _place(self, run: Run, device: Device) -> Any:
        """Scaling and position of the extra screen; returns the monitor as it is afterwards."""
        name = run.display.monitor.device
        try:
            if run.scale != device.scale:
                run.scale = device.scale
                if device.scale or device.kind == IPAD:
                    self._parts.set_scale(name, device.scale)        # 0 = what suits its size
            if device.position is not None and run.position != device.position:
                run.position = list(device.position)
                self._parts.set_position(name, *device.position)
                run.placed = None
        except Exception:  # noqa: BLE001
            log.exception("%s: scaling or position could not be set", run.id)
        monitor = self._monitor(name) or run.display.monitor
        if run.placed is None:
            run.placed = (monitor.x, monitor.y)      # Windows may have shifted it until it touched another
        return monitor

    def _learn_sizes(self, run: Run, epoch: int, size: Tuple[int, int, int]) -> None:
        """Teach the display driver the sizes of all our iPads at once; Windows asks for permission.

        Only when the person at this PC pressed Connect, and never again after a No.
        """
        with self._lock:
            if not run.asked_here or self._sizes_refused:
                return
            # One impossible size (an iPad's narrow Split View) would have all of them refused.
            wanted = [mode for mode in [size] + [screen_size(d) for d in self.app.devices
                                                 if d.kind == IPAD and d.width and d.height]
                      if mode_possible(mode)]
        if size not in wanted:
            return
        try:
            if not self._parts.modes_missing([size]) or self._parts.screens_in_use():
                return                               # the driver learns only while no extra screen is there
            self._state(run, epoch, CONNECTING, tr(
                "Windows asks once for permission to add this screen size."))
            if not self._parts.add_modes(list(dict.fromkeys(wanted))):
                self._sizes_refused = True
                log.info("%s: %dx%d@%d is not available; using the nearest size", run.id, *size)
        except Exception:  # noqa: BLE001  (the nearest size will do)
            self._sizes_refused = True
            log.exception("the extra screen sizes could not be added")
        self._state(run, epoch, CONNECTING, tr("Adding the extra screen..."))

    def _other_source(self, run: Run, device: Device) -> Source:
        old = run.source if run.sender is not None else None
        if device.show == WINDOW:
            source = self._window_source(run, device, old)
        else:
            monitors = self._parts.monitors()
            chosen = next((m for m in monitors if m.device.lower() == device.monitor.lower()), None)
            chosen = chosen or next((m for m in monitors if m.primary), None) or next(iter(monitors), None)
            if chosen is None:
                raise Problem(tr("This PC has no screen that could be shown."), retry=True)
            handle = chosen.handle
            if old and (old.device, old.width, old.height) == (chosen.device, chosen.width, chosen.height):
                handle = old.handle          # Windows may number monitors anew; the running picture is fine
            source = Source("screen", handle, chosen.width, chosen.height, chosen.device,
                            (chosen.x, chosen.y, chosen.width, chosen.height), getattr(chosen, "label", ""))
        with self._lock:
            run.source, run.missing = source, 0
        return source

    def _window_source(self, run: Run, device: Device, old: Optional[Source]) -> Source:
        if not device.window:
            raise Problem(tr("Choose the window to show."))
        if old is not None and old.kind == "window" and run.window == device.window \
                and self._parts.window_open(old.handle):
            handle, title = old.handle, old.title
        else:
            old = None
            window = self._parts.find_window(device.window)
            if window is None:
                raise Problem(tr("The window is not open. Open it, or choose another one."))
            handle, title = window.handle, window.title
        rect = self._parts.window_rect(handle)
        if rect is None and old is not None:
            rect = old.rect                  # minimised for now
        if rect is None:
            raise Problem(tr("The window is minimised. Bring it back and connect again."))
        run.window = device.window
        return Source("window", handle, rect[2], rect[3], "", rect, title)

    # ------------------------------------------------------------------ the sender
    def _send(self, run: Run, epoch: int, device: Device, source: Source) -> None:
        plan = make_plan(device, source, self.app, self._parts.encoder(
            device.kind == IPAD and device.picture == model.SHARP and device.hevc, self.app.encoder,
            source.handle if source.kind == "screen" else 0))
        picture = ("extend", run.id) if device.show == EXTEND else plan.spec
        self._reserve(run, picture)
        if not self._wanted(run, epoch):
            raise NoLongerWanted("stopped")
        if not device.sound:
            run.no_sound = False                     # a session that ended meanwhile may have set it
        elif run.no_sound:
            plan = replace(plan, sound=False)
        old = run.plan
        if run.sender is not None and old is not None:
            if replace(plan, bitrate_kbps=0) == replace(old, bitrate_kbps=0):
                if plan.bitrate_kbps != old.bitrate_kbps:
                    self._set_bitrate(run, device, plan)
            elif device.kind == IPAD:
                self._reconfigure(run, plan)
            else:
                self._drop_sender(run)
        if run.sender is None:
            self._reserve(run, picture)              # dropping the old one gave its place back
            self._start_sender(run, epoch, device, plan)
        if device.kind == IPAD and run.sound != device.sound:
            run.sound = device.sound
            run.sender.set_sound(device.sound)

    def _reconfigure(self, run: Run, plan: Plan) -> None:
        run.changed_at = time.monotonic()
        with self._lock:
            run.plan = plan
        run.sender.reconfigure(plan.settings(), self._opener(plan))

    def _set_bitrate(self, run: Run, device: Device, plan: Plan) -> None:
        change = getattr(run.sender, "set_bitrate", None)
        if change is not None:
            with self._lock:
                run.plan = plan
            change(plan.bitrate_kbps)
        elif device.kind == IPAD:
            self._reconfigure(run, plan)
        else:
            self._drop_sender(run)

    def _opener(self, plan: Plan) -> Callable[[], Any]:
        return lambda: self._pool.open(plan.spec, plan.bitrate_kbps)

    def _start_sender(self, run: Run, epoch: int, device: Device, plan: Plan) -> None:
        token = object()
        callbacks = dict(on_state=lambda state, error=None: self._sender_state(run, token, state, error),
                         on_stats=lambda stats: self._sender_stats(run, token, stats),
                         log=lambda message: log.info("%s: %s", run.id, message))
        settings, opener = plan.settings(), self._opener(plan)
        if device.kind == IPAD:
            sender = self._parts.app_sender(self._hub, device.id, settings, opener,
                                            open_audio=self._pool.open_audio, **callbacks)
        elif device.kind == TV:
            sender = self._parts.tv_sender(device.address, self.app, settings, opener,
                                           open_audio=self._pool.open_tv_audio, **callbacks)
        else:
            sender = self._parts.browser_sender(self.app, settings, opener, **callbacks)
        with self._lock:
            run.sender, run.token, run.plan, run.broken, run.sound = sender, token, plan, False, None
            run.stats, run.kbps = Stats(), 0
            if run.epoch == epoch and run.wanted:
                run.state, run.detail = CONNECTING, ""
                run.route = self._route(device, run)
        spec = plan.spec
        log.info("%s: %s %dx%d@%d %s, %d kbit/s", run.id, spec.kind, spec.width, spec.height, spec.fps,
                 "HEVC" if spec.hevc else "H.264", plan.bitrate_kbps)
        sender.start()
        self._notify()

    def _sender_state(self, run: Run, token: object, state: str, error: Optional[str]) -> None:
        with self._lock:
            if run.token is not token or not run.wanted:
                return
            device = self._device(run.id)
            injector = run.injector if state != "streaming" else None
            if state != "streaming" and run.state == LIVE:      # also when the app on the iPad was closed
                run.history.interruptions += 1
            if state == "streaming":
                now = time.monotonic()
                if run.state != LIVE:
                    run.steady_since = now
                run.state, run.detail = LIVE, ""
                run.live_since = run.live_since or now
                run.stats_at = now
            elif state in ("error", "stopped"):
                run.broken, run.failure = True, error or "screen capture ended"
                self._kick(run)
            elif device is not None:                 # connecting, waiting, ready
                again = run.live_since > 0
                run.state, run.detail = CONNECTING, ""
                if device.kind == BROWSER:
                    run.detail = tr("Open the address in Safari.")
                elif device.kind == TV:
                    if state == "waiting":
                        run.detail = tr("{name} is slow to answer...", name=device.name)
                elif again:
                    run.detail = tr("Connecting again...")
        self._let_go(run, injector)
        self._notify()

    def _let_go(self, run: Run, injector: Any) -> None:
        """Release what the device holds: once its picture or connection ends, its app no longer does."""
        if injector is not None:
            try:
                window_input = run.window_input      # the worker may take it away
                if window_input is not None:
                    window_input.reset()
                injector.release_all()
            except Exception:  # noqa: BLE001
                log.exception("%s: input could not be released", run.id)

    def _sender_stats(self, run: Run, token: object, stats: Any) -> None:
        with self._lock:
            if run.token is not token or run.plan is None:
                return
            spec = run.plan.spec
            if run.state == LIVE:
                refused = getattr(stats, "sound", "") == "refused" or run.no_sound
                run.detail = tr("The TV did not accept the sound.") if refused else ""
            run.kbps = int(getattr(stats, "encoder_bitrate_kbps", 0) or 0)
            run.stats = Stats(fps=stats.fps, mbps=stats.bitrate_kbps / 1000, delay_ms=stats.latency_ms,
                              width=stats.width or spec.width, height=stats.height or spec.height,
                              codec="HEVC" if spec.hevc else "H.264", encoder=self._pool.encoder_name(spec))
            now = time.monotonic()
            if run.state == LIVE and run.stats_at:
                run.history.add(min(2.0, now - run.stats_at), run.stats, spec.fps, run.kbps, run.plan.bitrate_kbps,
                                run.route)
            run.stats_at = now
        self._notify()

    # ------------------------------------------------------------------ touch and keys
    def _match_injector(self, run: Run, device: Device) -> None:
        if device.kind != IPAD or not device.touch:
            self._drop_injector(run)
            return
        source = run.source
        if source is not None and source.kind == "window":
            handle = source.handle
            if run.window_input is None or run.window_input.handle != handle:
                run.window_input = WindowInput(handle, lambda x, y: self._parts.window_at(handle, x, y),
                                               lambda: self._parts.window_focused(handle))
        else:
            run.window_input = None
        if run.injector is None:
            injector = self._parts.injector(lambda: self._input_rect(run),
                                            lambda message: log.info("%s: %s", run.id, message))
            with self._lock:
                run.injector = injector

    def _input_rect(self, run: Run) -> Optional[Rect]:
        """Where on the desktop the device's fingers land; None when that is not there any more."""
        with self._lock:
            source, missing = run.source, run.missing
        if source is None or missing:
            return None
        return self._parts.window_rect(source.handle) if source.kind == "window" else source.rect

    def _input(self, device_id: str, kind: int, payload: bytes) -> None:
        with self._lock:
            run, device = self._runs.get(device_id), self._device(device_id)
            if (run is None or device is None or not device.touch or not run.wanted or run.paused
                    or run.state != LIVE or run.injector is None):
                return
            injector, source, plan, window_input = run.injector, run.source, run.plan, run.window_input
        if source is not None and source.kind == "window":
            rect = self._parts.window_rect(source.handle)
            if window_input is None or window_input.handle != source.handle or plan is None or rect is None:
                return
            translated = window_input.translate(kind, payload, rect, plan.spec.width, plan.spec.height)
            if translated is None:
                return
            payload = translated
        injector.handle(kind, payload)

    # ------------------------------------------------------------------ taking things down
    def _drop_injector(self, run: Run) -> None:
        with self._lock:
            injector, run.injector, run.window_input = run.injector, None, None
        if injector is not None:
            try:
                injector.release_all()
                injector.close()
            except Exception:  # noqa: BLE001
                log.exception("%s: input did not end properly", run.id)

    def _drop_sender(self, run: Run, reason: str = "stopped") -> None:
        with self._lock:
            sender, run.sender = run.sender, None
            run.token = run.plan = run.picture = None
            run.broken = False
            run.stats, run.kbps = Stats(), 0
        if sender is None:
            return
        try:
            if run.id.startswith("ipad:"):           # its app is told why the picture ends
                sender.stop(wait=6.0, reason="quit" if self._closing else reason)
            else:
                sender.stop(wait=6.0)
        except Exception:  # noqa: BLE001
            log.exception("%s: the sender did not end properly", run.id)

    def _drop_display(self, run: Run) -> None:
        if run.display is not None:
            with self._screens:
                self._unplug(run)

    def _unplug(self, run: Run) -> None:
        """With self._screens held."""
        display = run.display
        if display is None:
            return
        try:
            self._remember_place(run)
        except Exception:  # noqa: BLE001
            log.exception("%s: the extra screen's place could not be read", run.id)
        with self._lock:
            run.display = None
        try:
            display.destroy()
        except Exception:  # noqa: BLE001
            log.exception("%s: removing the extra screen failed", run.id)

    def _remember_place(self, run: Run) -> None:
        """If the person moved the extra screen in Windows' own settings, put it there next time."""
        monitor = self._monitor(run.display.monitor.device) if run.display.monitor is not None else None
        if monitor is None or monitor.primary or run.placed is None or (monitor.x, monitor.y) == run.placed:
            return
        with self._lock:
            device = self._device(run.id)
            if device is not None and device.position == run.position:       # not changed here meanwhile
                self._put(replace(device, position=[monitor.x, monitor.y]))
                self._unsaved = True

    def _tear_down(self, run: Run) -> None:
        self._drop_injector(run)
        self._drop_sender(run)
        self._drop_display(run)
        with self._lock:
            run.source = None

    def _monitor(self, name: str) -> Any:
        return next((m for m in self._parts.monitors() if m.device.lower() == name.lower()), None)

    # ================================================================== iPads (hub threads)
    def _hub_secrets(self) -> Dict[str, bytes]:
        with self._lock:
            return {device_id: secret for device_id, secret in self._secrets.items() if secret}

    def _hub_addresses(self) -> Dict[str, str]:
        with self._lock:
            return {d.id: d.address for d in self.app.devices if d.kind == IPAD and d.address}

    def _look_at_presence(self) -> None:
        self._presence_due = True
        self._wake.set()

    def _request(self, device_id: str, message: dict) -> None:
        """The person pressed something in the app."""
        action = message.get("action") if isinstance(message, dict) else None
        if action == "start":
            self._connect(device_id, here=False)
        elif action == "stop":
            self.disconnect(device_id)
        elif action == "set" and isinstance(message.get("sound"), bool):
            self.update(device_id, sound=message["sound"])

    def _size(self, device_id: str, width: int, height: int) -> None:
        if not (64 <= width <= 16384 and 64 <= height <= 16384):
            return
        with self._lock:
            if self._device(device_id) is None:
                return
            run = self._run(device_id)
            run.new_size, run.size_at = (int(width), int(height)), time.monotonic() + SETTLE
        self._wake.set()

    def _paired(self, device_id: str, presence: Any, secret: bytes) -> None:
        sealed = settings_mod.seal(secret)
        with self._lock:
            if self._closing:
                return
            old = self._device(device_id)
            device = old or Device(device_id, IPAD, presence.name or "iPad")
            if old is not None:
                # Its id is no secret, so this may be another device that uses it: what the person allowed
                # the first one, and showed it, has to be chosen again.
                device = replace(device, touch=False, sound=False, show=EXTEND, window="",
                                 share_out=False, share_in=False)
            self._put(self._with_presence(replace(device, secret=sealed), presence))
            self._secrets[device_id] = secret
            run = self._run(device_id)
            run.error, run.hold = None, False
            run.auto_due = old is None or run.unknown
            run.unknown = False
        self._match_sharing(device_id)
        self._save()                                 # at once: the iPad has stored its half
        if presence.route == "Cable":                # there only the iPad asks, and nobody may be at this PC
            self._message(tr("{name} was paired over the cable. If that was not you, forget it.",
                             name=presence.name or "iPad"))
        self._look_at_presence()
        self._notify()

    @staticmethod
    def _with_presence(device: Device, presence: Any) -> Device:
        return replace(device, model=presence.model or device.model,
                       address=presence.address or device.address,
                       width=int(presence.width) or device.width,
                       height=int(presence.height) or device.height,
                       refresh=int(presence.fps) or device.refresh, hevc=bool(presence.hevc))

    # ================================================================== the "airbridge-devices" thread
    def _watch(self) -> None:
        next_look = 0.0
        while True:
            with self._lock:
                hurry = any(run.new_size or (run.wanted and run.retry_at) for run in self._runs.values())
            self._wake.wait(0.1 if hurry else 1.0)
            self._wake.clear()
            if self._closing:
                return
            steps = [self._read_presence, self._due]
            if time.monotonic() >= next_look:
                next_look = time.monotonic() + 1.0
                steps.append(self._look_at_screens)
            for step in [*steps, self._tell_ipads, self._tell_window]:
                try:
                    step()
                except Exception:  # noqa: BLE001
                    log.exception("looking after the devices failed")

    def _read_presence(self) -> None:
        hub = self._hub
        if not self._presence_due or hub is None:
            return
        self._presence_due = False
        present = {presence.id: presence for presence in hub.present()}
        strangers = {found.id for found in hub.unpaired()}
        now = time.monotonic()
        left = []
        with self._lock:
            for device in list(self.app.devices):
                if device.kind != IPAD:
                    continue
                run, presence = self._run(device.id), present.get(device.id)
                before, run.presence = run.presence, presence
                run.unknown = presence is None and device.id in strangers
                if presence is None:
                    if before is not None:
                        run.away_since, run.told, run.new_size = now, None, None
                        left.append((run, run.injector))
                    continue
                if before is None:
                    if run.away_since is not None and now - run.away_since >= REOPENED:
                        run.hold, run.error = False, None
                    run.away_since, run.told = None, None
                    run.auto_due = True
                elif before.route != presence.route:
                    run.told = None                  # another connection: tell it again
                if run.wanted:
                    run.route = presence.route
                if before != presence:
                    updated = self._with_presence(device, presence)
                    if before is not None and presence.name and presence.name != before.name:
                        updated = replace(updated, name=presence.name)       # renamed in the app
                    if updated != device:
                        turned = screen_size(updated) != screen_size(device)
                        self._put(updated)
                        self._unsaved = True
                        if turned and run.wanted:
                            self._kick(run)
        for run, injector in left:
            self._let_go(run, injector)
        self._notify()

    def _due(self) -> None:
        """Everything that waited for its time: auto-connect, new tries, turned iPads, closed apps."""
        now = time.monotonic()
        connect = []
        with self._lock:
            paused = self.paused
            for run in list(self._runs.values()):
                device = self._device(run.id)
                if device is None:
                    continue
                if run.auto_due and run.presence is not None:
                    run.auto_due = False
                    if (not getattr(run.presence, "old", False) and device.auto and self.app.auto_connect
                            and not (run.wanted or run.hold or paused)):
                        connect.append(run.id)
                if run.new_size and now >= run.size_at:
                    (width, height), run.new_size = run.new_size, None
                    if (width, height) != (device.width, device.height):
                        self._put(replace(device, width=width, height=height))
                        self._unsaved = True
                        if run.wanted:
                            self._kick(run)
                if not run.wanted:
                    continue
                if run.retry_at and now >= run.retry_at:
                    run.retry_at = 0.0
                    self._kick(run)
                if run.state == LIVE and run.failures and now - run.steady_since > STEADY:
                    run.failures = 0
                if run.away_since is not None and now - run.away_since > AWAY:
                    log.info("%s: its app was closed; removing its screen", run.id)
                    self._end(run)
                    self._changed = True
            tvs_idle = any(d.kind == TV and not (d.id in self._runs and self._runs[d.id].wanted)
                           for d in self.app.devices)
        for device_id in connect:
            self._connect(device_id, here=False, automatic=True)
        if tvs_idle and now >= self._next_scan:
            self.rescan()

    def _look_at_screens(self) -> None:
        """Notice screens and windows that moved, changed their size or went away."""
        with self._lock:
            busy = [(run, run.source) for run in self._runs.values()
                    if run.wanted and not run.retry_at and run.source is not None and run.thread is None]
        if not busy:
            return
        monitors = {m.device.lower(): m for m in self._parts.monitors()}
        for run, source in busy:
            gone = False
            if source.kind == "window":
                rect = self._parts.window_rect(source.handle)
                if rect is None:                     # minimised is fine: the last picture stays
                    gone = not self._parts.window_open(source.handle)
            else:
                monitor = monitors.get(source.device.lower())
                gone = monitor is None
                rect = (monitor.x, monitor.y, monitor.width, monitor.height) if monitor is not None else None
            with self._lock:
                if run.source is not source or not run.wanted or run.thread is not None:
                    continue
                if gone:
                    run.missing += 1
                    if source.kind == "window":
                        self._fail(run, Problem(tr("The window was closed.")))
                    elif run.missing >= GONE_TICKS:
                        run.missing = 0
                        if run.display is not None:
                            self._fail(run, Problem(tr("The extra screen was disconnected.")))
                        else:
                            self._kick(run)          # continues with the main screen
                    continue
                run.missing = 0
                if rect is None or rect == source.rect:
                    run.changed_ticks = 0
                    continue
                if rect[2:] == (source.width, source.height):
                    run.source = replace(source, rect=rect)
                    self._changed = True
                    continue
                run.changed_ticks += 1               # wait until the person has let go of the frame
                if run.changed_ticks >= 2:
                    run.changed_ticks = 0
                    self._kick(run)

    def _fail(self, run: Run, problem: Problem) -> None:
        run.failure = problem
        self._kick(run)

    def _tell_ipads(self) -> None:
        hub = self._hub
        if hub is None:
            return
        news = []
        with self._lock:
            for run in self._runs.values():
                device = self._device(run.id)
                if (device is None or device.kind != IPAD or run.presence is None
                        or getattr(run.presence, "old", False)):
                    continue
                title = run.source.title if run.wanted and run.source is not None else ""
                state = {"live": run.wanted and run.state == LIVE, "show": device.show, "touch": device.touch,
                         "sound": device.sound, "title": title, "accepts": device.share_in}
                if state != run.told:
                    run.told = state
                    news.append((run.id, state))
        for device_id, state in news:
            hub.send_state(device_id, dict(state))

    def _tell_window(self) -> None:
        if self._unsaved:
            self._save()
        with self._lock:
            for device_id, names in self._arrived.items():
                self._messages.append(
                    tr("{file} from {name} is in Downloads.", file=names[0], name=self._name(device_id))
                    if len(names) == 1 else
                    tr("{count} files from {name} are in Downloads.", count=len(names), name=self._name(device_id)))
            self._arrived = {}
            messages, self._messages = self._messages, []
            changed, self._changed = self._changed, False
        for text in messages:
            self._on_message(text)
        if changed:
            self._on_change()

    # ================================================================== Apple TVs
    def _check_paired(self, address: str) -> None:
        try:
            paired = self._parts.tv_paired(address)
        except Exception:  # noqa: BLE001
            log.exception("the pairing with a TV could not be read")
            return
        with self._lock:
            self._tv_paired[address] = paired

    def _scan(self, known: List[str]) -> None:
        receivers = None
        try:
            receivers = self._parts.scan(known)
        except Exception:  # noqa: BLE001
            log.exception("looking for TVs failed")
        for address in known:
            self._check_paired(address)
        with self._lock:
            self.scanning = False
            if receivers is not None:
                self._tvs = {receiver.address: receiver for receiver in receivers}
                for receiver in receivers:
                    device = self._device(f"tv:{receiver.address}")
                    if device is not None and not device.model:
                        self._put(replace(device, model=_tv_model(receiver)))
                        self._unsaved = True
        self._notify()


def _tv_model(receiver: Any) -> str:
    """"Apple TV 4K (gen 3), tvOS 27.2" -> "Apple TV 4K (gen 3)"."""
    return str(getattr(receiver, "description", "") or "").split(",")[0].strip()


def _browser_port() -> int:
    from airbridge.ipad import HTTP_PORT
    return HTTP_PORT
