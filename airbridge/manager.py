"""Start/stop mirror or extend sessions for the UI (no Qt in here).

    mirror   capture an existing monitor and send it to the receiver
    extend   plug in a virtual monitor, then mirror *that* - the TV becomes an
             extra desktop you can drag windows onto

All slow work (creating the virtual display, connecting, tearing down) runs on
worker threads; progress is reported through the callbacks.
"""
from __future__ import annotations

import logging
import threading
from typing import Callable, Optional

from airbridge.displays import Monitor, fit_size, list_monitors
from airbridge.sender.session import SenderIdentity
from airbridge.sender.streamer import MirrorSender, Source, StreamSettings, StreamStats
from airbridge.settings import DELAYS, AppSettings
from airbridge.vdisplay import DriverMissing, VirtualDisplay, VirtualDisplayError

log = logging.getLogger("airbridge")

# state names reported to the UI
IDLE, PREPARING, CONNECTING, STREAMING, STOPPING, ERROR = (
    "idle", "preparing", "connecting", "streaming", "stopping", "error")


class SessionManager:
    def __init__(self, on_state: Optional[Callable[[str, str], None]] = None,
                 on_stats: Optional[Callable[[StreamStats], None]] = None) -> None:
        self._on_state = on_state
        self._on_stats = on_stats
        self._lock = threading.Lock()
        self._sender: Optional[MirrorSender] = None
        self._vdisplay: Optional[VirtualDisplay] = None
        self._generation = 0
        self.state = IDLE
        self.detail = ""
        self.mode = ""
        self.host = ""
        self.error_kind = ""           # "", "password", "driver", "unpaired", "firewall"
        self.source_device = ""        # \\.\DISPLAYn currently being sent (for the preview)

    # ------------------------------------------------------------------ helpers
    def _emit(self, state: str, detail: str = "") -> None:
        self.state, self.detail = state, detail
        log.info("state: %s %s", state, detail)
        if self._on_state:
            try:
                self._on_state(state, detail)
            except Exception:  # noqa: BLE001
                log.exception("state callback failed")

    @property
    def active(self) -> bool:
        return self.state in (PREPARING, CONNECTING, STREAMING, STOPPING)

    def _cleanup_display(self) -> None:
        self.source_device = ""
        vdisplay, self._vdisplay = self._vdisplay, None
        if vdisplay is not None:
            try:
                vdisplay.destroy()
            except Exception:  # noqa: BLE001
                log.exception("removing the virtual display failed")

    # ------------------------------------------------------------------ start
    def start(self, host: str, mode: str, app: AppSettings) -> bool:
        """Begin a session.  Returns False if one is already running."""
        with self._lock:
            if self.active:
                return False
            self._generation += 1
            generation = self._generation
            self.mode, self.host, self.error_kind = mode, host, ""
            self._emit(PREPARING, "Creating the extra display…" if mode == "extend" else "")
        threading.Thread(target=self._start_worker, args=(generation, host, mode, app),
                         name="airbridge-start", daemon=True).start()
        return True

    def _pick_monitor(self, app: AppSettings) -> Monitor:
        monitors = list_monitors()
        if not monitors:
            raise VirtualDisplayError("no display found to mirror")
        for monitor in monitors:
            if app.monitor_device and monitor.device.lower() == app.monitor_device.lower():
                return monitor
        return next((m for m in monitors if m.primary), monitors[0])

    def _start_worker(self, generation: int, host: str, mode: str, app: AppSettings) -> None:
        try:
            max_w, max_h = app.max_size()
            if mode == "extend":
                vdisplay = VirtualDisplay()
                monitor = vdisplay.create(max_w, max_h, app.fps)
                self._vdisplay = vdisplay
                width, height = fit_size(monitor.width, monitor.height, max_w, max_h)
            else:
                monitor = self._pick_monitor(app)
                width, height = fit_size(monitor.width, monitor.height, max_w, max_h)
            if generation != self._generation or self.state == STOPPING:
                self._cleanup_display()
                return
            self.source_device = monitor.device

            settings = StreamSettings(
                width=width, height=height, fps=app.fps, bitrate_kbps=app.bitrate_mbps * 1000,
                quality=app.quality, show_cursor=app.show_cursor,
                adaptive_bitrate=app.adaptive_bitrate, lead_ms=DELAYS[app.delay])
            sender = MirrorSender(
                host, settings, Source(kind="screen", monitor_handle=monitor.handle),
                identity=SenderIdentity(device_id=app.device_id, name=app.sender_name),
                on_state=lambda state, error: self._sender_state(generation, state, error),
                on_stats=self._on_stats, log=lambda message: log.info("%s", message))
            self._sender = sender
            log.info("starting %s: %s -> %dx%d@%d, %d Mbit/s", mode, monitor.device, width, height,
                     app.fps, app.bitrate_mbps)
            sender.start()
        except DriverMissing as exc:
            self._cleanup_display()
            self.error_kind = "driver"
            self._emit(ERROR, str(exc))
        except Exception as exc:  # noqa: BLE001
            log.exception("could not start the session")
            self._cleanup_display()
            self._emit(ERROR, str(exc))

    def _sender_state(self, generation: int, state: str, error: Optional[str]) -> None:
        if generation != self._generation:
            return
        if state == "connecting":
            self._emit(CONNECTING)
        elif state == "waiting":
            if self.state == CONNECTING:
                self._emit(CONNECTING, "waiting")      # the receiver is slow to answer
        elif state == "streaming":
            self._emit(STREAMING)
        elif state == "stopped":
            self._sender = None
            self._cleanup_display()
            self._emit(IDLE)
        elif state == "error":
            self._sender = None
            self._cleanup_display()
            text = error or "the session ended unexpectedly"
            lowered = text.lower()
            if "password" in lowered:
                self.error_kind = "password"
            elif "not paired" in lowered:
                self.error_kind = "unpaired"
            elif "firewall" in lowered:
                self.error_kind = "firewall"
            self._emit(ERROR, text)

    # ------------------------------------------------------------------ stop
    def stop(self) -> None:
        with self._lock:
            if not self.active:
                return
            self._emit(STOPPING)
            sender = self._sender
        threading.Thread(target=self._stop_worker, args=(sender,), name="airbridge-stop",
                         daemon=True).start()

    def _stop_worker(self, sender: Optional[MirrorSender]) -> None:
        if sender is not None:
            sender.stop()              # its "stopped" callback finishes the cleanup
            if self.state == STOPPING:     # sender never reported (e.g. not started yet)
                self._sender = None
                self._cleanup_display()
                self._emit(IDLE)
        else:
            self._generation += 1      # cancels a start that is still preparing
            self._cleanup_display()
            self._emit(IDLE)

    def shutdown(self) -> None:
        """Synchronous stop for application exit."""
        sender, self._sender = self._sender, None
        self._generation += 1
        if sender is not None:
            try:
                sender.stop(wait=4.0)
            except Exception:  # noqa: BLE001
                pass
        self._cleanup_display()
        self.state = IDLE
