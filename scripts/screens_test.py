"""Live test of the extra screens: really plugs in two of them for about half a minute.

    python scripts/screens_test.py                    two built-in or already added sizes
    python scripts/screens_test.py --add-modes        first adds the iPads' sizes (Windows asks once)
    python scripts/screens_test.py --size 2360x1640@60 --size 2732x2048@120

The desktop flickers, windows may move.  Stops at once if a virtual screen is in use already.
"""
import argparse
import ctypes
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from airbridge import displays, vdisplay, windows        # noqa: E402

failures = 0


def check(what: str, ok: bool, detail="") -> None:
    global failures
    failures += not ok
    print(f"{'pass' if ok else 'FAIL'}  {what}  {detail}", flush=True)


def parse_size(text: str):
    size, _, rate = text.partition("@")
    width, height = size.lower().split("x")
    return int(width), int(height), int(rate or 60)


def snapshot():
    return {(m.device, m.x, m.y, m.width, m.height, m.refresh, m.primary) for m in displays.list_monitors()}


def touches(a, b) -> bool:
    return (a.x <= b.x + b.width and b.x <= a.x + a.width
            and a.y <= b.y + b.height and b.y <= a.y + a.height)


def overlaps(a, b) -> bool:
    return (a.x < b.x + b.width and b.x < a.x + a.width
            and a.y < b.y + b.height and b.y < a.y + a.height)


def run(sizes) -> None:
    before = snapshot()
    main = next(m for m in displays.list_monitors() if m.primary)
    screens = []
    try:
        for size in sizes:
            exact = not vdisplay.modes_missing([size])
            display = vdisplay.VirtualDisplay()
            screens.append(display)
            start = time.monotonic()
            monitor = display.create(*size)
            got = (monitor.width, monitor.height)
            check(f"screen {len(screens)} is plugged in", monitor.virtual,
                  f"{monitor.device} connector {monitor.connector} in {time.monotonic() - start:.1f} s")
            check(f"size {size[0]}x{size[1]}@{size[2]}" + ("" if exact else " (nearest, driver lacks it)"),
                  got == size[:2] and monitor.refresh % size[2] == 0 if exact else got[0] > 0,
                  f"got {got[0]}x{got[1]}@{monitor.refresh}")
        first, second = (screen.monitor for screen in screens)
        check("two different screens", first.device != second.device and first.connector != second.connector)
        check("the other monitors stayed", before <= snapshot())

        wanted = {first.device: (main.width, 0), second.device: (0, -second.height)}
        check("arrange: right and above", displays.arrange(wanted))
        real = displays.positions()
        check("positions", all(real.get(device) == place for device, place in wanted.items()),
              f"wanted {wanted}, real {real}")
        check("main display is at 0, 0", real.get(main.device) == (0, 0))
        check("a gap is accepted", displays.set_position(first.device, main.width + 700, 0))
        monitors = displays.list_monitors()
        moved = displays.find_monitor(first.device)
        check("and closed by Windows", any(touches(moved, m) for m in monitors if m.device != moved.device)
              and not any(overlaps(moved, m) for m in monitors if m.device != moved.device),
              f"now at {moved.x}, {moved.y}")

        for percent in (100, 150, 0):
            done = displays.set_scale(first.device, percent)
            check(f"scaling {percent or 'automatic'}", done, f"now {displays.get_scale(first.device)} %")

        width, height, rate = sizes[0]
        turned = screens[0].resize(height, width, rate)
        check("portrait", turned.height > turned.width, f"got {turned.width}x{turned.height}")
        turned = screens[0].resize(width, height, rate)
        check("landscape again", turned.width > turned.height, f"got {turned.width}x{turned.height}")
        check("windows can be listed", bool(windows.list_windows()), f"{len(windows.list_windows())} windows")

        place = displays.positions()[second.device]
        screens[0].destroy()
        check("first screen is gone", displays.find_monitor(first.device) is None)
        left = displays.find_monitor(second.device)
        check("second one stays where it was", left is not None and (left.x, left.y) == place,
              left and f"{left.x}, {left.y}, wanted {place}")
        check("and keeps its size", left is not None and (left.width, left.height, left.refresh)
              == (second.width, second.height, second.refresh), left and f"{left.width}x{left.height}@{left.refresh}")
    except Exception as error:  # noqa: BLE001 - a failed test like any other; clean up below
        check("no error", False, repr(error))
    finally:
        for screen in screens:
            screen.destroy()
        time.sleep(1.0)
        check("everything is as before", snapshot() == before)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--size", action="append", type=parse_size, help="WxH@Hz; give it twice")
    parser.add_argument("--add-modes", action="store_true",
                        help="add missing sizes (administrator permission)")
    options = parser.parse_args()
    sizes = options.size or ([(2360, 1640, 60), (2752, 2064, 120)] if options.add_modes
                             else [(1920, 1080, 60), (2256, 1504, 60)])
    if len(sizes) != 2:
        parser.error("two sizes are needed")
    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    if not vdisplay.driver_installed():
        print("The virtual display driver is not installed.")
        return 2
    if vdisplay.screens_in_use():
        print("A virtual screen is in use. Stop AirBridge first.")
        return 2
    if options.add_modes:
        check("sizes added", vdisplay.add_modes(sizes), f"in the registry: {vdisplay.read_slots()}")
    run(sizes)
    print("All passed." if not failures else f"{failures} failed.")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
