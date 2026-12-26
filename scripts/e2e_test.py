"""The whole PC app (window, manager, hub, encoder, sound) against stand-in iPads.  About 40 seconds.

    .venv\\Scripts\\python.exe scripts\\e2e_test.py [number of iPads]

Shows the real main screen and one small window of its own to the stand-ins; nothing is saved or leaves this PC.
Uses no virtual screen and no input, so it may run while somebody uses the PC.
"""
import ctypes
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]
os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["AIRBRIDGE_HOME"] = tempfile.mkdtemp(prefix="airbridge-e2e-")

import fake_ipad  # noqa: E402

loop = fake_ipad.Loop()
usb = fake_ipad.FakeUsb(loop)
os.environ["AIRBRIDGE_USB"] = f"127.0.0.1:{usb.address[1]}"

from PySide6.QtWidgets import QApplication  # noqa: E402

from airbridge import control, settings as settings_mod, vdisplay  # noqa: E402
from airbridge.app import theme  # noqa: E402
from airbridge.app.main import Running  # noqa: E402
from airbridge.model import LIVE, MIRROR, PAUSED, READY, WINDOW  # noqa: E402


def refuse(*_args, **_kwargs):
    raise RuntimeError("not in this test")


vdisplay.VirtualDisplay.create = refuse
control.Injector.handle = refuse
ctypes.windll.shcore.SetProcessDpiAwareness(2)

app = QApplication([])
theme.configure(app)
failed = []


def wait(condition, seconds=10.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.005)
    return bool(condition())


def check(name, ok, note=""):
    print(("ok    " if ok else "FAIL  ") + name + (f"  ({note})" if note else ""), flush=True)
    if not ok:
        failed.append(name)


def rate(ipad, seconds=2.0):
    frames, start = ipad.frames, time.monotonic()
    wait(lambda: False, seconds)
    return (ipad.frames - frames) / (time.monotonic() - start)


count = int(sys.argv[1]) if len(sys.argv) > 1 else 4
settings = settings_mod.load()
settings.auto_connect = False
settings.check_updates = False
settings.first_run_done = True
settings.hotkeys = {}
running = Running(app, settings)
manager = running.manager
window = running.window
window.resize(1000, 720)
running.start(False)
window.show()
probe = None
try:
    ipads = [fake_ipad.FakeIpad(loop, f"iPad {n + 1}", hevc=n % 2 == 0) for n in range(count)]
    for number, ipad in enumerate(ipads):
        usb.plug(number + 1, ipad)
    ids = [f"ipad:{ipad.id}" for ipad in ipads]
    check("found on the cable", wait(lambda: len([f for f in manager.found() if f.id in ids])
                                     + len([v for v in manager.views() if v.id in ids]) >= count))
    for ipad_id, ipad in zip(ids, ipads):
        if manager.view(ipad_id) is None:
            manager.pair_ipad(ipad_id).start(lambda: None, lambda ok, text: print("      paired", ok, text), None)
        check(f"paired and ready: {ipad.name}", wait(
            lambda: (view := manager.view(ipad_id)) is not None and view.state == READY, 15))
        manager.update(ipad_id, show=MIRROR)
    first, ipad = ids[0], ipads[0]
    for ipad_id in ids:
        manager.connect(ipad_id)
    check("all live", wait(lambda: all(manager.view(i).state == LIVE for i in ids), 20),
          "; ".join(f"{manager.view(i).state} {manager.view(i).detail}" for i in ids))
    wait(lambda: False, 1.5)
    rates = [rate(ipads[0], 3.0)]
    before = [i.frames for i in ipads]
    start = time.monotonic()
    wait(lambda: False, 3.0)
    rates = [(i.frames - b) / (time.monotonic() - start) for i, b in zip(ipads, before)]
    stats = [manager.view(i).stats for i in ids]
    check("frame rate", min(rates) > 55, ", ".join(f"{r:.0f}" for r in rates) + " fps")
    check("delay", max(s.delay_ms for s in stats) < 30, ", ".join(f"{s.delay_ms:.1f} ms {s.codec} {s.encoder}"
                                                                    for s in stats))
    check("no input allowed", not any(state.get("touch") for state in ipad.states))
    ipad.touch((0, 0, 100, 100))                      # refused by the manager: Injector.handle would raise

    manager.update(first, sound=True)
    check("sound", wait(lambda: ipad.sound_bytes > 48000 * 4, 6), f"{ipad.sound_bytes} bytes")
    manager.update(first, sound=False)

    manager.pause_all(True)
    check("paused", wait(lambda: all(manager.view(i).state == PAUSED for i in ids) and ipad.paused))
    manager.pause_all(False)
    check("goes on", wait(lambda: all(manager.view(i).state == LIVE for i in ids) and not ipad.paused)
          and rate(ipad) > 50)

    manager.update(first, picture="fast")
    wait(lambda: ipad.config and ipad.config[1] <= 1080, 8)
    check("other picture size", bool(ipad.config and ipad.config[1] <= 1080) and rate(ipad) > 50, str(ipad.config))

    probe = subprocess.Popen([sys.executable, "-c",
                              "import tkinter as t; r=t.Tk(); r.title('AirBridge test window'); r.geometry('420x260+40+40')\n"
                              "l=t.Label(r, font=('Segoe UI', 40)); l.pack(expand=1); n=[0]\n"
                              "def f():\n n[0]+=1; l.config(text=str(n[0])); r.after(16, f)\n"
                              "f(); r.mainloop()"])
    from airbridge import windows
    found = []
    wait(lambda: found.extend(w for w in windows.list_windows() if w.title == "AirBridge test window") or found, 8)
    if found:
        configs = ipad.configs
        manager.update(first, show=WINDOW, window=found[0].key)
        check("one window", wait(lambda: ipad.configs > configs and manager.view(first).state == LIVE, 12)
              and rate(ipad) > 20, f"{ipad.config}, {manager.view(first).detail}")
    else:
        check("one window", False, "test window not listed")

    ipad.request("stop")
    check("stopped from the iPad", wait(lambda: manager.view(first).state == READY))
    if count > 1:
        usb.unplug(2)
        check("cable pulled: the others go on", wait(lambda: manager.view(ids[1]).state != LIVE)
              and all(rate(i, 1.0) > 50 for i in ipads[2:3]))
    check("nothing a decoder would choke on", not any(i.problems for i in ipads),
          "; ".join(sorted({p for i in ipads for p in i.problems})))
finally:
    if probe is not None:
        probe.kill()
    start = time.monotonic()
    running.close()
    print(f"      closed in {time.monotonic() - start:.1f} s")
print("\nPASSED" if not failed else "\nFAILED: " + ", ".join(failed))
sys.stdout.flush()
os._exit(bool(failed))
