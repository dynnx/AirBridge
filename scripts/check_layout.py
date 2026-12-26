"""Show every window in every language with stand-ins and list the texts that were cut off for lack of room.

    python scripts/check_layout.py [language ...]          pictures go to build-shots/<language>

Names of devices and files may be cut; texts of the app should not be.  Shows nothing on the screen.
"""
import json
import os
import runpy
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ("make_window_shots.py", "make_dialog_shots.py")


def one(code: str, script: str, out: str) -> None:
    """In a process of its own: Qt starts only once."""
    sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
    from airbridge import text
    text.set_language(code)
    from airbridge.app import desk, dialogs, widgets

    cut, before = set(), widgets.elided

    def elided(full, font, width):
        short = before(full, font, width)
        if short != full and width > 0:
            cut.add(full)
        return short

    for module in (widgets, desk, dialogs):
        module.elided = elided
    sys.argv = [script, out]
    try:
        runpy.run_path(str(ROOT / "scripts" / script), run_name="__main__")
    except SystemExit:
        pass
    print("CUT " + json.dumps(sorted(cut)))


def main() -> int:
    if len(sys.argv) == 5 and sys.argv[1] == "--one":
        one(*sys.argv[2:])
        return 0
    sys.path.insert(0, str(ROOT))
    from airbridge import text
    for code in sys.argv[1:] or text.languages():
        cut = set()
        for script in SCRIPTS:
            out = ROOT / "build-shots" / code
            done = subprocess.run([sys.executable, __file__, "--one", code, script, str(out)], capture_output=True,
                                  text=True, encoding="utf-8", env={**os.environ, "PYTHONIOENCODING": "utf-8"})
            lines = [line for line in done.stdout.splitlines() if line.startswith("CUT ")]
            if not lines:
                print(done.stderr[-2000:])
                return 1
            cut.update(json.loads(lines[-1][4:]))
        print(f"{code}: {len(cut)} cut")
        for line in sorted(cut):
            print(f"    {line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
