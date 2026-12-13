"""Run the capture helper alone (no network) and report what it produces.

    python scripts/capture_test.py --source screen --secs 4
    python scripts/capture_test.py --source screen --monitor 1 --res 1920x1080 --hevc
"""
import argparse
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from airbridge.capture import (  # noqa: E402
    REC_LOG,
    REC_VCODEC,
    REC_VIDEO,
    CaptureProcess,
    parse_video_config,
    screen_pipeline,
    test_pipeline,
)
from airbridge.sender.timing import qpc_ns  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", default="screen", choices=["screen", "test"])
    ap.add_argument("--monitor", type=int, default=0)
    ap.add_argument("--secs", type=float, default=4.0)
    ap.add_argument("--res", default="1920x1080")
    ap.add_argument("--fps", type=int, default=60)
    ap.add_argument("--bitrate", type=int, default=20000)
    ap.add_argument("--hevc", action="store_true")
    ap.add_argument("--pipeline", default=None, help="raw pipeline override")
    ap.add_argument("--rebitrate", type=int, default=0,
                    help="switch the encoder to this bitrate (kbit/s) halfway through")
    args = ap.parse_args()
    width, height = (int(x) for x in args.res.lower().split("x"))
    if args.pipeline:
        pipeline = args.pipeline
    elif args.source == "test":
        pipeline = test_pipeline(width, height, args.fps, args.bitrate, args.hevc)
    else:
        pipeline = screen_pipeline(args.monitor, width, height, args.fps, args.bitrate, args.hevc)
    print("pipeline:", pipeline)

    cap = CaptureProcess(pipeline)
    cap.start()
    stats = {"frames": 0, "keys": 0, "bytes": 0, "age_ns": 0, "config": None, "logs": [],
             "first": None, "last": None}

    def reader():
        while True:
            rec = cap.read_record()
            if rec is None:
                return
            if rec.type == REC_VCODEC:
                stats["config"] = parse_video_config(rec)
            elif rec.type == REC_VIDEO:
                now = time.monotonic()
                stats["first"] = stats["first"] or now
                stats["last"] = now
                stats["frames"] += 1
                stats["keys"] += 1 if rec.keyframe else 0
                stats["bytes"] += len(rec.payload)
                stats["age_ns"] += qpc_ns() - rec.ts_ns
            elif rec.type == REC_LOG:
                stats["logs"].append(rec.payload.decode("utf-8", "replace"))

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    if args.rebitrate:
        time.sleep(args.secs / 2)
        half_bytes, half_frames = stats["bytes"], stats["frames"]
        cap.set_bitrate(args.rebitrate, max(64, int(args.rebitrate * 1.5 / args.fps)))
        time.sleep(args.secs / 2)
        b2, f2 = stats["bytes"] - half_bytes, stats["frames"] - half_frames
        print(f"first half : {half_bytes * 8 / 1e6 / (args.secs / 2):.2f} Mbit/s ({half_frames} frames)")
        print(f"second half: {b2 * 8 / 1e6 / (args.secs / 2):.2f} Mbit/s ({f2} frames) "
              f"after switching to {args.rebitrate} kbit/s")
    else:
        time.sleep(args.secs)
    cap.stop()
    thread.join(2.0)

    cfg = stats["config"]
    if cfg:
        print(f"config: {cfg.width}x{cfg.height} @ {cfg.fps_n}/{cfg.fps_d} hevc={cfg.hevc} "
              f"codec_data={len(cfg.codec_data)}B")
    span = (stats["last"] - stats["first"]) if stats["frames"] > 1 else 0
    fps = (stats["frames"] - 1) / span if span > 0 else 0
    print(f"frames={stats['frames']} keyframes={stats['keys']} fps={fps:.1f} "
          f"avg_size={stats['bytes'] // max(1, stats['frames'])}B "
          f"rate={stats['bytes'] * 8 / 1e6 / max(span, 1e-3):.2f} Mbit/s "
          f"avg_capture_to_python={stats['age_ns'] / max(1, stats['frames']) / 1e6:.2f} ms")
    for line in stats["logs"]:
        print("helper log:", line)
    return 0 if stats["frames"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
