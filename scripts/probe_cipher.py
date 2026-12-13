"""Pin down the frame protection the receiver expects on the screen data port.

Sends pre-captured frames ONE AT A TIME over the type-110 data connection and
reports exactly which packet (if any) makes the receiver close the connection.
Nobody has to watch the TV: a wrong format shows up as the receiver dropping
the connection right after the offending packet.

    python scripts/probe_cipher.py [host] [--enc video|all|none] [--aad header|none]
                                   [--nonce std|le12] [--key out|in] [--ts ntp|stream]

The keys come from the HomeKit pair-verify session (same scheme pyatv uses for
its AirPlay 2 channels); this is transport security for our own screen stream.
"""
import argparse
import asyncio
import select
import socket
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305  # noqa: E402

from airbridge.capture import (  # noqa: E402
    REC_VCODEC,
    REC_VIDEO,
    CaptureProcess,
    parse_video_config,
    test_pipeline,
)
from airbridge.sender.mirror import strip_parameter_sets  # noqa: E402
from airbridge.sender.pairing import load_credentials, load_password  # noqa: E402
from airbridge.sender.session import MirrorControl  # noqa: E402

HEADER_LEN = 128


def codec_header(size, hevc, ts64, w, h):
    header = bytearray(HEADER_LEN)
    struct.pack_into("<IHHQ", header, 0, size, 0x0001, 0x011E if hevc else 0x0116, ts64)
    struct.pack_into("<ff", header, 16, float(w), float(h))
    struct.pack_into("<ffffff", header, 40, float(w), float(h), 0.0, 0.0, float(w), float(h))
    return header


def video_header(size, keyframe, ts64, clock_id):
    header = bytearray(HEADER_LEN)
    struct.pack_into("<IHHQ", header, 0, size, 0x1000 if keyframe else 0x0000, 0, ts64)
    struct.pack_into("<Q", header, 40, clock_id)
    return header


def precapture(count, width, height, hevc):
    cap = CaptureProcess(test_pipeline(width, height, 60, 8000, hevc=hevc, gop=30))
    cap.start()
    config, frames = None, []
    try:
        while len(frames) < count:
            rec = cap.read_record()
            if rec is None:
                break
            if rec.type == REC_VCODEC:
                config = parse_video_config(rec)
            elif rec.type == REC_VIDEO:
                frames.append((rec.payload, rec.keyframe))
    finally:
        cap.stop()
    return config, frames


def check_closed(sock, wait):
    """Wait up to ``wait`` s.  Returns (reason or None, data received)."""
    readable, _, _ = select.select([sock], [], [], wait)
    if not readable:
        return None, b""
    try:
        data = sock.recv(65536)
    except (ConnectionResetError, ConnectionAbortedError) as exc:
        return f"RESET by receiver ({getattr(exc, 'winerror', exc)})", b""
    except OSError as exc:
        return f"socket error {exc}", b""
    if data == b"":
        return "CLOSED by receiver (FIN)", b""
    return None, data


def nonce_for(counter, style):
    if style == "std":      # 64-bit nonce form: 32 zero bits + little-endian counter
        return b"\x00\x00\x00\x00" + struct.pack("<Q", counter)
    return struct.pack("<Q", counter) + b"\x00\x00\x00\x00"


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("host", help="receiver IP address")
    ap.add_argument("--password", default=None)
    ap.add_argument("--enc", default="video", choices=["video", "all", "none"])
    ap.add_argument("--aad", default="header", choices=["header", "none"])
    ap.add_argument("--nonce", default="std", choices=["std", "le12"])
    ap.add_argument("--key", default="out", choices=["out", "in"])
    ap.add_argument("--ts", default="stream", choices=["stream", "ntp"],
                    help="timestamp encoding; the receiver ACCEPTS both, but with 'ntp' the "
                         "picture freezes - this probe cannot tell them apart (docs/PROTOCOL.md)")
    ap.add_argument("--no-strip", action="store_true")
    ap.add_argument("--frames", type=int, default=10)
    ap.add_argument("--wait", type=float, default=0.4)
    ap.add_argument("--res", default="1280x720")
    ap.add_argument("--hevc", action="store_true")
    ap.add_argument("--hold", type=float, default=0.0)
    args = ap.parse_args()
    width, height = (int(x) for x in args.res.lower().split("x"))

    creds = load_credentials(args.host)
    if not creds:
        print("No stored credentials; pair first.")
        return
    password = args.password or load_password(args.host)

    config, frames = precapture(args.frames, width, height, args.hevc)
    if config is None or not frames:
        print("capture helper produced no frames")
        return
    print(f"captured {len(frames)} frames ({config.width}x{config.height}, "
          f"config {len(config.codec_data)}B, first key={frames[0][1]})")

    def on_event(evt):
        body = evt.get("body")
        desc = sorted(body.keys()) if isinstance(body, dict) else (type(body).__name__)
        print(f"   [event from TV] {evt.get('method')} {evt.get('path')} body={desc}")
        if isinstance(body, dict):
            for k, v in body.items():
                text = repr(v)
                print(f"       {k} = {text[:200]}")

    ctl = MirrorControl(args.host, creds, password, on_event=on_event)
    await ctl.open()
    print(f"session up: eventPort={ctl.event_port} dataPort={ctl.data_port} "
          f"setup keys={sorted(ctl.setup_info.keys())}")
    out_key, in_key = ctl.stream_keys()
    aead = ChaCha20Poly1305(out_key if args.key == "out" else in_key)
    conv = ctl.clock.to_ntp64 if args.ts == "ntp" else ctl.timeline.stamp

    sock = socket.create_connection((args.host, ctl.data_port), timeout=5.0,
                                    source_address=(ctl.conn.local_ip, 0))
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    await ctl.start()
    loop = asyncio.get_running_loop()
    counter = 0

    def seal(header, body):
        nonlocal counter
        struct.pack_into("<I", header, 0, len(body) + 16)
        aad = bytes(header) if args.aad == "header" else None
        sealed = aead.encrypt(nonce_for(counter, args.nonce), body, aad)
        counter += 1
        return bytes(header) + sealed

    print(f"variant: enc={args.enc} aad={args.aad} nonce={args.nonce} key={args.key} "
          f"ts={args.ts} strip={not args.no_strip}")
    dropped_at = None
    try:
        ts64 = conv(ctl.clock.now_ns())
        packets = [("config", None)] + [("video", f) for f in frames]
        for index, (kind, frame) in enumerate(packets):
            if index > 1:
                ts64 = conv(ctl.clock.now_ns())
            if kind == "config":
                header = codec_header(len(config.codec_data), config.hevc, ts64,
                                      config.width, config.height)
                body = config.codec_data
                encrypt = args.enc == "all"
                label = f"config {len(body)}B"
            else:
                au, key = frame
                body = au if args.no_strip else strip_parameter_sets(au, config.hevc)
                header = video_header(len(body), key, ts64, ctl.timeline.clock_id)
                encrypt = args.enc in ("video", "all")
                label = f"video {'IDR' if key else 'P'} {len(body)}B"
            wire = seal(header, body) if encrypt else bytes(header) + body
            try:
                sock.sendall(wire)
            except OSError as exc:
                dropped_at = (index, label, f"send failed: {exc}")
                print(f"  #{index:<2} {label:<18} {'enc' if encrypt else 'clear'} -> SEND FAILED {exc}")
                break
            reason, data = await loop.run_in_executor(None, check_closed, sock, args.wait)
            extra = f" (TV sent {len(data)}B: {data[:48].hex()})" if data else ""
            if reason:
                dropped_at = (index, label, reason)
                print(f"  #{index:<2} {label:<18} {'enc' if encrypt else 'clear'} -> {reason}")
                break
            print(f"  #{index:<2} {label:<18} {'enc' if encrypt else 'clear'} -> ok{extra}")

        if dropped_at is None and args.hold > 0:
            waited = 0.0
            while waited < args.hold:
                reason, data = await loop.run_in_executor(None, check_closed, sock, 1.0)
                waited += 1.0
                if reason:
                    dropped_at = (len(packets), "idle", reason)
                    print(f"  idle -> {reason}")
                    break
        code, fb = await ctl.feedback()
        print(f"feedback -> {code} body={fb}")
    finally:
        try:
            sock.close()
        except OSError:
            pass
        timing_requests = ctl.timing.requests if ctl.timing else 0
        await ctl.close()

    if dropped_at is None:
        print(f"RESULT: ALIVE after {len(packets)} packets (timing requests {timing_requests})")
    else:
        print(f"RESULT: DROPPED at packet #{dropped_at[0]} ({dropped_at[1]}): {dropped_at[2]}")


if __name__ == "__main__":
    asyncio.run(main())
