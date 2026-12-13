"""Python side of the native capture/encode helper (``airbridge-capture.exe``).

The helper runs a GStreamer pipeline (screen capture -> GPU encoder) and writes
framed records to its stdout; this module starts it, parses the records and
forwards the few control commands (key-frame request, bitrate change, quit).

Record layout (little endian): ``'A' 'B' type flags u32:len u64:qpc_ns`` + payload.
"""
from __future__ import annotations

import os
import struct
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from airbridge.paths import APP_DIR, NATIVE_HELPER, PROJECT_ROOT

REC_VCODEC, REC_VIDEO, REC_AUDIO, REC_ACODEC, REC_LOG = 1, 2, 3, 4, 9
FLAG_KEY, FLAG_HEVC = 1, 2


@dataclass
class Record:
    type: int
    flags: int
    ts_ns: int
    payload: bytes

    @property
    def keyframe(self) -> bool:
        return bool(self.flags & FLAG_KEY)

    @property
    def hevc(self) -> bool:
        return bool(self.flags & FLAG_HEVC)


@dataclass
class VideoConfig:
    width: int
    height: int
    fps_n: int
    fps_d: int
    codec_data: bytes      # avcC / hvcC record
    hevc: bool


def parse_video_config(rec: Record) -> VideoConfig:
    width, height, fps_n, fps_d = struct.unpack_from("<IIII", rec.payload, 0)
    return VideoConfig(width, height, fps_n, fps_d or 1, bytes(rec.payload[16:]), rec.hevc)


def toolchain_bin() -> Path:
    """GStreamer DLLs of the developer toolchain (used when running from source)."""
    return PROJECT_ROOT / "_toolchain" / "msys64" / "ucrt64" / "bin"


def runtime_root() -> Optional[Path]:
    """Folder of a bundled GStreamer runtime (``bin`` + ``lib/gstreamer-1.0``), if any.

    Release builds ship one next to the app; ``AIRBRIDGE_RUNTIME`` points at another.
    """
    override = os.environ.get("AIRBRIDGE_RUNTIME")
    if override:
        return Path(override)
    bundled = PROJECT_ROOT / "runtime"
    return bundled if (bundled / "bin").is_dir() else None


def helper_path() -> Path:
    root = runtime_root()
    if root is not None:
        return root / "bin" / "airbridge-capture.exe"
    return NATIVE_HELPER


def helper_environment() -> dict:
    """Environment for the helper: only our own GStreamer, with a private plugin cache."""
    env = dict(os.environ)
    root = runtime_root()
    if root is None:
        env["PATH"] = str(toolchain_bin()) + os.pathsep + env.get("PATH", "")
        return env
    env["PATH"] = str(root / "bin") + os.pathsep + env.get("PATH", "")
    for name in ("GST_PLUGIN_PATH", "GST_PLUGIN_PATH_1_0", "GST_PLUGIN_SYSTEM_PATH"):
        env.pop(name, None)
    env["GST_PLUGIN_SYSTEM_PATH_1_0"] = str(root / "lib" / "gstreamer-1.0")
    scanner = root / "libexec" / "gstreamer-1.0" / "gst-plugin-scanner.exe"
    if scanner.exists():
        env["GST_PLUGIN_SCANNER_1_0"] = str(scanner)
    cache = APP_DIR / "cache"
    try:
        cache.mkdir(parents=True, exist_ok=True)
        env["GST_REGISTRY_1_0"] = str(cache / "gst-registry.bin")
    except OSError:
        pass
    return env


# --------------------------------------------------------------------------- pipelines
ENCODER_PRESETS = {"speed": "p1", "balanced": "p3", "quality": "p5"}


def vbv_kbit(bitrate_kbps: int, fps: int) -> int:
    """VBV sized for ~1.5 frames, so every frame can leave within about one frame interval."""
    return max(64, int(bitrate_kbps * 1.5 / max(1, fps)))


def _encoder_chain(hevc: bool, bitrate_kbps: int, gop: int, fps: int, quality: str = "speed") -> str:
    """NVENC tuned for the shortest possible delay (measured ~1.7 ms per 1080p frame)."""
    enc = "nvd3d11h265enc" if hevc else "nvd3d11h264enc"
    parse = "h265parse" if hevc else "h264parse"
    caps = ("video/x-h265,stream-format=hvc1,alignment=au" if hevc
            else "video/x-h264,stream-format=avc,alignment=au")
    preset = ENCODER_PRESETS.get(quality, "p1")
    return (
        f"{enc} name=enc preset={preset} tune=ultra-low-latency zerolatency=true rc-mode=cbr "
        f"bitrate={int(bitrate_kbps)} vbv-buffer-size={vbv_kbit(bitrate_kbps, fps)} "
        f"gop-size={int(gop)} bframes=0 aud=false ! {parse} ! {caps} ! appsink name=vsink"
    )


def test_pipeline(width: int = 1280, height: int = 720, fps: int = 60, bitrate_kbps: int = 15000,
                  hevc: bool = False, gop: int = 60, pattern: str = "ball") -> str:
    """Synthetic moving picture (for protocol tests; no screen capture involved)."""
    return (
        f"videotestsrc name=src is-live=true pattern={pattern} ! "
        f"video/x-raw,framerate={int(fps)}/1,width={int(width)},height={int(height)},format=NV12 ! "
        f"d3d11upload ! " + _encoder_chain(hevc, bitrate_kbps, gop, fps)
    )


def screen_pipeline(monitor_index: int = 0, width: int = 1920, height: int = 1080, fps: int = 60,
                    bitrate_kbps: int = 20000, hevc: bool = False, gop: int = -1,
                    show_cursor: bool = True, monitor_handle: Optional[int] = None,
                    quality: str = "speed") -> str:
    """Zero-copy desktop capture: DXGI duplication -> GPU scale/convert -> NVENC.

    Frames stay on the GPU from the desktop to the encoder (about 2.6 ms end to
    end).  ``videorate drop-only`` pins the cadence to exactly ``fps`` without
    adding delay - the capture source overshoots on very fast monitors.
    """
    if monitor_handle:
        which = f"monitor-handle={int(monitor_handle)}"
    else:
        which = f"monitor-index={int(monitor_index)}"
    cursor = "true" if show_cursor else "false"
    gpu = "video/x-raw(memory:D3D11Memory)"
    return (
        f"d3d11screencapturesrc name=src {which} show-cursor={cursor} ! {gpu},framerate={int(fps)}/1 ! "
        f"videorate drop-only=true ! {gpu},framerate={int(fps)}/1 ! "
        f"d3d11convert ! {gpu},format=NV12,width={int(width)},height={int(height)} ! "
        + _encoder_chain(hevc, bitrate_kbps, gop, fps, quality)
    )


# --------------------------------------------------------------------------- process
class CaptureProcess:
    """Runs the helper and yields its records."""

    def __init__(self, pipeline: str, helper: Optional[Path] = None) -> None:
        self.pipeline = pipeline
        self.helper = Path(helper) if helper else helper_path()
        self.proc: Optional[subprocess.Popen] = None

    def start(self) -> None:
        if not self.helper.exists():
            raise FileNotFoundError(f"capture helper not found: {self.helper}")
        env = helper_environment()
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.proc = subprocess.Popen(
            [str(self.helper), self.pipeline], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, bufsize=0, env=env, creationflags=flags,
        )

    def _read_exact(self, n: int) -> Optional[bytes]:
        assert self.proc is not None and self.proc.stdout is not None
        chunks = []
        got = 0
        while got < n:
            chunk = self.proc.stdout.read(min(n - got, 1 << 20))   # never allocate a bogus length
            if not chunk:
                return None
            chunks.append(chunk)
            got += len(chunk)
        return chunks[0] if len(chunks) == 1 else b"".join(chunks)

    def read_record(self) -> Optional[Record]:
        """Blocking read of the next record; None when the helper has exited."""
        header = self._read_exact(16)
        if header is None or header[0:2] != b"AB":
            return None
        rtype, flags = header[2], header[3]
        length, ts_ns = struct.unpack_from("<IQ", header, 4)
        payload = self._read_exact(length) if length else b""
        if payload is None:
            return None
        return Record(rtype, flags, ts_ns, payload)

    def _command(self, line: bytes) -> None:
        proc = self.proc
        if proc is None or proc.stdin is None:
            return
        try:
            proc.stdin.write(line)
            proc.stdin.flush()
        except OSError:
            pass

    def request_keyframe(self) -> None:
        self._command(b"K\n")

    def set_bitrate(self, kbps: int, vbv: Optional[int] = None) -> None:
        """Change the encoder bitrate on the fly (optionally with a new VBV size in kbit)."""
        if vbv:
            self._command(f"B {int(kbps)} {int(vbv)}\n".encode("ascii"))
        else:
            self._command(f"B {int(kbps)}\n".encode("ascii"))

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def stop(self) -> None:
        """Ask the helper to quit (it exits within ~0.1 s, reader or not); kill it if it won't."""
        proc = self.proc
        if proc is None:
            return
        self._command(b"Q\n")
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            proc.kill()
        self.proc = None
