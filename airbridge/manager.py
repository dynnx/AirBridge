"""Start/stop mirror or extend sessions for the UI (no Qt in here).

    mirror   capture an existing monitor and send it to the receiver
    extend   plug in a virtual monitor, then mirror *that* - the TV becomes an
             extra desktop you can drag windows onto
    extend via Moonlight
             plug in the virtual monitor and leave the sending to Sunshine
             (see sunshine.py); AirBridge only watches whether a device is connected

All slow work (creating the virtual display, connecting, tearing down) runs on
worker threads; progress is reported through the callbacks.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Optional

from airbridge import sunshine
from airbridge.displays import Monitor, find_monitor, fit_size, list_monitors
from airbridge.sender.session import SenderIdentity
from airbridge.sender.streamer import MirrorSender, Source, StreamSettings, StreamStats
from airbridge.settings import DELAYS, EXTRA_SCREENS, AppSettings
from airbridge.vdisplay import DriverMissing, NoLongerWanted, VirtualDisplay, VirtualDisplayError

log = logging.getLogger("airbridge")

# state names reported to the UI
IDLE, PREPARING, CONNECTING, STREAMING, STOPPING, ERROR = (
    "idle", "preparing", "connecting", "streaming", "stopping", "error")

# details reported with STREAMING while extending over Moonlight
MOONLIGHT_READY, MOONLIGHT_LIVE, MOONLIGHT_STALE = (
    "moonlight-ready",      # the extra screen is there, no device is connected yet
    "moonlight-live",       # a device is connected
    "moonlight-stale")      # it connected before the extra screen existed and shows the main one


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
        self.via = "airplay"           # how the current session reaches the TV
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
            self.via = app.extend_via if mode == "extend" else "airplay"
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
            if self.via == "moonlight":
                self._extend_over_moonlight(generation, app)
                return
            max_w, max_h = app.max_size()
            if mode == "extend":
                vdisplay = VirtualDisplay()
                monitor = vdisplay.create(max_w, max_h, app.fps, wanted=lambda: self._wanted(generation))
                self._vdisplay = vdisplay
                width, height = fit_size(monitor.width, monitor.height, max_w, max_h)
            else:
                monitor = self._pick_monitor(app)
                width, height = fit_size(monitor.width, monitor.height, max_w, max_h)
            if not self._wanted(generation):
                if mode == "extend":
                    self._discard(vdisplay)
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
        except NoLongerWanted:
            pass
        except DriverMissing as exc:
            if generation == self._generation:
                self._cleanup_display()
                self.error_kind = "driver"
                self._emit(ERROR, str(exc))
        except Exception as exc:  # noqa: BLE001
            log.exception("the session could not start or continue")
            if generation == self._generation:     # otherwise it was stopped meanwhile
                self._cleanup_display()
                self._emit(ERROR, str(exc))

    def _wanted(self, generation: int) -> bool:
        """False once the session a worker is preparing was stopped (or replaced)."""
        return generation == self._generation and self.state != STOPPING

    def _discard(self, vdisplay: VirtualDisplay) -> None:
        """Unplug a screen whose session was stopped while it was still being prepared."""
        if self._vdisplay is vdisplay:
            self._cleanup_display()
        else:
            vdisplay.destroy()                     # does nothing if stop() got there first

    # ------------------------------------------------------------------ Moonlight
    def _extend_over_moonlight(self, generation: int, app: AppSettings) -> None:
        """Plug in the extra screen, make sure Sunshine sends it, then watch until stop()."""
        stale = sunshine.streaming()           # connected already: that device keeps the main screen
        vdisplay = VirtualDisplay()
        monitor = vdisplay.create(*EXTRA_SCREENS[app.extra_resolution], app.extra_refresh,
                                  wanted=lambda: self._wanted(generation))
        self._vdisplay = vdisplay
        screen = sunshine.device_id(monitor.device)
        log.info("extra screen for Moonlight: %s %dx%d@%d, %s", monitor.device, monitor.width,
                 monitor.height, monitor.refresh, screen)
        if sunshine.configured_output().lower() != screen and generation == self._generation:
            self._emit(PREPARING, "Setting up Sunshine, about half a minute…")
            if not sunshine.point_at(screen):
                raise sunshine.SunshineError(
                    "Sunshine was not set up. Choose Yes when Windows asks for permission.")
            log.info("Sunshine now sends the extra screen")
            stale = False                      # the restart ended any session
        if not self._wanted(generation):
            self._discard(vdisplay)
            return
        self.source_device = monitor.device
        detail, missing = "", 0
        while generation == self._generation and self.state in (PREPARING, STREAMING):
            connected = sunshine.streaming()
            stale = stale and connected
            now = MOONLIGHT_STALE if stale else MOONLIGHT_LIVE if connected else MOONLIGHT_READY
            if now != detail:
                detail = now
                self._emit(STREAMING, detail)
            time.sleep(1.0)
            # gone for good (Win+P, driver removed), not just the lock screen in between
            missing = missing + 1 if find_monitor(monitor.device) is None else 0
            if missing >= 5 and generation == self._generation and self.state == STREAMING:
                raise VirtualDisplayError("the extra screen was disconnected")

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
