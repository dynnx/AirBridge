"""Pictures of the main window in its different states, in both themes, made with a stand-in manager.

    python scripts/make_window_shots.py [folder]

Shows nothing on the screen, uses no network and changes no settings.  QT_SCALE_FACTOR=1.5 is Windows at 150 %.
"""
import dataclasses
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")       # "offscreen" has no fonts of its own
os.environ["AIRBRIDGE_HOME"] = tempfile.mkdtemp(prefix="airbridge-shots-")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from airbridge import model  # noqa: E402
from airbridge.app import theme, window  # noqa: E402
from airbridge.displays import Monitor  # noqa: E402
from fake_manager import FakeManager  # noqa: E402


def main() -> int:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "build-shots" / "window"
    out.mkdir(parents=True, exist_ok=True)
    app = QApplication([])
    theme.configure(app)
    window.list_monitors = lambda: [Monitor(1, r"\\.\DISPLAY1", 0, 0, 2560, 1440, 60, True, "Monitor")]

    def ready(win, manager):
        win.show_device("ipad:2")

    def failed(win, manager):
        manager._set("ipad:2", state=model.ERROR, detail="The iPad did not answer. It may have joined another "
                     "network.", error_kind=model.ERR_NETWORK)
        win.show_device("ipad:2")

    def advanced(win, manager):
        win.screens.panel.advanced.click()

    def tv(win, manager):
        win.show_device("tv:192.168.1.50")

    def files(win, manager):
        device = dataclasses.replace(manager.view("ipad:1").device, share_out=True, share_in=True)
        manager._set("ipad:1", device=device, transfers=(
            model.Transfer(1, "Holiday in the mountains.jpg", True, 5_400_000, 5_400_000, "done"),
            model.Transfer(3, "Presentation.pptx", True, 48_000_000, 20_100_000, "running"),
            model.Transfer(2, "Sketch.pdf", False, 900_000, 900_000, "done", "", "x"),
            model.Transfer(5, "Film.mov", True, 5 << 30, 0, "failed", "Too large to send")))
        win.resize(1000, 1150)

    def empty(win, manager):
        manager.views = lambda: []
        manager.paused = False

    states = {"main": None, "ready": ready, "error": failed, "advanced": advanced, "tv": tv, "files": files, "empty": empty}
    for mode in (theme.DARK, theme.LIGHT):
        for name, change in states.items():
            for size in ((1000, 700), (760, 560)) if name == "main" else ((1000, 700),):
                manager = FakeManager()
                manager.app.theme = mode
                win = window.MainWindow(manager, manager.app)
                win.setAttribute(Qt.WA_DontShowOnScreen)
                win.resize(*size)
                win.show()
                if change:
                    change(win, manager)
                    win.refresh()
                QTest.qWait(300)
                small = "-small" if size[0] < 1000 else ""
                win.grab().save(str(out / f"{name}{small}-{mode}.png"))
                win.prepare_quit()
                win.close()
    print(f"saved in {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
