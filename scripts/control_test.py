"""Try touch, Pencil, mouse and keyboard input on this PC, in a window of its own.

    .venv\\Scripts\\python.exe scripts\\control_test.py [--screen 1]

Takes the keyboard focus for about eight seconds; leave mouse and keyboard alone meanwhile.  Input is only
sent while the test window is in front.  Prints PASS or FAIL for each part.  --screen picks another
monitor (0 = main), which is worth trying with one left of the main one or with another scaling.
"""
import argparse
import ctypes
import ctypes.wintypes as wt
import struct
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QEvent, Qt, QTimer  # noqa: E402
from PySide6.QtGui import QEventPoint  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from airbridge import control  # noqa: E402
from airbridge.ipad.protocol import KEY, PEN, POINTER, SCROLL, TEXT, TOUCH  # noqa: E402

LIMIT = 13.0                    # seconds, whatever happens
TOLERANCE = 2.0                 # physical pixels


@dataclass
class Seen:
    """One thing that arrived; x and y in physical pixels from the window's corner."""
    kind: str                   # "touch", "pen", "mouse", "wheel", "key"
    what: str                   # "down", "move", "up", "cancel", "" for the wheel
    x: float = 0.0
    y: float = 0.0
    info: dict = field(default_factory=dict)


class Recorder(QWidget):
    """Writes down every input event and does nothing else with it."""

    def __init__(self) -> None:
        super().__init__()
        self.seen: List[Seen] = []
        self.setAttribute(Qt.WidgetAttribute.WA_AcceptTouchEvents)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setWindowTitle("AirBridge input test - please wait")
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)

    def _add(self, kind: str, what: str, position=None, **info) -> None:
        ratio = self.devicePixelRatioF()
        x, y = (position.x() * ratio, position.y() * ratio) if position is not None else (0.0, 0.0)
        self.seen.append(Seen(kind, what, x, y, info))

    def event(self, event) -> bool:
        kind = event.type()
        T = QEvent.Type
        if kind in (T.TouchBegin, T.TouchUpdate, T.TouchEnd):
            names = {QEventPoint.State.Pressed: "down", QEventPoint.State.Updated: "move",
                     QEventPoint.State.Released: "up"}
            for point in event.points():
                if point.state() in names:
                    self._add("touch", names[point.state()], point.position(), id=point.id())
        elif kind == T.TouchCancel:
            self._add("touch", "cancel")
        elif kind in (T.TabletPress, T.TabletMove, T.TabletRelease):
            what = {T.TabletPress: "down", T.TabletMove: "move", T.TabletRelease: "up"}[kind]
            self._add("pen", what, event.position(), pressure=event.pressure(),
                      tilt=(event.xTilt(), event.yTilt()),
                      pointer=event.pointerType().name, buttons=event.buttons().value)
        elif kind in (T.MouseButtonPress, T.MouseButtonDblClick, T.MouseMove, T.MouseButtonRelease):
            what = {T.MouseMove: "move", T.MouseButtonRelease: "up"}.get(kind, "down")
            self._add("mouse", what, event.position(), button=event.button().value)
        elif kind == T.Wheel:
            self._add("wheel", "", event.position(), dx=event.angleDelta().x(), dy=event.angleDelta().y())
        elif kind in (T.KeyPress, T.KeyRelease):
            self._add("key", "down" if kind == T.KeyPress else "up", scan=event.nativeScanCode(),
                      text=event.text(), again=event.isAutoRepeat())
        elif kind != T.ShortcutOverride:        # accepted below: no key may start anything else
            return super().event(event)
        event.accept()
        return True


# ------------------------------------------------ what is sent, and what has to come of it

def near(seen: Seen, x: float, y: float, size: Tuple[int, int]) -> bool:
    """x and y as in the protocol, 0 to 65535."""
    return (abs(seen.x - x * (size[0] - 1) / 65535) <= TOLERANCE
            and abs(seen.y - y * (size[1] - 1) / 65535) <= TOLERANCE)


def fingers(*items: Tuple[int, int, int, int]) -> Tuple[int, bytes]:
    return TOUCH, bytes([len(items)]) + b"".join(struct.pack("<BBHH", *item) for item in items)


def pen(phase, buttons, x, y, pressure=0, tilt_x=0, tilt_y=0) -> Tuple[int, bytes]:
    return PEN, struct.pack("<BBHHHbb", phase, buttons, x, y, pressure, tilt_x, tilt_y)


def pointer(buttons, x, y) -> Tuple[int, bytes]:
    return POINTER, struct.pack("<BBHH", buttons, 0, x, y)


def key(usage, down) -> Tuple[int, bytes]:
    return KEY, struct.pack("<HB", usage, down)


@dataclass
class Step:
    name: str
    messages: list              # (kind, payload), or a number: seconds to wait
    judge: Callable[[List[Seen], Tuple[int, int]], str]         # "" = right, else what is wrong


def _shift_hint(event: Seen, x: float, y: float, size) -> str:
    dx, dy = event.x - x * (size[0] - 1) / 65535, event.y - y * (size[1] - 1) / 65535
    return f"arrived {dx:+.1f}, {dy:+.1f} pixels away"


def judge_touch(seen, size):
    touch = [s for s in seen if s.kind == "touch"]
    if any(s.what == "cancel" for s in touch):
        return "Windows cancelled the touch"
    downs, ups = ([s for s in touch if s.what == what] for what in ("down", "up"))
    if len(downs) != 2 or len(ups) != 2:
        return f"{len(downs)} fingers came down and {len(ups)} went up instead of 2 and 2"
    for event, at in ((downs[0], (16000, 20000)), (downs[1], (40000, 30000)),
                      (ups[0], (20000, 24000)), (ups[1], (44000, 34000))):
        if not near(event, *at, size):
            return _shift_hint(event, *at, size)
    if downs[0].info["id"] == downs[1].info["id"]:
        return "both fingers have the same number"
    return "" if any(s.what == "move" for s in touch) else "no movement arrived"


def judge_pen(seen, size):
    strokes = [s for s in seen if s.kind == "pen"]
    downs = [s for s in strokes if s.what == "down"]
    if len(downs) != 2 or sum(s.what == "up" for s in strokes) != 2:
        return f"{len(downs)} strokes began and {sum(s.what == 'up' for s in strokes)} ended instead of 2"
    if not near(downs[0], 30000, 20000, size):
        return _shift_hint(downs[0], 30000, 20000, size)
    if not any(s.what == "move" and abs(s.info["pressure"] - 0.75) < 0.02 for s in strokes):
        return "the pressure did not arrive"
    if not any(s.what == "move" and abs(s.info["tilt"][0] - 30) <= 2 and abs(s.info["tilt"][1] + 20) <= 2
               for s in strokes):
        return "the tilt did not arrive"
    return "" if downs[1].info["pointer"] == "Eraser" else "the eraser arrived as a pen"


def judge_mouse(seen, size):
    mouse = [s for s in seen if s.kind == "mouse"]
    downs, ups = ([s for s in mouse if s.what == what] for what in ("down", "up"))
    if [s.info["button"] for s in downs] != [1, 2, 4] or [s.info["button"] for s in ups] != [1, 2, 4]:
        return f"buttons pressed: {[s.info['button'] for s in downs]} instead of left, right, middle"
    for event, at in ((downs[0], (10000, 50000)), (ups[0], (50000, 52000)), (downs[1], (100, 65400))):
        if not near(event, *at, size):
            return _shift_hint(event, *at, size)
    return ""


def judge_wheel(seen, size):
    wheel = [s for s in seen if s.kind == "wheel"]
    down, side = sum(s.info["dy"] for s in wheel), sum(s.info["dx"] for s in wheel)
    if down != -180:
        return f"scrolled {down} up instead of -180"
    # Qt counts sideways the other way round from Windows: right is negative.
    return "" if side == -120 else f"scrolled {side} sideways instead of -120"


def judge_keys(seen, _size):
    # Qt writes the mark of an extended key as 0x100 or as 0xE000, depending on its version
    keys = [(s.what, s.info["scan"] & 0xFF | (0x100 if s.info["scan"] & 0xE100 else 0)) for s in seen if s.kind == "key" and not s.info["again"]]
    # a, left arrow (with the E0 mark), right Ctrl, keypad 5, the key beside left Shift
    wanted = [(what, scan) for scan in (0x1E, 0x14B, 0x11D, 0x4C, 0x56) for what in ("down", "up")]
    return "" if keys == wanted else f"keys arrived as {[(w, hex(c)) for w, c in keys]}"


def judge_held_key(seen, _size):
    count = sum(s.kind == "key" and s.what == "down" for s in seen)
    ups = sum(s.kind == "key" and s.what == "up" and not s.info["again"] for s in seen)
    if count < 3:
        return "a held key does not repeat"
    return "" if ups == 1 else f"the key went up {ups} times"


SAMPLE = "Hé ß €\n\t\b"         # no emoji: they reach ordinary programs, but Qt drops them from its key events


def judge_text(seen, _size):
    text = "".join(s.info["text"] for s in seen if s.kind == "key" and s.what == "down")
    text = text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace").replace("\r", "\n")
    return "" if text == SAMPLE else f"typed {SAMPLE!a}, got {text!a}"


def judge_lost(seen, _size):
    if not any(s.kind == "mouse" and s.what == "down" for s in seen):
        return "the button did not go down"
    return "" if any(s.kind == "mouse" and s.what == "up" for s in seen) else "the button stayed down"


STEPS = [
    Step("Two fingers", [fingers((0, 0, 16000, 20000)), 0.05,
                         fingers((0, 1, 16000, 20000), (3, 0, 40000, 30000)),
                         0.05, fingers((0, 1, 18000, 22000), (3, 1, 42000, 32000)), 0.4,
                         fingers((0, 2, 20000, 24000), (3, 1, 42000, 32000)), 0.05,
                         fingers((3, 2, 44000, 34000)), 0.2], judge_touch),
    Step("Pencil", [pen(3, 0, 29000, 20000), 0.05, pen(0, 0, 30000, 20000, 300), 0.03,
                    pen(1, 0, 32000, 22000, 768, 30, -20), 0.3, pen(2, 0, 33000, 23000), 0.05,
                    pen(4, 0, 0, 0), 0.1,
                    pen(3, 2, 40000, 40000), 0.05, pen(0, 2, 40000, 40000, 500), 0.05,
                    pen(2, 2, 40000, 40000), 0.05, pen(4, 0, 0, 0), 0.2], judge_pen),
    Step("Mouse", [pointer(0, 10000, 50000), 0.05, pointer(1, 10000, 50000), 0.05,
                   pointer(1, 30000, 51000), 0.05, pointer(0, 50000, 52000), 0.05,
                   pointer(2, 100, 65400), 0.05, pointer(0, 100, 65400), 0.05,
                   pointer(4, 32000, 32000), 0.05, pointer(0, 32000, 32000), 0.2], judge_mouse),
    Step("Wheel", [(SCROLL, struct.pack("<hhHH", 0, -120, 32000, 32000)), 0.05,
                   (SCROLL, struct.pack("<hhHH", 0, -60, 32000, 32000)), 0.05,
                   (SCROLL, struct.pack("<hhHH", 120, 0, 32000, 32000)), 0.2], judge_wheel),
    Step("Keys", [message for usage in (0x04, 0x50, 0xE4, 0x5D, 0x64)
                  for message in (key(usage, 1), 0.02, key(usage, 0), 0.02)] + [0.2], judge_keys),
    Step("Held key", [message for _ in range(7) for message in (key(0x05, 1), 0.2)] + [key(0x05, 0), 0.2],
         judge_held_key),
    Step("Text", [(TEXT, SAMPLE.encode("utf-8")), 0.4], judge_text),
    Step("Lost connection", [pointer(1, 32000, 32000), 1.9], judge_lost),
]


class Run:
    """Goes through the steps with Qt's timer, so that the window can receive in between."""

    def __init__(self, window: Recorder, send: Callable[[int, bytes], None],
                 size: Callable[[], Tuple[int, int]], may_send: Callable[[int], bool],
                 done: Callable[[int], None], steps=None, say=print) -> None:
        self.window, self.send, self.size, self.may_send, self.done = window, send, size, may_send, done
        self.steps, self.say = list(STEPS if steps is None else steps), say
        self.failed, self.finished = 0, False
        self._step: Optional[Step] = None
        self._queue: list = []

    def next(self) -> None:
        if self.finished:
            return
        while True:
            if not self._queue:
                if self._step:
                    wrong = self._step.judge(self.window.seen, self.size())
                    self.failed += bool(wrong)
                    self.say(f"FAIL  {self._step.name}: {wrong}" if wrong else f"PASS  {self._step.name}")
                if not self.steps:
                    return self.finish()
                self._step = self.steps.pop(0)
                self.window.seen.clear()
                self._queue = list(self._step.messages)
            item = self._queue.pop(0)
            if isinstance(item, float):
                QTimer.singleShot(int(item * 1000), self.next)
                return
            if not self.may_send(item[0]):
                self.failed += 1
                self.say(f"FAIL  {self._step.name}: another window is in front, so nothing more was sent")
                return self.finish()
            self.send(*item)

    def give_up(self) -> None:
        if not self.finished:
            self.failed += 1
            self.say("FAIL  it took too long")
            self.finish()

    def finish(self) -> None:
        self.finished = True
        self.done(1 if self.failed else 0)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--screen", type=int, default=0)
    args = parser.parse_args()
    app = QApplication(sys.argv[:1])
    screens = sorted(app.screens(), key=lambda screen: screen is not app.primaryScreen())
    if not 0 <= args.screen < len(screens):
        parser.error(f"there are {len(screens)} screens, counted from 0")
    user32 = ctypes.WinDLL("user32")
    user32.GetForegroundWindow.restype = wt.HWND
    user32.WindowFromPoint.argtypes, user32.WindowFromPoint.restype = [wt.POINT], wt.HWND
    user32.ClientToScreen.argtypes = [wt.HWND, ctypes.POINTER(wt.POINT)]
    user32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    user32.SetForegroundWindow.argtypes = [wt.HWND]
    before, cursor = user32.GetForegroundWindow(), wt.POINT()
    user32.GetCursorPos(ctypes.byref(cursor))

    window = Recorder()
    space = screens[args.screen].availableGeometry()
    window.setGeometry(space.adjusted(space.width() // 10, space.height() // 10,
                                      -space.width() // 10, -space.height() // 10))
    window.show()
    window.raise_()
    window.activateWindow()
    handle = int(window.winId())

    def rect() -> Optional[Tuple[int, int, int, int]]:
        corner, size = wt.POINT(), wt.RECT()
        if not (user32.ClientToScreen(handle, ctypes.byref(corner))
                and user32.GetClientRect(handle, ctypes.byref(size))):
            return None
        return corner.x, corner.y, size.right, size.bottom

    def in_front(kind: int) -> bool:
        """Keys go to the active window, the rest to what lies under it; the first touch makes ours active."""
        if kind in (KEY, TEXT):
            return user32.GetForegroundWindow() == handle
        x, y, width, height = rect() or (0, 0, 0, 0)
        return all(user32.WindowFromPoint(wt.POINT(x + width * a // 100, y + height * b // 100)) == handle
                   for a, b in ((50, 50), (1, 99), (24, 30), (67, 52), (76, 79), (61, 61)))

    injector = control.Injector(rect, lambda message: print("log:", message, flush=True))
    run = Run(window, injector.handle, lambda: (rect() or (0, 0, 1, 1))[2:], in_front, app.exit,
              say=lambda text: print(text, flush=True))
    print(f"window at {rect()}, whole desktop {control.Win32().desktop()}, "
          f"scaling {window.devicePixelRatioF():.2f}", flush=True)
    started = time.monotonic()
    QTimer.singleShot(700, run.next)
    QTimer.singleShot(int(LIMIT * 1000), run.give_up)
    try:
        code = app.exec()
    finally:
        injector.close()
        window.close()
        user32.SetCursorPos(cursor.x, cursor.y)
        if before:
            user32.SetForegroundWindow(before)
    print(f"{'everything works' if not code else 'something is wrong'} ({time.monotonic() - started:.1f} s)")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
