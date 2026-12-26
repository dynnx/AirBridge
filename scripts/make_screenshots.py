"""Render the README pictures (docs/*.png) with example devices, never anyone's real desktop.

    .venv\\Scripts\\python.exe scripts\\make_screenshots.py
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["QT_QPA_FONTDIR"] = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")   # offscreen finds none itself
os.environ["QT_SCALE_FACTOR"] = "1.5"
os.environ["AIRBRIDGE_HOME"] = tempfile.mkdtemp(prefix="airbridge-shots-")

from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from airbridge.app import dialogs, theme, window  # noqa: E402
from airbridge.displays import Monitor  # noqa: E402
from airbridge.model import Found, IPAD  # noqa: E402
from fake_manager import FakeManager  # noqa: E402

DOCS = ROOT / "docs"


def main() -> int:
    app = QApplication([])
    theme.configure(app)
    pc = Monitor(1, r"\\.\DISPLAY1", 0, 0, 2560, 1440, 60, True, "Monitor")
    window.list_monitors = lambda: [pc]
    for mode, name in ((theme.DARK, "screens"), (theme.LIGHT, "screens-light")):
        manager = FakeManager()
        manager.app.theme = mode
        win = window.MainWindow(manager, manager.app)
        win.resize(1000, 700)
        win.show()
        QTest.qWait(250)
        win.grab().save(str(DOCS / f"{name}.png"))
        if mode == theme.DARK:
            found = Found("ipad:9", IPAD, "Kitchen iPad", "192.168.1.60", "iPad mini")
            dialog = dialogs.PairIpadDialog(manager, found)
            dialog.show()
            QTest.qWait(200)
            dialog.code.setText("482")
            QTest.qWait(100)
            dialog.grab().save(str(DOCS / "pairing.png"))
            dialog.close()
        win.prepare_quit()
        win.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
