"""``AirBridge --selftest``: check that this installation can capture, encode and send.

    encoders  try every video encoder this PC could have
    capture   grab the screen and encode it with the best one for a few seconds
    pool      two devices showing the same picture share one helper
    stream    seal video packets and open them again over loopback
    ui        build the window without showing it
    discovery count the AirPlay receivers that answer   (skipped by --selftest-offline)
    mirror    a short real session with a paired TV      (skipped by --selftest-offline)

A capture helper that crashes while it is used fails the test.  One that crashed only while the encoders were
looked for gives a line under "warnings": AirBridge avoids that encoder from then on.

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


def _encoder_check() -> Dict[str, Any]:
    from airbridge import encoders

    found = encoders.available(refresh=True)
    return {"ok": bool(found), "found": [{"id": item.id, "hevc": item.hevc, "max_fps": item.max_fps}
                                         for item in found],
            "problems": encoders.problems(), "avoided": encoders.avoided(), "crashes": encoders.crashes()}


def _capture_check(seconds: float) -> Dict[str, Any]:
    from airbridge import encoders
    from airbridge.capture import REC_LOG, REC_VCODEC, REC_VIDEO, CaptureProcess, helper_path, \
        parse_video_config, screen_pipeline

    out: Dict[str, Any] = {"helper": str(helper_path()), "frames": 0, "config": None, "log": []}
    capture = CaptureProcess(screen_pipeline(-1, 1280, 720, 60, 8000, encoder=encoders.choose()))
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
    out["died"] = capture.died(0.0) if not capture.running else False
    capture.stop()
    thread.join(2.0)
    if capture.crashed:
        out["crashed"] = f"{capture.exit_code & 0xFFFFFFFF:#010x}"
    out["ok"] = out["frames"] > 0 and not out["died"] and not capture.crashed
    return out


def _pool_check(seconds: float) -> Dict[str, Any]:
    """Two subscribers of one test picture: each must first get the configuration, then a key frame."""
    from airbridge.capture import REC_VCODEC, REC_VIDEO
    from airbridge.pool import CapturePool, StreamSpec

    spec = StreamSpec(kind="test", monitor_handle=0, window_handle=0, width=1280, height=720, fps=60,
                      hevc=False, quality="speed", show_cursor=False)
    pool = CapturePool()
    results = [{"frames": 0, "config": False, "starts_right": False} for _ in range(2)]

    def reader(subscription, result: Dict[str, Any]) -> None:
        while True:
            record = subscription.read_record()
            if record is None:
                return
            if record.type == REC_VCODEC:
                result["config"] = True
            elif record.type == REC_VIDEO:
                if not result["frames"]:
                    result["starts_right"] = result["config"] and record.keyframe
                result["frames"] += 1

    subscriptions, threads = [], []
    try:
        for result in results:
            subscription = pool.open(spec, 8000)
            subscriptions.append(subscription)
            subscription.start()
            threads.append(threading.Thread(target=reader, args=(subscription, result), daemon=True))
            threads[-1].start()
            time.sleep(seconds / 2)                    # the second one joins a running picture
    finally:
        for subscription in subscriptions:
            subscription.stop()
        for thread in threads:
            thread.join(2.0)
    deaths = getattr(pool, "deaths", 0)
    return {"ok": not deaths and all(result["frames"] > 0 and result["starts_right"] for result in results),
            "deaths": deaths, "subscribers": results}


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
    from airbridge.sessions import DeviceManager
    from airbridge.settings import AppSettings

    app = QApplication.instance() or QApplication([])
    theme.configure(app)
    settings = AppSettings()                       # not the person's own; services stay off: no network
    window = MainWindow(DeviceManager(settings, lambda: None), settings)
    window.setAttribute(Qt.WA_DontShowOnScreen, True)
    window.show()
    app.processEvents()
    image = window.grab().toImage()
    window.hide()
    window.deleteLater()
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
    from airbridge.model import TV
    from airbridge.sender.pairing import load_credentials
    from airbridge.sender.streamer import CONNECT_TIMEOUT, MirrorSender, Source, StreamSettings

    app = settings.load()
    host = next((device.address for device in app.devices
                 if device.kind == TV and device.address and load_credentials(device.address)), "")
    if not host:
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
    for name, check in (("encoders", _encoder_check), ("capture", lambda: _capture_check(seconds)),
                        ("pool", lambda: _pool_check(seconds)), ("stream", _stream_check), ("ui", _ui_check),
                        ("discovery", _discovery_check), ("mirror", lambda: _mirror_check(seconds))):
        if name in ("discovery", "mirror") and not network:
            continue
        try:
            result[name] = check()
        except Exception as exc:  # noqa: BLE001
            result[name] = {"error": f"{type(exc).__name__}: {exc}"}
    result["warnings"] = [f"the capture helper crashed {count} times with {kind or 'no encoder'}"
                          for kind, count in (result["encoders"].get("crashes") or {}).items()]
    ensure_app_dir()
    (APP_DIR / "selftest.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    ok = all(result[name].get("ok") is True for name in ("encoders", "capture", "pool", "stream", "ui"))
    return 0 if ok else 1
