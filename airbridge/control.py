"""Touch, Pencil, mouse and keyboard from an iPad, given to Windows as if they came from real hardware.

The messages are described in docs/APP-PROTOCOL.md (36 to 41).  They come from another device, so
everything is checked; a message that makes no sense is dropped as a whole.

Three rules of Windows shape this file:
* a synthetic finger or pen that is not reported again soon is dropped, so held ones are repeated;
* every touch frame has to list all fingers, and a finger lifts exactly where it was last seen;
* programs running as administrator do not accept input from an ordinary program.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import struct
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable, Dict, Iterator, List, Optional, Sequence, Tuple

from airbridge.ipad.protocol import KEY, PEN, POINTER, SCROLL, TEXT, TOUCH

Rect = Tuple[int, int, int, int]            # x, y, width, height in physical pixels
Point = Tuple[int, int]

HOLD_TIMEOUT = 1.5                          # seconds without a message before everything held is let go
REPEAT_POINTER = 0.04                       # seconds between repeats of a finger or pen that rests
MAX_PAYLOAD = 64 << 10
FINGERS = 10
FULL = 65535

REFUSED = ("Windows did not accept the touch or keyboard input. The program in front is probably running as "
           "administrator, which can't be controlled from an iPad.")
TOO_OLD = "Touch and Pencil need Windows 10 version 1809 or newer. Mouse and keyboard still work."
NO_DEVICE = "Windows could not set up touch or Pencil input (error {error})."

# ---------------------------------------------------------------- Win32 structures (sizes are for x64)

PT_TOUCH, PT_PEN = 2, 3
POINTER_FEEDBACK_DEFAULT = 1                # the ring under a finger follows the person's Windows settings

POINTER_FLAG_INRANGE, POINTER_FLAG_INCONTACT = 0x2, 0x4
POINTER_FLAG_CANCELED = 0x8000
POINTER_FLAG_DOWN, POINTER_FLAG_UPDATE, POINTER_FLAG_UP = 0x10000, 0x20000, 0x40000
F_DOWN = POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT | POINTER_FLAG_DOWN
F_MOVE = POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT | POINTER_FLAG_UPDATE
F_UP = POINTER_FLAG_UP
F_CANCEL = POINTER_FLAG_UP | POINTER_FLAG_CANCELED
F_HOVER = POINTER_FLAG_INRANGE | POINTER_FLAG_UPDATE
F_LEAVE = POINTER_FLAG_UPDATE

TOUCH_MASK_CONTACTAREA, TOUCH_MASK_ORIENTATION, TOUCH_MASK_PRESSURE = 1, 2, 4
PEN_FLAG_BARREL, PEN_FLAG_INVERTED, PEN_FLAG_ERASER = 1, 2, 4
PEN_MASK_PRESSURE, PEN_MASK_TILT_X, PEN_MASK_TILT_Y = 1, 4, 8

INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
MOUSEEVENTF_MOVE, MOUSEEVENTF_WHEEL, MOUSEEVENTF_HWHEEL = 0x0001, 0x0800, 0x1000
MOUSEEVENTF_VIRTUALDESK, MOUSEEVENTF_ABSOLUTE = 0x4000, 0x8000
MOUSE_BUTTONS = {1: (0x0002, 0x0004), 2: (0x0008, 0x0010), 4: (0x0020, 0x0040)}    # bit: (down, up)
KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP, KEYEVENTF_UNICODE, KEYEVENTF_SCANCODE = 1, 2, 4, 8

ERROR_ACCESS_DENIED, ERROR_NOT_READY, ERROR_CALL_NOT_IMPLEMENTED = 5, 21, 120


class POINTER_INFO(ctypes.Structure):
    _fields_ = [("pointerType", wt.DWORD), ("pointerId", ctypes.c_uint32), ("frameId", ctypes.c_uint32),
                ("pointerFlags", wt.DWORD), ("sourceDevice", wt.HANDLE), ("hwndTarget", wt.HWND),
                ("ptPixelLocation", wt.POINT), ("ptHimetricLocation", wt.POINT),
                ("ptPixelLocationRaw", wt.POINT), ("ptHimetricLocationRaw", wt.POINT),
                ("dwTime", wt.DWORD), ("historyCount", ctypes.c_uint32), ("InputData", ctypes.c_int32),
                ("dwKeyStates", wt.DWORD), ("PerformanceCount", ctypes.c_uint64),
                ("ButtonChangeType", ctypes.c_int)]


class POINTER_TOUCH_INFO(ctypes.Structure):
    _fields_ = [("pointerInfo", POINTER_INFO), ("touchFlags", wt.DWORD), ("touchMask", wt.DWORD),
                ("rcContact", wt.RECT), ("rcContactRaw", wt.RECT),
                ("orientation", ctypes.c_uint32), ("pressure", ctypes.c_uint32)]


class POINTER_PEN_INFO(ctypes.Structure):
    _fields_ = [("pointerInfo", POINTER_INFO), ("penFlags", wt.DWORD), ("penMask", wt.DWORD),
                ("pressure", ctypes.c_uint32), ("rotation", ctypes.c_uint32),
                ("tiltX", ctypes.c_int32), ("tiltY", ctypes.c_int32)]


class _PointerUnion(ctypes.Union):
    _fields_ = [("touchInfo", POINTER_TOUCH_INFO), ("penInfo", POINTER_PEN_INFO)]


class POINTER_TYPE_INFO(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wt.DWORD), ("u", _PointerUnion)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD), ("dwFlags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD), ("time", wt.DWORD),
                ("dwExtraInfo", ctypes.c_size_t)]


class _InputUnion(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wt.DWORD), ("u", _InputUnion)]


# ---------------------------------------------------------------- keyboard: HID usage -> scan code

EXT = 0xE000                                # the key's scan code has the E0 prefix


def _key_table() -> Dict[int, int]:
    table: Dict[int, int] = {}

    def run(first: int, codes: Sequence[int]) -> None:
        table.update((first + i, code) for i, code in enumerate(codes))

    # letters a-m, n-z
    run(0x04, (0x1E, 0x30, 0x2E, 0x20, 0x12, 0x21, 0x22, 0x23, 0x17, 0x24, 0x25, 0x26, 0x32,
               0x31, 0x18, 0x19, 0x10, 0x13, 0x1F, 0x14, 0x16, 0x2F, 0x11, 0x2D, 0x15, 0x2C))
    run(0x1E, range(0x02, 0x0C))                                        # 1-9, 0
    run(0x28, (0x1C, 0x01, 0x0E, 0x0F, 0x39, 0x0C, 0x0D, 0x1A, 0x1B))   # enter esc back tab space - = [ ]
    run(0x31, (0x2B, 0x2B, 0x27, 0x28, 0x29, 0x33, 0x34, 0x35, 0x3A))   # \ ISO# ; ' ` , . / caps lock
    run(0x3A, (*range(0x3B, 0x45), 0x57, 0x58))                         # F1-F12
    run(0x46, (EXT | 0x37, 0x46))                                       # print screen, scroll lock
    # insert, home, page up, delete, end, page down
    run(0x49, (EXT | 0x52, EXT | 0x47, EXT | 0x49, EXT | 0x53, EXT | 0x4F, EXT | 0x51))
    run(0x4F, (EXT | 0x4D, EXT | 0x4B, EXT | 0x50, EXT | 0x48))         # right, left, down, up
    run(0x54, (EXT | 0x35, 0x37, 0x4A, 0x4E, EXT | 0x1C))               # keypad / * - + enter
    run(0x59, (0x4F, 0x50, 0x51, 0x4B, 0x4C, 0x4D, 0x47, 0x48, 0x49, 0x52, 0x53))       # keypad 1-9 0 .
    run(0x64, (0x56, EXT | 0x5D))                                       # ISO key beside left shift, menu key
    run(0x67, (0x59,))                                                  # keypad =; 0x66, power, is left out
    run(0x68, (*range(0x64, 0x6F), 0x76))                               # F13-F24
    run(0x7F, (EXT | 0x20, EXT | 0x30, EXT | 0x2E))                     # mute, volume up, volume down
    run(0x85, (0x7E,))                                                  # keypad ,
    run(0x87, (0x73, 0x70, 0x7D, 0x79, 0x7B))                           # Japanese keys
    run(0x90, (0x72, 0x71))                                             # Korean keys
    # Ctrl, Shift, Alt, Windows: left, then right
    run(0xE0, (0x1D, 0x2A, 0x38, EXT | 0x5B, EXT | 0x1D, 0x36, EXT | 0x38, EXT | 0x5C))
    return table


SCAN_CODES = _key_table()
# These two share a scan code that SendInput can't tell apart, so they go by name:
# (virtual key, scan, extended).
NAMED_KEYS = {0x48: (0x13, 0x45, False), 0x53: (0x90, 0x45, True)}      # pause, num lock
NO_REPEAT = frozenset((*range(0xE0, 0xE8), 0x39, 0x47, 0x48, 0x53, 0x46, 0x7F))
TEXT_KEYS = {"\n": 0x28, "\t": 0x2B, "\b": 0x2A, "\x7f": 0x2A}


def key_input(usage: int, down: bool) -> Optional[INPUT]:
    """The Windows event for a key of a USB keyboard, or None for a key that is not passed on."""
    item = INPUT(type=INPUT_KEYBOARD)
    if usage in NAMED_KEYS:
        item.ki.wVk, item.ki.wScan, extended = NAMED_KEYS[usage]
        flags = KEYEVENTF_EXTENDEDKEY if extended else 0
    elif usage in SCAN_CODES:
        code = SCAN_CODES[usage]
        item.ki.wScan = code & 0xFF
        flags = KEYEVENTF_SCANCODE | (KEYEVENTF_EXTENDEDKEY if code & EXT else 0)
    else:
        return None
    item.ki.dwFlags = flags | (0 if down else KEYEVENTF_KEYUP)
    return item


def text_inputs(text: str) -> List[INPUT]:
    """Typed text, independent of the keyboard layout.  Emoji take two UTF-16 units, sent in order."""
    items: List[INPUT] = []
    for char in text.replace("\r\n", "\n").replace("\r", "\n"):
        if char in TEXT_KEYS:                       # programs expect real keys for these
            items += [key_input(TEXT_KEYS[char], True), key_input(TEXT_KEYS[char], False)]
            continue
        if ord(char) < 0x20 or 0x80 <= ord(char) < 0xA0:
            continue
        for (unit,) in struct.iter_unpack("<H", char.encode("utf-16-le")):
            for flags in (KEYEVENTF_UNICODE, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP):
                item = INPUT(type=INPUT_KEYBOARD)
                item.ki.wScan, item.ki.dwFlags = unit, flags
                items.append(item)
    return items


def mouse_input(flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> INPUT:
    item = INPUT(type=INPUT_MOUSE)
    item.mi.dx, item.mi.dy, item.mi.mouseData, item.mi.dwFlags = dx, dy, data & 0xFFFFFFFF, flags
    return item


# ---------------------------------------------------------------- the calls into Windows

class Win32:
    """Everything that reaches Windows goes through here; tests put a stand-in in its place."""

    def __init__(self) -> None:
        # Own library objects: argument types set here must not leak into other modules.
        user32 = self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        user32.SendInput.argtypes = [wt.UINT, ctypes.c_void_p, ctypes.c_int]
        user32.SendInput.restype = wt.UINT
        user32.WindowFromPoint.argtypes, user32.WindowFromPoint.restype = [wt.POINT], wt.HWND
        user32.GetForegroundWindow.argtypes, user32.GetForegroundWindow.restype = [], wt.HWND
        user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
        user32.GetWindowThreadProcessId.restype = wt.DWORD
        user32.SystemParametersInfoW.argtypes = [wt.UINT, wt.UINT, ctypes.c_void_p, wt.UINT]
        self._dpi = getattr(user32, "SetThreadDpiAwarenessContext", None)               # Windows 10 1607
        if self._dpi:
            self._dpi.argtypes, self._dpi.restype = [ctypes.c_void_p], ctypes.c_void_p
        self.has_pointers = all(hasattr(user32, name) for name in (                     # Windows 10 1809
            "CreateSyntheticPointerDevice", "InjectSyntheticPointerInput", "DestroySyntheticPointerDevice"))
        if self.has_pointers:
            user32.CreateSyntheticPointerDevice.argtypes = [ctypes.c_int, wt.ULONG, ctypes.c_int]
            user32.CreateSyntheticPointerDevice.restype = wt.HANDLE
            user32.InjectSyntheticPointerInput.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_uint32]
            user32.InjectSyntheticPointerInput.restype = wt.BOOL
            user32.DestroySyntheticPointerDevice.argtypes = [wt.HANDLE]
            user32.DestroySyntheticPointerDevice.restype = None
        kernel32, advapi32 = self._kernel32, self._advapi32
        kernel32.OpenProcess.argtypes, kernel32.OpenProcess.restype = [wt.DWORD, wt.BOOL, wt.DWORD], wt.HANDLE
        kernel32.GetCurrentProcessId.restype = wt.DWORD
        kernel32.CloseHandle.argtypes = [wt.HANDLE]
        advapi32.OpenProcessToken.argtypes = [wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE)]
        advapi32.GetTokenInformation.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD,
                                                 ctypes.POINTER(wt.DWORD)]
        self._own_admin = self._is_admin(kernel32.GetCurrentProcessId())
        self._last_checked: Tuple[int, bool] = (0, False)

    @contextmanager
    def real_pixels(self) -> Iterator[None]:
        """Coordinates mean physical pixels on every monitor, whatever the calling thread was set to."""
        before = self._dpi(ctypes.c_void_p(-4)) if self._dpi else None      # per monitor aware, version 2
        if self._dpi and not before:
            before = self._dpi(ctypes.c_void_p(-3))  # version 1, before Windows 10 1703
        try:
            yield
        finally:
            if before:
                self._dpi(before)

    def desktop(self) -> Rect:
        """All monitors together; x and y are negative with a monitor left of or above the main one."""
        return tuple(self._user32.GetSystemMetrics(index) for index in (76, 77, 78, 79))    # type: ignore

    def buttons_swapped(self) -> bool:
        return bool(self._user32.GetSystemMetrics(23))

    def key_repeat(self) -> Tuple[float, float]:
        """The person's own keyboard settings: seconds until a held key repeats, and between repeats."""
        delay, speed = ctypes.c_int(1), wt.DWORD(31)
        self._user32.SystemParametersInfoW(0x0016, 0, ctypes.byref(delay), 0)
        self._user32.SystemParametersInfoW(0x000A, 0, ctypes.byref(speed), 0)
        return 0.25 * (1 + min(3, max(0, delay.value))), 1 / (2.5 + 27.5 * min(31, speed.value) / 31)

    def send(self, items: Sequence[INPUT]) -> Optional[int]:
        """None when everything was taken, else the Windows error (0 when Windows does not say why)."""
        array = (INPUT * len(items))(*items)
        ctypes.set_last_error(0)
        if self._user32.SendInput(len(items), array, ctypes.sizeof(INPUT)) == len(items):
            return None
        return ctypes.get_last_error()

    def create_device(self, kind: int, count: int) -> Tuple[Optional[int], int]:
        ctypes.set_last_error(0)
        handle = self._user32.CreateSyntheticPointerDevice(kind, count, POINTER_FEEDBACK_DEFAULT)
        return handle, 0 if handle else ctypes.get_last_error()

    def inject(self, device: int, items: Sequence[POINTER_TYPE_INFO]) -> Optional[int]:
        array = (POINTER_TYPE_INFO * len(items))(*items)
        for _ in range(4):
            ctypes.set_last_error(0)
            if self._user32.InjectSyntheticPointerInput(device, array, len(items)):
                return None
            error = ctypes.get_last_error()
            if error != ERROR_NOT_READY:            # two frames within 0.1 ms are too fast for Windows
                break
            time.sleep(0.001)
        return error

    def destroy_device(self, device: int) -> None:
        self._user32.DestroySyntheticPointerDevice(device)

    def out_of_reach(self, point: Optional[Point]) -> bool:
        """Is the window at this point (or the one with the keyboard) run as administrator, and we are not?

        Windows often drops such input without an error, so this is the only way to know.
        """
        if self._own_admin:
            return False
        window = (self._user32.WindowFromPoint(wt.POINT(*point))
                  if point else self._user32.GetForegroundWindow())
        process = wt.DWORD()
        if not window or not self._user32.GetWindowThreadProcessId(window, ctypes.byref(process)):
            return False
        if self._last_checked[0] != process.value:
            self._last_checked = (process.value, self._is_admin(process.value))
        return self._last_checked[1]

    def _is_admin(self, process_id: int) -> bool:
        process = self._kernel32.OpenProcess(0x1000, False, process_id)     # query limited information
        if not process:
            return ctypes.get_last_error() == ERROR_ACCESS_DENIED
        token = wt.HANDLE()
        try:
            if not self._advapi32.OpenProcessToken(process, 0x0008, ctypes.byref(token)):   # query
                return ctypes.get_last_error() == ERROR_ACCESS_DENIED
            elevated, size = wt.DWORD(), wt.DWORD()
            self._advapi32.GetTokenInformation(token, 20, ctypes.byref(elevated), 4, ctypes.byref(size))
            return bool(elevated.value)
        finally:
            if token:
                self._kernel32.CloseHandle(token)
            self._kernel32.CloseHandle(process)


# ---------------------------------------------------------------- the injector

@dataclass
class _Pen:
    x: int
    y: int
    contact: bool
    flags: int = 0
    pressure: int = 0
    tilt_x: int = 0
    tilt_y: int = 0


class Injector:
    """Input of one device, aimed at one rectangle of the desktop: x, y, width, height in physical pixels.

    `rect` is asked for every message and may return None when there is nothing to aim at.  `rect` and `log`
    are never called while the injector's own lock is held, so they may take locks of their own.
    """

    def __init__(self, rect: Callable[[], Optional[Rect]], log: Callable[[str], None],
                 *, api=None, clock: Callable[[], float] = time.monotonic) -> None:
        self._rect, self._log, self._clock = rect, log, clock
        self._api = api or Win32()
        self._wake = threading.Condition(threading.RLock())
        self._worker: Optional[threading.Thread] = None
        self._closed = False
        self._notes: List[str] = []                 # log lines waiting until the lock is free
        self._told: set = set()
        self._devices: Dict[int, int] = {}          # PT_TOUCH / PT_PEN: handle
        self._fingers: Dict[int, Point] = {}
        self._pen: Optional[_Pen] = None
        self._buttons = 0
        self._swapped = False
        self._mouse_at: Point = (0, 0)
        self._keys: List[int] = []                  # in the order they went down
        # The rectangle a gesture began in counts until it ends.  A window that is dragged by its title bar
        # moves with the finger; measuring from its new place each time would make it run away.
        self._areas: Dict[int, Rect] = {}
        self._last_message = 0.0
        self._last_frame = {PT_TOUCH: 0.0, PT_PEN: 0.0}
        self._repeat_key: Optional[int] = None
        self._repeat_at = self._repeat_every = 0.0

    # ---- from outside

    def handle(self, kind: int, payload: bytes) -> None:
        """Carry out one input message.  Any thread; never raises because of what is in the message."""
        action = {TOUCH: self._touch, PEN: self._pen_message, POINTER: self._pointer, SCROLL: self._scroll,
                  KEY: self._key, TEXT: self._text}.get(kind)
        if action is None or len(payload) > MAX_PAYLOAD or self._closed:
            return
        area = self._current_area()
        with self._wake:
            if self._closed:
                return
            with self._api.real_pixels():
                if area is None:
                    self._let_go()
                elif action(bytes(payload), area):
                    self._last_message = self._clock()
            if self._held():
                self._start_worker()
                self._wake.notify_all()
        self._write_notes()

    def release_all(self) -> None:
        """Lift every finger, the pen, all mouse buttons and all keys."""
        with self._wake:
            with self._api.real_pixels():
                self._let_go()
        self._write_notes()

    def close(self) -> None:
        with self._wake:
            if not self._closed:
                with self._api.real_pixels():
                    self._let_go()
                    for kind in list(self._devices):
                        self._drop_device(kind)
                self._closed = True
                self._wake.notify_all()
        self._write_notes()

    # ---- messages; each returns whether the message was valid

    def _touch(self, data: bytes, area: Rect) -> bool:
        if not data or data[0] > FINGERS or len(data) != 1 + 6 * data[0]:
            return False
        seen: Dict[int, Tuple[int, Point]] = {}
        area = self._area(TOUCH, area, bool(self._fingers))
        for finger, phase, x, y in struct.iter_unpack("<BBHH", data[1:]):
            if finger >= FINGERS or phase > 3 or finger in seen:
                return False
            seen[finger] = phase, _place(area, x, y)
        # A finger that is missing was lifted without us hearing of it.  A finger that comes down while it is
        # down was too: the number is in use again.
        lifted = {f: F_CANCEL if f in seen and seen[f][0] == 3 else F_UP
                  for f in self._fingers if f not in seen or seen[f][0] != 1}
        # One that moves without having come down (after a timeout, say) waits for its next touch.
        pressed = {f: at for f, (phase, at) in seen.items() if phase == 0}
        before = dict(self._fingers)
        for finger in self._fingers:
            if finger in seen and seen[finger][0] != 0:
                self._fingers[finger] = seen[finger][1]
        if lifted:
            if any(self._fingers[f] != before[f] for f in lifted) and not self._frame({}):
                return True
            if not self._frame(lifted):
                return True
            for finger in lifted:
                del self._fingers[finger]
        if pressed:
            self._fingers.update(pressed)
            for at in pressed.values():
                self._check_reach(at)
            self._frame(dict.fromkeys(pressed, F_DOWN))
        elif self._fingers and not lifted:
            self._frame({})
        return True

    def _pen_message(self, data: bytes, area: Rect) -> bool:
        if len(data) != 10:
            return False
        phase, buttons, x, y, pressure, tilt_x, tilt_y = struct.unpack("<BBHHHbb", data)
        if phase > 4:
            return False
        old = self._pen
        touching = old is not None and old.contact
        area = self._area(PEN, area, touching and phase in (1, 2))
        if phase == 4:
            self._pen_away()
            return True
        if phase in (1, 2) and not touching:
            return True                             # its beginning was never seen
        contact = phase != 3
        if touching and phase in (0, 3):            # it was lifted without us hearing of it
            if not self._pen_frame(F_UP):
                return True
            self._pen = None
        flags = PEN_FLAG_BARREL if buttons & 1 else 0
        if phase in (1, 2):                         # a pen can't turn round in the middle of a stroke
            flags |= old.flags & PEN_FLAG_ERASER
        elif buttons & 2:
            flags |= PEN_FLAG_ERASER if contact else PEN_FLAG_INVERTED
        # Contact without pressure would draw nothing.
        self._pen = _Pen(*_place(area, x, y), contact, flags, max(1, min(1024, pressure)) if contact else 0,
                         max(-90, min(90, tilt_x)), max(-90, min(90, tilt_y)))
        if phase == 0:
            self._check_reach((self._pen.x, self._pen.y))
            self._pen_frame(F_DOWN)
        elif phase == 1:
            self._pen_frame(F_MOVE)
        elif phase == 3:
            self._pen_frame(F_HOVER)
        else:
            self._pen.pressure = old.pressure       # the last report of a stroke is often 0; keep its width
            if (self._pen.x, self._pen.y) == (old.x, old.y) or self._pen_frame(F_MOVE):
                self._pen_frame(F_UP)
            self._pen = None
        return True

    def _pointer(self, data: bytes, area: Rect) -> bool:
        if len(data) != 6:
            return False
        buttons, _, x, y = struct.unpack("<BBHH", data)
        buttons &= 7
        self._mouse_at = _place(self._area(POINTER, area, bool(self._buttons)), x, y)
        if not self._buttons:
            self._swapped = self._api.buttons_swapped()
        if buttons & ~self._buttons:
            self._check_reach(self._mouse_at)
        self._send([self._mouse_move(), *self._button_changes(buttons)])
        return True

    def _scroll(self, data: bytes, area: Rect) -> bool:
        if len(data) != 8:
            return False
        dx, dy, x, y = struct.unpack("<hhHH", data)
        self._mouse_at = _place(self._area(POINTER, area, bool(self._buttons)), x, y)
        items = [self._mouse_move()]
        if dy:
            items.append(mouse_input(MOUSEEVENTF_WHEEL, data=dy))
        if dx:
            items.append(mouse_input(MOUSEEVENTF_HWHEEL, data=dx))
        self._check_reach(self._mouse_at)
        self._send(items)
        return True

    def _key(self, data: bytes, _area: Rect) -> bool:
        if len(data) != 3 or data[2] > 1:
            return False
        usage, down = struct.unpack("<HB", data)
        item = key_input(usage, bool(down))
        if item is None:
            return True
        if down and usage in self._keys:
            return True                             # the app says that it is still held
        if down:
            self._keys.append(usage)
            self._check_reach(None)
            self._repeat_key = None
            if usage not in NO_REPEAT:  # a real keyboard repeats by itself, Windows does not do it
                delay, self._repeat_every = self._api.key_repeat()
                self._repeat_key, self._repeat_at = usage, self._clock() + delay
            self._send([item])
        elif usage in self._keys:
            self._keys.remove(usage)
            if self._repeat_key == usage:
                self._repeat_key = None
            self._send([item])
        return True

    def _text(self, data: bytes, _area: Rect) -> bool:
        try:
            items = text_inputs(data.decode("utf-8"))
        except UnicodeDecodeError:
            return False
        if items:
            self._check_reach(None)
        for start in range(0, len(items), 200):
            if not self._send(items[start:start + 200]):
                break
        return True

    # ---- helpers; the lock is held

    def _current_area(self) -> Optional[Rect]:
        try:
            x, y, width, height = (int(value) for value in self._rect())        # type: ignore[union-attr]
        except (TypeError, ValueError, OverflowError, OSError):
            return None
        return (x, y, width, height) if width > 0 and height > 0 else None

    def _area(self, kind: int, now: Rect, holding: bool) -> Rect:
        if not holding or kind not in self._areas:
            self._areas[kind] = now
        return self._areas[kind]

    def _mouse_move(self) -> INPUT:
        left, top, width, height = self._api.desktop()
        # The middle of the pixel in 65536ths of the whole desktop, so that rounding can't move it.
        dx, dy = (min(FULL, max(0, ((2 * (value - start) + 1) << 15) // max(1, size)))
                  for value, start, size in ((self._mouse_at[0], left, width),
                                             (self._mouse_at[1], top, height)))
        return mouse_input(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, dx, dy)

    def _button_changes(self, buttons: int) -> List[INPUT]:
        items = []
        for bit in MOUSE_BUTTONS:
            if (buttons ^ self._buttons) & bit:
                # With swapped buttons Windows turns a "left" into a right click; the iPad means the main one.
                real = {1: 2, 2: 1}.get(bit, bit) if self._swapped else bit
                items.append(mouse_input(MOUSE_BUTTONS[real][0 if buttons & bit else 1]))
        self._buttons = buttons
        return items

    def _send(self, items: Sequence[INPUT]) -> bool:
        error = self._api.send(items)
        if error is not None:
            self._tell(REFUSED)
        return error is None

    def _relative(self, x: int, y: int) -> Point:
        """Pointer injection counts from the corner of the whole desktop, not from the main monitor."""
        left, top, width, height = self._api.desktop()
        return min(max(0, x - left), max(0, width - 1)), min(max(0, y - top), max(0, height - 1))

    def _frame(self, changes: Dict[int, int]) -> bool:
        """Report all fingers: those in `changes` with these flags, the others as moved or still."""
        items = []
        for finger, (x, y) in sorted(self._fingers.items()):
            item = POINTER_TYPE_INFO(type=PT_TOUCH)
            touch, (px, py) = item.touchInfo, self._relative(x, y)
            touch.pointerInfo.pointerType, touch.pointerInfo.pointerId = PT_TOUCH, finger
            touch.pointerInfo.pointerFlags = changes.get(finger, F_MOVE)
            touch.pointerInfo.ptPixelLocation = wt.POINT(px, py)
            touch.touchMask = TOUCH_MASK_CONTACTAREA | TOUCH_MASK_ORIENTATION | TOUCH_MASK_PRESSURE
            touch.rcContact = wt.RECT(max(0, px - 4), max(0, py - 4), px + 4, py + 4)
            touch.orientation, touch.pressure = 90, 512
            items.append(item)
        if self._inject(PT_TOUCH, items):
            return True
        self._fingers.clear()
        return False

    def _pen_frame(self, flags: int) -> bool:
        pen = self._pen
        item = POINTER_TYPE_INFO(type=PT_PEN)
        info = item.penInfo
        info.pointerInfo.pointerType, info.pointerInfo.pointerFlags = PT_PEN, flags
        info.pointerInfo.ptPixelLocation = wt.POINT(*self._relative(pen.x, pen.y))
        pen_flags = pen.flags
        if flags == F_UP and pen_flags & PEN_FLAG_ERASER:
            # Lifted, the eraser only hovers.  Reported as still erasing, the stroke never ends (seen on Windows 11).
            pen_flags = pen_flags & ~PEN_FLAG_ERASER | PEN_FLAG_INVERTED
        info.penFlags, info.penMask = pen_flags, PEN_MASK_PRESSURE | PEN_MASK_TILT_X | PEN_MASK_TILT_Y
        info.pressure, info.tiltX, info.tiltY = pen.pressure, pen.tilt_x, pen.tilt_y
        if self._inject(PT_PEN, [item]):
            return True
        self._pen = None
        return False

    def _inject(self, kind: int, items: Sequence[POINTER_TYPE_INFO]) -> bool:
        if not self._api.has_pointers:
            self._tell(TOO_OLD)
            return False
        if kind not in self._devices:
            device, error = self._api.create_device(kind, FINGERS if kind == PT_TOUCH else 1)
            if not device:
                self._tell(TOO_OLD if error == ERROR_CALL_NOT_IMPLEMENTED else NO_DEVICE.format(error=error))
                return False
            self._devices[kind] = device
        self._last_frame[kind] = self._clock()
        error = self._api.inject(self._devices[kind], items)
        if error is None:
            return True
        if error == ERROR_ACCESS_DENIED:
            self._tell(REFUSED)
        # Windows and we no longer agree on what is down.  Without its device nothing can stay down.
        self._drop_device(kind)
        return False

    def _drop_device(self, kind: int) -> None:
        self._api.destroy_device(self._devices.pop(kind))

    def _pen_away(self) -> None:
        if self._pen:
            self._pen_frame(F_CANCEL if self._pen.contact else F_LEAVE)
            self._pen = None

    def _held(self) -> bool:
        return bool(self._fingers or self._pen or self._buttons or self._keys)

    def _let_go(self) -> None:
        if self._fingers:
            self._frame(dict.fromkeys(self._fingers, F_CANCEL))     # cancelled, so that nothing gets clicked
            self._fingers.clear()
        self._pen_away()
        items = self._button_changes(0)
        items += [key_input(usage, False) for usage in reversed(self._keys)]
        self._keys.clear()
        self._repeat_key = None
        if items:
            self._send(items)

    def _check_reach(self, at: Optional[Point]) -> None:
        if REFUSED not in self._told and self._api.out_of_reach(at):
            self._tell(REFUSED)

    def _tell(self, message: str) -> None:
        if message not in self._told:
            self._told.add(message)
            self._notes.append(message)

    def _write_notes(self) -> None:
        with self._wake:
            notes, self._notes = self._notes, []
        for note in notes:
            self._log(note)

    # ---- repeats and the timeout, on a thread that sleeps while nothing is held

    def _start_worker(self) -> None:
        if self._worker is None:
            self._worker = threading.Thread(target=self._run, name="airbridge-control", daemon=True)
            self._worker.start()

    def _run(self) -> None:
        while True:
            with self._wake:
                if self._closed:
                    return
                with self._api.real_pixels():
                    delay = self._tick()
                if not self._notes:
                    self._wake.wait(delay)
            self._write_notes()

    def _tick(self) -> Optional[float]:
        """Do what is due; returns the seconds until the next thing is, None if nothing is held."""
        if not self._held():
            return None
        now = self._clock()
        if now - self._last_message >= HOLD_TIMEOUT:
            self._let_go()
            return None
        due = [self._last_message + HOLD_TIMEOUT]
        if self._fingers:
            if now - self._last_frame[PT_TOUCH] >= REPEAT_POINTER:
                self._frame({})
            due.append(self._last_frame[PT_TOUCH] + REPEAT_POINTER)
        if self._pen:
            if now - self._last_frame[PT_PEN] >= REPEAT_POINTER:
                self._pen_frame(F_MOVE if self._pen.contact else F_HOVER)
            due.append(self._last_frame[PT_PEN] + REPEAT_POINTER)
        if self._repeat_key is not None:
            if now >= self._repeat_at:
                self._send([key_input(self._repeat_key, True)])
                self._repeat_at = now + self._repeat_every
            due.append(self._repeat_at)
        return max(0.001, min(due) - now)


def _place(area: Rect, x: int, y: int) -> Point:
    left, top, width, height = area
    return (left + (x * (width - 1) + FULL // 2) // FULL, top + (y * (height - 1) + FULL // 2) // FULL)
