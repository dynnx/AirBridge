"""Run the capture helper alone (no network) and report what it produces.

    python scripts/capture_test.py                                  main display, best encoder
    python scripts/capture_test.py --encoder amf --hevc --fps 120
    python scripts/capture_test.py --all                 every encoder: speed, delay, bitrate, key frames
    python scripts/capture_test.py --window              a small window of its own: resize, minimise, close
    python scripts/capture_test.py --upright --monitor 1            is this (turned) screen captured upright?
    python scripts/capture_test.py --audio                          what the PC plays

No picture or sound is stored.
"""
import argparse
import os
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("AIRBRIDGE_DEBUG_AGE", "1")

from airbridge import encoders  # noqa: E402
from airbridge.capture import (  # noqa: E402
    REC_AUDIO, REC_LOG, REC_VCODEC, REC_VIDEO, CaptureProcess, audio_pipeline, parse_video_config,
    screen_pipeline, test_pipeline, vbv_kbit)
from airbridge.sender.timing import qpc_ns  # noqa: E402

BUSY = "smpte horizontal-speed=8"          # a test picture that really uses the bitrate


# --------------------------------------------------------------------------- reading the stream's header
class Bits:
    def __init__(self, data: bytes) -> None:
        clean = bytearray()
        for i, byte in enumerate(data):    # without the emulation prevention bytes
            if not (byte == 3 and i >= 2 and data[i - 1] == 0 and data[i - 2] == 0):
                clean.append(byte)
        self.value, self.left = int.from_bytes(clean, "big"), len(clean) * 8

    def u(self, count: int) -> int:
        self.left -= count
        if self.left < 0:
            raise ValueError("header too short")
        return (self.value >> self.left) & ((1 << count) - 1)

    def ue(self) -> int:
        zeros = 0
        while not self.u(1):
            zeros += 1
        return (1 << zeros) - 1 + (self.u(zeros) if zeros else 0)


def h264_order(avcc: bytes) -> str:
    """Profile, and whether a decoder may show pictures at once (no reordering)."""
    size = struct.unpack_from(">H", avcc, 6)[0]
    bits = Bits(avcc[9:8 + size])
    profile, constraints, _level = bits.u(8), bits.u(8), bits.u(8)
    bits.ue()
    if profile in (100, 110, 122, 244):
        if bits.ue() == 3:
            bits.u(1)
        bits.ue(), bits.ue(), bits.u(1)
        if bits.u(1):
            return f"profile {profile}, scaling lists"
    bits.ue()
    order = bits.ue()
    if order == 0:
        bits.ue()
    refs = bits.ue()
    bits.u(1), bits.ue(), bits.ue()
    if not bits.u(1):
        bits.u(1)
    bits.u(1)
    if bits.u(1):
        for _ in range(4):
            bits.ue()
    reorder = "not said"
    if bits.u(1):                                     # VUI
        if bits.u(1) and bits.u(8) == 255:
            bits.u(32)
        if bits.u(1):
            bits.u(1)
        if bits.u(1):
            bits.u(4)
            if bits.u(1):
                bits.u(24)
        if bits.u(1):
            bits.ue(), bits.ue()
        if bits.u(1):
            bits.u(32), bits.u(32), bits.u(1)
        hrd = 0
        for _ in range(2):
            if bits.u(1):
                hrd = 1
                count = bits.ue() + 1
                bits.u(8)
                for _ in range(count):
                    bits.ue(), bits.ue(), bits.u(1)
                bits.u(20)
        if hrd:
            bits.u(1)
        bits.u(1)
        if bits.u(1):
            bits.u(1), bits.ue(), bits.ue(), bits.ue(), bits.ue()
            reorder = str(bits.ue())
    return f"profile {profile}/{constraints:02x}, order type {order}, refs {refs}, reorder {reorder}"


# --------------------------------------------------------------------------- measuring
class Run:
    """Reads a capture in the background and counts."""

    def __init__(self, pipeline: str) -> None:
        self.capture = CaptureProcess(pipeline)
        self.records, self.logs, self.config, self.last = [], [], None, b""
        self.started = time.perf_counter()
        self.capture.start()
        self.thread = threading.Thread(target=self._read, daemon=True)
        self.thread.start()

    def _read(self) -> None:
        while True:
            rec = self.capture.read_record()
            if rec is None:
                return
            if rec.type == REC_VCODEC:
                self.config = parse_video_config(rec)
            elif rec.type in (REC_VIDEO, REC_AUDIO):
                self.records.append((time.perf_counter(), len(rec.payload), rec.keyframe,
                                     (qpc_ns() - rec.ts_ns) / 1e6))
                self.last = rec.payload
            elif rec.type == REC_LOG:
                self.logs.append((time.perf_counter() - self.started, rec.payload.decode("utf-8", "replace")))

    def wait_first(self, seconds: float = 10.0) -> None:
        end = time.perf_counter() + seconds
        while not self.records and self.thread.is_alive() and time.perf_counter() < end:
            time.sleep(0.01)

    def summary(self, since: float = 0.0) -> dict:
        part = [r for r in self.records if r[0] >= since]
        if len(part) < 2:
            return {"count": len(part), "fps": 0.0, "mbps": 0.0, "delay": 0.0,
                    "worst": 0.0, "gap": 0.0, "keys": 0}
        span = max(part[-1][0] - part[0][0], 1e-3)
        ages = sorted(r[3] for r in part)
        return {"count": len(part), "fps": (len(part) - 1) / span,
                "mbps": sum(r[1] for r in part[1:]) * 8 / 1e6 / span,
                "delay": sum(ages) / len(ages), "worst": ages[int(len(ages) * 0.99)],
                "gap": max(b[0] - a[0] for a, b in zip(part, part[1:])) * 1000,
                "keys": sum(r[2] for r in part)}

    def stop(self) -> None:
        self.capture.stop()
        self.thread.join(2.0)


def show(label: str, s: dict) -> None:
    print(f"{label:<30} {s['fps']:6.1f} fps  {s['mbps']:6.1f} Mbit/s  delay {s['delay']:5.1f} ms "
          f"(99%: {s['worst']:5.1f})  longest gap {s['gap']:5.0f} ms  key frames {s['keys']}")


def print_logs(run: Run, everything: bool = False) -> None:
    for when, text in run.logs:
        if everything or text.startswith(("ERROR", "WARNING", "INFO")):
            print(f"   {when:5.1f} s  {text}")


def check_encoder(encoder: encoders.Encoder, hevc: bool, width: int, height: int, fps: int, secs: float,
                  from_screen: bool, monitor: int) -> bool:
    name = f"{encoder.name} {'HEVC' if hevc else 'H.264'} {width}x{height}@{fps}"
    if from_screen:
        pipeline = screen_pipeline(monitor, width, height, fps, 20000, hevc, encoder=encoder)
    else:
        pipeline = test_pipeline(width, height, fps, 20000, hevc, gop=-1, pattern=BUSY, encoder=encoder)
    run = Run(pipeline)
    run.wait_first()
    begin = time.perf_counter()
    time.sleep(secs)
    first = run.summary(begin + 0.5)
    show(name + (" screen" if from_screen else ""), first)
    asked = time.perf_counter()
    run.capture.request_keyframe()
    time.sleep(0.6)
    forced = [(r[0] - asked) * 1000 for r in run.records if r[2] and r[0] > asked]
    changed = time.perf_counter()
    run.capture.set_bitrate(6000, vbv_kbit(6000, fps))
    time.sleep(secs)
    second, gap = run.summary(changed + 1.0), run.summary(changed)["gap"]
    run.stop()
    order = "" if hevc or not run.config else h264_order(run.config.codec_data)
    print(f"   key frame after {forced[0]:.0f} ms" if forced else "   NO KEY FRAME ON REQUEST",
          f"| 20 -> 6 Mbit/s: {second['mbps']:.1f}, longest gap {gap:.0f} ms | {order}")
    print_logs(run)
    return first["fps"] > fps * 0.95 and bool(forced)


# --------------------------------------------------------------------------- a window of our own
def test_window(size: str, position: str, seconds: float) -> None:
    """Red, green, blue and yellow corners; resizes, minimises and returns when told on stdin."""
    import ctypes
    import tkinter
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
    root = tkinter.Tk()
    root.title("AirBridge capture test")
    root.overrideredirect(True)
    root.geometry(f"{size}+{position.replace(',', '+')}")
    canvas = tkinter.Canvas(root, highlightthickness=0, bg="#404040")
    canvas.pack(fill="both", expand=True)

    def draw() -> None:
        width, height = canvas.winfo_width(), canvas.winfo_height()
        canvas.delete("all")
        for colour, x, y in (("#ff0000", 0, 0), ("#00ff00", 3, 0), ("#0000ff", 0, 3), ("#ffff00", 3, 3)):
            canvas.create_rectangle(x * width / 4, y * height / 4, (x + 1) * width / 4, (y + 1) * height / 4,
                                    fill=colour, outline=colour)
        left = width * (0.3 + 0.3 * (time.time() % 1))
        canvas.create_rectangle(left, height * 0.4, left + width * 0.1, height * 0.6, fill="white")
        root.after(4, draw)

    def commands() -> None:
        for line in sys.stdin:
            word = line.strip()
            if word == "min":
                user32.ShowWindow(handle, 6)
            elif word == "back":
                user32.ShowWindow(handle, 9)
            elif word == "close":
                root.after(0, root.destroy)
                return
            elif word:
                root.after(0, root.geometry, word)

    root.update()
    draw()
    user32 = ctypes.windll.user32
    user32.GetAncestor.restype = ctypes.c_void_p
    handle = ctypes.c_void_p(user32.GetAncestor(ctypes.c_void_p(root.winfo_id()), 2))
    print(handle.value, flush=True)
    threading.Thread(target=commands, daemon=True).start()
    root.after(int(seconds * 1000), root.destroy)
    root.mainloop()


def open_test_window(size: str, position: str, seconds: float):
    process = subprocess.Popen([sys.executable, __file__, "--own-window", size, position, str(seconds)],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    handle = int(process.stdout.readline())
    time.sleep(0.4)

    def tell(word: str) -> None:
        process.stdin.write(word + "\n")
        process.stdin.flush()
    return process, handle, tell


def raw(pipeline: str) -> str:
    """The same capture with plain NV12 pictures instead of an encoder, to look at single points."""
    before = pipeline[:pipeline.index(" name=enc ")].rsplit(" ! ", 1)[0]
    download = "" if "d3d11download" in before else "d3d11download ! "
    return f"{before} ! {download}video/x-raw,format=NV12 ! appsink name=vsink"


def colour_at(picture: bytes, width: int, height: int, x: float, y: float) -> str:
    column, row = int(x * width), int(y * height)
    light = picture[row * width + column]
    base = width * height + row // 2 * width + column // 2 * 2
    blue, red = picture[base] - 128, picture[base + 1] - 128
    if abs(blue) < 12 and abs(red) < 12:
        return "black" if light < 30 else "grey"
    if red > 40 and blue < 20:
        return "red"
    if blue > 40:
        return "blue"
    return "yellow" if red > -10 else "green"


def corners(picture: bytes, width: int, height: int, box=(0.0, 0.0, 1.0, 1.0)) -> list:
    left, top, right, bottom = box
    return [colour_at(picture, width, height, left + (right - left) * x, top + (bottom - top) * y)
            for x, y in ((0.12, 0.12), (0.88, 0.12), (0.12, 0.88), (0.88, 0.88))]


RIGHT = ["red", "green", "blue", "yellow"]


def check_window(encoder: encoders.Encoder, fps: int) -> bool:
    width, height = 1280, 720
    good = True

    def expect(label: str, condition: bool, detail: object = "") -> None:
        nonlocal good
        good = good and condition
        print(f"   {'ok  ' if condition else 'FAIL'} {label} {detail}")

    process, handle, tell = open_test_window("640x360", "80,80", 60)
    try:
        run = Run(raw(screen_pipeline(0, width, height, fps, encoder=encoder, window_handle=handle)))
        run.wait_first()
        time.sleep(1.0)
        found = corners(run.last, width, height)
        expect("same shape fills the picture", found == RIGHT, found)
        tell("400x400")
        time.sleep(0.8)
        side = (1 - 720 / 1280) / 2
        found = corners(run.last, width, height, (side, 0, 1 - side, 1))
        edge = colour_at(run.last, width, height, 0.05, 0.5)
        expect("square window: right shape, black bars", found == RIGHT and edge == "black", (found, edge))
        begin = time.perf_counter()
        for step in range(60):
            tell(f"{400 + step * 8}x{400 + step * 3}")
            time.sleep(0.016)
        s = run.summary(begin)
        show("while being resized", s)
        expect("no stop while being resized", s["gap"] < 150)
        expect("size of the pictures never changes", len(run.last) == width * height * 3 // 2)
        run.stop()
        print_logs(run)

        run = Run(screen_pipeline(0, width, height, fps, encoder=encoder, window_handle=handle))
        run.wait_first()
        time.sleep(2.5)
        show(f"window, {encoder.name}", run.summary(run.started + 1.0))
        tell("min")
        time.sleep(1.0)
        before = len(run.records)
        time.sleep(0.5)
        expect("minimised: pictures go on", len(run.records) - before > fps / 4)
        tell("back")
        time.sleep(1.0)
        tell("close")
        run.thread.join(3.0)
        expect("closed: the helper ends", not run.thread.is_alive())
        text = " / ".join(text for _when, text in run.logs)
        expect("log says so",
               all(part in text for part in ("is minimised", "is back", "ERROR", "was closed")))
        run.stop()
        print_logs(run)
    finally:
        process.kill()
    return good


def check_upright(monitor: int) -> bool:
    """Covers the screen for a second with a coloured window and looks at the corners of the capture."""
    gpu, output = encoders.find_screen(None, monitor)
    if output is None:
        print("there is no such screen")
        return False
    import ctypes
    from ctypes import wintypes
    ctypes.windll.shcore.SetProcessDpiAwareness(2)

    class Info(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("rect", wintypes.RECT), ("work", wintypes.RECT),
                    ("flags", wintypes.DWORD)]
    info = Info(ctypes.sizeof(Info))
    ctypes.windll.user32.GetMonitorInfoW(ctypes.c_void_p(output.monitor), ctypes.byref(info))
    r = info.rect
    width, height = r.right - r.left, r.bottom - r.top
    print(f"{output.device} on {gpu.name}: {width}x{height}, turned by Windows: {output.turned}")
    out_w, out_h = width // 16 * 8, height // 16 * 8
    process, _handle, _tell = open_test_window(f"{width}x{height}", f"{r.left},{r.top}", 20)
    good = True
    try:
        after = (f" ! d3d11convert add-borders=true ! video/x-raw(memory:D3D11Memory),format=NV12,"
                 f"width={out_w},height={out_h},pixel-aspect-ratio=1/1 ! x name=enc ")
        capture = f"airbridgewindowsrc name=src monitor={output.monitor} fps=60"
        duplication = f"d3d11screencapturesrc name=src monitor-handle={output.monitor}"
        for label, pipeline in (
                ("as AirBridge does it", screen_pipeline(0, out_w, out_h, 60, monitor_handle=output.monitor)),
                ("Windows.Graphics.Capture", capture + after),
                ("desktop duplication", duplication + after)):
            run = Run(raw(pipeline))
            run.wait_first()
            time.sleep(1.0)
            found = corners(run.last, out_w, out_h) if run.last else []
            run.stop()
            print(f"   {label:<26} {'upright' if found == RIGHT else 'WRONG'} {found}")
            print_logs(run)
            if label == "as AirBridge does it":
                good = found == RIGHT
    finally:
        process.kill()
    return good


def check_audio(secs: float) -> bool:
    run = Run(audio_pipeline())
    run.wait_first(5.0)
    begin = time.perf_counter()
    time.sleep(secs)
    s = run.summary(begin)
    run.stop()
    sizes = {r[1] for r in run.records}
    first = (run.records[0][0] - run.started) * 1000 if run.records else 0
    print(f"first buffer after {first:.0f} ms" if run.records else "NO SOUND BUFFERS")
    print(f"{s['fps']:.1f} buffers/s of {sizes} bytes, delay {s['delay']:.1f} ms (99%: {s['worst']:.1f}), "
          f"longest gap {s['gap']:.0f} ms")
    print_logs(run, True)
    return sizes == {1920} and 97 < s["fps"] < 103


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source", default="screen", choices=["screen", "test"])
    ap.add_argument("--monitor", type=int, default=0, help="number of the screen, 0 = the first")
    ap.add_argument("--secs", type=float, default=4.0)
    ap.add_argument("--res", default="1920x1080")
    ap.add_argument("--fps", type=int, default=60)
    ap.add_argument("--hevc", action="store_true")
    ap.add_argument("--encoder", default="", choices=["", *encoders.NAMES])
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--window", action="store_true")
    ap.add_argument("--upright", action="store_true")
    ap.add_argument("--audio", action="store_true")
    ap.add_argument("--pipeline", default=None, help="raw pipeline override")
    ap.add_argument("--own-window", nargs=3, help=argparse.SUPPRESS)
    args = ap.parse_args()
    width, height = (int(x) for x in args.res.lower().split("x"))
    if args.own_window:
        test_window(args.own_window[0], args.own_window[1], float(args.own_window[2]))
        return 0
    if args.audio:
        return 0 if check_audio(args.secs) else 1
    if args.upright:
        return 0 if check_upright(args.monitor) else 1
    if args.pipeline:
        run = Run(args.pipeline)
        run.wait_first()
        time.sleep(args.secs)
        run.stop()
        show("pipeline", run.summary())
        print_logs(run, True)
        return 0 if run.records else 1
    if args.all:
        encoders.choose(encoder_id="mf")
        good = True
        for encoder in encoders.available():
            for hevc in ([False, True] if encoder.hevc else [False]):
                good &= check_encoder(encoder, hevc, width, height, args.fps, args.secs,
                                      args.source == "screen", args.monitor)
        return 0 if good else 1
    encoder = encoders.choose(args.hevc, args.encoder)
    if args.window:
        return 0 if check_window(encoder, args.fps) else 1
    return 0 if check_encoder(encoder, args.hevc, width, height, args.fps, args.secs, args.source == "screen",
                              args.monitor) else 1


if __name__ == "__main__":
    raise SystemExit(main())
