# Building AirBridge

## Run it from source

Windows 10 or 11, Python 3.12 and Git:

```powershell
git clone https://github.com/dynnx/AirBridge
cd AirBridge
py -3.12 -m venv .venv
.venv\Scripts\pip install -r requirements-dev.txt
.venv\Scripts\python -m unittest discover -s tests     # needs no device, graphics card or network
```

Sending a picture also needs the capture helper, a small C program:

```powershell
scripts\setup_toolchain.ps1          # MSYS2, GCC and GStreamer in _toolchain\, about 4 GB
native\build.ps1                     # native\build\airbridge-capture.exe
.venv\Scripts\python -m airbridge
```

Set `AIRBRIDGE_HOME` to another folder to leave your real settings alone while you experiment.

## How it fits together

```
desktop or window ─► airbridge-capture.exe ─► airbridge (Python) ─┬─► iPad app, cable or Wi-Fi
                     GStreamer: capture,       sessions, pairing,  ├─► Apple TV, AirPlay
                     scale, hardware encoder   encryption          └─► Safari page
```

| Where | What |
|---|---|
| `airbridge/app/` | the window and tray icon (PySide6) |
| `airbridge/sessions.py`, `pool.py` | one session for each device; equal pictures share an encoder |
| `airbridge/capture.py`, `encoders.py` | GStreamer pipelines and the choice of encoder |
| `airbridge/ipad/` | connection to the iPad app, and the Safari page |
| `airbridge/sender/` | AirPlay |
| `airbridge/control.py` | touch, pen and keyboard from the iPad |
| `airbridge/vdisplay.py`, `displays.py` | extra screens |
| `native/capture/` | the capture helper |
| `ipad-app/` | the iPad app (Swift) |

The two protocols are described in [APP-PROTOCOL.md](APP-PROTOCOL.md) and [PROTOCOL.md](PROTOCOL.md).

## The iPad app

On a Mac, open `ipad-app/AirBridge.xcodeproj` in Xcode and follow [IPAD-INSTALL.md](IPAD-INSTALL.md#xcode).
Without a Mac, the *iPad app* workflow on GitHub builds an unsigned `.ipa` from your fork.

An unsigned `.ipa` on a Mac, and the checks that need no iPad:

```sh
cd ipad-app
xcodebuild -project AirBridge.xcodeproj -scheme AirBridge -configuration Release -destination 'generic/platform=iOS' \
  -derivedDataPath build CODE_SIGNING_ALLOWED=NO build
mkdir Payload && cp -R build/Build/Products/Release-iphoneos/AirBridge.app Payload/
zip -qry AirBridge-unsigned.ipa Payload

swiftc AirBridge/Core/{Crypto,Sharing}.swift Tests/VectorCheck/main.swift -o /tmp/vectorcheck && /tmp/vectorcheck ../docs/protocol-vectors.json
swiftc AirBridge/UI/FingerTracker.swift AirBridge/UI/BarRules.swift Tests/BarCheck/main.swift -o /tmp/barcheck && /tmp/barcheck
```

## The release files

```powershell
.venv\Scripts\python scripts\build_release.py
```

This writes to `dist\`: the zip, `SHA256SUMS.txt` and, if [Inno Setup](https://jrsoftware.org/isinfo.php) 6.3 or newer is
installed, the setup program. Only the GStreamer plugins listed in the script are included; add a plugin there when a
pipeline starts to use it.

To publish a version:

1. Set `__version__` in `airbridge/__init__.py` (Windows) or `MARKETING_VERSION` in the Xcode project (iPad), and describe the version in `CHANGELOG.md`.
2. Push a tag with the Windows version, such as `v2.2.0`; the app compares it with its own version to find updates.
   Then start the *Release* workflow by hand on that tag. It runs the tests, builds the Windows files and the `.ipa` from the
   public source, and leaves them as a **draft pre-release**.
3. Download the files, check them against `SHA256SUMS.txt`, try them, then publish the draft.
