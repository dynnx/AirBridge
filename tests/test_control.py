"""Input from the iPad: what reaches Windows, checked against a stand-in that is as strict as Windows.

Nothing here touches the real desktop.
"""
import ctypes
import os
import random
import struct
import sys
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from airbridge import control as c  # noqa: E402
from airbridge.ipad.protocol import KEY, PEN, POINTER, SCROLL, TEXT, TOUCH  # noqa: E402

UP, MOVE, DOWN = c.F_UP, c.F_MOVE, c.F_DOWN


class FakeWindows:
    """Records input, and refuses what InjectSyntheticPointerInput would refuse."""

    def __init__(self, desktop=(0, 0, 1920, 1080)):
        self.has_pointers = True
        self.area, self.swapped, self.admin = desktop, False, False
        self.sent, self.frames, self.devices, self.down = [], [], {}, {}
        self.fail_send = self.fail_inject = None
        self.create_error = 0
        self.depth = 0
        self.wrong = []

    @contextmanager
    def real_pixels(self):
        self.depth += 1
        yield
        self.depth -= 1

    def desktop(self):
        self._in_pixels()
        return self.area

    def _in_pixels(self):
        if not self.depth:
            self.wrong.append("coordinates used without physical pixels")

    def buttons_swapped(self):
        return self.swapped

    def key_repeat(self):
        return 0.5, 0.05

    def out_of_reach(self, _point):
        return self.admin

    def send(self, items):
        self._in_pixels()
        if self.fail_send is not None:
            return self.fail_send
        for item in items:
            if item.type == c.INPUT_MOUSE:
                self.sent.append(("mouse", item.mi.dwFlags, item.mi.dx, item.mi.dy,
                                  ctypes.c_int32(item.mi.mouseData).value))
            else:
                self.sent.append(("key", item.ki.wVk, item.ki.wScan, item.ki.dwFlags))
        return None

    def create_device(self, kind, count):
        if self.create_error:
            return None, self.create_error
        assert count == (10 if kind == c.PT_TOUCH else 1)
        handle = 100 + len(self.devices)
        self.devices[handle], self.down[handle] = kind, {}
        return handle, 0

    def destroy_device(self, device):
        self.down[device] = {}
        self.devices[device] = None

    def inject(self, device, items):
        self._in_pixels()
        if self.fail_inject is not None:
            return self.fail_inject
        kind, down, frame = self.devices[device], self.down[device], []
        now = dict(down)
        for item in items:
            info = item.touchInfo.pointerInfo
            number, flags = info.pointerId, info.pointerFlags
            at = info.ptPixelLocation.x, info.ptPixelLocation.y
            ok = item.type == kind == info.pointerType
            ok &= 0 <= at[0] < self.area[2] and 0 <= at[1] < self.area[3]
            if flags == DOWN:
                ok &= number not in down
                now[number] = at
            elif flags == MOVE:
                ok &= number in down
                now[number] = at
            elif flags in (UP, c.F_CANCEL):
                ok &= down.get(number) == at
                now.pop(number, None)
            else:
                ok &= kind == c.PT_PEN and flags in (c.F_HOVER, c.F_LEAVE) and number not in down
            if not ok:
                self.wrong.append((number, hex(flags), at, dict(down)))
                return 87
            extra = item.touchInfo if kind == c.PT_TOUCH else item.penInfo
            frame.append((number, flags, at, extra))
        if kind == c.PT_TOUCH and not set(down) <= {f[0] for f in frame}:
            self.wrong.append("a finger is missing from the frame")
            return 87
        self.down[device] = now
        self.frames.append((kind, frame))
        return None

    def flags(self):
        return [{number: flags for number, flags, *_ in frame} for _, frame in self.frames]


def touch(*fingers):
    return bytes([len(fingers)]) + b"".join(struct.pack("<BBHH", *f) for f in fingers)


def pen(phase, buttons=0, x=0, y=0, pressure=0, tx=0, ty=0):
    return struct.pack("<BBHHHbb", phase, buttons, x, y, pressure, tx, ty)


def pointer(buttons, x=0, y=0):
    return struct.pack("<BBHH", buttons, 0, x, y)


class Case(unittest.TestCase):
    desktop = (0, 0, 1920, 1080)

    def setUp(self):
        self.windows = FakeWindows(self.desktop)
        self.rect, self.now, self.log = (0, 0, 1920, 1080), 100.0, []
        self.injector = c.Injector(lambda: self.rect, self.log.append, api=self.windows,
                                   clock=lambda: self.now)
        self.injector._start_worker = lambda: None          # time is moved by hand

    def tearDown(self):
        self.injector.close()
        self.assertEqual(self.windows.wrong, [])
        self.assertFalse(any(self.windows.down.values()))
        self.assertTrue(all(kind is None for kind in self.windows.devices.values()))

    def pass_time(self, seconds):
        end = self.now + seconds
        while self.now < end - 1e-9:
            self.now += 0.01
            with self.windows.real_pixels():
                self.injector._tick()

    def keys(self):
        return [item for item in self.windows.sent if item[0] == "key"]


class Layout(unittest.TestCase):
    @unittest.skipUnless(ctypes.sizeof(ctypes.c_void_p) == 8, "64-bit only")
    def test_sizes_and_offsets_match_winuser_h(self):
        for kind, size in ((c.POINTER_INFO, 96), (c.POINTER_TOUCH_INFO, 144), (c.POINTER_PEN_INFO, 120),
                           (c.POINTER_TYPE_INFO, 152), (c.MOUSEINPUT, 32), (c.KEYBDINPUT, 24), (c.INPUT, 40)):
            self.assertEqual(ctypes.sizeof(kind), size, kind.__name__)
        for kind, name, offset in (
                (c.POINTER_INFO, "pointerFlags", 12), (c.POINTER_INFO, "sourceDevice", 16),
                (c.POINTER_INFO, "ptPixelLocation", 32), (c.POINTER_INFO, "dwTime", 64),
                (c.POINTER_INFO, "PerformanceCount", 80), (c.POINTER_INFO, "ButtonChangeType", 88),
                (c.POINTER_TOUCH_INFO, "touchFlags", 96), (c.POINTER_TOUCH_INFO, "rcContact", 104),
                (c.POINTER_TOUCH_INFO, "pressure", 140), (c.POINTER_PEN_INFO, "pressure", 104),
                (c.POINTER_PEN_INFO, "tiltX", 112), (c.POINTER_TYPE_INFO, "u", 8), (c.INPUT, "u", 8),
                (c.MOUSEINPUT, "dwExtraInfo", 24), (c.KEYBDINPUT, "dwExtraInfo", 16)):
            self.assertEqual(getattr(kind, name).offset, offset, f"{kind.__name__}.{name}")

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_real_library_loads_and_answers_harmless_questions(self):
        windows = c.Win32()
        self.assertTrue(windows.has_pointers)
        user32 = windows._user32
        user32.GetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        user32.AreDpiAwarenessContextsEqual.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        before = user32.GetThreadDpiAwarenessContext()
        with windows.real_pixels():
            self.assertTrue(user32.AreDpiAwarenessContextsEqual(user32.GetThreadDpiAwarenessContext(), -4))
            self.assertGreater(windows.desktop()[2], 0)
        self.assertTrue(user32.AreDpiAwarenessContextsEqual(user32.GetThreadDpiAwarenessContext(), before))
        delay, every = windows.key_repeat()
        self.assertTrue(0.25 <= delay <= 1 and 0.03 <= every <= 0.4)
        self.assertIsInstance(windows.out_of_reach(None), bool)
        self.assertIsInstance(windows.out_of_reach((5, 5)), bool)


class Touch(Case):
    def test_down_move_up(self):
        self.injector.handle(TOUCH, touch((2, 0, 0, 0)))
        self.injector.handle(TOUCH, touch((2, 1, 65535, 65535)))
        self.injector.handle(TOUCH, touch((2, 2, 65535, 65535)))
        self.assertEqual(self.windows.flags(), [{2: DOWN}, {2: MOVE}, {2: UP}])
        self.assertEqual([f[0][2] for _, f in self.windows.frames], [(0, 0), (1919, 1079), (1919, 1079)])

    def test_a_finger_that_lifts_elsewhere_moves_there_first(self):
        self.injector.handle(TOUCH, touch((0, 0, 0, 0)))
        self.injector.handle(TOUCH, touch((0, 2, 30000, 0)))
        self.assertEqual(self.windows.flags(), [{0: DOWN}, {0: MOVE}, {0: UP}])

    def test_lift_and_press_in_one_message(self):
        self.injector.handle(TOUCH, touch((0, 0, 0, 0), (1, 0, 9, 9)))
        self.injector.handle(TOUCH, touch((0, 2, 0, 0), (1, 1, 9, 9), (5, 0, 99, 99)))
        self.assertEqual(self.windows.flags(), [{0: DOWN, 1: DOWN}, {0: UP, 1: MOVE}, {1: MOVE, 5: DOWN}])

    def test_lost_up_and_number_used_again(self):
        self.injector.handle(TOUCH, touch((0, 0, 0, 0), (1, 0, 0, 0)))
        self.injector.handle(TOUCH, touch((1, 1, 0, 0)))
        self.assertEqual(self.windows.flags()[-1], {0: UP, 1: MOVE})
        self.injector.handle(TOUCH, touch((1, 0, 5000, 5000)))
        self.assertEqual(self.windows.flags()[-2:], [{1: UP}, {1: DOWN}])

    def test_cancel(self):
        self.injector.handle(TOUCH, touch((0, 0, 0, 0)))
        self.injector.handle(TOUCH, touch((0, 3, 0, 0)))
        self.assertEqual(self.windows.flags()[-1], {0: c.F_CANCEL})

    def test_still_fingers_are_repeated_then_let_go(self):
        self.injector.handle(TOUCH, touch((0, 0, 0, 0)))
        self.pass_time(1.0)
        self.assertGreaterEqual(len(self.windows.frames), 20)
        self.assertEqual(self.windows.flags()[-1], {0: MOVE})
        self.injector.handle(TOUCH, touch((0, 1, 0, 0)))
        self.pass_time(1.4)
        self.assertEqual(self.windows.flags()[-1], {0: MOVE})
        self.pass_time(0.2)
        self.assertEqual(self.windows.flags()[-1], {0: c.F_CANCEL})
        count = len(self.windows.frames)
        self.injector.handle(TOUCH, touch((0, 1, 0, 0)))        # no surprise press afterwards
        self.assertEqual(len(self.windows.frames), count)

    def test_nonsense_is_dropped_whole_and_does_not_count_as_a_sign_of_life(self):
        self.injector.handle(TOUCH, touch((0, 0, 0, 0)))
        self.pass_time(1.0)
        for bad in (b"", b"\x01", touch((10, 0, 0, 0)), touch((1, 4, 0, 0)), touch((1, 0, 0, 0),
                (1, 0, 0, 0)),
                    touch((1, 0, 0, 0)) + b"x", b"\xff" * 7, touch(*[(i, 0, 0, 0) for i in range(11)])):
            self.injector.handle(TOUCH, bad)
        self.assertEqual(set().union(*self.windows.flags()), {0})
        self.pass_time(0.6)
        self.assertEqual(self.windows.flags()[-1], {0: c.F_CANCEL})

    def test_moving_window_keeps_the_place_where_the_gesture_began(self):
        self.rect = (100, 100, 500, 500)
        self.injector.handle(TOUCH, touch((0, 0, 0, 0)))
        self.rect = (300, 300, 500, 500)
        self.injector.handle(TOUCH, touch((0, 1, 0, 0)))
        self.assertEqual(self.windows.frames[-1][1][0][2], (100, 100))
        self.injector.handle(TOUCH, touch((0, 2, 0, 0)))
        self.injector.handle(TOUCH, touch((0, 0, 0, 0)))
        self.assertEqual(self.windows.frames[-1][1][0][2], (300, 300))

    def test_nothing_to_aim_at_lets_go(self):
        for gone in (None, (0, 0, 0, 5), (1, 2), "abcd"):
            self.rect = (0, 0, 100, 100)
            self.injector.handle(TOUCH, touch((0, 0, 0, 0)))
            self.rect = gone
            self.injector.handle(TOUCH, touch((0, 1, 0, 0)))
            self.assertEqual(self.windows.flags()[-1], {0: c.F_CANCEL})
        count = len(self.windows.frames)
        self.injector.handle(TOUCH, touch((0, 0, 0, 0)))
        self.injector.handle(TEXT, b"abc")
        self.assertEqual((len(self.windows.frames), self.windows.sent), (count, []))

    def test_failed_injection_starts_over_with_a_new_device(self):
        self.injector.handle(TOUCH, touch((0, 0, 0, 0)))
        self.windows.fail_inject = 87
        self.injector.handle(TOUCH, touch((0, 1, 0, 0)))
        self.windows.fail_inject = None
        self.injector.handle(TOUCH, touch((0, 1, 0, 0)))
        self.injector.handle(TOUCH, touch((0, 0, 0, 0)))
        self.assertEqual(self.windows.flags(), [{0: DOWN}, {0: DOWN}])
        self.assertEqual(self.log, [])

    def test_random_messages_never_break_the_rules(self):
        chance = random.Random(7)
        for _ in range(4000):
            kind = chance.choice((TOUCH, TOUCH, TOUCH, PEN, POINTER, KEY, SCROLL))
            count = chance.randrange(5)
            data = {TOUCH: touch(*[(i, chance.randrange(4), chance.randrange(65536), chance.randrange(65536))
                                   for i in chance.sample(range(10), count)]),
                    PEN: pen(chance.randrange(6), chance.randrange(256), chance.randrange(65536),
                             chance.randrange(65536), chance.randrange(65536), chance.randrange(-128, 128),
                             chance.randrange(-128, 128)),
                    POINTER: pointer(chance.randrange(256), chance.randrange(65536), 5),
                    KEY: struct.pack("<HB", chance.randrange(300), chance.randrange(3)),
                    SCROLL: chance.randbytes(8)}[kind]
            if chance.random() < 0.05:
                data = data[:-1]
            self.rect = None if chance.random() < 0.02 else (chance.randrange(-50, 50), 0, 1900, 1200)
            self.injector.handle(kind, data)
            self.pass_time(chance.choice((0, 0, 0.02, 0.1, 1.6 if chance.random() < 0.05 else 0)))
        self.injector.release_all()
        balance = {}
        for _, vk, scan, flags in self.keys():
            name = vk, scan, flags & c.KEYEVENTF_EXTENDEDKEY
            balance[name] = not flags & c.KEYEVENTF_KEYUP
        self.assertFalse(any(balance.values()), "a key stayed down")


class LeftMonitor(Case):
    desktop = (-2560, -200, 4480, 1640)

    def test_pointers_count_from_the_corner_of_the_whole_desktop(self):
        self.rect = (-2560, -200, 2560, 1440)
        self.injector.handle(TOUCH, touch((0, 0, 0, 0)))
        self.assertEqual(self.windows.frames[-1][1][0][2], (0, 0))
        self.rect = (0, 0, 1920, 1080)
        self.injector.release_all()
        self.injector.handle(TOUCH, touch((0, 0, 0, 0)))
        self.assertEqual(self.windows.frames[-1][1][0][2], (2560, 200))
        self.injector.handle(PEN, pen(3, 0, 65535, 65535))
        self.assertEqual(self.windows.frames[-1][1][0][2], (4479, 1279))

    def test_mouse_lands_on_the_exact_pixel_on_every_desktop(self):
        for desktop in ((-2560, -200, 4480, 1640), (0, 0, 1366, 768), (-3840, 0, 11520, 2160)):
            self.windows.area = desktop
            left, top, width, height = desktop
            for wanted in (left, left + 1, -1 if left < 0 else 1, 0, 777, left + width - 1):
                self.rect = (wanted, top, 1, height)
                self.injector.handle(POINTER, pointer(0, 0, 65535))
                _, flags, dx, dy, _ = self.windows.sent[-1]
                self.assertEqual(flags, 0xC001)
                self.assertEqual(dx * width // 65536 + left, wanted)
                self.assertEqual(dy * height // 65536 + top, top + height - 1)
                self.assertLessEqual(max(dx, dy), 65535)


class Pen(Case):
    def test_hover_stroke_leave(self):
        for message in (pen(3), pen(0, 1, 0, 0, 0), pen(1, 1, 9000, 0, 5000, 100, -100), pen(2, 0, 20000,
                0), pen(3),
                        pen(4)):
            self.injector.handle(PEN, message)
        self.assertEqual([f[0] for f in self.windows.flags()],
                         [c.F_HOVER, DOWN, MOVE, MOVE, UP, c.F_HOVER, c.F_LEAVE])
        pens = [frame[0][3] for _, frame in self.windows.frames]
        self.assertEqual([p.pressure for p in pens[:4]], [0, 1, 1024, 1024])
        self.assertEqual((pens[2].tiltX, pens[2].tiltY), (90, -90))
        self.assertEqual([p.penFlags for p in pens[:3]], [0, 1, 1])
        self.assertEqual({p.penMask for p in pens}, {1 | 4 | 8})

    def test_eraser_is_kept_for_the_stroke(self):
        for message in (pen(3, 2), pen(0, 2), pen(1, 0), pen(2, 0), pen(0, 0), pen(1, 2)):
            self.injector.handle(PEN, message)
        self.assertEqual([frame[0][3].penFlags for _, frame in self.windows.frames], [2, 4, 4, 2, 0, 0])

    def test_lost_messages(self):
        self.injector.handle(PEN, pen(1))
        self.injector.handle(PEN, pen(2))
        self.injector.handle(PEN, pen(4))
        self.assertEqual(self.windows.frames, [])
        self.injector.handle(PEN, pen(0))
        self.injector.handle(PEN, pen(0, 0, 500, 500))
        self.injector.handle(PEN, pen(3))
        self.assertEqual([f[0] for f in self.windows.flags()], [DOWN, UP, DOWN, UP, c.F_HOVER])
        self.pass_time(1.6)
        self.assertEqual(self.windows.flags()[-1], {0: c.F_LEAVE})

    def test_pen_traffic_does_not_starve_a_resting_finger(self):
        self.injector.handle(TOUCH, touch((0, 0, 0, 0)))
        for _ in range(50):
            self.injector.handle(PEN, pen(3))
            self.pass_time(0.02)
        self.assertGreaterEqual(sum(kind == c.PT_TOUCH for kind, _ in self.windows.frames), 20)


class Mouse(Case):
    def buttons(self):
        return [item[1] for item in self.windows.sent if not item[1] & c.MOUSEEVENTF_MOVE]

    def test_buttons_send_only_changes(self):
        for held in (1, 1, 3, 2, 0xF8 | 4, 0):
            self.injector.handle(POINTER, pointer(held))
        self.assertEqual(self.buttons(), [0x2, 0x8, 0x4, 0x10, 0x20, 0x40])

    def test_left_handed_mouse(self):
        self.windows.swapped = True
        self.injector.handle(POINTER, pointer(1))
        self.windows.swapped = False                    # changed while held: the same button must go up
        self.injector.handle(POINTER, pointer(0))
        self.assertEqual(self.buttons(), [0x8, 0x10])

    def test_wheel(self):
        self.injector.handle(SCROLL, struct.pack("<hhHH", 30, -120, 0, 0))
        self.assertEqual([(i[1], i[4]) for i in self.windows.sent[1:]], [(0x0800, -120), (0x1000, 30)])
        self.injector.handle(SCROLL, b"1234567")
        self.assertEqual(len(self.windows.sent), 3)

    def test_button_released_after_silence(self):
        self.injector.handle(POINTER, pointer(1))
        self.pass_time(1.6)
        self.assertEqual(self.buttons(), [0x2, 0x4])


class Keyboard(Case):
    def key(self, usage, down):
        self.injector.handle(KEY, struct.pack("<HB", usage, down))

    def test_scan_codes(self):
        E = c.KEYEVENTF_EXTENDEDKEY
        for usage, scan, extended in ((0x04, 0x1E, 0), (0x1D, 0x2C, 0), (0x1E, 2, 0), (0x27, 0x0B, 0),
                (0x28, 0x1C, 0),
                                      (0x2D, 0x0C, 0), (0x38, 0x35, 0), (0x39, 0x3A, 0), (0x3A, 0x3B, 0),
                                      (0x43, 0x44, 0), (0x45, 0x58, 0), (0x46, 0x37, E), (0x4C, 0x53, E),
                                      (0x4E, 0x51, E), (0x4F, 0x4D, E), (0x52, 0x48, E), (0x54, 0x35, E),
                                      (0x58, 0x1C, E), (0x61, 0x49, 0), (0x62, 0x52, 0), (0x63, 0x53, 0),
                                      (0x64, 0x56, 0), (0x65, 0x5D, E), (0x68, 0x64, 0), (0x73, 0x76, 0),
                                      (0x81, 0x2E, E), (0xE1, 0x2A, 0), (0xE3, 0x5B, E), (0xE4, 0x1D, E),
                                      (0xE5, 0x36, 0), (0xE6, 0x38, E), (0xE7, 0x5C, E)):
            item = c.key_input(usage, True).ki
            self.assertEqual((item.wVk, item.wScan, item.dwFlags), (0, scan, 8 | extended), hex(usage))
        for usage, name in ((0x48, 0x13), (0x53, 0x90)):
            item = c.key_input(usage, False).ki
            self.assertEqual((item.wVk, item.dwFlags & 8, item.dwFlags & 2), (name, 0, 2))

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_table_agrees_with_windows(self):
        """MapVirtualKeyEx only looks things up; it sends nothing."""
        lookup = ctypes.WinDLL("user32").MapVirtualKeyW
        names = {**{0x04 + i: 0x41 + i for i in range(26) if chr(65 + i) not in "AQWZYM"},
                 **{0x3A + i: 0x70 + i for i in range(12)}, **{0x68 + i: 0x7C + i for i in range(12)},
                 0x28: 0x0D, 0x29: 0x1B, 0x2A: 0x08, 0x2B: 0x09, 0x2C: 0x20, 0x39: 0x14, 0x46: 0x2C,
                         0x47: 0x91,
                 0x49: 0x2D, 0x4A: 0x24, 0x4B: 0x21, 0x4C: 0x2E, 0x4D: 0x23, 0x4E: 0x22, 0x4F: 0x27,
                         0x50: 0x25,
                 0x51: 0x28, 0x52: 0x26, 0x54: 0x6F, 0x55: 0x6A, 0x56: 0x6D, 0x57: 0x6B, 0x64: 0xE2,
                         0x65: 0x5D,
                 0x7F: 0xAD, 0x80: 0xAF, 0x81: 0xAE, 0xE0: 0xA2, 0xE1: 0xA0, 0xE2: 0xA4, 0xE3: 0x5B,
                         0xE4: 0xA3,
                 0xE5: 0xA1, 0xE6: 0xA5, 0xE7: 0x5C}
        for usage, name in names.items():
            self.assertEqual(lookup(c.SCAN_CODES[usage], 3), name, hex(usage))      # scan code -> virtual key

    def test_every_usual_key_is_there_and_power_is_not(self):
        missing = [hex(u) for u in (*range(0x04, 0x66), *range(0x67, 0x74), *range(0xE0, 0xE8))
                   if c.key_input(u, True) is None]
        self.assertEqual(missing, [])
        self.assertIsNone(c.key_input(0x66, True))
        self.key(0x66, 1)
        self.key(0xFFFF, 1)
        self.assertEqual(self.windows.sent, [])

    def test_held_key_repeats_and_reminders_do_not_type(self):
        self.key(0x04, 1)
        for _ in range(4):
            self.pass_time(0.25)
            self.key(0x04, 1)
        downs = len(self.keys())
        self.assertTrue(8 <= downs <= 12, downs)
        self.key(0x04, 0)
        self.pass_time(1)
        self.assertEqual(len(self.keys()), downs + 1)
        self.key(0x04, 0)
        self.assertEqual(len(self.keys()), downs + 1)

    def test_modifiers_do_not_repeat_and_go_up_in_reverse_order(self):
        self.key(0xE0, 1)
        self.key(0xE1, 1)
        self.pass_time(1.4)
        self.assertEqual(len(self.keys()), 2)
        self.pass_time(0.2)
        self.assertEqual([(k[2], k[3] & 2) for k in self.keys()], [(0x1D, 0), (0x2A, 0), (0x2A, 2),
                (0x1D, 2)])

    def test_text(self):
        self.injector.handle(TEXT, "é\U0001F600\r\n\t\x7f\x00\x1b\x85".encode())
        self.assertEqual([k[2:] for k in self.keys()],
                         [(0xE9, 4), (0xE9, 6), (0xD83D, 4), (0xD83D, 6), (0xDE00, 4), (0xDE00, 6),
                          (0x1C, 8), (0x1C, 10), (0x0F, 8), (0x0F, 10), (0x0E, 8), (0x0E, 10)])
        self.injector.handle(TEXT, b"abc\xff")
        self.injector.handle(TEXT, b"a" * (c.MAX_PAYLOAD + 1))
        self.assertEqual(len(self.keys()), 12)


class Trouble(Case):
    def test_refused_is_said_once(self):
        self.windows.fail_send = 0
        for usage in (4, 5):
            self.injector.handle(KEY, struct.pack("<HB", usage, 1))
        self.windows.fail_inject = 5
        self.injector.handle(TOUCH, touch((0, 0, 0, 0)))
        self.assertEqual(self.log, [c.REFUSED])

    def test_administrator_window_is_noticed_although_windows_says_nothing(self):
        self.windows.admin = True
        self.injector.handle(POINTER, pointer(0))
        self.assertEqual(self.log, [])
        self.injector.handle(POINTER, pointer(1))
        self.injector.handle(TEXT, b"abc")
        self.assertEqual(self.log, [c.REFUSED])

    def test_old_windows(self):
        self.windows.has_pointers = False
        self.injector.handle(TOUCH, touch((0, 0, 0, 0)))
        self.injector.handle(PEN, pen(0))
        self.injector.handle(TEXT, b"a")
        self.assertEqual(self.log, [c.TOO_OLD])
        self.assertEqual(len(self.keys()), 2)

    def test_no_device(self):
        self.windows.create_error = 1450
        self.injector.handle(TOUCH, touch((0, 0, 0, 0)))
        self.injector.handle(TOUCH, touch((0, 0, 0, 0)))
        self.assertEqual(self.log, [c.NO_DEVICE.format(error=1450)])

    def test_close_lets_go_and_ends_it(self):
        self.injector.handle(TOUCH, touch((0, 0, 0, 0)))
        self.injector.handle(PEN, pen(0))
        self.injector.handle(POINTER, pointer(1))
        self.injector.handle(KEY, struct.pack("<HB", 4, 1))
        self.injector.close()
        self.injector.close()
        self.assertEqual(self.windows.flags()[-2:], [{0: c.F_CANCEL}, {0: c.F_CANCEL}])
        self.assertEqual(self.windows.sent[-2:], [("mouse", 4, 0, 0, 0), ("key", 0, 0x1E, 10)])
        count = len(self.windows.sent)
        self.injector.handle(TEXT, b"abc")
        self.injector.handle(99, b"")
        self.assertEqual(len(self.windows.sent), count)


class Threads(unittest.TestCase):
    def test_real_worker_repeats_times_out_and_ends(self):
        windows = FakeWindows()
        injector = c.Injector(lambda: (0, 0, 100, 100), lambda _: None, api=windows)
        injector.handle(TOUCH, touch((0, 0, 0, 0)))
        time.sleep(0.5)
        self.assertGreaterEqual(len(windows.frames), 6)
        time.sleep(1.2)
        self.assertEqual(windows.flags()[-1], {0: c.F_CANCEL})
        count = len(windows.frames)
        injector.handle(TOUCH, touch((0, 0, 0, 0)))             # the sleeping worker wakes up again
        time.sleep(0.2)
        self.assertGreater(len(windows.frames), count + 1)
        injector.close()
        injector._worker.join(1)
        self.assertFalse(injector._worker.is_alive())
        self.assertEqual(windows.wrong, [])

    def test_many_threads_and_callbacks_that_take_a_lock(self):
        windows, outside = FakeWindows(), threading.Lock()

        def rect():
            with outside:
                return 0, 0, 1920, 1080

        def log(_message):
            with outside:
                pass

        injector = c.Injector(rect, log, api=windows)
        windows.admin = True

        def hammer(seed):
            chance = random.Random(seed)
            for _ in range(300):
                injector.handle(TOUCH, touch((seed, chance.randrange(3), chance.randrange(65536), 0)))
                with outside:
                    injector.release_all() if chance.random() < 0.1 else None

        threads = [threading.Thread(target=hammer, args=(i,), daemon=True) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(8)
        self.assertFalse(any(thread.is_alive() for thread in threads), "deadlock")
        with outside:
            injector.close()
        self.assertEqual(windows.wrong, [])


class LiveScript(unittest.TestCase):
    """The logic of scripts/control_test.py, with events made here instead of real input."""

    @classmethod
    def setUpClass(cls):
        import control_test
        from PySide6.QtWidgets import QApplication
        cls.script, cls.app = control_test, QApplication.instance() or QApplication([])

    def test_recorder_understands_qt_events(self):
        from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
        from PySide6.QtGui import QKeyEvent, QMouseEvent, QWheelEvent
        from PySide6.QtTest import QTest
        window = self.script.Recorder()
        window.resize(400, 300)
        window.show()
        none, left = Qt.KeyboardModifier.NoModifier, Qt.MouseButton.LeftButton
        at = QPointF(20, 30)
        for event in (QMouseEvent(QEvent.Type.MouseButtonPress, at, at, left, left, none),
                      QWheelEvent(at, at, QPoint(), QPoint(0, -120), Qt.MouseButton.NoButton, none,
                                  Qt.ScrollPhase.NoScrollPhase, False),
                      QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Tab, none, 0x0F, 9, 0, "\t")):
            self.app.sendEvent(window, event)
        device = QTest.createTouchDevice()
        QTest.touchEvent(window, device).press(0, QPoint(40, 50), window).commit()
        QTest.touchEvent(window, device).release(0, QPoint(40, 50), window).commit()
        ratio = window.devicePixelRatioF()
        found = [(s.kind, s.what, s.x / ratio, s.y / ratio) for s in window.seen]
        self.assertEqual(found, [("mouse", "down", 20, 30), ("wheel", "", 20, 30), ("key", "down", 0, 0),
                                 ("touch", "down", 40, 50), ("touch", "up", 40, 50)])
        self.assertEqual((window.seen[1].info["dy"], window.seen[2].info["scan"]), (-120, 0x0F))
        window.close()

    def test_every_step_passes_with_a_perfect_windows_and_fails_with_a_dead_one(self):
        """The steps go through a real Injector; what comes out of it is turned back into window events."""
        script, size = self.script, (1000, 800)
        for step in script.STEPS:
            self.assertNotEqual(step.judge([], size), "", step.name)
            windows, now = FakeWindows((-500, 0, 2500, 1080)), [10.0]
            injector = c.Injector(lambda: (-400, 100, *size), lambda _: None, api=windows,
                                  clock=lambda: now[0])
            injector._start_worker = lambda: None
            for item in step.messages:
                if not isinstance(item, float):
                    injector.handle(*item)
                    continue
                for _ in range(round(item * 100)):
                    now[0] += 0.01
                    with windows.real_pixels():
                        injector._tick()
            seen = self._as_seen(windows, (-400, 100))
            self.assertEqual(step.judge(seen, size), "", step.name)
            injector.close()
            self.assertEqual(windows.wrong, [])

    def _as_seen(self, windows, corner):
        Seen, seen = self.script.Seen, []
        left, top, width, height = windows.area
        for kind, frame in windows.frames:
            for number, flags, at, extra in frame:
                what = {DOWN: "down", MOVE: "move", UP: "up"}.get(flags)
                x, y = at[0] + left - corner[0], at[1] + top - corner[1]
                if what and kind == c.PT_TOUCH:
                    seen.append(Seen("touch", what, x, y, {"id": number}))
                elif what:
                    seen.append(Seen("pen", what, x, y, {
                        "pressure": extra.pressure / 1024, "tilt": (extra.tiltX, extra.tiltY),
                        "pointer": "Eraser" if extra.penFlags & c.PEN_FLAG_ERASER else "Pen"}))
        x = y = 0.0
        held = set()
        names = {0x2: ("down", 1), 0x4: ("up", 1), 0x8: ("down", 2), 0x10: ("up", 2), 0x20: ("down", 4),
                 0x40: ("up", 4)}
        for kind, *item in windows.sent:
            if kind == "mouse":
                flags, dx, dy, data = item
                if flags & 1:
                    x, y = dx * width // 65536 + left - corner[0], dy * height // 65536 + top - corner[1]
                elif flags in names:
                    seen.append(Seen("mouse", names[flags][0], x, y, {"button": names[flags][1]}))
                else:
                    seen.append(Seen("wheel", "", x, y, {"dy": data if flags == 0x800 else 0,
                                                         "dx": -data if flags == 0x1000 else 0}))
                continue
            _, scan, flags = item
            text = chr(scan) if flags & 4 else {0x1C: "\r", 0x0F: "\t", 0x0E: "\b"}.get(scan, "")
            code = scan | (0x100 if flags & 1 else 0)
            up = bool(flags & 2)
            seen.append(Seen("key", "up" if up else "down", 0, 0,
                             {"scan": code, "text": text, "again": not up and code in held}))
            (held.discard if up else held.add)(code)
        return seen

    def test_run_stops_when_another_window_is_in_front(self):
        said, sent, codes = [], [], []
        run = self.script.Run(self.script.Recorder(), lambda *m: sent.append(m), lambda: (10, 10),
                              lambda _: False, codes.append, say=said.append)
        run.next()
        self.assertEqual((sent, codes, len(said)), ([], [1], 1))
        run.give_up()
        self.assertEqual(codes, [1])

    def test_the_whole_run_stays_within_the_limit(self):
        total = sum(item for step in self.script.STEPS for item in step.messages if isinstance(item, float))
        self.assertLess(total + 0.7, self.script.LIMIT - 3)


if __name__ == "__main__":
    unittest.main()
