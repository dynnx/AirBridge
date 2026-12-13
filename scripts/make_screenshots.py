"""Render the README screenshots (docs/*.png) without showing anyone's real desktop.

The window is driven into each state by hand and the live preview is replaced with a
drawn stand-in, so no network, TV or screen capture is involved.

    .venv\\Scripts\\python.exe scripts\\make_screenshots.py
"""
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QPointF, QRectF, Qt  # noqa: E402
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPixmap, QRadialGradient  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from airbridge import settings as settings_mod  # noqa: E402
from airbridge.app import theme, widgets, window as window_mod  # noqa: E402
from airbridge.discovery import Receiver  # noqa: E402
from airbridge.settings import AppSettings  # noqa: E402
from airbridge.manager import IDLE, MOONLIGHT_READY, STREAMING  # noqa: E402
from airbridge.sender.streamer import StreamStats  # noqa: E402

DOCS = ROOT / "docs"


def fake_desktop(variant: int) -> QPixmap:
    """An abstract wallpaper with a couple of windows and a taskbar."""
    w, h = 760, 428
    pixmap = QPixmap(w, h)
    p = QPainter(pixmap)
    p.setRenderHint(QPainter.Antialiasing, True)
    sky = QLinearGradient(0, 0, w, h)
    colours = (("#1b2a5c", "#5b3f9c", "#e2705a"), ("#0f3b4f", "#2b7a78", "#e9c46a"))[variant % 2]
    sky.setColorAt(0.0, QColor(colours[0]))
    sky.setColorAt(0.55, QColor(colours[1]))
    sky.setColorAt(1.0, QColor(colours[2]))
    p.fillRect(0, 0, w, h, sky)
    for cx, cy, radius, alpha in ((560, 120, 210, 70), (160, 330, 260, 55), (700, 400, 180, 60)):
        glow = QRadialGradient(QPointF(cx, cy), radius)
        glow.setColorAt(0.0, QColor(255, 255, 255, alpha))
        glow.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.setBrush(glow)
        p.setPen(Qt.NoPen)
        p.drawEllipse(QPointF(cx, cy), radius, radius)

    def app_window(x, y, ww, hh, accent):
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(0, 0, 0, 70))
        p.drawRoundedRect(QRectF(x + 3, y + 6, ww, hh), 10, 10)
        p.setBrush(QColor(28, 28, 32, 240))
        p.drawRoundedRect(QRectF(x, y, ww, hh), 10, 10)
        p.setBrush(QColor(accent))
        p.drawRoundedRect(QRectF(x + 16, y + 40, ww * 0.34, 12), 6, 6)
        p.setBrush(QColor(255, 255, 255, 40))
        for row in range(4):
            p.drawRoundedRect(QRectF(x + 16, y + 68 + row * 22, ww * (0.82 - row * 0.12), 9), 4.5, 4.5)
        for i, dot in enumerate(("#ff5f57", "#febc2e", "#28c840")):
            p.setBrush(QColor(dot))
            p.drawEllipse(QPointF(x + 18 + i * 16, y + 18), 4.5, 4.5)

    if variant == 0:
        app_window(70, 60, 330, 210, "#60a5fa")
        app_window(330, 150, 340, 200, "#f472b6")
    else:
        app_window(190, 90, 380, 230, "#34d399")
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(18, 18, 22, 215))
    p.drawRect(QRectF(0, h - 30, w, 30))
    p.setBrush(QColor(255, 255, 255, 150))
    for i in range(6):
        p.drawRoundedRect(QRectF(w / 2 - 78 + i * 27, h - 22, 15, 15), 4, 4)
    p.end()
    return pixmap


def main() -> None:
    app = QApplication([])
    theme.configure(app)
    DOCS.mkdir(exist_ok=True)

    main_shot, extra_shot = fake_desktop(0), fake_desktop(1)

    def staged_grab(self):                      # stand-in for the live preview
        self._main_pix = main_shot
        self._extra_pix = extra_shot if self._state == "live" else None
        self.update()

    widgets.StageView._grab = staged_grab
    window_mod.MainWindow.scan = lambda self: None
    window_mod.known_receivers = lambda: {}
    window_mod.load_credentials = lambda address: "paired"
    window_mod.side_of_primary = lambda device: "right"
    # default settings, and never touch the real settings file
    settings_mod.load = lambda: AppSettings(device_id="02:00:00:00:00:01")
    settings_mod.save = lambda settings: None
    window_mod.sunshine.installed = lambda: False

    win = window_mod.MainWindow()
    win.receivers = {"demo": Receiver(name="Living Room", address="demo",
                                      description="Apple TV 4K (gen 3), tvOS 27")}
    win._address = "demo"
    win._update_device_button()

    def settle(seconds=0.4):
        end = time.time() + seconds
        while time.time() < end:
            app.processEvents()
            time.sleep(0.01)

    def set_mode(mode):
        win.app.mode = mode
        win.mode.set_value(mode)
        win._update_mode_ui()
        win._render_state(win.manager.state, "")

    def set_live(live, stats=None):
        win.manager.state = STREAMING if live else IDLE
        win.manager.source_device = r"\\.\DISPLAY2" if live else ""
        win._render_state(win.manager.state, "")
        if live:
            win._live_since = time.monotonic() - 754
            win._tick()
            win._on_stats(stats)
        win.stage._grab()

    def shot(name):
        settle()
        win.grab().save(str(DOCS / name))
        print("wrote", DOCS / name)

    win.show()
    set_mode("mirror")
    set_live(False)
    shot("mirror-ready.png")

    set_live(True, StreamStats(fps=60.0, bitrate_kbps=14200, latency_ms=1.3, width=1920, height=1080))
    shot("mirror-live.png")

    set_live(False)
    set_mode("extend")
    set_live(True, StreamStats(fps=60.0, bitrate_kbps=11800, latency_ms=1.2, width=1920, height=1080))
    win._refresh_notice()
    shot("extend-live.png")

    set_live(False)
    win._sunshine = True
    win.via.set_value("moonlight")
    win._via_changed()
    win.manager.state, win.manager.detail = STREAMING, MOONLIGHT_READY
    win.manager.source_device = r"\\.\DISPLAY2"
    win._on_state(STREAMING, MOONLIGHT_READY)
    win.stage._grab()
    shot("extend-moonlight.png")
    win.manager.detail = ""
    win.via.set_value("airplay")
    win._via_changed()
    win._sunshine = False

    set_live(False)
    set_mode("mirror")
    win._toggle_picture()
    shot("picture-settings.png")

    win.manager.state = IDLE
    win._quitting = True
    win.close()


if __name__ == "__main__":
    main()
