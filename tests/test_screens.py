"""Extra screens, their arrangement and scaling, and the list of windows.  Nothing real is changed."""
import ctypes
import os
import subprocess
import tempfile
import threading
import unittest
from dataclasses import replace
from unittest import mock

os.environ.setdefault("AIRBRIDGE_HOME", tempfile.mkdtemp())

from airbridge import displays, vdisplay, windows                      # noqa: E402
from airbridge.displays import Monitor                                 # noqa: E402
from airbridge.model import WindowInfo                                 # noqa: E402
from airbridge.vdisplay import BUILT_IN_MODES, Slot, VirtualDisplay    # noqa: E402

IPADS = [(2360, 1640, 60), (2266, 1488, 60), (2752, 2064, 120), (2388, 1668, 120), (2732, 2048, 120)]


def screen(number, x=0, y=0, width=2560, height=1440, index=None, primary=False):
    virtual = index is not None
    return Monitor(number, rf"\\.\DISPLAY{number}", x, y, width, height, 60, primary,
                   device_id="MONITOR\\PSCCDD0\\x" if virtual else "MONITOR\\SAM793F\\x",
                   path=rf"\\?\DISPLAY#PSCCDD0#1&UID{256 + index}#x" if virtual else rf"\\?\DISPLAY#{number}")


class FakePc:
    """Windows and the driver: monitors come and go, and Windows moves things about."""

    def __init__(self):
        self.monitors = [screen(1, primary=True), screen(2, x=2560)]
        self.extra_modes = set()
        self.names = 10
        self.refuse_turning = False
        self.stranger_first = False
        self.no_monitor = False

    def ioctl(self, display, code, payload=b""):
        if code == vdisplay._IOCTL_ADD:
            index = next(i for i in range(16) if all(m.connector != 256 + i for m in self.monitors))
            if self.no_monitor:
                return index
            if self.stranger_first:
                self.monitors.append(self._new(index + 7))
            self.monitors.append(self._new(index))
            self.monitors[1] = replace(self.monitors[1], x=-2560)      # the kind of thing Windows does
            return index
        if code == vdisplay._IOCTL_REMOVE:
            index = payload[0] * 256 + payload[1]
            self.monitors = [m for m in self.monitors if m.connector != 256 + index]
            self.monitors[1] = replace(self.monitors[1], x=-2560)
            self.monitors = [replace(m, width=2256, height=1504, refresh=60) if m.virtual else m
                             for m in self.monitors]                   # seen on Windows 11
        return 0

    def _new(self, index):
        self.names += 1
        return screen(self.names, x=5120 + index * 1280, width=1280, height=720, index=index)

    def set_mode(self, device, width, height, refresh, orientation=None):
        native = (height, width, refresh) if orientation else (width, height, refresh)
        if native not in self.modes(device) or (orientation and self.refuse_turning):
            return False
        self._change(device, width=width, height=height, refresh=refresh)
        return True

    def modes(self, _device):
        return BUILT_IN_MODES | self.extra_modes

    def arrange(self, wanted):
        for device, (x, y) in wanted.items():
            self._change(device, x=x, y=y)
        return True

    def _change(self, device, **values):
        self.monitors = [replace(m, **values) if m.device == device else m for m in self.monitors]

    def patches(self):
        fake = self
        return [
            mock.patch.object(displays, "list_monitors", lambda: list(fake.monitors)),
            mock.patch.object(vdisplay, "list_monitors", lambda: list(fake.monitors)),
            mock.patch.object(vdisplay, "list_modes", self.modes),
            mock.patch.object(vdisplay, "set_mode", self.set_mode),
            mock.patch.object(vdisplay, "arrange", self.arrange),
            mock.patch.object(vdisplay, "extend_desktop", lambda: True),
            mock.patch.object(vdisplay, "_open_device", lambda: 1),
            mock.patch.object(vdisplay, "_api", lambda: (mock.MagicMock(), mock.MagicMock())),
            mock.patch.object(vdisplay, "read_slots", lambda: {}),
            mock.patch.object(vdisplay, "_POLL", 0.005),
            mock.patch.object(VirtualDisplay, "_ioctl", lambda display, *args: fake.ioctl(display, *args)),
        ]


class PcCase(unittest.TestCase):
    def setUp(self):
        self.pc = FakePc()
        for patch in self.pc.patches():
            patch.start()
            self.addCleanup(patch.stop)
        vdisplay._not_loaded.clear()
        self.addCleanup(vdisplay._not_loaded.clear)
        self.addCleanup(vdisplay._plugged.clear)


class ExtraScreens(PcCase):
    def test_two_sizes_and_everything_restored(self):
        self.pc.extra_modes = {(2360, 1640, 60), (2752, 2064, 120)}
        before = list(self.pc.monitors)
        first, second = VirtualDisplay(), VirtualDisplay()
        a = first.create(2360, 1640, 60)
        b = second.create(2752, 2064, 120)
        self.assertEqual((a.width, a.height, b.width, b.height, b.refresh), (2360, 1640, 2752, 2064, 120))
        self.assertNotEqual(a.device, b.device)
        self.assertEqual(self.pc.monitors[1].x, 2560)                  # the real one stayed in its place
        first.destroy()
        self.assertEqual([m for m in self.pc.monitors if m.virtual], [b])      # same place, same size
        self.assertTrue(vdisplay.screens_in_use())
        second.destroy()
        second.destroy()
        self.assertEqual(self.pc.monitors, before)
        self.assertFalse(vdisplay.screens_in_use())

    def test_many_threads_get_their_own_screen(self):
        shown = {}

        def plug(index):
            shown[index] = VirtualDisplay().create(1920 if index % 2 else 2560, 1080 if index % 2 else 1440)

        threads = [threading.Thread(target=plug, args=(i,)) for i in range(4)]
        [thread.start() for thread in threads]
        [thread.join(10) for thread in threads]
        self.assertEqual(len({monitor.device for monitor in shown.values()}), 4)
        self.assertTrue(all(m.width == (1920 if i % 2 else 2560) for i, m in shown.items()))
        [display.destroy() for display in list(vdisplay._plugged)]

    def test_screen_of_another_program_is_not_taken(self):
        self.pc.stranger_first = True
        display = VirtualDisplay()
        self.assertEqual(display.create().connector, 256)
        display.destroy()

    def test_portrait_and_resize(self):
        self.pc.extra_modes = {(2360, 1640, 60)}
        display = VirtualDisplay()
        monitor = display.create(1640, 2360)
        self.assertEqual((monitor.width, monitor.height), (1640, 2360))
        monitor = display.resize(2360, 1640)
        self.assertEqual((monitor.width, monitor.height), (2360, 1640))
        display.destroy()
        with self.assertRaises(vdisplay.VirtualDisplayError):
            display.resize(2360, 1640)

    def test_nearest_size_and_no_turning(self):
        display = VirtualDisplay()
        monitor = display.create(2360, 1640, 60)
        self.assertEqual((monitor.width, monitor.height), (2496, 1664))
        display.destroy()
        self.pc.refuse_turning = True
        self.assertGreater(display.create(1640, 2360, 60).width, 0)    # some picture, not an error
        display.destroy()

    def test_a_stalled_driver_is_asked_again_to_unplug(self):
        """The other screen's keep-alive would keep a forgotten one plugged in."""
        first, second = VirtualDisplay(), VirtualDisplay()
        first.create()
        second.create()
        real, stalled = self.pc.ioctl, []

        def ioctl(display, code, payload=b""):
            if code == vdisplay._IOCTL_REMOVE and not stalled:
                stalled.append(code)
                raise vdisplay.VirtualDisplayError("the virtual display driver did not respond")
            return real(display, code, payload)
        with mock.patch.object(self.pc, "ioctl", ioctl):
            first.destroy()
        self.assertEqual(len([m for m in self.pc.monitors if m.virtual]), 1)
        second.destroy()

    def test_nothing_left_behind_when_it_fails(self):
        self.pc.no_monitor = True
        with self.assertRaises(vdisplay.VirtualDisplayError):
            VirtualDisplay().create(timeout=0.05)
        self.assertFalse(vdisplay._plugged)
        self.pc.no_monitor = False
        with self.assertRaises(vdisplay.NoLongerWanted):
            VirtualDisplay().create(wanted=iter((True, False)).__next__)
        self.assertEqual(len(self.pc.monitors), 2)


class Sizes(PcCase):
    def setUp(self):
        super().setUp()
        self.slots = {}
        self.commands = []
        self.answer = 0
        for name, value in (("read_slots", lambda: dict(self.slots)), ("driver_installed", lambda: True),
                            ("run_elevated", self.elevated)):
            patch = mock.patch.object(vdisplay, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def elevated(self, program, arguments, timeout):
        self.commands.append(arguments)
        if self.answer is not None:
            self.slots.update(self.writes)
        return self.answer

    def add(self, *modes):
        plan = vdisplay.plan_slots

        def spy(*args):
            self.writes, complete = plan(*args)
            return self.writes, complete

        with mock.patch.object(vdisplay, "plan_slots", spy):
            return vdisplay.add_modes(modes)

    def test_missing(self):
        self.assertEqual(vdisplay.modes_missing(IPADS + [(1640, 2360, 60), (1920, 1080, 120)]), IPADS)
        self.slots = {0: Slot(2360, 1640, 120)}
        self.assertEqual(vdisplay.modes_missing([(2360, 1640, 60), (1640, 2360, 120)]), [])

    def test_five_ipads_with_one_question(self):
        self.assertTrue(self.add(*IPADS))
        self.assertEqual(len(self.commands), 1)
        self.assertEqual(sorted(slot.mode for slot in self.slots.values()), sorted(IPADS))
        self.assertIn("/restart-device", self.commands[0])
        self.assertTrue(self.add(*IPADS))
        self.assertEqual(len(self.commands), 1)                        # nothing to ask any more

    def test_declined(self):
        self.answer = None
        self.assertFalse(self.add(IPADS[0]))
        self.assertEqual(vdisplay.modes_missing(IPADS[:1]), IPADS[:1])

    def test_no_restart_while_a_screen_is_in_use(self):
        self.pc.monitors.append(screen(9, index=0))
        self.assertFalse(self.add(IPADS[0]))
        self.assertNotIn("pnputil", self.commands[0])
        self.assertFalse(self.add(IPADS[0]))
        self.assertEqual(len(self.commands), 1)                        # stored already: no second question
        self.assertEqual(vdisplay.modes_missing(IPADS[:1]), IPADS[:1])
        self.pc.monitors.pop()
        self.assertTrue(self.add(IPADS[0]))                            # now only the restart is left
        self.assertNotIn("reg.exe", self.commands[1])
        self.assertEqual(vdisplay.modes_missing(IPADS[:1]), [])

    def test_a_possible_size(self):
        self.assertTrue(all(vdisplay.mode_possible(mode) for mode in IPADS + [(1640, 2360, 60)]))
        self.assertFalse(vdisplay.mode_possible((320, 1488, 60)))

    def test_nonsense_is_refused(self):
        for mode in ((0, 0, 60), (2361, 1640, 60), (20000, 1640, 60), (2360, 1640, 0)):
            self.assertFalse(self.add(mode))
        self.assertFalse(self.commands)

    def test_which_place_is_replaced(self):
        slots = {i: Slot(*mode, added=100 - i) for i, mode in enumerate(IPADS)}
        slots[4].added = 0                                             # another program's
        new = (2160, 1620, 60)
        writes, complete = vdisplay.plan_slots(slots, [new], [(2064, 2752)], 500)
        self.assertEqual((list(writes), complete), ([3], True))        # our oldest one
        writes, _ = vdisplay.plan_slots(slots, [new, IPADS[3]], [], 500)
        self.assertEqual(list(writes), [2])                            # the oldest is wanted too
        writes, _ = vdisplay.plan_slots(slots, [(1640, 2360, 120)], [], 500)
        self.assertEqual(writes, {0: Slot(2360, 1640, 120, 500)})      # same size, faster: same place
        foreign = {i: Slot(1000 + i, 800, 60) for i in range(5)}
        self.assertEqual(vdisplay.plan_slots(foreign, [new], [], 500), ({}, False))

    def test_command_line_survives_cmd(self):
        line = vdisplay.slot_commands({0: Slot(2360, 1640, 60, 7), 3: Slot(2752, 2064, 120, 7)}, True)
        system = os.path.join(os.environ["SystemRoot"], "System32")
        cmd = os.path.join(system, "cmd.exe")
        for program in ("reg.exe", "pnputil.exe"):                     # only print what would be run
            line = line.replace(f'"{os.path.join(system, program)}"', f'"{cmd}" /c echo {program}')
        done = subprocess.run(f'"{cmd}" /d /c "{line}"', capture_output=True, text=True, timeout=20)
        lines = done.stdout.split("\n")
        self.assertEqual(done.returncode, 0)
        self.assertEqual(lines[0].strip(), r'reg.exe add "HKLM\SOFTWARE\Parsec\vdd\0" /v width '
                                           r'/t REG_DWORD /d 2360 /f /reg:64')
        self.assertEqual(lines[8].strip(), r'pnputil.exe /restart-device /deviceid "Root\Parsec\VDA"')

    def test_choices(self):
        def best(*wanted, offered=BUILT_IN_MODES):
            return tuple(vdisplay.mode_choices(offered, *wanted)[0])

        self.assertEqual(best(1920, 1080, 60), (1920, 1080, 60, False))
        self.assertEqual(best(1080, 1920, 120), (1080, 1920, 240, True))
        self.assertEqual(best(1640, 2360, 60), (1664, 2496, 60, True))
        self.assertEqual(best(1640, 2360, 60, offered={(2360, 1640, 60), (1640, 2360, 60)}),
                         (1640, 2360, 60, False))
        self.assertEqual(vdisplay.mode_choices([], 1920, 1080, 60), [])


class Arrangement(unittest.TestCase):
    def setUp(self):
        self.monitors = [screen(1, primary=True), screen(2, x=2560), screen(3, x=5120, index=0)]
        self.user32 = mock.MagicMock()
        self.calls = []
        self.result = 0

        def change(device, mode, _window, flags, _param):
            self.calls.append((device, mode and (mode._obj.dmPositionX, mode._obj.dmPositionY,
                                                 mode._obj.dmFields), flags))
            return self.result if device else 0

        self.user32.ChangeDisplaySettingsExW.side_effect = change
        for name, value in (("list_monitors", lambda: self.monitors), ("_user32", lambda: self.user32)):
            patch = mock.patch.object(displays, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def test_all_move_together_around_the_main_one(self):
        one, two, three = (m.device for m in self.monitors)
        self.assertTrue(displays.arrange({one: (100, 50), two.lower(): (-2460, 50), three: (100, 1490)}))
        noted = displays.CDS_UPDATEREGISTRY | displays.CDS_NORESET
        self.assertEqual(self.calls, [(two, (-2560, 0, displays.DM_POSITION), noted),
                                      (three, (0, 1440, displays.DM_POSITION), noted), (None, None, 0)])

    def test_main_unknown_unchanged_and_refused(self):
        one, two, _ = (m.device for m in self.monitors)
        self.assertFalse(displays.set_position(one, 10, 10))
        self.assertFalse(displays.set_position("nope", 10, 10))
        self.assertTrue(displays.set_position(two, 2560, 0))
        self.assertEqual(self.calls, [])
        self.result = -2
        self.assertFalse(displays.set_position(two, 0, 1440))
        self.assertEqual(self.calls[-1], (None, None, 0))


class Scaling(unittest.TestCase):
    def setUp(self):
        self.info = displays._ScaleGet(minimum=-2, current=0, maximum=3)       # recommended: 150 %
        self.fails = 0
        user32 = mock.MagicMock()

        def change(pointer):
            if not self.fails:
                self.info.current = pointer._obj.wanted
            return self.fails

        user32.DisplayConfigSetDeviceInfo.side_effect = change
        for name, value in (("_user32", lambda: user32), ("_scale_info", lambda device: self.info),
                            ("find_monitor", lambda device: screen(1, width=2360, height=1640))):
            patch = mock.patch.object(displays, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def test_steps(self):
        self.assertEqual(displays.get_scale("x"), 150)
        for wanted, got in ((100, 100), (0, 175), (210, 200), (500, 225)):
            self.assertTrue(displays.set_scale("x", wanted))
            self.assertEqual(displays.get_scale("x"), got)

    def test_soft_failure(self):
        self.fails = 31
        self.assertFalse(displays.set_scale("x", 200))
        self.info = None
        self.assertFalse(displays.set_scale("x", 200))
        self.assertEqual(displays.get_scale("x"), 0)

    def test_structures(self):
        sizes = [ctypes.sizeof(kind) for kind in (
            displays._PathInfo, displays._ModeInfo, displays._SourceName, displays._ScaleGet,
            displays._ScaleSet)]
        self.assertEqual(sizes, [72, 64, 84, 32, 24])


class Windows(unittest.TestCase):
    def test_taskbar_rule(self):
        rule = windows._is_app_window
        self.assertTrue(rule(0, 0, False))
        self.assertFalse(rule(0, 0, True))
        self.assertTrue(rule(0, windows._WS_EX_APPWINDOW, True))
        self.assertFalse(rule(0, windows._WS_EX_TOOLWINDOW, False))
        self.assertFalse(rule(0, windows._WS_EX_NOACTIVATE, False))
        self.assertFalse(rule(windows._WS_CHILD, 0, False))

    def test_find(self):
        there = [WindowInfo(1, "Letter.txt - Notepad", "notepad.exe"), WindowInfo(2, "a|b", "Code.exe"),
                 WindowInfo(3, "Shopping list - Notepad", "notepad.exe")]
        with mock.patch.object(windows, "list_windows", lambda: there):
            def handle(key):
                found = windows.find_window(key)
                return found and found.handle

            self.assertEqual(handle(there[0].key), 1)
            self.assertEqual(handle("notepad.exe|*Letter.txt - Notepad"), 1)
            self.assertEqual(handle("code.exe|something else"), 2)
            self.assertEqual(handle("Code.exe|a|b"), 2)
            self.assertIsNone(handle("notepad.exe|qqqq"))
            self.assertIsNone(handle("paint.exe|x"))
            self.assertIsNone(handle(""))

    def test_real_list_is_plausible(self):
        for window in windows.list_windows():
            self.assertTrue(window.title and window.width > 0 and window.height > 0)
        self.assertFalse(windows.is_open(0))
        self.assertIsNone(windows.window_rect(0))


if __name__ == "__main__":
    unittest.main()
