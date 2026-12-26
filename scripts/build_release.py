"""Build the self-contained AirBridge release: ``dist/AirBridge/``, a zip and, with Inno Setup, an installer.

    .venv\\Scripts\\python.exe scripts\\build_release.py [--skip-app] [--require-installer]

    dist/AirBridge-<version>-win64.zip      the portable package, also what install.ps1 downloads
    dist/AirBridge-<version>-setup.exe      only if Inno Setup's ISCC.exe is found
    dist/SHA256SUMS.txt                     fingerprints of both

Layout of the result (what end users get; no Python or GStreamer install needed):

    AirBridge/
      AirBridge.exe            the tray app (PyInstaller, one-folder build)
      _internal/               Python + Qt runtime
      runtime/bin/             airbridge-capture.exe + the GStreamer DLLs it needs
      runtime/lib/gstreamer-1.0/   the handful of GStreamer plugins AirBridge uses
      runtime/lib/gstreamer-intel/ Intel's, by itself: only loaded to use an Intel encoder
      licenses/                the licence texts of everything bundled
      README.md, CHANGELOG.md, LICENSE, THIRD_PARTY_NOTICES.md, docs/

Needs the developer toolchain (``_toolchain``, see scripts/setup_toolchain.ps1), the
built helper (native/build.ps1) and ``pip install pyinstaller``.
"""
from __future__ import annotations

import hashlib
import importlib.metadata as metadata
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from airbridge import __version__  # noqa: E402
from airbridge.capture import INTEL_PLUGINS  # noqa: E402

TOOLCHAIN = ROOT / "_toolchain" / "msys64" / "ucrt64"
BIN = TOOLCHAIN / "bin"
PLUGINS = TOOLCHAIN / "lib" / "gstreamer-1.0"
SCANNER = TOOLCHAIN / "libexec" / "gstreamer-1.0" / "gst-plugin-scanner.exe"
HELPER = ROOT / "native" / "build" / "airbridge-capture.exe"
DIST = ROOT / "dist"
APP = DIST / "AirBridge"
LOCALES = ROOT / "airbridge" / "locales"
INSTALLER = ROOT / "installer" / "airbridge.iss"
NOT_SHIPPED = ("BUILD-PLAN.md",)                          # working notes in docs/

# Every GStreamer element AirBridge's pipelines use lives in one of these plugins.
PLUGIN_NAMES = [
    "libgstcoreelements",       # capsfilter & friends
    "libgstapp",                # appsink
    "libgstd3d11",              # d3d11screencapturesrc, d3d11convert, d3d11upload
    "libgstnvcodec",            # nvd3d11h264enc / nvd3d11h265enc
    "libgstvideoparsersbad",    # h264parse / h265parse
    "libgstvideorate",          # videorate
    "libgstvideotestsrc",       # test pattern (diagnostics)
    "libgstamfcodec",           # AMD: amfh264enc / amfh265enc
    "libgstqsv",                # Intel: qsvh264enc / qsvh265enc
    "libgstmediafoundation",    # whatever encoder Windows itself offers
    "libgstwasapi2",            # the PC's sound
    "libgstaudioconvert",       # ... as 16-bit stereo
    "libgstaudioresample",      # ... at 48 kHz
    "libgstaudiobuffersplit",   # ... in 10 ms pieces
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
    intel_out = target / "lib" / INTEL_PLUGINS
    intel_out.mkdir(exist_ok=True)
    for plugin in plugins:                       # why it is kept apart: capture.helper_environment
        shutil.copy2(plugin, (intel_out if plugin.stem == "libgstqsv" else plugin_out) / plugin.name)
    shutil.copy2(SCANNER, scanner_out / SCANNER.name)
    size = sum(f.stat().st_size for f in target.rglob("*") if f.is_file()) / 1e6
    print(f"runtime: {len(libraries)} libraries + {len(plugins)} plugins, {size:.0f} MB")


def copy_licenses(target: Path) -> None:
    """The licence texts: MSYS2's for the DLLs, and those the Python packages bring along."""
    source = TOOLCHAIN / "share" / "licenses"
    for name in ("crt", "gcc", "gettext-runtime", "glib2", "libffi", "libiconv", "orc",
                 "pcre2", "winpthreads", "zlib"):
        if (source / name).is_dir():
            shutil.copytree(source / name, target / name, dirs_exist_ok=True)
    for text in (ROOT / "licenses").glob("*.txt"):         # Qt, GStreamer and others come without the full text
        target.mkdir(parents=True, exist_ok=True)
        shutil.copy2(text, target / text.name)
    build_tools = {"altgraph", "packaging", "pefile", "pillow", "pip", "psutil", "pyinstaller",
                   "pyinstaller-hooks-contrib", "pywin32-ctypes", "setuptools"}
    for package in metadata.distributions():
        name = (package.metadata["Name"] or "").lower()
        if not name or name in build_tools:
            continue
        for file in package.files or []:
            if ".dist-info" in file.parts[0] and re.match(r"(licen[cs]e|copying|notice)", file.name, re.I):
                path = Path(package.locate_file(file))
                if path.is_file():
                    out = target / "python" / name / "-".join(file.parts[1:])
                    out.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(path, out)
    python_license = Path(sys.base_prefix) / "LICENSE.txt"
    if python_license.exists():
        shutil.copy2(python_license, target / "python" / "LICENSE-Python.txt")


def find_iscc() -> Optional[Path]:
    """Inno Setup's compiler, wherever its installer put it."""
    on_path = shutil.which("ISCC")
    if on_path:
        return Path(on_path)
    folders = [os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"),
               os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs")]
    for folder in filter(None, folders):
        for found in sorted(Path(folder).glob("Inno Setup *\\ISCC.exe"), reverse=True):
            return found
    return None


def build_installer(iscc: Path) -> Path:
    subprocess.run([str(iscc), "/Qp", f"/DAppVersion={__version__}", f"/DSource={APP}", f"/DOutput={DIST}",
                    str(INSTALLER)], check=True)
    return DIST / f"AirBridge-{__version__}-setup.exe"


def write_sums(files: List[Path]) -> Path:
    """SHA256SUMS.txt in the format of sha256sum, so that ``sha256sum -c`` can check it."""
    lines = []
    for file in files:
        with file.open("rb") as stream:
            lines.append(f"{hashlib.file_digest(stream, 'sha256').hexdigest()}  {file.name}\n")
    sums = DIST / "SHA256SUMS.txt"
    sums.write_text("".join(lines), encoding="ascii", newline="\n")
    return sums


def version_resource(version: str) -> str:
    """What Windows shows under Properties, Details of AirBridge.exe, as PyInstaller's --version-file wants it."""
    numbers = tuple(([int(part) for part in re.match(r"[\d.]+", version)[0].split(".")] + [0] * 4)[:4])
    texts = {"FileDescription": "AirBridge", "ProductName": "AirBridge", "OriginalFilename": "AirBridge.exe",
             "FileVersion": version, "ProductVersion": version}
    strings = ", ".join(f"StringStruct({name!r}, {text!r})" for name, text in texts.items())
    return (f"VSVersionInfo(ffi=FixedFileInfo(filevers={numbers}, prodvers={numbers}, mask=0x3f, flags=0x0, OS=0x40004, "
            "fileType=0x1, subtype=0x0, date=(0, 0)), kids=["
            f"StringFileInfo([StringTable('040904B0', [{strings}])]), VarFileInfo([VarStruct('Translation', [1033, 1200])])])\n")


def build_app() -> None:
    resource = ROOT / "build" / "version.txt"
    resource.parent.mkdir(exist_ok=True)
    resource.write_text(version_resource(__version__), encoding="utf-8")
    command = [
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--windowed",
        "--name", "AirBridge",
        "--icon", str(ROOT / "assets" / "airbridge.ico"),
        "--version-file", str(resource),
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
    ]
    if LOCALES.is_dir():                                  # where airbridge/text.py looks for them
        command += ["--add-data", f"{LOCALES}{os.pathsep}airbridge/locales"]
    command.append(str(ROOT / "AirBridge.pyw"))
    subprocess.run(command, check=True, cwd=ROOT)


def main() -> None:
    skip_app = "--skip-app" in sys.argv
    iscc = find_iscc()
    if iscc is None and "--require-installer" in sys.argv:
        raise SystemExit("Inno Setup (ISCC.exe) was not found")
    if not skip_app:
        shutil.rmtree(APP, ignore_errors=True)
        build_app()
    runtime = APP / "runtime"
    shutil.rmtree(runtime, ignore_errors=True)
    build_runtime(runtime)
    for name in ("README.md", "CHANGELOG.md", "LICENSE", "THIRD_PARTY_NOTICES.md"):
        if (ROOT / name).exists():
            shutil.copy2(ROOT / name, APP / name)
    shutil.rmtree(APP / "docs", ignore_errors=True)        # what README.md links to
    shutil.copytree(ROOT / "docs", APP / "docs", ignore=shutil.ignore_patterns(*NOT_SHIPPED))
    shutil.rmtree(APP / "licenses", ignore_errors=True)
    copy_licenses(APP / "licenses")
    base = DIST / f"AirBridge-{__version__}-win64"        # note: Path.with_suffix would eat ".0-win64"
    zip_path = Path(str(base) + ".zip")
    zip_path.unlink(missing_ok=True)
    shutil.make_archive(str(base), "zip", root_dir=DIST, base_dir="AirBridge")
    total = sum(f.stat().st_size for f in APP.rglob("*") if f.is_file()) / 1e6
    print(f"built {APP}  ({total:.0f} MB unpacked)")
    print(f"built {zip_path}  ({zip_path.stat().st_size / 1e6:.0f} MB)")
    files = [zip_path]
    if iscc is None:
        print("no installer: Inno Setup was not found")
    else:
        files.append(build_installer(iscc))
        print(f"built {files[-1]}  ({files[-1].stat().st_size / 1e6:.0f} MB)")
    print(f"wrote {write_sums(files)}")


if __name__ == "__main__":
    main()
