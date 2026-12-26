"""Real extra screens on two stand-in iPads through the whole PC app.  Flickers; ends in about 25 seconds.

    .venv\\Scripts\\python.exe scripts\\e2e_extend.py
"""
import ctypes, os, sys, tempfile, time  # noqa: E401
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]
os.environ["AIRBRIDGE_HOME"] = tempfile.mkdtemp(prefix="airbridge-e2e-")
import fake_ipad  # noqa: E402

loop = fake_ipad.Loop()
usb = fake_ipad.FakeUsb(loop)
os.environ["AIRBRIDGE_USB"] = f"127.0.0.1:{usb.address[1]}"
ctypes.windll.shcore.SetProcessDpiAwareness(2)
from airbridge import displays, settings as settings_mod  # noqa: E402
from airbridge.model import LIVE, READY  # noqa: E402
from airbridge.sessions import DeviceManager  # noqa: E402

failed = []


def wait(condition, seconds=15.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end and not condition():
        time.sleep(0.02)
    return bool(condition())


def check(name, ok, note=""):
    print(("ok    " if ok else "FAIL  ") + name + (f"  ({note})" if note != "" else ""), flush=True)
    if not ok:
        failed.append(name)


def rate(ipad, seconds=2.0):
    frames = ipad.frames
    time.sleep(seconds)
    return (ipad.frames - frames) / seconds


def screens():
    return [(m.x, m.y, m.width, m.height) for m in displays.list_monitors()]


before = screens()
settings = settings_mod.load()
settings.auto_connect = False
manager = DeviceManager(settings, lambda: None, lambda text: print("      says:", text))
manager.start_services()
try:
    ipads = [fake_ipad.FakeIpad(loop, "iPad A"), fake_ipad.FakeIpad(loop, "iPad Pro", width=2752, height=2064, fps=120)]
    ids = [f"ipad:{ipad.id}" for ipad in ipads]
    for number, ipad in enumerate(ipads):
        usb.plug(number + 1, ipad)
    check("paired", wait(lambda: all(manager.view(i) and manager.view(i).state == READY for i in ids)))
    a, b = ipads
    manager.update(ids[0], position=[2560, 0])
    manager.update(ids[1], position=[-2752, 0], picture="custom", max_height=0, fps=120, bitrate_mbps=50)
    for i in ids:
        manager.connect(i)
    check("both live", wait(lambda: all(manager.view(i).state == LIVE for i in ids), 25),
          "; ".join(manager.view(i).state + " " + manager.view(i).detail for i in ids))
    check("own sizes", wait(lambda: a.config and b.config and a.config[:2] == (2360, 1640) and b.config[:2] == (2752, 2064), 5),
          f"{a.config} {b.config}")
    time.sleep(1.5)
    check("60 fps", rate(a) > 55, round(rate(a)))
    check("120 fps", rate(b) > 105, round(rate(b)))
    check("delay", max(manager.view(i).stats.delay_ms for i in ids) < 30,
          [f"{manager.view(i).stats.delay_ms:.1f} {manager.view(i).stats.codec}" for i in ids])
    check("places", wait(lambda: manager.view(ids[0]).rect and manager.view(ids[0]).rect[:2] == (2560, 0)
                         and manager.view(ids[1]).rect[:2] == (-2752, 0), 5), [manager.view(i).rect for i in ids])
    a.rotate()
    check("turned", wait(lambda: a.config[:2] == (1640, 2360) and manager.view(ids[0]).state == LIVE), a.config)
    check("turned: goes on", rate(a) > 50, manager.view(ids[0]).rect)
    a.rotate()
    check("turned back", wait(lambda: a.config[:2] == (2360, 1640)), a.config)
    place = manager.view(ids[1]).rect
    manager.disconnect(ids[0])
    check("one screen gone", wait(lambda: len(screens()) == len(before) + 1), screens())
    time.sleep(1.5)
    check("the other one stays and goes on", manager.view(ids[1]).rect == place and rate(b) > 100, manager.view(ids[1]).rect)
    check("no decoder problems", not a.problems and not b.problems, a.problems + b.problems)
finally:
    start = time.monotonic()
    manager.shutdown()
    print(f"      closed in {time.monotonic() - start:.1f} s")
check("desktop as before", wait(lambda: screens() == before, 5), screens())
print("PASSED" if not failed else "FAILED: " + ", ".join(failed), flush=True)
os._exit(bool(failed))
