"""AirBridge entry point: system-tray icon + control window."""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import logging.handlers
import os
import sys
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from PySide6.QtCore import QObject, QProcess, Qt, QTimer, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication, QMessageBox, QSystemTrayIcon

from airbridge import __version__, sunshine
from airbridge import settings as settings_mod
from airbridge.app import autostart, theme
from airbridge.app.actions import foreground_window, hooks, run_hotkey
from airbridge.app.tray import Tray
from airbridge.app.workers import Job, finish
from airbridge.paths import APP_DIR, PROJECT_ROOT, ensure_app_dir
from airbridge.text import set_language, tr
from airbridge.winperf import disable_power_throttling

SERVER_NAME = os.environ.get("AIRBRIDGE_INSTANCE", "AirBridge-single-instance")
FIRST_UPDATE_CHECK_MS = 15_000           # not while the first pictures are starting
UPDATE_EVERY_MS = 24 * 3600 * 1000

log = logging.getLogger("airbridge")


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
        None, tr("AirBridge was updated"),
        tr("The AirBridge that is running is an older version.") + "\n\n"
        + tr("Restart it now to use the new one? Anything it is showing on a device will stop."),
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


class Bridge(QObject):
    """Carries callbacks from worker threads onto the UI thread."""

    changed = Signal()
    message = Signal(str)
    hotkey = Signal(str, int)            # action, the window that was in front


class Running:
    """The app while it runs: the devices, the window, the tray icon and the shortcuts."""

    def __init__(self, app: QApplication, settings, manager=None) -> None:
        from airbridge.app.clipboard import Clipboard
        from airbridge.app.window import MainWindow

        self.app = app
        self.settings = settings
        self.restart_wanted = False
        self._closed = False
        self._update_dialog = None
        self._update_job = None
        self.bridge = Bridge()
        if manager is None:
            from airbridge.sessions import DeviceManager

            manager = DeviceManager(settings, self.bridge.changed.emit, self.bridge.message.emit)
        self.manager = manager
        self.window = MainWindow(manager, settings)
        self.clipboard = Clipboard(manager)
        self.tray = Tray(app, self.window, manager, self.quit)

        # many changes at once (statistics of several devices) become one redraw
        self._redraw = QTimer()
        self._redraw.setSingleShot(True)
        self._redraw.setInterval(60)
        self._redraw.timeout.connect(self._refresh)
        self.bridge.changed.connect(self._changed)
        self.bridge.message.connect(self._message)
        self.bridge.hotkey.connect(self._hotkey)
        self.hotkeys = None
        self._update_timer = QTimer()
        self._update_timer.setInterval(UPDATE_EVERY_MS)
        self._update_timer.timeout.connect(self.look_for_update)
        hooks.set_hotkeys = self.set_hotkeys
        hooks.quit = self.quit
        hooks.restart = self.restart
        hooks.update_found = self._update_found
        app.aboutToQuit.connect(self.close)
        # Windows shuts down: the window must not answer "I only hide"
        app.commitDataRequest.connect(lambda _session: self.window.prepare_quit(), Qt.DirectConnection)

    # ------------------------------------------------------------------ start and end
    def start(self, show: bool) -> None:
        self.set_hotkeys(dict(self.settings.hotkeys))
        self.manager.start_services()
        if show:
            self.tray.show_window()
            if not self.settings.first_run_done:
                QTimer.singleShot(250, self.first_run)
        QTimer.singleShot(FIRST_UPDATE_CHECK_MS, self.look_for_update)
        self._update_timer.start()

    def first_run(self) -> None:
        from airbridge.app.dialogs import FirstRun

        FirstRun(self.manager, self.window).exec()

    def quit(self) -> None:
        self.close()
        self.app.quit()

    def restart(self) -> None:
        self.restart_wanted = True
        self.quit()

    def close(self) -> None:
        """End everything once, whichever way the app is told to go (menu, update, Windows shutting down)."""
        if self._closed:
            return
        self._closed = True
        self._update_timer.stop()
        self._redraw.stop()
        self.clipboard.close()
        self.tray.tray.hide()
        self.window.prepare_quit()
        self.window.hide()
        if self.hotkeys is not None:
            self.hotkeys.close()
        try:
            self.manager.shutdown()                    # unplugs the extra screens
        except Exception:  # noqa: BLE001
            log.exception("AirBridge did not close cleanly")
        log.info("AirBridge closed")

    # ------------------------------------------------------------------ changes
    def _changed(self) -> None:
        if not self._closed and not self._redraw.isActive():
            self._redraw.start()

    def _refresh(self) -> None:
        self.window.refresh()
        self.tray.refresh()

    def _message(self, text: str) -> None:
        log.info("message: %s", text)
        if self.tray.window_in_view():
            self.window.show_message(text)
        else:
            self.tray.notify("AirBridge", text)

    # ------------------------------------------------------------------ shortcuts
    def set_hotkeys(self, wanted) -> list:
        """Register the shortcuts; returns those another program already uses."""
        if self.hotkeys is None:
            if not any(wanted.values()):
                return []
            from airbridge.hotkeys import Hotkeys

            self.hotkeys = Hotkeys(lambda action: self.bridge.hotkey.emit(action, foreground_window()))
        return list(self.hotkeys.set({action: keys for action, keys in wanted.items() if keys}))

    def _hotkey(self, action: str, window: int) -> None:
        try:
            text = run_hotkey(self.manager, action, window, self.settings.last_device)
        except Exception:  # noqa: BLE001
            log.exception("the shortcut %s failed", action)
            return
        if text:
            self.tray.notify("AirBridge", text, always=True)

    # ------------------------------------------------------------------ updates
    def look_for_update(self) -> None:
        if self._closed or not self.settings.check_updates or self._update_job is not None:
            return
        from airbridge import updater

        job = Job(updater.check, self.app)
        job.done.connect(lambda update: self._update_found(update) if update else None)
        job.finished.connect(self._update_checked)
        self._update_job = job
        job.start()

    def _update_checked(self) -> None:
        self._update_job = None

    def _update_found(self, update) -> None:
        self.tray.offer_update(update, lambda: self.show_update(update))

    def show_update(self, update) -> None:
        from airbridge.app.dialogs import UpdateDialog

        if self._update_dialog is not None:
            self._update_dialog.raise_()
            return
        self.tray.show_window()
        self._update_dialog = UpdateDialog(update, self.window)
        try:
            self._update_dialog.exec()
        finally:
            self._update_dialog = None


def _restart_command() -> Tuple[str, List[str]]:
    if getattr(sys, "frozen", False):
        return sys.executable, []
    return sys.executable, [str(PROJECT_ROOT / "AirBridge.pyw")]


def _elevated_step(argv: List[str]) -> Optional[int]:
    """The small jobs AirBridge starts itself for with administrator rights."""
    if sunshine.APPLY_FLAG in argv:                    # sunshine.point_at
        rest = argv[argv.index(sunshine.APPLY_FLAG) + 1:]
        return sunshine.apply_output(rest[0] if rest else "")
    return None


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv if argv is None else argv)
    code = _elevated_step(argv)
    if code is not None:
        return code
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
    app.setApplicationVersion(__version__)
    app.setQuitOnLastWindowClosed(False)
    settings = settings_mod.load()
    set_language(settings.language)
    theme.configure(app, settings.theme)

    if _leave_it_to_the_running_copy():
        return 0
    QLocalServer.removeServer(SERVER_NAME)
    server = QLocalServer()
    server.listen(SERVER_NAME)

    running = Running(app, settings)

    def on_connection() -> None:
        connection = server.nextPendingConnection()
        if connection is not None:
            connection.write(STAMP.encode())
            connection.flush()
            connection.disconnected.connect(connection.deleteLater)
            connection.disconnectFromServer()          # once the stamp has been sent
        running.tray.show_window()

    server.newConnection.connect(on_connection)
    running.start(show=autostart.TRAY_FLAG not in argv or not QSystemTrayIcon.isSystemTrayAvailable())
    log.info("AirBridge %s started", __version__)
    code = app.exec()
    running.close()                                    # normally done already, by aboutToQuit
    server.close()
    if running.restart_wanted:
        QProcess.startDetached(*_restart_command())
    if not finish():                           # e.g. it still tries out the video encoders
        _leave_at_once(code)
    return code


def _leave_at_once(code: int) -> None:
    """Without taking Python and Qt apart, which is a crash while one of their threads runs."""
    logging.shutdown()
    os._exit(code)


if __name__ == "__main__":
    raise SystemExit(main())
