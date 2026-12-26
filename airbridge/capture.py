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

from airbridge.encoders import NVENC, Encoder, find_screen
from airbridge.paths import APP_DIR, NATIVE_HELPER, PROJECT_ROOT

INTEL_PLUGINS = "gstreamer-intel"        # folder in the bundled runtime, see scripts/build_release.py
REC_VCODEC, REC_VIDEO, REC_AUDIO, REC_ACODEC, REC_LOG = 1, 2, 3, 4, 9
FLAG_KEY, FLAG_HEVC = 1, 2
NO_CRASH = (0xC000013A, 0xC0000142, 0xC0000135)     # Windows ends it (signing out), or a DLL did not start or is missing

# Parts of REC_LOG texts of a window capture.  "ERROR" ends the stream, "WARNING" and "INFO" do not.
WINDOW_CLOSED = "The window was closed"             # ERROR
WINDOW_MINIMISED = "The window is minimised"        # WARNING, the last picture stays
WINDOW_BACK = "The window is back"                  # INFO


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


def helper_environment(intel: bool = False) -> dict:
    """Environment for the helper: only our own GStreamer, with a private plugin cache.

    ``intel``: with Intel's plugin, which lies in a folder of its own.  Some Intel drivers damage the memory of
    every program that loads it (see encoders.INTEL_FAULT), so nothing else may even look at it.
    """
    env = dict(os.environ)
    root = runtime_root()
    if root is None:
        env["PATH"] = str(toolchain_bin()) + os.pathsep + env.get("PATH", "")
        return env
    env["PATH"] = str(root / "bin") + os.pathsep + env.get("PATH", "")
    for name in ("GST_PLUGIN_PATH", "GST_PLUGIN_PATH_1_0", "GST_PLUGIN_SYSTEM_PATH"):
        env.pop(name, None)
    plugins = [root / "lib" / "gstreamer-1.0"] + ([root / "lib" / INTEL_PLUGINS] if intel else [])
    env["GST_PLUGIN_SYSTEM_PATH_1_0"] = os.pathsep.join(map(str, plugins))
    if intel:                                # a crash must end the helper itself, not a process of its own unseen
        env["GST_REGISTRY_FORK"] = "no"
    scanner = root / "libexec" / "gstreamer-1.0" / "gst-plugin-scanner.exe"
    if scanner.exists():
        env["GST_PLUGIN_SCANNER_1_0"] = str(scanner)
    cache = APP_DIR / "cache"
    try:
        cache.mkdir(parents=True, exist_ok=True)
        env["GST_REGISTRY_1_0"] = str(cache / ("gst-registry-intel.bin" if intel else "gst-registry.bin"))
    except OSError:
        pass
    return env


# --------------------------------------------------------------------------- pipelines
ENCODER_PRESETS = {"speed": "p1", "balanced": "p3", "quality": "p5"}


def vbv_kbit(bitrate_kbps: int, fps: int) -> int:
    """VBV sized for ~1.5 frames, so every frame can leave within about one frame interval."""
    return max(64, int(bitrate_kbps * 1.5 / max(1, fps)))


GPU_MEMORY = "video/x-raw(memory:D3D11Memory)"
NEVER = 100_000                          # key frame distance: only when asked for


def _encoder_settings(encoder: Encoder, hevc: bool, bitrate_kbps: int, gop: int, fps: int,
                      quality: str) -> str:
    """Constant bitrate, no reordering, shortest delay; every encoder has its own words and units."""
    kbps, vbv = int(bitrate_kbps), vbv_kbit(bitrate_kbps, fps)
    distance = int(gop) if gop > 0 else NEVER
    if encoder.id == "nvenc":
        return (f"preset={ENCODER_PRESETS.get(quality, 'p1')} tune=ultra-low-latency zerolatency=true "
                f"rc-mode=cbr bitrate={kbps} vbv-buffer-size={vbv} gop-size={int(gop)} bframes=0 aud=false")
    if encoder.id == "amf":
        preset = {"balanced": "balanced", "quality": "quality"}.get(quality, "speed")
        return (f"usage=ultra-low-latency preset={preset} rate-control=cbr bitrate={kbps} "
                f"gop-size={distance} ref-frames=1 aud=false"
                + ("" if hevc else " b-frames=0 max-b-frames=0"))
    if encoder.id == "qsv":
        usage = {"balanced": 4, "quality": 2}.get(quality, 7)
        return (f"low-latency=true target-usage={usage} rate-control=cbr bitrate={kbps} "
                f"gop-size={min(distance, 65535)} b-frames=0 ref-frames=1")
    if encoder.id == "mf":               # its VBV is in bytes
        speed = {"balanced": 50, "quality": 100}.get(quality, 0)
        return (f"low-latency=true rc-mode=cbr bitrate={kbps} vbv-buffer-size={vbv * 125} "
                f"gop-size={distance} quality-vs-speed={speed}")
    return (f"usage-type=camera complexity=low rate-control=bitrate bitrate={kbps * 1000} "
            f"gop-size={distance} scene-change-detection=false slice-mode=auto multi-thread=0")


def _encoder_chain(hevc: bool, bitrate_kbps: int, gop: int, fps: int, quality: str = "speed",
                   encoder: Encoder = NVENC) -> str:
    """The encoder and what follows it (NVENC takes ~1.7 ms per 1080p frame)."""
    parse = "h265parse" if hevc else "h264parse"
    caps = ("video/x-h265,stream-format=hvc1,alignment=au" if hevc
            else "video/x-h264,stream-format=avc,alignment=au")
    settings = _encoder_settings(encoder, hevc, bitrate_kbps, gop, fps, quality)
    return f"{encoder.element(hevc)} name=enc {settings} ! {parse} ! {caps} ! appsink name=vsink"


def _fit(width: int, height: int, encoder: Encoder, same_gpu: bool = True) -> str:
    """Scales on the graphics card to exactly this size (black bars, never stretched).

    An encoder on another graphics card, or in software, gets the finished small picture through
    main memory (about 0.5 ms for 1080p).
    """
    raw = "I420" if encoder.id == "software" else "NV12"
    text = (f"d3d11convert add-borders=true ! {GPU_MEMORY},format={raw},width={int(width)},"
            f"height={int(height)},pixel-aspect-ratio=1/1 ! ")
    if encoder.id == "software" or not same_gpu:
        text += f"d3d11download ! video/x-raw,format={raw} ! "
    return text


def test_pipeline(width: int = 1280, height: int = 720, fps: int = 60, bitrate_kbps: int = 15000,
                  hevc: bool = False, gop: int = 60, pattern: str = "ball",
                  encoder: Optional[Encoder] = None) -> str:
    """Synthetic moving picture (for protocol tests; no screen capture involved)."""
    encoder = encoder or NVENC
    raw = "I420" if encoder.id == "software" else "NV12"
    return (
        f"videotestsrc name=src is-live=true pattern={pattern} ! "
        f"video/x-raw,framerate={int(fps)}/1,width={int(width)},height={int(height)},format={raw} ! "
        + _encoder_chain(hevc, bitrate_kbps, gop, fps, encoder=encoder)
    )


def speed_test_pipeline(width: int, height: int, frames: int, encoder: Encoder, hevc: bool = False) -> str:
    """A few moving pictures as fast as the encoder takes them, then the end."""
    raw = "I420" if encoder.id == "software" else "NV12"
    return (
        f"videotestsrc name=src num-buffers={int(frames)} horizontal-speed=8 ! "
        f"video/x-raw,framerate=60/1,width={int(width)},height={int(height)},format={raw} ! "
        + _encoder_chain(hevc, 20000, -1, 60, encoder=encoder)
    )


def screen_pipeline(monitor_index: int = 0, width: int = 1920, height: int = 1080, fps: int = 60,
                    bitrate_kbps: int = 20000, hevc: bool = False, gop: int = -1,
                    show_cursor: bool = True, monitor_handle: Optional[int] = None,
                    quality: str = "speed", encoder: Optional[Encoder] = None,
                    window_handle: Optional[int] = None) -> str:
    """A screen or one window -> scaled on the graphics card -> encoder.

    Frames stay on the GPU from the desktop to the encoder (about 2.6 ms end to
    end).  ``videorate drop-only`` pins the cadence to exactly ``fps`` without
    adding delay - the capture source overshoots on very fast monitors.

    ``encoder`` comes from encoders.choose(); None means NVIDIA.  The picture always has the
    given size: other shapes get black bars.  A closed window ends the stream (WINDOW_CLOSED),
    a minimised one keeps its last picture.
    """
    encoder = encoder or NVENC
    cursor = "true" if show_cursor else "false"
    chain = _encoder_chain(hevc, bitrate_kbps, gop, fps, quality, encoder)
    if window_handle:                    # this source paces itself and works on the encoder's own card
        return (f"airbridgewindowsrc name=src handle={int(window_handle)} fps={int(fps)} "
                f"show-cursor={cursor} ! " + _fit(width, height, encoder) + chain)
    gpu, output = find_screen(monitor_handle, monitor_index)
    if output is not None and output.turned:       # portrait: this way in, pictures always arrive upright
        return (f"airbridgewindowsrc name=src monitor={output.monitor} fps={int(fps)} show-cursor={cursor} ! "
                + _fit(width, height, encoder) + chain)
    if monitor_handle:
        which = f"monitor-handle={int(monitor_handle)}"
    else:
        which = f"monitor-index={int(monitor_index)}"
    same_gpu = gpu is None or encoder.gpu == (0, 0) or encoder.gpu == gpu.model
    return (
        f"d3d11screencapturesrc name=src {which} show-cursor={cursor} ! "
        f"{GPU_MEMORY},framerate={int(fps)}/1 ! videorate drop-only=true ! "
        f"{GPU_MEMORY},framerate={int(fps)}/1 ! "
        + _fit(width, height, encoder, same_gpu) + chain
    )


def audio_pipeline(rate: int = 48000) -> str:
    """What the PC plays (default output), as 10 ms pieces of stereo 16-bit sound."""
    return (
        "wasapi2src name=audio loopback=true low-latency=true continue-on-error=true ! "
        "audioconvert dithering=none ! audioresample ! "
        f"audio/x-raw,format=S16LE,rate={int(rate)},channels=2,layout=interleaved ! "
        "audiobuffersplit output-buffer-duration=1/100 ! appsink name=asink"
    )


# --------------------------------------------------------------------------- process
def is_crash(code: Optional[int]) -> bool:
    """Whether a process with this exit code was ended by a fault (0xC0000374 = damaged heap)."""
    return code is not None and (code < 0 or code >= 0x80000000) and code & 0xFFFFFFFF not in NO_CRASH


class CaptureProcess:
    """Runs the helper and yields its records."""

    def __init__(self, pipeline: str, helper: Optional[Path] = None) -> None:
        self.pipeline = pipeline
        self.helper = Path(helper) if helper else helper_path()
        self.proc: Optional[subprocess.Popen] = None
        self.kind = ""                               # encoders.Encoder.id, for whoever counts crashes
        self.exit_code: Optional[int] = None         # once it is known
        self._told = False                           # we ended it, or it said why it ends
        self._killed = False                         # its exit code says nothing then

    def start(self) -> None:
        if not self.helper.exists():
            raise FileNotFoundError(f"capture helper not found: {self.helper}")
        env = helper_environment(" qsvh26" in self.pipeline)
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
        if rtype == REC_LOG and payload.startswith((b"ERROR", b"end of stream")):
            self._told = True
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

    @property
    def crashed(self) -> bool:
        """It was ended by a fault of its own; known once it has ended or stop() was called."""
        return is_crash(self.exit_code)

    def died(self, wait: float = 2.0) -> bool:
        """After read_record() gave None: it ended without a word, and nobody had told it to."""
        proc = self.proc
        if proc is None or self._told:
            return False
        try:
            self.exit_code = proc.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            return False
        return not self._told

    def kill(self) -> None:
        """End the helper at once, from any thread; read_record then returns None."""
        proc = self.proc
        if proc is not None:
            self._killed = self._told = True
            proc.kill()

    def stop(self) -> None:
        """Ask the helper to quit (it exits within ~0.1 s, reader or not); kill it if it won't."""
        proc = self.proc
        if proc is None:
            return
        self._told = True
        self._command(b"Q\n")
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            code = proc.wait(timeout=1.5)
            if not self._killed:
                self.exit_code = code
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:              # it is ending already, but stuck in a driver: nothing helps there
                pass
        self.proc = None
