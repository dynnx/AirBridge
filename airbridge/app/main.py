"""AirBridge entry point: system-tray icon + control window."""
from __future__ import annotations

import ctypes
import logging
import logging.handlers
import sys
import winreg
from pathlib import Path
from typing import List, Optional

from PySide6.QtGui import QAction, QCursor, QGuiApplication
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from airbridge import settings as settings_mod
from airbridge.app import theme
from airbridge.app.window import MainWindow
from airbridge.paths import APP_DIR, PROJECT_ROOT, ensure_app_dir
from airbridge.winperf import disable_power_throttling

SERVER_NAME = "AirBridge-single-instance"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "AirBridge"

log = logging.getLogger("airbridge")


# --------------------------------------------------------------------------- start with Windows
def _launch_command() -> str:
    if getattr(sys, "frozen", False):                  # installed build: the app's own .exe
        return f'"{sys.executable}" --tray'
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if not pythonw.exists():
        pythonw = Path(sys.executable)
    return f'"{pythonw}" "{PROJECT_ROOT / "AirBridge.pyw"}" --tray'


def autostart_enabled() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.QueryValueEx(key, RUN_VALUE)
            return True
    except OSError:
        return False


def set_autostart(enabled: bool) -> None:
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, RUN_VALUE, 0, winreg.REG_SZ, _launch_command())
        else:
            try:
                winreg.DeleteValue(key, RUN_VALUE)
            except OSError:
                pass


# --------------------------------------------------------------------------- tray
class Tray:
    def __init__(self, app: QApplication, window: MainWindow) -> None:
        self.app = app
        self.window = window
        self._icons = {state: theme.make_icon(state) for state in ("idle", "busy", "streaming", "error")}
        self.tray = QSystemTrayIcon(self._icons["idle"], app)
        self.tray.setToolTip("AirBridge")

        self.menu = QMenu()
        self.mirror_action = QAction("Mirror my screen", self.menu)
        self.mirror_action.triggered.connect(lambda: self.window.start("mirror"))
        self.extend_action = QAction("Extend my desktop", self.menu)
        self.extend_action.triggered.connect(lambda: self.window.start("extend"))
        self.stop_action = QAction("Stop", self.menu)
        self.stop_action.triggered.connect(self.window.stop)
        self.open_action = QAction("Open AirBridge", self.menu)
        self.open_action.triggered.connect(self.show_window)
        self.autostart_action = QAction("Start with Windows", self.menu)
        self.autostart_action.setCheckable(True)
        self.autostart_action.triggered.connect(self._toggle_autostart)
        self.quit_action = QAction("Quit", self.menu)
        self.quit_action.triggered.connect(self.quit)
        self.menu.addAction(self.mirror_action)
        self.menu.addAction(self.extend_action)
        self.menu.addAction(self.stop_action)
        self.menu.addSeparator()
        self.menu.addAction(self.open_action)
        self.menu.addAction(self.autostart_action)
        self.menu.addSeparator()
        self.menu.addAction(self.quit_action)
        self.menu.aboutToShow.connect(self._refresh_menu)
        self.tray.setContextMenu(self.menu)
        self.tray.activated.connect(self._activated)

        window.state_changed.connect(self._state_changed)
        window.hidden_to_tray.connect(self._hidden)
        self._state = "idle"
        self.tray.show()

    def _refresh_menu(self) -> None:
        receiver = self.window.current_receiver()
        target = f" to {receiver.name}" if receiver else ""
        active = self.window.manager.active
        self.mirror_action.setText(f"Mirror my screen{target}")
        self.extend_action.setText(f"Extend my desktop{target}")
        self.mirror_action.setEnabled(not active and receiver is not None)
        self.extend_action.setEnabled(not active and receiver is not None)
        self.stop_action.setEnabled(active)
        self.autostart_action.setChecked(autostart_enabled())

    def _toggle_autostart(self, checked: bool) -> None:
        try:
            set_autostart(checked)
        except OSError:
            log.exception("could not change the start-with-Windows setting")

    def _activated(self, reason) -> None:
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            if self.window.isVisible() and not self.window.isMinimized():
                self.window.hide()
            else:
                self.show_window()

    def _state_changed(self, state: str) -> None:
        self._state = state
        self.tray.setIcon(self._icons.get(state, self._icons["idle"]))
        receiver = self.window.current_receiver()
        name = receiver.name if receiver else "your TV"
        self.tray.setToolTip({
            "streaming": f"AirBridge — live on {name}",
            "busy": "AirBridge — working…",
            "error": "AirBridge — stopped (see window)",
        }.get(state, "AirBridge"))
        self.window.setWindowIcon(self._icons.get(state, self._icons["idle"]))

    def _hidden(self) -> None:
        if not self.window.app.tray_hint_shown:
            self.window.app.tray_hint_shown = True
            settings_mod.save(self.window.app)
            self.tray.showMessage("AirBridge is still running",
                                  "Click the tray icon to open it again.",
                                  self._icons["idle"], 4000)

    def show_window(self) -> None:
        window = self.window
        window.refresh_monitors()
        screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        area = screen.availableGeometry()
        size = window.sizeHint()
        x = area.right() - size.width() - 18
        y = area.bottom() - size.height() - 48
        window.move(max(area.left() + 8, x), max(area.top() + 8, y))
        window.showNormal()
        window.raise_()
        window.activateWindow()

    def quit(self) -> None:
        self.window.prepare_quit()
        self.tray.hide()
        self.app.quit()


# --------------------------------------------------------------------------- startup
def _setup_logging() -> None:
    ensure_app_dir()
    handler = logging.handlers.RotatingFileHandler(
        APP_DIR / "airbridge.log", maxBytes=1_000_000, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    root = logging.getLogger("airbridge")
    root.setLevel(logging.INFO)
    root.addHandler(handler)

    def excepthook(exc_type, exc, tb):
        root.error("unhandled exception", exc_info=(exc_type, exc, tb))
        sys.__excepthook__(exc_type, exc, tb)

    sys.excepthook = excepthook


def _notify_running_instance() -> bool:
    socket = QLocalSocket()
    socket.connectToServer(SERVER_NAME)
    if not socket.waitForConnected(300):
        return False
    socket.write(b"show")
    socket.waitForBytesWritten(300)
    socket.disconnectFromServer()
    return True


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv if argv is None else argv)
    _setup_logging()
    disable_power_throttling()
    if "--selftest" in argv or "--selftest-offline" in argv:
        from airbridge import selftest

        return selftest.run(network="--selftest-offline" not in argv)
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("AirBridge.App")
    except Exception:  # noqa: BLE001
        pass

    app = QApplication(argv)
    app.setApplicationName("AirBridge")
    app.setQuitOnLastWindowClosed(False)
    theme.configure(app)

    if _notify_running_instance():
        return 0
    QLocalServer.removeServer(SERVER_NAME)
    server = QLocalServer()
    server.listen(SERVER_NAME)

    window = MainWindow()
    tray = Tray(app, window)

    def on_connection() -> None:
        connection = server.nextPendingConnection()
        if connection is not None:
            connection.close()
        tray.show_window()

    server.newConnection.connect(on_connection)
    app.aboutToQuit.connect(window.prepare_quit)

    if "--tray" not in argv or not QSystemTrayIcon.isSystemTrayAvailable():
        tray.show_window()
    log.info("AirBridge started")
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
