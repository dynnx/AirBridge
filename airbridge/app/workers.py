"""Background jobs for the UI: network scan, pairing, driver install."""
from __future__ import annotations

import asyncio
import time
from typing import Iterable, Optional

from PySide6.QtCore import QThread, Signal

from airbridge import discovery, vdisplay
from airbridge.sender.pairing import AirPlayPairing


class ScanWorker(QThread):
    """Looks for AirPlay receivers; emits the list when done."""

    found = Signal(list)

    def __init__(self, known_hosts: Iterable[str], parent=None) -> None:
        super().__init__(parent)
        self._hosts = list(known_hosts)

    def run(self) -> None:
        try:
            receivers = discovery.scan(4.0, self._hosts)
        except Exception:  # noqa: BLE001
            receivers = []
        self.found.emit(receivers)


def _friendly_pairing_error(exc: Exception) -> str:
    text = str(exc)
    if "470" in text or "Authentication" in type(exc).__name__ or "proof" in text.lower():
        return "That code or password was not accepted. Please try again."
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "The TV did not answer in time."
    if isinstance(exc, OSError):
        return f"Could not reach the TV ({text or type(exc).__name__})."
    return text or type(exc).__name__


class PairingWorker(QThread):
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
            self._loop.call_soon_threadsafe(self._resolve, None)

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
                self.failed.emit("Pairing timed out.")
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


class DriverInstallWorker(QThread):
    """Downloads the virtual display driver, starts its installer, waits for it."""

    progress = Signal(str)
    finished_install = Signal(bool, str)

    def run(self) -> None:
        try:
            self.progress.emit("Downloading the display driver…")

            def report(done: int, total: int) -> None:
                if total:
                    self.progress.emit(f"Downloading the display driver… {done * 100 // total}%")

            path = vdisplay.download_driver(report)
            self.progress.emit("Waiting for Windows to approve the installer…")
            if not vdisplay.run_installer(path):
                self.finished_install.emit(False, "The installer was not started (permission declined?).")
                return
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline:
                if vdisplay.driver_installed():
                    self.finished_install.emit(True, "")
                    return
                time.sleep(1.0)
            self.finished_install.emit(False, "The driver did not appear. You may need to restart Windows.")
        except Exception as exc:  # noqa: BLE001
            self.finished_install.emit(False, str(exc) or type(exc).__name__)
