"""Pictures of every page and dialog in both themes, made with a stand-in manager.

    python scripts/make_dialog_shots.py [folder]

Shows nothing on the screen, uses no network and changes no settings.
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")       # "offscreen" has no fonts of its own
os.environ["AIRBRIDGE_HOME"] = tempfile.mkdtemp(prefix="airbridge-shots-")

from types import ModuleType, SimpleNamespace  # noqa: E402
from unittest import mock  # noqa: E402

from PySide6.QtCore import QEventLoop, Qt, QThread, QTimer, Signal  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

import airbridge  # noqa: E402
from airbridge.app import autostart, dialogs, pages, theme  # noqa: E402
from airbridge.model import LIVE, READY, TV, Check, Found  # noqa: E402
from airbridge.updater import Update  # noqa: E402
from fake_manager import FakeManager  # noqa: E402

LINES = [
    Check("graphics", "Graphics card", True, "NVIDIA video encoder ready."),
    Check("driver", "Display driver", None, "An extra screen needs a small free driver from Parsec. Showing the same "
          "picture works without it.", "Install", "driver"),
    Check("network", "Network", False, "Studio iPad: not on this PC's network, but on a phone's hotspot when last "
          "seen. Join the network this PC is on (\"Home\") in its Wi-Fi settings, or plug in the cable."),
    Check("firewall", "Firewall", True, "Nothing to allow: this PC calls your devices, not the other way."),
    Check("cable", "Cable", True, "Ready. No iPad is plugged in right now."),
    Check("versions", "Versions", True, "AirBridge 2.2.0 on this PC. No device needs an update."),
]
NOTES = """## Several devices at once

- Every iPad and TV has its **own screen** and its own choices.
- Pair an iPad with a six-digit code. No cable needed.
- Touch, Pencil and keyboard on the iPad.

## Fixed

- The picture no longer stops for a moment when Wi-Fi is busy.
- Extra screens come back where you put them.
"""
REPORT = """### Setup

- AirBridge 2.2.0 (app)
- Windows 11, build 26100
- Graphics: NVIDIA GeForce RTX 3060, driver 32.0.15.6094
- Video encoders: NVIDIA + HEVC, Software
- Check my setup: graphics ok, driver ok, network PROBLEM

### Devices

1. iPad (A16), extra screen, balanced, offline
2. Apple TV 4K (gen 3), same as PC, live, AirPlay

### Last warnings and errors

```text
12:04:11 WARNING [device] closed the connection
```"""


RUNS = """### This PC

- AirBridge 2.2.0 (app)
- Windows 11, build 26100
- Graphics: Intel(R) Iris(R) Xe Graphics, driver 32.0.101.6078
- Video encoders: Intel + HEVC, Software

### How it ran

- **iPad (A16)**, screen 2360x1640 at 60 Hz
  - extend, picture balanced: 2360x1640 H.264 by Intel, over Wi-Fi and Cable
  - ran for 2 h 4 min, interruptions: 0
  - 59.9 of 60 pictures/s on average, 52 in the worst second; 3 s below nine tenths
  - 12 ms on average, 48 ms at worst (from capture to shown, as the screen reports it)
  - 30 Mbit/s wanted, 22 at the lowest
  - switched on: touch, sound"""


class Lines(QThread):
    """Stands in for CheckWorker."""

    line, failed = Signal(object), Signal(str)
    checks = LINES

    def __init__(self, manager, parent=None):
        super().__init__(parent)

    def run(self):
        for check in self.checks:
            self.line.emit(check)


class TvWorker(QThread):
    """Stands in for PairingWorker: the TV answers at once."""

    ready, succeeded, failed = Signal(), Signal(), Signal(str)

    def __init__(self, address, name, parent=None):
        super().__init__(parent)

    def run(self):
        self.ready.emit()

    def submit(self, secret, is_password):
        self.succeeded.emit()

    def cancel(self):
        pass


class Encoders(ModuleType):
    """Stands in for airbridge.encoders, which would try out the real graphics card."""

    @staticmethod
    def available(refresh=False):
        return [SimpleNamespace(id=id, name=name, hevc=True, max_fps=120)
                for id, name in (("nvenc", "NVIDIA"), ("qsv", "Intel"), ("software", "Software"))]


def wait(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def main() -> int:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "build-shots" / "pages"
    out.mkdir(parents=True, exist_ok=True)
    app = QApplication([])
    theme.configure(app, "dark")
    airbridge.encoders = sys.modules["airbridge.encoders"] = Encoders("airbridge.encoders")
    for patch in (mock.patch.object(autostart, "enabled", return_value=True),
                  mock.patch("airbridge.report.build", return_value=REPORT),
                  mock.patch("airbridge.report.how_it_runs", return_value=RUNS),
                  mock.patch("airbridge.checks.run", return_value=iter(LINES))):
        patch.start()

    for mode in ("dark", "light"):
        theme.apply(mode)

        def shoot(name: str, widget: QWidget, ms: int = 120, size=None) -> QWidget:
            if size:
                widget.resize(*size)
            widget.setAttribute(Qt.WA_DontShowOnScreen)
            widget.show()
            wait(ms)
            widget.grab().save(str(out / f"{name}-{mode}.png"))
            return widget

        manager = FakeManager()
        manager.app.theme = mode
        manager.app.pc_name = "Desktop PC"

        def page(factory, *args) -> QWidget:
            holder = QWidget()                   # a page has the window's colour behind it
            from PySide6.QtWidgets import QVBoxLayout
            layout = QVBoxLayout(holder)
            layout.setContentsMargins(0, 0, 0, 0)
            holder.page = factory(*args)
            layout.addWidget(holder.page)
            return holder

        with mock.patch.object(pages.CheckList, "worker_class", Lines):
            shoot("check-running", page(pages.CheckPage, manager), 330, (940, 640)).hide()
            shoot("check-done", page(pages.CheckPage, manager), 1500, (940, 640)).hide()
            first = shoot("first-1-check", dialogs.FirstRun(manager), 1300)
            first.go(1)
            shoot("first-2-add", first)
            manager._set("ipad:2", state=READY)
            first._added("ipad:2")
            shoot("first-3-ready", first)
            manager._set("ipad:2", state=LIVE)
            shoot("first-3-live", first, 400)
            first.done(0)
        manager.app.browser_enabled = True
        settings = page(pages.SettingsPage, manager)
        shoot("settings-1", settings, 300, (940, 640))
        shoot("settings-all", settings, 200, (940, 1420)).hide()
        add = shoot("add-ipad", dialogs.AddDeviceDialog(manager))
        add.content.how.kind._choose(1)
        add.content.how.field.setText("the tv")
        add.content.how._send()
        shoot("add-tv", add, 250)
        add.content.how.kind._choose(0)
        add.content.show_app_page(True)
        shoot("add-app", add, 200)
        add.done(0)
        with mock.patch.object(manager, "found", return_value=[]):
            shoot("add-nothing", dialogs.AddDeviceDialog(manager)).done(0)
        ipad = shoot("pair-ipad", dialogs.PairIpadDialog(manager, manager.found()[0]))
        ipad.code._tidy("482 9")
        shoot("pair-ipad-typing", ipad)
        ipad.code._tidy("111 111")
        shoot("pair-ipad-wrong", ipad).done(0)
        cable = Found("ipad:8", "ipad", "Studio iPad", detail="Tap Pair on the iPad.", asking=True)
        with mock.patch.object(manager, "found", return_value=[cable, *manager.found()]):
            shoot("add-cable", dialogs.AddDeviceDialog(manager)).done(0)
        with mock.patch.object(dialogs.PairTvDialog, "worker_class", TvWorker):
            tv = shoot("pair-tv", dialogs.PairTvDialog(manager, Found("tv:1", TV, "Bedroom", "192.168.1.51")))
            tv._switch()
            shoot("pair-tv-password", tv).done(0)
        shoot("password", dialogs.PasswordDialog("Living Room")).done(0)
        update = Update("2.3.0", NOTES, "https://github.com/x", "0" * 64)
        dialog = shoot("update", dialogs.UpdateDialog(update))
        dialog.progress.show()
        dialog._progress(41_000_000, 96_000_000)
        dialog.now.setEnabled(False)
        dialogs.quiet_focus(dialog.later)
        shoot("update-downloading", dialog).done(0)
        shoot("report", dialogs.ReportDialog(manager), 400).done(0)
        shoot("report-runs", dialogs.ReportDialog(manager, runs=True), 400).done(0)
        shoot("licences", dialogs.LicencesDialog()).done(0)
        from airbridge.app.tray import Tray
        window = QWidget()
        window.hidden_to_tray = mock.Mock()
        tray = Tray(app, window, manager, lambda: None)
        tray.menu.ensurePolished()
        shoot("tray-menu", tray.menu)
        tray.menu.hide()
    print(f"saved in {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
