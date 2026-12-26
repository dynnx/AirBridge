"""The window with a manager that has no devices: python -m unittest tests.test_window"""
import dataclasses
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
if sys.platform == "win32":
    os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")       # "offscreen" has no fonts of its own there
os.environ.setdefault("AIRBRIDGE_HOME", tempfile.mkdtemp(prefix="airbridge-test-"))
sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]

from PySide6.QtCore import QEvent, QMimeData, QPoint, QPointF, Qt, QUrl  # noqa: E402
from PySide6.QtGui import QDropEvent, QFontMetricsF  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from airbridge import model, text  # noqa: E402
from airbridge.app import desk, devices, theme, widgets, window  # noqa: E402
from airbridge.app.devices import picture_values  # noqa: E402
from airbridge.displays import Monitor  # noqa: E402
from airbridge.model import Device, DeviceView, Stats, WindowInfo  # noqa: E402
from fake_manager import FakeManager  # noqa: E402

app = QApplication.instance() or QApplication([])
theme.configure(app, theme.DARK)

PC = (0, 0, 2560, 1440)
MONITORS = [Monitor(1, r"\\.\DISPLAY1", 0, 0, 2560, 1440, 144, True),
            Monitor(2, r"\\.\DISPLAY2", -1920, 200, 1920, 1080, 60, False)]


class Geometry(unittest.TestCase):
    def test_lands_beside_the_nearest_edge(self):
        self.assertEqual(desk.place((2700, 100, 1000, 800), [PC]), (2560, 100))
        self.assertEqual(desk.place((-1300, 100, 1000, 800), [PC]), (-1000, 100))
        self.assertEqual(desk.place((500, -900, 1000, 800), [PC]), (500, -800))
        self.assertEqual(desk.place((500, 1300, 1000, 800), [PC]), (500, 1440))

    def test_lines_up_when_nearly_level(self):
        self.assertEqual(desk.place((2600, 30, 1000, 800), [PC], magnet=60), (2560, 0))
        self.assertEqual(desk.place((2600, 620, 1000, 800), [PC], magnet=60), (2560, 640))

    def test_always_touches_and_never_covers(self):
        others = [PC, (2560, 0, 2360, 1640), (-1920, 200, 1920, 1080)]
        for x in range(-5000, 6000, 700):
            for y in range(-3000, 4000, 700):
                spot = (*desk.place((x, y, 2048, 1536), others, 80), 2048, 1536)
                self.assertFalse(any(desk.overlap(spot, other) for other in others), (x, y, spot))
                grown = (spot[0] - 1, spot[1] - 1, spot[2] + 2, spot[3] + 2)
                self.assertTrue(any(desk.overlap(grown, other) for other in others), (x, y, spot))

    def test_arrow_keys_reach_every_side(self):
        rect = (2560, 0, 1000, 800)
        self.assertEqual(desk.nudge(rect, [PC], "right"), (2560, 0))          # nothing to stand on
        self.assertEqual(desk.nudge(rect, [PC], "left"), (-1000, 0))
        self.assertEqual(desk.nudge(rect, [PC], "below"), (2560, 120))
        for direction, side in (("above", "above"), ("below", "below")):
            spot = rect
            for _ in range(40):
                spot = (*desk.nudge(spot, [PC], direction), 1000, 800)
                if desk._touching(spot, [PC])[1] == side:
                    break
            self.assertEqual(desk._touching(spot, [PC])[1], side)


class Choices(unittest.TestCase):
    """The row of segments; Windows' Japanese letters are wider than those of the Mac."""

    def shown(self, control):
        """What is really written, by painting it."""
        seen = []
        real = widgets.elided

        def elided(text, font, width):
            seen.append(real(text, font, width))
            return seen[-1]
        with mock.patch.object(widgets, "elided", elided):
            control.grab()
        return seen

    def make(self, labels, width):
        control = widgets.Segmented([(label, i) for i, label in enumerate(labels)])
        control.resize(width, 32)
        self.addCleanup(control.deleteLater)
        return control

    LABELS = ["720p", "1080p", "1440p", "4K", "\u5143\u306e\u30b5\u30a4\u30ba" * 3]

    def test_a_long_text_gets_the_room_the_others_do_not_need(self):
        """Just enough room for all together, in whatever font this computer has: an equal share would cut the last."""
        metrics = QFontMetricsF(theme.font(theme.BODY))
        lengths = [metrics.horizontalAdvance(label) for label in self.LABELS]
        width = max(300, int(sum(lengths)) + 5 * 9 + 4)
        self.assertGreater(lengths[-1] + 6, (width - 4) / 5)
        control = self.make(self.LABELS, width)
        self.assertGreaterEqual(width, control.minimumSizeHint().width())
        for control._index in range(5):
            self.assertEqual(self.shown(control), self.LABELS)
        for length, given in zip(lengths, control._widths()):
            self.assertGreaterEqual(given, length + 6)
        self.assertAlmostEqual(sum(control._widths()), width - 4)

    def test_the_sizes_fit_in_the_panel_in_every_language(self):
        """In the one text size the app has: it names its sizes itself, so Windows' text size setting does not reach
        them, and display scaling makes the letters and the control larger together."""
        self.addCleanup(text.set_language, text.language())
        for code in text.languages():
            text.set_language(code)
            labels = [devices.size_name(height) for height in (720, 1080, 1440, 2160, 0)]
            with self.subTest(code):
                control = self.make(labels, devices.CONTROL_WIDTH)
                self.assertGreaterEqual(devices.CONTROL_WIDTH, control.minimumSizeHint().width())
                for control._index in range(5):
                    self.assertEqual(self.shown(control), labels)

    def test_short_texts_stay_equally_wide(self):
        control = self.make(["30 fps", "60 fps", "120 fps"], 372)
        self.assertEqual([round(width, 3) for width in control._widths()], [122.667] * 3)

    def test_without_enough_room_nothing_leaves_the_control(self):
        control = self.make(["A rather long text"] * 4, 200)
        self.assertAlmostEqual(sum(control._widths()), 196)
        self.assertTrue(all(label.endswith("\u2026") for label in self.shown(control)))

    def test_a_click_meets_the_segment_that_is_seen(self):
        control = self.make(["a", "b", "The long one of the three, by far"], 300)
        left = 2
        for index, width in enumerate(control._widths()):
            self.assertEqual((control._index_at(left + 1), control._index_at(left + width - 1)), (index, index))
            left += width
        self.assertEqual((control._index_at(-5), control._index_at(999)), (0, 2))


class WindowTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(window, "list_monitors", lambda: MONITORS[:1])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.manager = FakeManager()
        self.manager.app.theme = theme.DARK
        self.window = window.MainWindow(self.manager, self.manager.app)
        self.window.show()
        self.panel = self.window.screens.panel
        self.desk = self.window.screens.desk
        app.processEvents()
        self.addCleanup(self._close)

    def _close(self):
        self.window.prepare_quit()
        self.window.close()
        self.window.deleteLater()
        app.sendPostedEvents(None, QEvent.DeferredDelete)

    def wait(self, ms=120):
        QTest.qWait(ms)

    def updates(self):
        return [call[2] for call in self.manager.calls if call[0] == "update"]

    # ---- list and panel
    def test_shows_the_active_device_first(self):
        self.assertEqual(self.panel.view.id, "ipad:1")
        self.assertEqual(self.panel.connect_button.text(), "Disconnect")
        self.assertIn("60 fps over Wi-Fi", self.panel.status.text())

    def test_choices_reach_the_manager(self):
        self.panel.picture._choose(2)
        self.panel.touch.click()
        self.panel.show_choice._choose(0)
        self.assertEqual(self.updates(), [{"picture": "sharp"}, {"touch": False}, {"show": "mirror"}])

    def test_showing_a_device_changes_nothing(self):
        for view in self.manager.views():
            self.window.show_device(view.id)
            self.wait(60)
        self.assertEqual(self.updates(), [])

    def test_connect_and_disconnect(self):
        self.window.show_device("ipad:2")
        self.panel.connect_button.click()
        self.wait()
        self.assertEqual(self.panel.connect_button.text(), "Disconnect")
        self.panel.connect_button.click()
        self.assertEqual(self.manager.calls[-2:], [("connect", "ipad:2"), ("disconnect", "ipad:2")])

    def test_an_exact_value_makes_the_picture_custom(self):
        self.panel.advanced.setChecked(True)
        self.panel.size._choose(1)
        self.assertEqual(self.updates()[-1],
                         {"picture": "custom", "max_height": 1080, "fps": 60, "bitrate_mbps": 30})
        self.wait()
        self.assertIsNone(self.panel.picture.value())

    def test_the_bitrate_is_sent_once(self):
        self.panel.advanced.setChecked(True)
        for value in (31, 35, 40):
            self.panel.bitrate.setValue(value)
        self.wait(550)
        self.assertEqual([change["bitrate_mbps"] for change in self.updates()], [40])

    def test_one_window_asks_which(self):
        notes = WindowInfo(7, "Notes", "notepad.exe")
        with mock.patch.dict(sys.modules, {"airbridge.windows": mock.Mock(list_windows=lambda: [notes])}), \
                mock.patch("airbridge.windows", mock.Mock(list_windows=lambda: [notes]), create=True):
            self.panel.show_choice._choose(2)
            self.wait()
            self.assertEqual(self.updates(), [])
            self.assertFalse(self.panel.window_row.isHidden())
            self.assertEqual(self.panel.window_pick.itemText(0), "Notes")
            self.panel.window_pick.picked.emit(self.panel.window_pick.itemData(0))
        self.assertEqual(self.updates(), [{"show": "window", "window": "notepad.exe|Notes"}])

    def test_tv_has_no_touch_but_a_delay(self):
        self.window.show_device("tv:192.168.1.50")
        self.assertTrue(self.panel.touch.isHidden())
        self.assertTrue(self.panel.sound.isHidden())
        self.assertFalse(self.panel.tv_sound.isHidden())
        self.assertFalse(self.panel.tv_sound.isChecked())
        self.panel.tv_sound.click()
        self.assertEqual(self.updates(), [{"sound": True}])
        self.assertFalse(self.panel.delay_row.isHidden())
        self.assertEqual([value for _, value in self.panel.size._options], [720, 1080])

    def test_presets(self):
        pro = Device("a", model.IPAD, "Pro", picture=model.FAST, refresh=120)
        self.assertEqual(picture_values(pro), (1080, 120, 20))
        tv = Device("b", model.TV, "TV", picture=model.SHARP)
        self.assertEqual(picture_values(tv), (1080, 60, 50))

    def test_rename(self):
        self.panel.rename()
        self.panel.name_edit.setText("  Desk   iPad ")
        QTest.keyClick(self.panel.name_edit, Qt.Key_Return)
        self.assertEqual(self.updates(), [{"name": "Desk iPad"}])

    def test_escape_keeps_the_name(self):
        self.panel.rename()
        self.panel.name_edit.setText("Other")
        QTest.keyClick(self.panel.name_edit, Qt.Key_Escape)
        self.wait()
        self.assertEqual(self.updates(), [])
        self.assertFalse(self.panel.name.isHidden())

    def test_errors_offer_what_to_do(self):
        self.manager._set("ipad:2", state=model.ERROR, detail="No answer.", error_kind=model.ERR_NETWORK)
        self.window.show_device("ipad:2")
        self.assertFalse(self.panel.notice.isHidden())
        with mock.patch.object(self.window, "open_page") as opened:
            self.panel.notice._button.click()
        opened.assert_called_once_with("check")
        self.window.show_device("ipad:1")
        self.assertTrue(self.panel.notice.isHidden())

    def test_a_refusal_becomes_a_sentence(self):
        self.window.show_device("ipad:2")
        with mock.patch.object(self.manager, "connect", side_effect=RuntimeError("Eight devices at most.")), \
                self.assertLogs("airbridge", "ERROR"):
            self.panel.connect_button.click()
        self.assertFalse(self.window.screens.message.isHidden())
        self.assertEqual(self.window.screens.message._text.text(), "Eight devices at most.")

    def test_empty_and_safari(self):
        self.manager._views = []
        self.window.refresh()
        self.assertEqual(self.window.screens.stack.currentIndex(), 1)
        self.manager.app.browser_enabled = True
        self.window.refresh()
        self.assertEqual(self.window.screens.stack.currentIndex(), 0)
        self.assertFalse(self.window.screens.safari.isHidden())
        self.assertTrue(self.panel.isHidden())
        self.manager.app.browser_enabled = False

    def test_the_first_text_is_not_cut_off(self):
        text = self.window.screens.empty.text
        for count in (0, 1, 2):
            self.window.screens.empty.set_nearby(count)
            self.assertGreaterEqual(text.height(), text.heightForWidth(text.width()))

    # ---- updates
    def test_many_changes_become_one_refresh(self):
        self.wait()
        with mock.patch.object(self.manager, "views", wraps=self.manager.views) as views:
            threads = [threading.Thread(target=lambda: [self.manager.on_change() for _ in range(200)])
                       for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.wait(200)
            self.assertLessEqual(views.call_count, 3)
            self.assertGreaterEqual(views.call_count, 1)

    def test_a_refresh_keeps_focus_and_rows(self):
        row = self.window.screens.list.row("ipad:2")
        self.window.activateWindow()
        self.panel.touch.setFocus()
        self.manager._set("ipad:1", stats=Stats(58, 13, 9, 2360, 1640, "H.264", "NVIDIA"))
        self.wait()
        self.assertIs(self.window.focusWidget(), self.panel.touch)
        self.assertIs(self.window.screens.list.row("ipad:2"), row)
        self.assertIn("58 fps", self.panel.status.text())

    def test_the_listener_before_us_still_hears(self):
        heard = []
        manager = FakeManager(on_change=lambda: heard.append(1))
        other = window.MainWindow(manager, manager.app)
        manager.on_change()
        self.assertEqual(heard, [1])
        other.deleteLater()

    def test_state_for_the_tray(self):
        states = []
        self.window.state_changed.connect(states.append)
        self.manager.stop_all()
        self.wait()
        self.assertEqual((self.window.state, states), ("idle", ["idle"]))

    def test_close_goes_to_the_tray(self):
        hidden = []
        self.window.hidden_to_tray.connect(lambda: hidden.append(1))
        self.window.close()
        self.assertEqual((hidden, self.window.isVisible()), ([1], False))

    def test_theme_from_the_settings(self):
        self.manager.update_app(theme="light")
        self.wait()
        self.assertFalse(theme.dark)
        self.manager.update_app(theme="dark")
        self.wait()
        self.assertTrue(theme.dark)

    # ---- the desk
    def drag(self, tile, by: QPoint, release=True):
        middle = tile.rect().center()
        QTest.mousePress(tile, Qt.LeftButton, Qt.NoModifier, middle)
        start = tile.pos()
        for part in (0.5, 1.0):
            aim = start + QPoint(round(by.x() * part), round(by.y() * part))
            QTest.mouseMove(tile, middle + aim - tile.pos())
        if release:
            QTest.mouseRelease(tile, Qt.LeftButton, Qt.NoModifier, middle)

    def test_dragging_sends_the_new_position(self):
        tile = self.desk._tiles["ipad:1"]
        self.drag(tile, QPoint(-self.desk.width(), 0))
        self.assertEqual(self.updates(), [{"position": [-2360, 0]}])
        self.wait()
        self.assertEqual(self.desk.screen("ipad:1").rect[:2], (-2360, 0))     # stays until Windows answers
        self.manager._set("ipad:1", rect=(-2360, 0, 2360, 1640))
        self.wait()
        self.assertEqual(self.desk.screen("ipad:1").rect[:2], (-2360, 0))
        self.assertFalse(self.desk._moves)

    def test_nothing_moves_under_the_mouse(self):
        tile = self.desk._tiles["ipad:1"]
        self.drag(tile, QPoint(-60, 20), release=False)
        where = tile.pos()
        self.manager._set("ipad:1", rect=(0, 1440, 2360, 1640))
        self.wait()
        self.assertEqual(tile.pos(), where)
        self.assertIs(self.desk._tiles["ipad:1"], tile)
        QTest.mouseRelease(tile, Qt.LeftButton)

    def test_a_position_windows_refuses_goes_back(self):
        with mock.patch.object(desk, "TRUST_S", 0.0):
            self.drag(self.desk._tiles["ipad:1"], QPoint(-self.desk.width(), 0))
        self.desk._moves["ipad:1"].until = time.monotonic() - 1
        self.desk._forget_moves()
        self.assertEqual(self.desk.screen("ipad:1").rect[:2], (2560, 0))

    def test_arrow_keys_send_once(self):
        tile = self.desk._tiles["ipad:1"]
        for _ in range(3):
            QTest.keyClick(tile, Qt.Key_Down)
        self.assertEqual(self.updates(), [])
        self.wait(desk.COMMIT_MS + 150)
        self.assertEqual(self.updates(), [{"position": [2560, 360]}])

    def test_extra_screens_are_not_shown_twice(self):
        extra = Monitor(3, r"\\.\DISPLAY18", 2560, 0, 2360, 1640, 60, False)
        with mock.patch.object(window, "list_monitors", lambda: MONITORS + [extra]):
            self.window.refresh()
        self.assertEqual(set(self.desk._tiles), {MONITORS[0].device, MONITORS[1].device, "ipad:1"})
        self.assertIn("Living Room", self.desk.screen(MONITORS[0].device).subtitle)

    def test_everything_with_focus_has_a_name(self):
        for widget in self.window.findChildren(window.QWidget):
            if widget.focusPolicy() & Qt.TabFocus and not widget.isHidden() and widget.isVisible():
                name = widget.accessibleName() or getattr(widget, "text", lambda: "")()
                self.assertTrue(name, repr(widget))


class ManyDevices(unittest.TestCase):
    def test_eight_devices_at_the_smallest_size(self):
        manager = FakeManager()
        manager.app.theme = theme.DARK
        base = manager._views[0]
        manager._views = [
            DeviceView(dataclasses.replace(base.device, id=f"ipad:{n}",
                                           name=f"A rather long name for iPad number {n}"),
                       model.LIVE, rect=(2560 + n * 2360, 0, 2360, 1640), route="Wi-Fi") for n in range(8)]
        with mock.patch.object(window, "list_monitors", lambda: MONITORS):
            shown = window.MainWindow(manager, manager.app)
            shown.resize(shown.minimumSize())
            shown.show()
            app.processEvents()
        self.assertEqual((shown.width(), shown.height()), (760, 560))
        for tile in shown.screens.desk._tiles.values():
            self.assertTrue(shown.screens.desk.rect().contains(tile.geometry()))
            self.assertGreater(tile.width(), 10)
        shown.prepare_quit()
        shown.close()
        shown.deleteLater()


class Files(unittest.TestCase):
    def panel(self, **changes):
        manager = FakeManager()
        view = manager.view("ipad:1")
        manager._set("ipad:1", device=dataclasses.replace(view.device, **changes.pop("device", {})), **changes)
        panel = devices.DevicePanel(manager)
        panel.set_view(manager.view("ipad:1"))
        panel.resize(420, 900)
        self.addCleanup(panel.deleteLater)
        return manager, panel

    def drag(self, panel, *urls):
        data = QMimeData()
        data.setUrls([QUrl(url) for url in urls])
        event = QDropEvent(QPointF(5, 5), Qt.CopyAction | Qt.MoveAction, data, Qt.LeftButton, Qt.NoModifier)
        event.ignore()
        panel.dropEvent(event)
        return event.isAccepted()

    def test_off_until_switched_on(self):
        manager, panel = self.panel()
        self.assertFalse(panel.share_out.isChecked() or panel.share_in.isChecked() or not panel.files.isHidden())
        self.assertFalse(self.drag(panel, "file:///a/b.txt"))
        QTest.mouseClick(panel.share_out, Qt.LeftButton)
        self.assertIn(("update", "ipad:1", {"share_out": True}), manager.calls)
        manager.calls.clear()
        panel.set_view(manager.view("ipad:1"))
        self.assertFalse(panel.files.isHidden())
        self.assertTrue(self.drag(panel, "file:///a/b.txt", "file:///a/c.txt"))
        self.assertFalse(self.drag(panel, "https://example.com/x") or self.drag(panel, "file:///a", "https://b.c/"))
        self.assertEqual([call[:2] for call in manager.calls], [("send_files", "ipad:1")])

    def test_an_app_that_does_not_know_it(self):
        _, panel = self.panel(device={"share_out": True}, can_share=False)
        self.assertFalse(panel.files.choose.isEnabled())
        self.assertIn("Update", panel.files.hint.text())
        self.assertFalse(self.drag(panel, "file:///a/b.txt"))

    def test_the_list(self):
        states = ["done"] * 6 + ["running", "waiting", "failed"]
        manager, panel = self.panel(device={"share_out": True}, transfers=tuple(
            model.Transfer(n, f"{n}.txt", n % 2 == 0, 100, 50, state, "Why" if state == "failed" else "", "/a/x")
            for n, state in enumerate(states)))
        rows = panel.files._lines
        self.assertEqual(sorted(rows), [4, 5, 6, 7, 8])
        self.assertEqual((rows[6].bar.value(), rows[8].state.text()), (500, "Why"))
        self.assertEqual([n for n, row in rows.items() if not row.show_it.isHidden()], [5])
        rows[6].stop.click()
        panel.files.clear.click()
        self.assertEqual(manager.calls, [("cancel_transfer", "ipad:1", 6), ("clear_transfers", "ipad:1")])
        panel.set_view(manager.view("ipad:1"))
        self.assertEqual(panel.files._lines, {})


if __name__ == "__main__":
    unittest.main()
