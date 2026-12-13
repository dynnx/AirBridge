"""``AirBridge --selftest``: check that this installation can capture, encode and send.

    capture   grab the screen and encode it on the GPU for a few seconds
    stream    seal video packets and open them again over loopback
    ui        build the window without showing it
    discovery count the AirPlay receivers that answer   (skipped by --selftest-offline)
    mirror    a short real session with the paired one  (skipped by --selftest-offline)

Writes ``selftest.json`` into the AirBridge data folder (a windowed app has no
console).  Useful after installing, and it is how release builds are verified.
"""
from __future__ import annotations

import json
import sys
import threading
import time
from typing import Any, Dict

from airbridge import __version__
from airbridge.paths import APP_DIR, ensure_app_dir


def _capture_check(seconds: float) -> Dict[str, Any]:
    from airbridge.capture import REC_LOG, REC_VCODEC, REC_VIDEO, CaptureProcess, helper_path, \
        parse_video_config, screen_pipeline

    out: Dict[str, Any] = {"helper": str(helper_path()), "frames": 0, "config": None, "log": []}
    capture = CaptureProcess(screen_pipeline(-1, 1280, 720, 60, 8000))
    try:
        capture.start()
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {exc}"
        return out

    def reader() -> None:
        while True:
            record = capture.read_record()
            if record is None:
                return
            if record.type == REC_VIDEO:
                out["frames"] += 1
            elif record.type == REC_VCODEC:
                config = parse_video_config(record)
                out["config"] = f"{config.width}x{config.height}@{config.fps_n}/{config.fps_d}"
            elif record.type == REC_LOG:
                out["log"].append(record.payload.decode("utf-8", "replace"))

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    time.sleep(seconds)
    capture.stop()
    thread.join(2.0)
    return out


def _stream_check() -> Dict[str, Any]:
    """Seal two packets through the real sender code and open them again over loopback."""
    import socket

    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

    from airbridge.sender.mirror import HEADER_LEN, MirrorStream

    key = bytes(range(32))
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    stream = MirrorStream("127.0.0.1", listener.getsockname()[1], key)
    peer, _ = listener.accept()
    peer.settimeout(3.0)
    listener.close()

    def read(count: int) -> bytes:
        data = b""
        while len(data) < count:
            chunk = peer.recv(count - len(data))
            if not chunk:
                raise OSError("loopback connection closed early")
            data += chunk
        return data

    try:
        config, frame = b"\x01\x64\x00\x28" + bytes(20), b"\x00\x00\x00\x05\x65" + bytes(4) + b"frame"
        stream.send_config(config, 1920, 1080, False, 1 << 32)
        stream.send_frame(frame, True, 1 << 32)
        head = read(HEADER_LEN)
        config_ok = read(int.from_bytes(head[:4], "little")) == config
        head = read(HEADER_LEN)
        sealed = read(int.from_bytes(head[:4], "little"))
        opened = ChaCha20Poly1305(key).decrypt(bytes(12), sealed, head)
        return {"ok": bool(config_ok and opened == frame)}
    finally:
        stream.close()
        peer.close()


def _ui_check() -> Dict[str, Any]:
    """Build the real window (Qt platform plugin, theme, fonts) without putting it on screen."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    from airbridge.app import theme
    from airbridge.app.window import MainWindow

    app = QApplication.instance() or QApplication([])
    theme.configure(app)
    MainWindow.scan = lambda self: None            # no network traffic from a self-test
    window = MainWindow()
    window.setAttribute(Qt.WA_DontShowOnScreen, True)
    window.show()
    app.processEvents()
    image = window.grab().toImage()
    window._quitting = True
    window.close()
    app.processEvents()
    return {"ok": (not image.isNull()) and image.width() > 200,
            "window": f"{image.width()}x{image.height()}", "platform": app.platformName()}


def _discovery_check() -> Dict[str, Any]:
    """Count the receivers that answer (names and addresses are not written down)."""
    from airbridge.discovery import scan

    found = scan(4.0)
    return {"receivers": len(found), "can_mirror": sum(1 for r in found if r.supports_mirroring)}


def _mirror_check(seconds: float) -> Dict[str, Any]:
    from airbridge import settings
    from airbridge.sender.pairing import load_credentials
    from airbridge.sender.streamer import CONNECT_TIMEOUT, MirrorSender, Source, StreamSettings

    app = settings.load()
    host = app.last_host
    if not host or not load_credentials(host):
        return {"skipped": "no paired receiver"}
    stats, lines = [], []
    sender = MirrorSender(host, StreamSettings(width=1280, height=720, bitrate_kbps=8000),
                          Source(kind="screen", monitor_index=-1), on_stats=stats.append,
                          log=lines.append)
    started = time.monotonic()
    sender.start()
    deadline = started + CONNECT_TIMEOUT + 20
    while time.monotonic() < deadline and sender.state not in ("streaming", "error", "stopped"):
        time.sleep(0.1)
    connected_after = round(time.monotonic() - started, 1)
    if sender.state == "streaming":
        time.sleep(seconds)
    state, error = sender.state, sender.error
    sender.stop()
    out: Dict[str, Any] = {"state": state, "error": error, "seconds_to_connect": connected_after,
                           "session": next((line for line in lines if "negotiated" in line), None)}
    if stats:
        last = stats[-1]
        out.update(fps=round(last.fps, 1), mbit=round(last.bitrate_kbps / 1000, 2),
                   delay_ms=round(last.latency_ms, 2), frames=last.frames_total)
    return out


def run(seconds: float = 3.0, network: bool = True) -> int:
    """Run the checks; ``network=False`` skips the live session with the paired receiver."""
    result: Dict[str, Any] = {"version": __version__, "frozen": bool(getattr(sys, "frozen", False)),
                              "app_dir": str(APP_DIR)}
    for name, check in (("capture", lambda: _capture_check(seconds)), ("stream", _stream_check),
                        ("ui", _ui_check), ("discovery", _discovery_check),
                        ("mirror", lambda: _mirror_check(seconds))):
        if name in ("discovery", "mirror") and not network:
            continue
        try:
            result[name] = check()
        except Exception as exc:  # noqa: BLE001
            result[name] = {"error": f"{type(exc).__name__}: {exc}"}
    ensure_app_dir()
    (APP_DIR / "selftest.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    ok = (result["capture"].get("frames", 0) > 0 and result["stream"].get("ok") is True
          and result["ui"].get("ok") is True)
    return 0 if ok else 1
