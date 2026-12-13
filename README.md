# AirBridge

**Mirror your Windows screen to an Apple TV — or use the TV as an extra wireless monitor — with
the shortest delay the hardware allows.**

AirBridge is a small tray app for Windows that speaks AirPlay 2 screen mirroring. It grabs the
desktop on the GPU, encodes it with the graphics card's hardware encoder and sends it straight to
the TV: about **1.3 ms** from grabbing a frame to having it encrypted and on its way, at a steady
**60 fps**. The TV is asked to show each frame 75 ms after it was captured — or 40 ms, if your
network is up to it.

<p align="center">
  <img src="docs/mirror-live.png" width="330" alt="AirBridge mirroring a desktop to an Apple TV">
  &nbsp;&nbsp;
  <img src="docs/extend-live.png" width="330" alt="AirBridge using the TV as an extra display">
</p>

- **Mirror** – the TV shows what your monitor shows.
- **Extend** – the TV becomes a second screen you can drag windows onto, over AirPlay or, with
  even less delay, [over Moonlight](#even-less-delay-extend-over-moonlight).
- **Fast** – GPU capture → GPU scale → hardware H.264, nothing queued anywhere, 1 ms pacing.
- **Adaptive** – if the network falls behind, the bitrate drops within a second and recovers later.
- **Out of the way** – lives in the system tray; pairing is remembered; optional start with Windows.
- **Open** – MIT licensed, no Apple code, no FairPlay.

## Install

Open **PowerShell** and paste:

```powershell
irm https://raw.githubusercontent.com/dynnx/AirBridge/main/install.ps1 | iex
```

That downloads the latest release (≈60 MB), checks its SHA-256, unpacks it to
`%LOCALAPPDATA%\Programs\AirBridge`, adds Desktop and Start-menu shortcuts and starts the app.
It needs no administrator rights, and nothing else has to be installed — Python and GStreamer
are bundled. [The script](install.ps1) is about a hundred lines; read it first if you like.

<details>
<summary>Firewall question, manual install, uninstall</summary>

**Firewall.** The first time AirBridge looks for TVs, Windows may ask whether it may use the
network. Either answer is fine: with an Apple TV 4K everything AirBridge does is outgoing. Only
older receivers, which ask the PC for the time, need to get through; AirBridge notices that and
offers an **Allow** button.

**Manual install.** Download `AirBridge-…-win64.zip` from
[Releases](https://github.com/dynnx/AirBridge/releases), unpack it anywhere and run
`AirBridge.exe`. The app is not code-signed, so SmartScreen may show "Windows protected your PC"
the first time: *More info → Run anyway*.

**Uninstall.**

```powershell
irm https://raw.githubusercontent.com/dynnx/AirBridge/main/uninstall.ps1 | iex
```

</details>

### Requirements

| | |
|---|---|
| **PC** | Windows 10 or 11, 64-bit |
| **Graphics** | An NVIDIA card with a current driver (AirBridge uses its NVENC encoder). AMD and Intel encoders are not wired up yet. |
| **Receiver** | Apple TV 4K on the same network. Developed against tvOS 27; other AirPlay 2 receivers are listed but untested. |
| **Extend mode** | A virtual display driver — AirBridge offers to install the free, signed [Parsec Virtual Display Driver](https://github.com/nomi-san/parsec-vdd) when you first choose Extend. |
| **Extend over Moonlight** | Optional: [Sunshine](https://github.com/LizardByte/Sunshine) on the PC and the free [Moonlight](https://moonlight-stream.org/) app on the TV. |

So far AirBridge has been run on one PC (Windows 11, GeForce card) with one Apple TV 4K. Reports
from other setups are welcome.

## Using it

AirBridge sits in the system tray, near the clock. **Click the icon** to open the window;
right-click it for quick actions. Closing the window keeps it running.

1. **Pick your TV.** It is found automatically (*Add by IP…* if it is not listed).
2. **Pair, once.** Type the 4-digit code the TV shows. If the TV has *Settings → AirPlay and
   HomeKit → Require Password* switched on it shows no code — enter that password instead.
   Pairing is remembered; the password is stored encrypted with Windows DPAPI.
3. **Choose a mode and press Start.**
   - *Mirror screen* shows your monitor on the TV.
   - *Extend desktop* adds the TV as another screen. It starts out empty — drag a window across,
     or move the mouse over the edge AirBridge tells you about. Arrange it under
     *Windows Settings → System → Display*.
4. **Picture** (optional): 720p / 1080p, 30 / 60 fps, TV delay, encoder preset, bitrate. On
   Ethernet or good Wi-Fi, *1080p · 60 fps · 20 Mbit/s · Fastest* is the sweet spot. Try
   *TV delay: Lowest* for mouse work and games, *Smoothest* for video on busy Wi-Fi.

<p align="center">
  <img src="docs/mirror-ready.png" width="300" alt="Ready to mirror">
  &nbsp;&nbsp;
  <img src="docs/picture-settings.png" width="300" alt="Picture settings">
</p>

While live, the window shows frames per second, the real bitrate and the *encode delay* — the
time from grabbing a frame to handing its encrypted bytes to the network.

## Even less delay: Extend over Moonlight

AirPlay makes the TV hold every frame until a set moment. [Moonlight](https://moonlight-stream.org/),
a free game-streaming app that also runs on Apple TV, shows each frame as soon as it is decoded.
Its PC half is [Sunshine](https://github.com/LizardByte/Sunshine). On its own it sends your *main*
screen; AirBridge adds the missing piece, an extra screen for it to send.

<p align="center">
  <img src="docs/extend-moonlight.png" width="300" alt="Extending the desktop over Moonlight">
</p>

1. Install Sunshine on the PC and Moonlight on the TV, and pair them (Moonlight shows a PIN, you
   type it on Sunshine's page at `https://localhost:47990`).
2. In AirBridge choose *Extend desktop* → *Send with: Moonlight* and press **Start**. The first
   time, AirBridge sets one option in Sunshine, *Display Id*, and restarts it; Windows
   asks for permission.
3. On the TV, open Moonlight, pick the PC and choose **Desktop**.

Good to know:

- Press Start *before* connecting. A device that is already connected keeps your main screen.
- While AirBridge's extra screen is off, Moonlight shows the main screen as it always did.
- Moonlight moves the PC's sound to the TV. *Play Audio on Host PC* in its settings keeps it here.
- Resolution, bitrate and frame pacing are set in Moonlight; pick the same resolution in both.
- To undo the setting, clear *Display Id* on Sunshine's *Audio/Video* page.

## Speed

Measured at 1080p60 on a desktop PC with a current NVIDIA card:

| Stage | Time |
|---|---|
| Desktop grab → GPU scale → NVENC H.264 → bytes in the app | ≈ 1.2 ms |
| Encrypt + hand to the network | ≈ 0.1 ms |
| Frame pacing | 60 fps |

Frames never leave the GPU between the desktop and the encoder, and nothing is queued in the app.

What you see on the TV is a deliberate, constant delay on top: every frame carries the moment it
is due, 40, 75 or 150 ms after it was captured (*Picture → TV delay*). That window has to cover
the network hop and the TV's decoding; a frame that misses it is a stutter. So use Ethernet (or
5 GHz Wi-Fi) for both the PC and the Apple TV if you can, and then the lowest setting. Some TVs
add their own picture processing — *game mode* turns that off. A few things that turned out to
matter are written down in [docs/PROTOCOL.md](docs/PROTOCOL.md#5-latency-notes).

## If something does not work

| Symptom | What to do |
|---|---|
| TV not in the list | Same network? Press ⟳, or *Add by IP…* (Apple TV: *Settings → Network*). |
| "Code or password was not accepted" | Re-check the code (leading zeros count). No code on the TV → it wants the AirPlay password. |
| "This Apple TV requires its AirPlay password" | *Require Password* was switched on after pairing — enter it once. |
| "Windows Firewall is stopping the TV…" | Older receivers only (see *Install*). Press **Allow**; Windows asks for permission once. The TV may then need up to half a minute before it answers again; AirBridge waits for it. |
| "Waiting for … to respond" | The TV is busy finishing an earlier session, or asleep. It normally answers within 30 s. |
| Stops right after starting | Another device may be AirPlaying to the TV. |
| Blurry or blocky picture | Raise the bitrate under *Picture*; 20 Mbit/s is a good start for 1080p60. |
| Stutter | *Picture → TV delay: Smoothest*, then a lower bitrate or 720p; prefer Ethernet. |
| Extend shows only a wallpaper | That is the new, empty screen — drag a window onto it. |
| Moonlight shows the main screen | It connected before the extra screen was there. End the session on the TV, then choose *Desktop* again. |
| "No NVIDIA encoder" | See *Requirements*. |

Log file: `%LOCALAPPDATA%\AirBridge\airbridge.log` (settings and the pairing live next to it).
`AirBridge.exe --selftest` writes `selftest.json` there: capture, packet sealing and a short real
session.

## What it is — and is not

- **Sender only.** AirBridge sends this PC's screen *to* AirPlay receivers. Receiving AirPlay
  *from* an iPhone, iPad or Mac needs Apple's FairPlay, which is deliberately not implemented.
- **Video only** for now — sound keeps playing on the PC.
- **H.264 up to 1080p60.**
- It relies on ordinary HomeKit pairing with *your own* devices; it does not bypass any
  protection and cannot connect to a TV you cannot pair with.

## How it works

```
desktop ──DXGI duplication──► GPU scale/convert ──► NVENC ──► airbridge-capture.exe  (C, GStreamer)
                                                                   │ framed records over a pipe
                                                                   ▼
Apple TV ◄── ChaCha20-Poly1305 frames over TCP ◄── airbridge (Python): pairing · session · timing
```

- **Pairing and control** – HomeKit pair-setup / pair-verify (through
  [pyatv](https://github.com/postlund/pyatv)), an encrypted RTSP control channel, HTTP digest
  when the TV has a password, and the mirror `SETUP` sequence for stream type 110.
- **Timing** – every frame is stamped, on the TV's own clock, with the moment it is due.
- **Video** – each frame is a 128-byte clear header plus H.264 NAL units sealed with
  ChaCha20-Poly1305 under a key derived from the pairing session.
- **Extend** – a virtual monitor is plugged in while the session runs, captured like any other
  screen and unplugged afterwards. Over Moonlight, Sunshine does the capturing and sending.

The details — the exact packet layout, how to learn the TV's clock, what the TV does when
something is off — are in **[docs/PROTOCOL.md](docs/PROTOCOL.md)**. They took a while to find
and may save you the trouble. Thanks to [open-airplay](https://github.com/parsakhaz/open-airplay),
whose notes cracked the timing part.

## Building from source

```powershell
git clone https://github.com/dynnx/AirBridge
cd AirBridge
py -3.12 -m venv .venv
.venv\Scripts\pip install -r requirements-dev.txt
scripts\setup_toolchain.ps1          # private MSYS2 + GStreamer + gcc under _toolchain\ (≈4 GB)
native\build.ps1                     # builds native\build\airbridge-capture.exe
.venv\Scripts\python -m airbridge    # run the app
```

```
airbridge/            Python package
  app/                PySide6 tray UI
  sender/             pairing, session, mirror stream, timing, streamer
  capture.py          GStreamer pipelines + the helper process
  manager.py          mirror / extend sessions
  vdisplay.py         virtual display driver control
  sunshine.py         Extend over Moonlight: points Sunshine at the extra screen
  firewall.py         a Windows Firewall rule, for older receivers
native/capture/       airbridge-capture.c – capture + hardware encode helper
scripts/              stream.py, pair.py, capture_test.py, probe_cipher.py, build_release.py …
tests/                wire-format tests (no TV, GPU or network needed)
```

```powershell
.venv\Scripts\python -m unittest discover -s tests -v          # tests
.venv\Scripts\python scripts\capture_test.py --secs 5          # capture + encode only
.venv\Scripts\python scripts\stream.py 192.168.1.50 --secs 20  # mirror without the UI
.venv\Scripts\python scripts\build_release.py                  # dist\AirBridge-<version>-win64.zip
```

Contributions are welcome — other hardware encoders (AMD, Intel), audio and HEVC are the
obvious next steps.

## License

[MIT](LICENSE). Bundled third-party components keep their own licenses, see
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

AirPlay, Apple TV and HomeKit are trademarks of Apple Inc. AirBridge is an independent project,
not affiliated with or endorsed by Apple.
