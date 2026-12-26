"""Background jobs for the UI: setup check, pairing, driver install, updates, reports."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable, List, Optional

from PySide6.QtCore import QThread, Signal

from airbridge import vdisplay
from airbridge.text import tr

log = logging.getLogger("airbridge")


_started: List["Worker"] = []         # kept here until they are over


class Worker(QThread):
    """A thread that outlives the window that started it.

    Qt ends the whole program when a QThread is destroyed while it runs, and a child goes with its parent: closing
    a dialog, or AirBridge itself, during a job would do that.  So once started it belongs to nobody but _started.
    """

    def start(self, *args) -> None:
        self.setParent(None)
        _started[:] = [worker for worker in _started if worker is self or not worker.isFinished()]
        if self not in _started:
            _started.append(self)
        super().start(*args)


def finish(seconds: float = 1.0) -> bool:
    """Ask all jobs to end and wait that long.  False: one still runs, and Python must not be taken down (main.py)."""
    end = time.monotonic() + seconds
    _started[:] = [worker for worker in _started if not worker.isFinished()]
    for worker in _started:
        worker.requestInterruption()
        if isinstance(worker, PairingWorker):
            worker.cancel()
    for worker in _started:
        worker.wait(max(0, int((end - time.monotonic()) * 1000)))
    _started[:] = [worker for worker in _started if worker.isRunning()]
    return not _started


class Job(Worker):
    """Runs one function in the background; ``done`` carries its result, ``failed`` the reason."""

    done = Signal(object)
    failed = Signal(str)

    def __init__(self, work: Callable[[], object], parent=None) -> None:
        super().__init__(parent)
        self._work = work

    def run(self) -> None:
        try:
            result = self._work()
        except Exception as exc:  # noqa: BLE001
            log.warning("background job failed: %s", exc)
            self.failed.emit(str(exc) or type(exc).__name__)
        else:
            self.done.emit(result)


class CheckWorker(Worker):
    """Goes through "Check my setup"; emits each line as soon as it is known."""

    line = Signal(object)            # model.Check
    failed = Signal(str)

    def __init__(self, manager, parent=None) -> None:
        super().__init__(parent)
        self._manager = manager

    def run(self) -> None:
        try:
            from airbridge import checks

            for check in checks.run(self._manager):
                if self.isInterruptionRequested():
                    return
                self.line.emit(check)
        except Exception as exc:  # noqa: BLE001
            log.exception("the setup check failed")
            self.failed.emit(str(exc) or type(exc).__name__)


class _Cancelled(Exception):
    """Raised from the progress callback, which makes the updater stop and clean up."""


class DownloadWorker(Worker):
    """Fetches an update.  The updater refuses a file whose fingerprint is wrong."""

    progress = Signal(int, int)      # bytes so far, bytes in total (0 = not known)
    done = Signal(object)            # Path of the installer
    failed = Signal(str)

    def __init__(self, update, parent=None) -> None:
        super().__init__(parent)
        self._update = update

    def _report(self, done: int, total: int = 0) -> None:
        if self.isInterruptionRequested():
            raise _Cancelled
        self.progress.emit(int(done), int(total or 0))

    def run(self) -> None:
        try:
            from airbridge import updater

            path = updater.download(self._update, self._report)
        except _Cancelled:
            return
        except Exception as exc:  # noqa: BLE001
            log.warning("the update could not be downloaded: %s", exc)
            self.failed.emit(str(exc) or type(exc).__name__)
        else:
            self.done.emit(path)


def _friendly_pairing_error(exc: Exception) -> str:
    text = str(exc)
    if "470" in text or "Authentication" in type(exc).__name__ or "proof" in text.lower():
        return tr("That code or password was not accepted. Please try again.")
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return tr("The TV did not answer in time.")
    if isinstance(exc, OSError):
        return tr("Could not reach the TV ({reason}).", reason=text or type(exc).__name__)
    return text or type(exc).__name__


class PairingWorker(Worker):
    """One pairing attempt: begin -> (wait for the user's code) -> finish."""

    ready = Signal()            # the TV is waiting for the code / password
    succeeded = Signal()
    failed = Signal(str)

    def __init__(self, address: str, sender_name: str, parent=None) -> None:
        super().__init__(parent)
        self._address = address
        self._sender_name = sender_name
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._answer: Optional[asyncio.Future] = None

    def submit(self, secret: str, is_password: bool) -> None:
        if self._loop is not None and self._answer is not None:
            self._loop.call_soon_threadsafe(self._resolve, (secret, is_password))

    def cancel(self) -> None:
        if self._loop is not None and self._answer is not None:
            try:
                self._loop.call_soon_threadsafe(self._resolve, None)
            except RuntimeError:
                pass                                     # it has just ended by itself

    def _resolve(self, value) -> None:
        if self._answer is not None and not self._answer.done():
            self._answer.set_result(value)

    def run(self) -> None:
        try:
            asyncio.run(self._main())
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(_friendly_pairing_error(exc))

    async def _main(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._answer = self._loop.create_future()
        from airbridge.sender.pairing import AirPlayPairing      # slow to load, and rarely needed

        pairing = AirPlayPairing(self._address, self._sender_name)
        try:
            try:
                await asyncio.wait_for(pairing.begin(), timeout=12)
            except Exception as exc:  # noqa: BLE001
                self.failed.emit(_friendly_pairing_error(exc))
                return
            self.ready.emit()
            try:
                answer = await asyncio.wait_for(self._answer, timeout=300)
            except asyncio.TimeoutError:
                self.failed.emit(tr("Pairing timed out."))
                return
            if answer is None:
                return
            secret, is_password = answer
            try:
                await asyncio.wait_for(pairing.finish(secret, is_password=is_password), timeout=15)
            except Exception as exc:  # noqa: BLE001
                self.failed.emit(_friendly_pairing_error(exc))
                return
            self.succeeded.emit()
        finally:
            await pairing.close()


class DriverInstallWorker(Worker):
    """Downloads the virtual display driver, starts its installer, waits for it."""

    progress = Signal(str)
    finished_install = Signal(bool, str)

    def run(self) -> None:
        try:
            self.progress.emit(tr("Downloading the display driver…"))

            def report(done: int, total: int) -> None:
                if total:
                    self.progress.emit(tr("Downloading the display driver… {percent}%", percent=done * 100 // total))

            path = vdisplay.download_driver(report)
            self.progress.emit(tr("Waiting for Windows to approve the installer…"))
            if not vdisplay.run_installer(path):
                self.finished_install.emit(False, tr("The installer was not started (permission declined?)."))
                return
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline:
                if vdisplay.driver_installed():
                    self.finished_install.emit(True, "")
                    return
                time.sleep(1.0)
            self.finished_install.emit(False, tr("The driver did not appear. You may need to restart Windows."))
        except Exception as exc:  # noqa: BLE001
            self.finished_install.emit(False, str(exc) or type(exc).__name__)
