"""AirBridge entry point: system-tray icon + control window."""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import logging.handlers
import os
import sys
import winreg
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from PySide6.QtGui import QAction, QCursor, QGuiApplication
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QSystemTrayIcon

from airbridge import __version__, sunshine
from airbridge import settings as settings_mod
from airbridge.app import theme
from airbridge.app.window import MainWindow
from airbridge.paths import APP_DIR, PROJECT_ROOT, ensure_app_dir
from airbridge.winperf import disable_power_throttling

SERVER_NAME = os.environ.get("AIRBRIDGE_INSTANCE", "AirBridge-single-instance")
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
        moonlight = self.window.extend_uses_moonlight()
        self.mirror_action.setText(f"Mirror my screen{target}")
        self.extend_action.setText("Extend my desktop with Moonlight" if moonlight
                                   else f"Extend my desktop{target}")
        self.mirror_action.setEnabled(not active and receiver is not None)
        self.extend_action.setEnabled(not active and (moonlight or receiver is not None))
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
        name = self.window.target_name() or "your TV"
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


def _code_stamp() -> str:
    """Identifies the code on disk: changes whenever AirBridge is updated."""
    if getattr(sys, "frozen", False):
        files = [Path(sys.executable)]
    else:
        files = list(Path(__file__).resolve().parents[1].rglob("*.py"))
    return f"{__version__}+{int(max(file.stat().st_mtime for file in files))}"


STAMP = _code_stamp()                                  # i.e. of the code this process runs


def _running_copy() -> Optional[Tuple[int, str]]:
    """(process id, code stamp) of the AirBridge that is already running; it shows its window.

    The stamp is "" for versions that did not answer yet (before 1.1.0).
    """
    socket = QLocalSocket()
    socket.connectToServer(SERVER_NAME)
    if not socket.waitForConnected(300):
        return None
    pid = wt.ULONG(0)
    pipe = wt.HANDLE(int(socket.socketDescriptor()))
    ctypes.WinDLL("kernel32").GetNamedPipeServerProcessId(pipe, ctypes.byref(pid))
    socket.write(b"show")
    socket.waitForBytesWritten(300)
    stamp = bytes(socket.readAll()) if socket.bytesAvailable() or socket.waitForReadyRead(700) else b""
    socket.disconnectFromServer()
    return int(pid.value), stamp.decode("utf-8", "replace").strip()


def _close_process(pid: int, timeout_ms: int = 5000) -> bool:
    """End an outdated copy.  A session it had open ends with it (the driver unplugs the screen)."""
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.OpenProcess.restype = wt.HANDLE
    kernel32.TerminateProcess.argtypes = [wt.HANDLE, wt.UINT]
    kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    handle = kernel32.OpenProcess(0x1 | 0x100000, False, pid)         # TERMINATE | SYNCHRONIZE
    if not handle:
        return False
    try:
        kernel32.TerminateProcess(handle, 0)
        return kernel32.WaitForSingleObject(handle, timeout_ms) == 0
    finally:
        kernel32.CloseHandle(handle)


def _ask_restart() -> bool:
    answer = QMessageBox.question(
        None, "AirBridge was updated",
        "The AirBridge that is running is an older version.\n\nRestart it now to use the new one? "
        "If it is showing something on the TV, that will stop.",
        QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
    return answer == QMessageBox.Yes


def _leave_it_to_the_running_copy(ask_restart: Callable[[], bool] = _ask_restart) -> bool:
    """True if this process should exit because another AirBridge is running (and stays)."""
    running = _running_copy()
    if running is None:
        return False
    pid, stamp = running
    if stamp == STAMP or not pid or not ask_restart():
        return True
    log.info("replacing an older copy (%s)", stamp or "before 1.1.0")
    return not _close_process(pid)


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv if argv is None else argv)
    if sunshine.APPLY_FLAG in argv:                    # the administrator step of sunshine.point_at
        rest = argv[argv.index(sunshine.APPLY_FLAG) + 1:]
        return sunshine.apply_output(rest[0] if rest else "")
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

    if _leave_it_to_the_running_copy():
        return 0
    QLocalServer.removeServer(SERVER_NAME)
    server = QLocalServer()
    server.listen(SERVER_NAME)

    window = MainWindow()
    tray = Tray(app, window)

    def on_connection() -> None:
        connection = server.nextPendingConnection()
        if connection is not None:
            connection.write(STAMP.encode())
            connection.flush()
            connection.disconnected.connect(connection.deleteLater)
            connection.disconnectFromServer()          # once the stamp has been sent
        tray.show_window()

    server.newConnection.connect(on_connection)
    app.aboutToQuit.connect(window.prepare_quit)

    if "--tray" not in argv or not QSystemTrayIcon.isSystemTrayAvailable():
        tray.show_window()
    log.info("AirBridge started")
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
