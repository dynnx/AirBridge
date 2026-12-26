"""The pages, dialogs, tray and start-up, with a stand-in manager and nothing on the screen."""
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")
os.environ.setdefault("AIRBRIDGE_HOME", tempfile.mkdtemp(prefix="airbridge-test-"))
os.environ["AIRBRIDGE_INSTANCE"] = f"AirBridge-test-{os.getpid()}"
sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]

from PySide6.QtCore import QEvent, Qt, QThread, Signal  # noqa: E402
from PySide6.QtGui import QGuiApplication, QKeyEvent  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QDialog, QWidget  # noqa: E402

from airbridge.app import actions, autostart, dialogs, main, pages, theme, tray, workers  # noqa: E402
from airbridge.model import (IPAD, LIVE, MIRROR, OFFLINE, READY, TV, WINDOW, Check, Device, DeviceView,  # noqa: E402
                             Found, WindowInfo)
from airbridge.updater import Update  # noqa: E402
from fake_manager import FakeManager, FakePairing  # noqa: E402

app = QApplication.instance() or QApplication([])
theme.configure(app, "dark")


def until(condition, seconds=4.0):
    end = time.monotonic() + seconds
    while not condition() and time.monotonic() < end:
        app.processEvents()
        time.sleep(0.005)
    return bool(condition())


class Lines(QThread):
    line, failed = Signal(object), Signal(str)
    checks = []

    def __init__(self, manager, parent=None):
        super().__init__(parent)

    def run(self):
        for check in self.checks:
            self.line.emit(check)


class TvWorker(QThread):
    ready, succeeded, failed = Signal(), Signal(), Signal(str)
    made = []

    def __init__(self, address, name, parent=None):
        super().__init__(parent)
        self.address = address
        self.made.append(self)

    def run(self):
        self.ready.emit()

    def submit(self, secret, is_password):
        self.answer = secret, is_password
        if secret in ("1234", "word"):
            self.succeeded.emit()
        else:
            self.failed.emit("Not accepted.")

    def cancel(self):
        pass


class Code(unittest.TestCase):
    def test_typing_and_pasting(self):
        entry, done = dialogs.CodeEntry(6), []
        entry.completed.connect(done.append)
        entry.show()
        QTest.keyClicks(entry, "48x2")
        self.assertEqual(entry.text(), "482")
        entry.selectAll()
        QGuiApplication.clipboard().setText(" 482 913\n")
        entry.paste()
        self.assertEqual((entry.text(), done), ("482913", ["482913"]))
        QTest.keyClick(entry, Qt.Key_Backspace)
        self.assertEqual(entry.text(), "48291")

    def test_a_new_code_starts_empty(self):
        entry = dialogs.CodeEntry(6)
        entry.show()
        QTest.keyClicks(entry, "111111")
        entry.show_wrong()
        entry.restart()
        QTest.keyClicks(entry, "4")
        self.assertEqual(entry.text(), "4")


class Pairing(unittest.TestCase):
    def setUp(self):
        self.manager = FakeManager()

    def test_ipad(self):
        dialog = dialogs.PairIpadDialog(self.manager, self.manager.found()[0])
        dialog.show()
        self.assertTrue(until(dialog.code.isEnabled))
        self.assertFalse(dialog.ok_button.isEnabled())
        QTest.keyClicks(dialog.code, "111111")
        self.assertIn("Type the new code", dialog.error.text())
        self.assertEqual((dialog.code.text(), dialog.code.isEnabled()), ("", True))
        QTest.keyClicks(dialog.code, "550172")                     # the first code is used up
        self.assertTrue(until(lambda: dialog.result() == QDialog.Accepted))

    def test_ipad_gives_up_and_starts_again(self):
        dialog = dialogs.PairIpadDialog(self.manager, self.manager.found()[0])
        dialog.show()
        for _ in range(3):
            QTest.keyClicks(dialog.code, "111111")
        self.assertTrue(until(lambda: dialog.ok_button.text() == "Try again"))
        self.assertFalse(dialog.code.isEnabled())
        dialog.ok_button.click()
        self.assertTrue(until(dialog.code.isEnabled))
        self.assertEqual(dialog.code.text(), "")
        dialog.reject()

    def test_callbacks_from_another_thread(self):
        class Slow(FakePairing):
            def submit(self, code):
                threading.Thread(target=super().submit, args=(code,)).start()

        with mock.patch.object(self.manager, "pair_ipad", return_value=Slow()):
            dialog = dialogs.PairIpadDialog(self.manager, self.manager.found()[0])
        dialog.show()
        QTest.keyClicks(dialog.code, "111111")
        self.assertFalse(dialog.code.isEnabled())
        self.assertTrue(until(dialog.code.isEnabled))
        QTest.keyClicks(dialog.code, "550172")
        self.assertTrue(until(lambda: dialog.result() == QDialog.Accepted))

    def test_ipad_that_vanished(self):
        with mock.patch.object(self.manager, "pair_ipad", side_effect=KeyError("ipad:9")):
            dialog = dialogs.PairIpadDialog(self.manager, self.manager.found()[0])
        self.assertIn("does not answer", dialog.error.text())
        self.assertTrue(dialog.ok_button.isEnabled())
        dialog.reject()

    def test_tv_code_and_password(self):
        found = Found("tv:192.168.1.51", TV, "Bedroom", "192.168.1.51")
        with mock.patch.object(dialogs.PairTvDialog, "worker_class", TvWorker):
            dialog = dialogs.PairTvDialog(self.manager, found)
            dialog.show()
            self.assertTrue(until(dialog.code.isEnabled))
            QTest.keyClicks(dialog.code, "9999")
            self.assertTrue(until(lambda: dialog.ok_button.text() == "Try again"))
            dialog.ok_button.click()
            self.assertTrue(until(dialog.switch.isVisible))
            dialog.switch.click()
            QTest.keyClicks(dialog.password, "word")
            dialog.ok_button.click()
            self.assertEqual(dialog.result(), QDialog.Accepted)
            self.assertEqual(TvWorker.made[-1].answer, ("word", True))
        self.assertIn(("add_tv", "192.168.1.51"), self.manager.calls)


class Adding(unittest.TestCase):
    def test_found_devices_and_a_new_one_on_the_cable(self):
        manager = FakeManager()
        dialog = dialogs.AddDeviceDialog(manager)
        dialog.show()
        rows = dialog.content.finder.findChildren(dialogs._FoundRow)
        self.assertEqual([row.found.name for row in rows], ["New iPad", "Bedroom"])
        self.assertIn("rescan", manager.calls)
        manager._views.append(DeviceView(Device("ipad:9", IPAD, "New iPad"), READY, route="Cable"))
        dialog.content.finder.refresh()
        self.assertEqual((dialog.device_id, dialog.result()), ("ipad:9", QDialog.Accepted))

    def test_cable_waits_for_the_ipad(self):
        manager = FakeManager()
        cable = Found("ipad:1", IPAD, "Studio iPad", detail="Tap Pair on the iPad.", asking=True)   # known, but it forgot this PC
        with mock.patch.object(manager, "found", return_value=[cable]):
            finder = dialogs.DeviceFinder(manager)
        row, = finder.findChildren(dialogs._FoundRow)
        self.assertEqual(row.findChildren(dialogs.Button), [])
        self.assertTrue(row.findChildren(dialogs.Spinner))

    def test_address(self):
        how, sent = dialogs.HowTo(), []
        how.address.connect(sent.append)
        for text in ("tv", "300.1.1.1", "127.0.0.1", "192.168.1"):
            how.field.setText(text)
            how._send()
            self.assertFalse(how.wrong.isHidden())
        how.field.setText(" 192.168.1.51 ")
        how._send()
        self.assertEqual(sent, ["192.168.1.51"])


class GettingTheApp(unittest.TestCase):
    def test_safari_and_a_closed_firewall(self):
        page = dialogs.GetApp(FakeManager())
        with mock.patch("airbridge.firewall.ipad_allowed", return_value=False), \
                mock.patch("airbridge.firewall.allow_through_firewall", return_value=True) as allow:
            page.safari_button.click()
            self.assertTrue(until(lambda: page._blocked))
            self.assertTrue(page.qr.isHidden())
            page.safari_button.click()
            self.assertTrue(until(lambda: not page._blocked))
        allow.assert_called_once_with(browser=True)
        self.assertFalse(page.qr.isHidden())


class Checks(unittest.TestCase):
    def run_list(self, checks):
        with mock.patch.object(pages.CheckList, "worker_class", Lines), mock.patch.object(Lines, "checks", checks), \
                mock.patch.object(pages, "CHECK_STAGGER_MS", 1):
            page = pages.CheckPage(FakeManager())
            page.show()
            self.assertTrue(until(lambda: not page.checklist.running))
        return page

    def test_missing_lines(self):
        page = self.run_list([Check("graphics", "Graphics card", True, "Ready."), Check("new", "New", True, "Fine.")])
        self.assertEqual(page.heading.text(), "Not everything could be checked")
        self.assertEqual(page.checklist.lines["cable"].check.ok, None)
        self.assertIn("new", page.checklist.lines)

    def test_all_good(self):
        page = self.run_list([Check(name, "", True, "Fine.") for name in pages.check_titles()])
        self.assertEqual(page.heading.text(), "Everything is ready")

    def test_problem_and_repair(self):
        page = self.run_list([Check("firewall", "Firewall", False, "Blocked.", "Allow", "firewall")])
        self.assertEqual(page.heading.text(), "One thing needs your attention")
        line = page.checklist.lines["firewall"]
        self.assertFalse(line._button.isHidden())
        with mock.patch("airbridge.firewall.allow_through_firewall", return_value=False):
            line._button.click()
            self.assertTrue(until(lambda: "permission, so" in line._text.text()))
        self.assertFalse(line._button.isHidden())

    def test_only_safe_links_open(self):
        with mock.patch.object(pages.QDesktopServices, "openUrl") as opened:
            for url in ("file:///C:/x.exe", "http://example.com", "javascript:1", "C:\\x.exe"):
                pages.open_url(url)
            opened.assert_not_called()
            pages.open_url("https://github.com/")
            opened.assert_called_once()


class Settings(unittest.TestCase):
    def setUp(self):
        self.manager = FakeManager()
        self.page = pages.SettingsPage(self.manager)
        self.hooked = []
        patch = mock.patch.object(actions.hooks, "set_hotkeys", side_effect=lambda keys: self.hooked.append(keys) or [])
        patch.start()
        self.addCleanup(patch.stop)

    def test_switches_save(self):
        self.page.auto.click()
        self.assertIn(("update_app", {"auto_connect": False}), self.manager.calls)
        with mock.patch.object(autostart, "set_enabled") as change, \
                mock.patch.object(autostart, "enabled", return_value=True):
            self.page.boot.click()
        change.assert_called_once()
        self.assertTrue(self.page.boot.isChecked())

    def test_safari_and_a_closed_firewall(self):
        with mock.patch("airbridge.firewall.ipad_allowed", return_value=False):
            self.page.browser.click()
            self.assertTrue(until(lambda: not self.page.browser_blocked.isHidden()))
        self.page.refresh()
        self.assertFalse(self.page.browser_card.isHidden())
        self.page.browser.click()
        self.page.refresh()
        self.assertTrue(self.page.browser_card.isHidden())

    def test_name(self):
        self.page.pc_name.setText("  My   PC ")
        self.page._set_name()
        self.assertEqual(self.manager.app.pc_name, "My PC")
        self.page.pc_name.setText("  ")
        self.page._set_name()
        self.assertEqual((self.manager.app.pc_name, self.page.pc_name.text()), ("My PC", "My PC"))

    def press(self, button, key, modifiers=Qt.NoModifier, virtual=0):
        app.sendEvent(button, QKeyEvent(QEvent.KeyPress, key, modifiers, 0, virtual, 0))

    def test_shortcut(self):
        button = self.page.shortcuts["pause"]
        button.click()
        self.assertEqual(self.hooked[-1], {})                      # the old ones sleep meanwhile
        both = Qt.ControlModifier | Qt.ShiftModifier
        self.press(button, Qt.Key_Shift, both)
        self.press(button, Qt.Key_Exclam, both, 0x31)              # Shift+1 is still the key 1
        self.assertEqual(self.manager.app.hotkeys["pause"], "Ctrl+Shift+1")
        self.assertEqual(self.hooked[-1]["pause"], "Ctrl+Shift+1")
        button.click()
        self.press(button, Qt.Key_A)                               # would be lost to typing
        self.assertEqual(self.manager.app.hotkeys["pause"], "Ctrl+Shift+1")
        self.assertFalse(self.page._shortcut_rows["pause"].text.isHidden())
        button.click()
        self.press(button, Qt.Key_Backspace)
        self.assertEqual(self.manager.app.hotkeys["pause"], "")
        self.assertEqual(button.text(), "None")

    def test_shortcut_taken(self):
        before = dict(self.manager.app.hotkeys)
        self.page._set_shortcut("pause", before["stop_all"])
        self.assertIn("already used for", self.page._shortcut_rows["pause"].text.text())
        actions.hooks.set_hotkeys.side_effect = lambda keys: ["pause"]
        self.page._set_shortcut("pause", "Ctrl+Alt+X")
        self.assertIn("Another program", self.page._shortcut_rows["pause"].text.text())
        self.assertEqual(self.manager.app.hotkeys, before)


class First(unittest.TestCase):
    def test_from_check_to_picture(self):
        manager = FakeManager()
        with mock.patch.object(pages.CheckList, "worker_class", Lines):
            dialog = dialogs.FirstRun(manager)
            dialog.show()
            dialog.next_button.click()
            self.assertEqual(dialog.steps.current, 1)
            dialog._added("ipad:2")
            self.assertEqual((dialog.steps.current, dialog.next_button.text()), (2, "Connect"))
            dialog.show_choice._choose(1)
            self.assertEqual(manager.view("ipad:2").device.show, MIRROR)
            dialog.next_button.click()
            self.assertIn(("connect", "ipad:2"), manager.calls)
            self.assertIn("live on Kitchen iPad", dialog.state.text())
            dialog.next_button.click()
        self.assertEqual(dialog.result(), QDialog.Accepted)
        self.assertTrue(manager.app.first_run_done)


class Updating(unittest.TestCase):
    update = Update("9.0.0", "**New** [bad](file:///C:/x) ![p](https://example.com/p.png)", "https://github.com/x",
                    "0" * 64)

    def test_download_install_quit(self):
        def download(update, progress):
            progress(5, 10)
            return Path("setup.exe")
        with mock.patch("airbridge.updater.download", download), \
                mock.patch("airbridge.updater.install", return_value=True) as install, \
                mock.patch.object(actions.hooks, "quit") as leave:
            dialog = dialogs.UpdateDialog(self.update)
            dialog.show()
            dialog.now.click()
            self.assertTrue(until(lambda: leave.called))
        install.assert_called_once_with(Path("setup.exe"))

    def test_failure_and_cancel(self):
        with mock.patch("airbridge.updater.download", side_effect=RuntimeError("Damaged.")):
            dialog = dialogs.UpdateDialog(self.update)
            dialog.now.click()
            self.assertTrue(until(lambda: dialog.status.text() == "Damaged."))
        self.assertTrue(dialog.now.isEnabled())
        stopped = []

        def slow(update, progress):
            try:
                while True:
                    progress(1, 10)
                    time.sleep(0.005)
            except Exception:
                stopped.append(True)
                raise
        with mock.patch("airbridge.updater.download", slow):
            dialog.now.click()
            until(lambda: dialog.progress.maximum() == 1000)
            dialog.reject()
        self.assertEqual(stopped, [True])

    def test_by_hand(self):
        update = Update("9.0.0", "", "https://github.com/dynnx/AirBridge/releases/tag/v9.0.0", "", "")
        dialog = dialogs.UpdateDialog(update)
        with mock.patch.object(dialogs, "open_url") as opened:
            dialog.now.click()
        opened.assert_called_once_with(update.url)


class Reporting(unittest.TestCase):
    def test_copy_and_open(self):
        with mock.patch("airbridge.report.build", return_value="### Setup\nsecret-free"), \
                mock.patch("airbridge.checks.run", return_value=iter([])), \
                mock.patch.object(dialogs, "open_url") as opened:
            dialog = dialogs.ReportDialog(FakeManager())
            self.assertTrue(until(dialog.open_button.isEnabled))
            dialog.open_button.click()
        self.assertEqual(QGuiApplication.clipboard().text(), "### Setup\nsecret-free")
        self.assertNotIn("secret-free", opened.call_args.args[0])
        dialog.reject()

    def test_how_it_runs(self):
        """Its own text and its own form; the checks, which may name devices, are not even run."""
        with mock.patch("airbridge.report.how_it_runs", return_value="### This PC\nnumbers"), \
                mock.patch("airbridge.checks.run", side_effect=AssertionError("not here")), \
                mock.patch.object(dialogs, "open_url") as opened:
            dialog = dialogs.ReportDialog(FakeManager(), runs=True)
            self.assertTrue(until(dialog.open_button.isEnabled))
            opened.assert_not_called()
            dialog.open_button.click()
        self.assertEqual(QGuiApplication.clipboard().text(), "### This PC\nnumbers")
        opened.assert_called_once_with(dialogs.WORKS_URL)
        dialog.reject()

    def test_both_buttons_are_on_the_page(self):
        page = pages.CheckPage(FakeManager())
        with mock.patch.object(dialogs, "ReportDialog") as dialog:
            page.report.click()
            page.runs.click()
        self.assertEqual([call.args[2] for call in dialog.call_args_list], [False, True])


class Shortcuts(unittest.TestCase):
    def test_connect_last(self):
        manager = FakeManager()
        self.assertEqual(actions.run_hotkey(manager, "connect_last"), "")
        self.assertEqual(manager.calls, [("connect", "ipad:2")])
        manager._views = [DeviceView(Device("ipad:3", IPAD, "Old"), OFFLINE)]
        self.assertTrue(actions.run_hotkey(manager, "connect_last"))
        two = [DeviceView(Device("a", IPAD, "A"), READY), DeviceView(Device("b", IPAD, "B"), READY)]
        self.assertEqual(actions.last_device(two, "b").id, "b")

    def test_pause_and_stop(self):
        manager = FakeManager()
        actions.run_hotkey(manager, "pause")
        self.assertTrue(manager.paused)
        actions.run_hotkey(manager, "pause")
        self.assertFalse(manager.paused)
        actions.run_hotkey(manager, "stop_all")
        self.assertFalse(any(view.active for view in manager.views()))

    def test_window_goes_to_the_extra_screen(self):
        with mock.patch.object(actions, "move_window", return_value=True) as move:
            self.assertEqual(actions.run_hotkey(FakeManager(), "send_window", 42), "")
        move.assert_called_once_with(42, (2560, 0, 2360, 1640))

    def test_window_alone(self):
        manager = FakeManager()
        manager._views = [view for view in manager._views if view.id == "ipad:2"]
        listed = [WindowInfo(42, "Notes", "notepad.exe")]
        with mock.patch("airbridge.windows.list_windows", return_value=listed):
            self.assertTrue(actions.run_hotkey(manager, "send_window", 7))
            self.assertEqual(actions.run_hotkey(manager, "send_window", 42), "")
        device = manager.view("ipad:2").device
        self.assertEqual((device.show, device.window), (WINDOW, "notepad.exe|Notes"))

    def test_place_on_the_other_screen(self):
        source, target = (0, 0, 2560, 1400), (2560, 0, 1180, 820)
        self.assertEqual(actions.moved((100, 100, 3000, 900), source, target), (2560, 0, 1180, 820))
        x, y, width, height = actions.moved((1960, 800, 600, 600), source, target)
        self.assertEqual((x + width, y + height), (2560 + 1180, 820))              # bottom right stays there


class TrayIcon(unittest.TestCase):
    def setUp(self):
        class Window(QWidget):
            hidden_to_tray = Signal()
        self.manager, self.window, self.quit = FakeManager(), Window(), mock.Mock()
        self.tray = tray.Tray(app, self.window, self.manager, self.quit)
        self.tray.tray = mock.Mock()

    def entries(self):
        self.tray.fill_menu()
        return {action.text(): action for action in self.tray.menu.actions() if not action.isSeparator()}

    def test_menu(self):
        entries = self.entries()
        entries["Studio iPad\tDisconnect"].trigger()
        entries["Kitchen iPad\tConnect"].trigger()
        self.assertEqual(self.manager.calls, [("disconnect", "ipad:1"), ("connect", "ipad:2")])
        self.assertFalse(entries["Old iPad\tNot here"].isEnabled())
        entries["Pause"].trigger()
        self.assertIn("Continue", self.entries())
        self.entries()["Quit"].trigger()
        self.quit.assert_called_once()

    def test_tooltip_and_icon(self):
        views = self.manager.views()
        self.assertEqual(tray.tooltip(views, False), "AirBridge: live on Studio iPad and Living Room")
        self.assertEqual(tray.tooltip(views, True), "AirBridge: paused")
        self.assertEqual((tray.overall_state(views), tray.overall_state([])), ("streaming", "idle"))
        many = [DeviceView(Device(str(i), IPAD, "A long name " * 3), LIVE) for i in range(8)]
        self.assertEqual(tray.tooltip(many, False), "AirBridge: live on 8 devices")

    def test_notices_are_rare(self):
        self.manager._set("ipad:1", state="error", detail="The cable came loose.")
        self.tray.refresh()
        self.tray.refresh()
        self.assertEqual(self.tray.tray.showMessage.call_count, 1)
        self.assertFalse(self.tray.notify("Studio iPad stopped", "The cable came loose."))
        update = Update("9.0.0", "", "", "")
        show = mock.Mock()
        self.tray.offer_update(update, show)
        self.tray.offer_update(update, show)
        self.assertEqual(self.tray.tray.showMessage.call_count, 2)
        self.entries()["Update to AirBridge 9.0.0"].trigger()
        show.assert_called_once()


class Starting(unittest.TestCase):
    def test_flags_without_a_window(self):
        with mock.patch("airbridge.sunshine.apply_output", return_value=7) as apply:
            self.assertEqual(main.main(["app", main.sunshine.APPLY_FLAG, "x"]), 7)
        apply.assert_called_once_with("x")
        with mock.patch("airbridge.selftest.run", return_value=3) as run, mock.patch.object(main, "_setup_logging"), \
                mock.patch.object(main, "disable_power_throttling"):
            self.assertEqual(main.main(["app", "--selftest-offline"]), 3)
        run.assert_called_once_with(network=False)

    def test_running_copy(self):
        with mock.patch.object(main, "_running_copy", return_value=None):
            self.assertFalse(main._leave_it_to_the_running_copy())
        with mock.patch.object(main, "_running_copy", return_value=(5, main.STAMP)):
            self.assertTrue(main._leave_it_to_the_running_copy())
        with mock.patch.object(main, "_running_copy", return_value=(5, "old")), \
                mock.patch.object(main, "_close_process", return_value=True) as close:
            self.assertTrue(main._leave_it_to_the_running_copy(lambda: False))
            close.assert_not_called()
            self.assertFalse(main._leave_it_to_the_running_copy(lambda: True))
            close.assert_called_once_with(5)

    def test_life_of_the_app(self):
        manager = FakeManager()
        manager.app.first_run_done = True
        manager.app.check_updates = False
        hotkeys = mock.Mock()
        hotkeys.set.return_value = ["pause"]
        with mock.patch("airbridge.hotkeys.Hotkeys", return_value=hotkeys) as made, \
                mock.patch.object(actions.AppHooks, "restart", None):
            running = main.Running(app, manager.app, manager)
            manager.on_change = running.bridge.changed.emit
            running.start(show=False)
            self.assertIn("start_services", manager.calls)
            self.assertFalse(running.window.isVisible())
            made.call_args.args[0]("stop_all")                     # as from the shortcut thread
            until(lambda: not any(view.active for view in manager.views()))
            self.assertFalse(any(view.active for view in manager.views()))
            running.bridge.changed.emit()
            until(lambda: not running._redraw.isActive())
            self.assertEqual(running.set_hotkeys({"pause": "Ctrl+Alt+P"}), ["pause"])
            running.close()
            running.close()
        self.assertEqual(manager.calls.count("shutdown"), 1)
        hotkeys.close.assert_called_once()

    def test_update_found_in_the_background(self):
        manager = FakeManager()
        found = SimpleNamespace(version="9.0.0", notes="", url="", sha256="", page="")
        with mock.patch("airbridge.updater.check", return_value=found):
            running = main.Running(app, manager.app, manager)
            with mock.patch.object(running.tray, "offer_update") as offer:
                running.look_for_update()
                self.assertTrue(until(lambda: offer.called))
            self.assertTrue(until(lambda: running._update_job is None))
            running.close()


class Background(unittest.TestCase):
    def test_job(self):
        results = []
        job = workers.Job(lambda: 1 / 0)
        job.failed.connect(results.append)
        job.start()
        self.assertTrue(until(lambda: results))
        job.wait()

    def test_quitting_after_pairing(self):
        """A pairing that is over cannot be cancelled any more."""
        worker = workers.PairingWorker.__new__(workers.PairingWorker)
        workers.Worker.__init__(worker)
        worker.run = lambda: None
        worker.cancel = mock.Mock(side_effect=RuntimeError("Event loop is closed"))
        worker.start()
        worker.wait(5000)
        self.assertTrue(workers.finish(5))

    def test_a_job_outlives_its_window(self):
        """Closing a dialog or AirBridge during a job must not end the whole program (0xC0000409)."""
        code = """if True:
            import sys, threading
            sys.path[:0] = {path!r}
            from PySide6.QtCore import QCoreApplication, QObject
            from airbridge.app import workers
            app, window, go = QCoreApplication([]), QObject(), threading.Event()
            job = workers.Job(lambda: go.wait(20), window)
            job.start()
            del job
            import shiboken6
            shiboken6.delete(window)
            print(workers.finish(0.05))
            go.set()
            print(workers.finish(10))
            """.format(path=sys.path)
        done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stdout.split()), (0, ["False", "True"]), done.stderr[-2000:])


def tearDownModule():
    workers.finish(30)                                   # e.g. the search for the encoders of a Settings page


if __name__ == "__main__":
    unittest.main()
