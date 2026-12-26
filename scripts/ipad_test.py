"""Send a moving test picture (or the screen) to iPads without the AirBridge window.

    .venv\\Scripts\\python.exe scripts\\ipad_test.py --fake [--secs 10]     to a stand-in iPad in this process:
                                     code pairing, Wi-Fi, cable, back to Wi-Fi, another size; uses no fixed port
    .venv\\Scripts\\python.exe scripts\\ipad_test.py --page [--screen]      serve the page for a browser

Nothing is stored and no real iPad is touched.
"""
import argparse
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from airbridge.capture import CaptureProcess, screen_pipeline, test_pipeline  # noqa: E402
from airbridge.ipad import links  # noqa: E402
from airbridge.sender.streamer import StreamSettings  # noqa: E402


def say(text: str) -> None:
    print(f"{time.monotonic() - BEGAN:6.2f}  {text}", flush=True)


BEGAN = time.monotonic()


def source(settings: StreamSettings, screen: bool):
    def pipeline() -> str:
        if screen:
            return screen_pipeline(0, settings.width, settings.height, settings.fps, settings.bitrate_kbps)
        return test_pipeline(settings.width, settings.height, settings.fps, settings.bitrate_kbps, gop=240)
    return lambda: CaptureProcess(pipeline())


def wait(condition, what: str, patience: float = 10.0) -> None:
    until = time.monotonic() + patience
    while not condition():
        if time.monotonic() > until:
            raise SystemExit(f"FAILED: {what}")
        time.sleep(0.005)
    say(what)


def fake(args) -> int:
    import fake_ipad
    from airbridge.ipad import hub, sender, wifi

    loop, secrets, finders = fake_ipad.Loop(), {}, []

    class Finder:
        def __init__(self, on_change):
            self.on_change = on_change
            finders.append(self)

        def close(self):
            pass

    ipad = fake_ipad.FakeIpad(loop, "Test iPad", log=lambda text: say(f"iPad: {text}"))
    service = fake_ipad.FakeUsb(loop)
    ipad.listen()
    ipad.pairing_open = True
    link = hub.Hub("00112233445566778899aabbccddeeff", "Test PC", lambda: dict(secrets), dict,
                   hub.Events(paired=lambda id, presence, secret: secrets.update({id: secret})),
                   lambda text: say(f"hub: {text}"), usb_service=service.address, wifi_port=ipad.port, finder=Finder)
    link.start()
    wait(lambda: finders, "started")
    finders[0].on_change([wifi.Sighting(ipad.name, ipad.id, 2, (("127.0.0.1", ipad.port),))])
    wait(link.unpaired, "found")
    done = []
    attempt = link.pair(link.unpaired()[0].id)
    attempt.start(lambda: attempt.submit(ipad.code), lambda ok, text: done.append((ok, text)))
    wait(lambda: done, "pairing answered")
    wait(link.present, "connected")
    settings = StreamSettings(width=1920, height=1080, fps=60, bitrate_kbps=args.bitrate)
    picture = sender.AppSender(
        link, "ipad:" + ipad.id, settings, source(settings, args.screen),
        on_state=lambda state, error: say(f"state: {state} {error or ''}"),
        on_stats=lambda s: say(f"{s.fps:.1f} fps  {s.bitrate_kbps / 1000:.1f} Mbit/s  answered after "
                               f"{s.latency_ms:.1f} ms"), log=lambda text: say(f"sender: {text}"))
    picture.start()
    wait(lambda: ipad.frames, "first picture")
    time.sleep(args.secs / 3)
    service.plug(1, ipad)
    wait(lambda: ipad.source is not None and ipad.source.cable and not ipad.waiting_for_key, "picture over the cable")
    time.sleep(args.secs / 3)
    service.unplug(1)
    wait(lambda: ipad.source is not None and not ipad.source.cable and not ipad.waiting_for_key, "back on Wi-Fi")
    turned = StreamSettings(width=1080, height=1920, fps=60, bitrate_kbps=args.bitrate)
    picture.reconfigure(turned, source(turned, args.screen))
    wait(lambda: ipad.config[:2] == (1080, 1920) and not ipad.waiting_for_key, "turned")
    time.sleep(args.secs / 3)
    picture.stop()
    wait(lambda: ipad.ends[-1]["reason"] == "stopped", "stopped")
    link.stop()
    loop.close()
    say(f"{ipad.frames} frames, {ipad.keys} key frames, problems: {ipad.problems or 'none'}")
    return 1 if ipad.problems else 0


def page(args) -> int:
    from airbridge.ipad.server import BrowserSender

    found = [link.address for link in links.current_links()]
    settings = StreamSettings(width=1920, height=1080, fps=60, bitrate_kbps=args.bitrate)
    sender = BrowserSender(
        settings, source(settings, args.screen), key=args.key, http_port=args.port, https_port=args.port + 1,
        cert_file=Path(tempfile.gettempdir()) / "airbridge-ipad-test.pem", addresses=tuple(found),
        on_state=lambda state, error: say(f"state: {state} {error or ''}"),
        on_stats=lambda s: say(f"{s.fps:.1f} fps  {s.bitrate_kbps / 1000:.1f} Mbit/s  "
                               f"shown after {s.latency_ms:.0f} ms"), log=lambda message: say(f"log: {message}"))
    sender.start()
    for address in ["localhost", *found]:
        print(f"http://{address}:{sender.http_port}/?k={args.key}   (code {sender.code})", flush=True)
    time.sleep(args.secs)
    sender.stop()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--fake", action="store_true")
    parser.add_argument("--page", action="store_true")
    parser.add_argument("--secs", type=float, default=9)
    parser.add_argument("--screen", action="store_true", help="the real screen instead of a test picture")
    parser.add_argument("--bitrate", type=int, default=20000)
    parser.add_argument("--key", default="test-key")
    parser.add_argument("--port", type=int, default=47900)
    args = parser.parse_args()
    if args.fake == args.page:
        parser.error("choose --fake or --page")
    return fake(args) if args.fake else page(args)


if __name__ == "__main__":
    raise SystemExit(main())
