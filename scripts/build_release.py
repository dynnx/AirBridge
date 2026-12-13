"""Build the self-contained AirBridge release: ``dist/AirBridge/`` plus a zip.

    .venv\\Scripts\\python.exe scripts\\build_release.py [--skip-app]

Layout of the result (what end users get; no Python or GStreamer install needed):

    AirBridge/
      AirBridge.exe            the tray app (PyInstaller, one-folder build)
      _internal/               Python + Qt runtime
      runtime/bin/             airbridge-capture.exe + the GStreamer DLLs it needs
      runtime/lib/gstreamer-1.0/   the handful of GStreamer plugins AirBridge uses
      README.md, LICENSE, THIRD_PARTY_NOTICES.md

Needs the developer toolchain (``_toolchain``, see scripts/setup_toolchain.ps1), the
built helper (native/build.ps1) and ``pip install pyinstaller``.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from airbridge import __version__  # noqa: E402

TOOLCHAIN = ROOT / "_toolchain" / "msys64" / "ucrt64"
BIN = TOOLCHAIN / "bin"
PLUGINS = TOOLCHAIN / "lib" / "gstreamer-1.0"
SCANNER = TOOLCHAIN / "libexec" / "gstreamer-1.0" / "gst-plugin-scanner.exe"
HELPER = ROOT / "native" / "build" / "airbridge-capture.exe"
DIST = ROOT / "dist"
APP = DIST / "AirBridge"

# Every GStreamer element AirBridge's pipelines use lives in one of these plugins.
PLUGIN_NAMES = [
    "libgstcoreelements",       # capsfilter & friends
    "libgstapp",                # appsink
    "libgstd3d11",              # d3d11screencapturesrc, d3d11convert, d3d11upload
    "libgstnvcodec",            # nvd3d11h264enc / nvd3d11h265enc
    "libgstvideoparsersbad",    # h264parse / h265parse
    "libgstvideorate",          # videorate
    "libgstvideotestsrc",       # test pattern (diagnostics)
]


def dependencies(binaries) -> set:
    """Toolchain DLLs the given binaries need, recursively (via ntldd)."""
    env = dict(os.environ)
    env["PATH"] = str(BIN) + os.pathsep + env.get("PATH", "")
    found = set()
    for binary in binaries:
        out = subprocess.run([str(BIN / "ntldd.exe"), "-R", str(binary)], capture_output=True,
                             text=True, env=env).stdout
        for line in out.splitlines():
            match = re.search(r"=>\s*(.+?)\s*\(0x", line)
            if not match:
                continue
            candidate = BIN / Path(match.group(1).strip().replace("/", "\\")).name
            if candidate.exists():
                found.add(candidate)
    return found


def build_runtime(target: Path) -> None:
    bin_out = target / "bin"
    plugin_out = target / "lib" / "gstreamer-1.0"
    scanner_out = target / "libexec" / "gstreamer-1.0"
    for folder in (bin_out, plugin_out, scanner_out):
        folder.mkdir(parents=True, exist_ok=True)
    plugins = [PLUGINS / f"{name}.dll" for name in PLUGIN_NAMES]
    missing = [str(p) for p in [HELPER, SCANNER, *plugins] if not p.exists()]
    if missing:
        raise SystemExit("missing build inputs:\n  " + "\n  ".join(missing))
    libraries = dependencies([HELPER, SCANNER, *plugins])
    shutil.copy2(HELPER, bin_out / HELPER.name)
    for library in sorted(libraries):
        shutil.copy2(library, bin_out / library.name)
    for plugin in plugins:
        shutil.copy2(plugin, plugin_out / plugin.name)
    shutil.copy2(SCANNER, scanner_out / SCANNER.name)
    size = sum(f.stat().st_size for f in target.rglob("*") if f.is_file()) / 1e6
    print(f"runtime: {len(libraries)} libraries + {len(plugins)} plugins, {size:.0f} MB")


def build_app() -> None:
    command = [
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--windowed",
        "--name", "AirBridge",
        "--icon", str(ROOT / "assets" / "airbridge.ico"),
        "--paths", str(ROOT),
        "--distpath", str(DIST),
        "--workpath", str(ROOT / "build" / "pyinstaller"),
        "--specpath", str(ROOT / "build"),
        "--collect-submodules", "pyatv",
        "--collect-submodules", "zeroconf",
        "--collect-submodules", "srptools",
        "--collect-submodules", "chacha20poly1305_reuseable",
        "--hidden-import", "_cffi_backend",
        "--exclude-module", "tkinter",
        "--exclude-module", "PIL",
        "--exclude-module", "psutil",
        "--exclude-module", "PyInstaller",
        str(ROOT / "AirBridge.pyw"),
    ]
    subprocess.run(command, check=True, cwd=ROOT)


def main() -> None:
    skip_app = "--skip-app" in sys.argv
    if not skip_app:
        shutil.rmtree(APP, ignore_errors=True)
        build_app()
    runtime = APP / "runtime"
    shutil.rmtree(runtime, ignore_errors=True)
    build_runtime(runtime)
    for name in ("README.md", "LICENSE", "THIRD_PARTY_NOTICES.md"):
        if (ROOT / name).exists():
            shutil.copy2(ROOT / name, APP / name)
    shutil.rmtree(APP / "docs", ignore_errors=True)        # what README.md links to
    shutil.copytree(ROOT / "docs", APP / "docs")
    base = DIST / f"AirBridge-{__version__}-win64"        # note: Path.with_suffix would eat ".0-win64"
    zip_path = Path(str(base) + ".zip")
    zip_path.unlink(missing_ok=True)
    shutil.make_archive(str(base), "zip", root_dir=DIST, base_dir="AirBridge")
    total = sum(f.stat().st_size for f in APP.rglob("*") if f.is_file()) / 1e6
    print(f"built {APP}  ({total:.0f} MB unpacked)")
    print(f"built {zip_path}  ({zip_path.stat().st_size / 1e6:.0f} MB)")


if __name__ == "__main__":
    main()
