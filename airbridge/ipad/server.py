"""The screen as a page in the iPad's browser, for iPads (and other devices) without the AirBridge app.

The screen is only captured while somebody is watching.  Each viewer has a short queue; when it
overflows the viewer skips to a fresh key frame, so delay stays bounded, and the bitrate is lowered
until the link is calm.  Everything except the empty page needs the key from the QR code (or the
6-digit code, which is exchanged for the key).

The stream has the layout of docs/APP-PROTOCOL.md: CONFIG, FRAME and PING messages.  H.264 only.
"""
from __future__ import annotations

import asyncio
import errno
import hmac
import secrets
import socket
import threading
import time
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from aiohttp import web

from airbridge.capture import VideoConfig
from airbridge.ipad import HTTP_PORT, HTTPS_PORT
from airbridge.ipad.certificate import server_context
from airbridge.ipad.channel import SEND_BUFFER
from airbridge.ipad.outbox import Outbox, video_limit
from airbridge.ipad.page import PAGE
from airbridge.ipad.sender import Delay, OpenCapture, Picture, pack_config
from airbridge.sender.streamer import StreamSettings, StreamStats
from airbridge.winperf import disable_power_throttling

MAX_VIEWERS = 4
MAX_WRONG_CODES = 5         # then a new code is made up
CODE_PAUSE = 10.0           # ... and no code is accepted for so many seconds: else a program could try them all
LONGEST_PAUSE = 3600.0      # ... twice as long each time, up to this
STALLED = 5.0               # seconds without progress before a viewer is dropped

_HEADERS = {
    "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}


def new_code() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def code_pause(times: int) -> float:
    """Seconds without codes after the wrong ones were too many for the ``times``-th time in a row."""
    return min(LONGEST_PAUSE, CODE_PAUSE * 2 ** min(times - 1, 20)) if times > 0 else 0.0


class BrowserSender:
    """States: "ready" (nobody watches), "streaming", "stopped", "error"."""

    def __init__(self, settings: StreamSettings, open_capture: OpenCapture, *, key: str, cert_file: Path,
                 addresses: Tuple[str, ...] = (), bind: str = "0.0.0.0",
                 http_port: int = HTTP_PORT, https_port: int = HTTPS_PORT,
                 on_state: Optional[Callable[[str, Optional[str]], None]] = None,
                 on_stats: Optional[Callable[[StreamStats], None]] = None,
                 log: Optional[Callable[[str], None]] = None) -> None:
        self.key, self.code = key, new_code()
        self.http_port, self.https_port = http_port, https_port
        self._bind, self._cert_file, self._addresses = bind, cert_file, addresses
        self._on_state, self._on_stats = on_state, on_stats
        self._log = log or (lambda message: None)
        self._wrong_codes, self._paused_at, self._pauses = 0, -1e9, 0
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._viewers: List[Outbox] = []                 # server's loop; others only look whether it is empty
        self._config: Optional[bytes] = None             # server's loop
        self._delay = Delay()
        self.state = "idle"
        self._picture = Picture(settings, open_capture, on_config=self._configured, on_frame=self._frame,
                                on_tick=lambda: None, on_end=lambda error: None, log=self._log)

    @property
    def settings(self) -> StreamSettings:
        return self._picture.settings

    @property
    def encoder(self) -> str:
        return self._picture.encoder

    # ------------------------------------------------------------------ any thread
    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="airbridge-page", daemon=True)
        self._thread.start()

    def stop(self, wait: float = 6.0) -> None:
        self._stop.set()
        self._picture.halt()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(wait)

    def reconfigure(self, settings: StreamSettings, open_capture: OpenCapture) -> None:
        self._picture.reconfigure(settings, open_capture)

    # ------------------------------------------------------------------ server thread
    def _set_state(self, state: str, error: Optional[str] = None) -> None:
        self.state = state
        if self._on_state:
            self._on_state(state, error)

    def _run(self) -> None:
        disable_power_throttling()
        try:
            asyncio.run(self._main())
        except Exception as exc:  # noqa: BLE001
            self._log(f"the browser page ended: {type(exc).__name__}: {exc}")
            self._set_state("error", str(exc) or type(exc).__name__)
        else:
            self._set_state("stopped")

    async def _main(self) -> None:
        self._loop = asyncio.get_running_loop()
        app = web.Application(client_max_size=4096)
        app.add_routes([web.get("/", self._page), web.post("/code", self._check_code),
                        web.get("/stream", self._stream), web.post("/shown", self._shown)])
        runner = web.AppRunner(app, access_log=None, handle_signals=False, shutdown_timeout=0.5)
        await runner.setup()
        started = False
        try:
            try:
                context = server_context(self._cert_file, self._addresses)
                await web.TCPSite(runner, self._bind, self.http_port).start()
                await web.TCPSite(runner, self._bind, self.https_port, ssl_context=context).start()
            except OSError as exc:
                if exc.errno in (errno.EADDRINUSE, 10048):
                    raise RuntimeError(f"another program is using port {self.http_port} or "
                                       f"{self.https_port}, which AirBridge needs for the iPad") from exc
                raise RuntimeError(f"could not start the iPad page ({exc.strerror or exc})") from exc
            self._set_state("ready")
            self._picture.start()
            started = True
            await self._supervise()
        finally:
            self._stop.set()
            self._picture.halt()
            if started:
                await asyncio.to_thread(self._picture.join, 4.0)
            await runner.cleanup()

    async def _supervise(self) -> None:
        ticks = 0
        while not self._stop.is_set():
            await asyncio.sleep(0.1)
            ticks += 1
            if self._picture.error:
                raise RuntimeError(self._picture.error)
            wanted = "streaming" if self._viewers else "ready"
            if wanted != self.state and not self._stop.is_set():
                self._set_state(wanted)
            if ticks % 10 == 0:
                stats = self._picture.stats(self._delay.ms)
                if self.state == "streaming" and self._on_stats:
                    self._on_stats(stats)

    # ------------------------------------------------------------------ requests
    def _authorised(self, request: web.Request) -> bool:
        return hmac.compare_digest(request.headers.get("X-Key", "").encode(errors="replace"), self.key.encode())

    async def _page(self, _request: web.Request) -> web.Response:
        page = PAGE.replace("__HTTPS_PORT__", str(self.https_port))
        return web.Response(text=page, content_type="text/html", headers=_HEADERS)

    async def _check_code(self, request: web.Request) -> web.Response:
        if time.monotonic() - self._paused_at < code_pause(self._pauses):
            return web.Response(status=429, headers=_HEADERS)
        try:
            given = (await request.text()).strip()
        except (UnicodeDecodeError, LookupError):        # not text, or a character set that does not exist
            given = ""
        if not hmac.compare_digest(given.encode(errors="replace"), self.code.encode()):
            self._wrong_codes += 1
            if self._wrong_codes >= MAX_WRONG_CODES:
                self._wrong_codes, self._paused_at = 0, time.monotonic()
                self._pauses += 1
                self.code = new_code()
                self._log("too many wrong codes; made a new one")
            return web.Response(status=403, headers=_HEADERS)
        self._wrong_codes = self._pauses = 0
        return web.Response(text=self.key, headers=_HEADERS)

    async def _shown(self, request: web.Request) -> web.Response:
        """The page reports the capture time of the frame it has just shown."""
        if not self._authorised(request):
            return web.Response(status=403, headers=_HEADERS)
        try:
            self._delay.note(int((await request.text())[:20]))
        except (ValueError, LookupError):
            return web.Response(status=400, headers=_HEADERS)
        return web.Response(status=204, headers=_HEADERS)

    async def _stream(self, request: web.Request) -> web.StreamResponse:
        if not self._authorised(request):
            return web.Response(status=403, headers=_HEADERS)
        if len(self._viewers) >= MAX_VIEWERS or self._stop.is_set():
            return web.Response(status=503, headers=_HEADERS)
        response = web.StreamResponse(headers={**_HEADERS, "Content-Type": "application/octet-stream"})
        await response.prepare(request)
        await self._feed(response, request.transport, "https" if request.secure else "http")
        return response

    async def _feed(self, response: web.StreamResponse, transport, label: str) -> None:
        """Send the stream to one viewer until it leaves, stalls or the session ends."""
        if transport is not None:                # stale video must not pile up on this side
            transport.set_write_buffer_limits(high=32 << 10)
            sock = transport.get_extra_info("socket")
            if sock is not None:
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SEND_BUFFER)
                except OSError:
                    pass
        viewer = Outbox(video_limit(self.settings.fps))
        if self._config is not None and self._picture.config is not None:
            viewer.configure(self._config)
            self._picture.need_key()
        self._viewers.append(viewer)
        self._picture.want(True)
        self._delay.reset()
        self._log(f"viewer connected ({label})")
        why = "closed"
        try:
            while not self._stop.is_set():
                message = await viewer.next(1.0)
                async with asyncio.timeout(STALLED):
                    await response.write(message)
        except (OSError, TimeoutError) as exc:
            why = type(exc).__name__
            if transport is not None:
                transport.abort()
        finally:
            self._viewers.remove(viewer)
            self._picture.want(bool(self._viewers))
            self._log(f"viewer left ({why})")

    # ------------------------------------------------------------------ pump thread -> server's loop
    def _post(self, callback: Callable, *args) -> None:
        try:
            self._loop.call_soon_threadsafe(callback, *args)
        except RuntimeError:                     # the loop has closed
            pass

    def _configured(self, config: VideoConfig) -> None:
        self._post(self._send_config, pack_config(config))

    def _frame(self, message: bytes, key: bool) -> None:
        self._post(self._send_frame, message, key)

    def _send_config(self, message: bytes) -> None:
        self._config = message
        for viewer in self._viewers:
            viewer.configure(message, video_limit(self.settings.fps))

    def _send_frame(self, message: bytes, key: bool) -> None:
        if any([not viewer.push(message, key) for viewer in self._viewers]):     # to all, not only to the first
            self._picture.fell_behind()
