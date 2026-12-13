"""Command-line mirror session (handy for testing without the tray app).

    python scripts/stream.py 192.168.1.50 --source test   --secs 12
    python scripts/stream.py 192.168.1.50 --source screen --secs 20 --res 1920x1080 --fps 60
"""
import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from airbridge.sender.streamer import MirrorSender, Source, StreamSettings  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("host", help="receiver IP address")
    ap.add_argument("--source", default="screen", choices=["screen", "test"])
    ap.add_argument("--monitor", type=int, default=0)
    ap.add_argument("--secs", type=float, default=15.0)
    ap.add_argument("--res", default="1920x1080")
    ap.add_argument("--fps", type=int, default=60)
    ap.add_argument("--bitrate", type=int, default=20000)
    ap.add_argument("--hevc", action="store_true")
    ap.add_argument("--keyint", type=float, default=4.0)
    args = ap.parse_args()
    width, height = (int(x) for x in args.res.lower().split("x"))

    def on_state(state, error):
        print(f"[state] {state}" + (f": {error}" if error else ""), flush=True)

    def on_stats(st):
        print(f"[stats] t={st.seconds:5.1f}s {st.width}x{st.height} fps={st.fps:5.1f} "
              f"rate={st.bitrate_kbps / 1000:5.2f} Mbit/s (encoder {st.encoder_bitrate_kbps} kbit/s) "
              f"pc-latency={st.latency_ms:5.1f} ms frames={st.frames_total}", flush=True)

    sender = MirrorSender(
        args.host,
        StreamSettings(width=width, height=height, fps=args.fps, bitrate_kbps=args.bitrate,
                       hevc=args.hevc, keyframe_interval_s=args.keyint),
        Source(kind=args.source, monitor_index=args.monitor),
        on_state=on_state, on_stats=on_stats, log=lambda m: print(f"[log] {m}", flush=True),
    )
    sender.start()
    deadline = time.monotonic() + args.secs
    try:
        while time.monotonic() < deadline and sender.running:
            time.sleep(0.2)
    except KeyboardInterrupt:
        pass
    sender.stop()
    print(f"final state: {sender.state}" + (f" ({sender.error})" if sender.error else ""))
    return 0 if sender.state == "stopped" else 1


if __name__ == "__main__":
    raise SystemExit(main())
