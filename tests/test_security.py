"""What somebody who means harm could try: in the network, with a cable, or with the name of a window."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ.setdefault("AIRBRIDGE_HOME", tempfile.mkdtemp(prefix="airbridge-test-"))
sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]

from PySide6.QtGui import QTextDocument  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from airbridge import firewall, vdisplay  # noqa: E402
from airbridge.app import theme, widgets  # noqa: E402
from airbridge.ipad import hello, server  # noqa: E402

app = QApplication.instance() or QApplication([])
theme.configure(app, "dark")
PICTURE = '<img src="//203.0.113.9/share/x.png">'        # Windows would sign in to that server to fetch it


class Names(unittest.TestCase):
    """Anybody in the network can announce an iPad with any name, and any website chooses its title."""

    def loads_nothing(self, tip: str) -> None:
        document = QTextDocument()
        document.setHtml(tip)
        self.assertIn(PICTURE[:20], document.toPlainText())          # shown as text, not carried out
        self.assertNotIn("\ufffc", document.toPlainText())           # the place of a picture

    def test_a_name_in_a_tooltip_is_only_text(self):
        name = hello.clean(PICTURE)
        self.assertEqual(name, PICTURE)
        label = widgets.ElidedLabel(name)
        label.resize(40, 20)
        label.grab()
        row = widgets.ListRow(name, PICTURE)
        row.resize(60, 48)
        row.grab()
        button = widgets.IconButton("x", name)
        for widget in (label, row, button):
            with self.subTest(type(widget).__name__):
                self.assertTrue(widget.toolTip())
                self.loads_nothing(widget.toolTip())

    def test_every_tooltip_goes_through_the_same_door(self):
        for path in (Path(widgets.__file__).parent).glob("*.py"):
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if ".setToolTip(" in line and "self.tray." not in line and "plain_tip(" not in line:
                    self.fail(f"{path.name}:{number}: {line.strip()}")


class Elevation(unittest.TestCase):
    def test_a_users_autorun_command_does_not_run_as_administrator(self):
        with mock.patch.object(firewall, "run_elevated", return_value=None) as run:
            firewall.allow_through_firewall(browser=False)
        self.assertTrue(run.call_args[0][1].startswith("/d /c "), run.call_args[0][1][:12])

    def test_a_driver_installer_that_was_swapped_is_not_started(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "driver.exe"
            path.write_bytes(b"something else")
            with mock.patch.object(vdisplay.ctypes, "windll", mock.MagicMock(), create=True) as windll:
                windll.shell32.ShellExecuteW.return_value = 42
                with self.assertRaises(vdisplay.VirtualDisplayError):
                    vdisplay.run_installer(path)
                self.assertFalse(windll.shell32.ShellExecuteW.called)


class Codes(unittest.TestCase):
    def test_guessing_the_pages_code_takes_longer_each_time(self):
        """A program that tries codes day and night must not get through in a few weeks."""
        pauses = [server.code_pause(times) for times in range(1, 13)]
        self.assertEqual(pauses[0], server.CODE_PAUSE)
        self.assertEqual(pauses, sorted(pauses))
        now, guesses, times = 0.0, 0, 0
        while now < 30 * 86400:
            guesses, times = guesses + server.MAX_WRONG_CODES, times + 1
            now += server.code_pause(times)
        self.assertLess(guesses / 1_000_000, 0.005)


if __name__ == "__main__":
    unittest.main()
