# AirBridge

**Use your iPads and Apple TVs as extra screens for your Windows PC, or show them what is on it.**

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: light)" srcset="docs/screens-light.png">
    <img src="docs/screens.png" width="760" alt="The AirBridge window: devices on the left, the desk with every screen in the middle">
  </picture>
</p>

- **Several devices at once.** Each one gets an extra screen, the same picture as your PC, or just one window.
- **Cable or Wi-Fi.** Open the app on the iPad and it connects by itself.
- **More than a screen.** Touch, Apple Pencil with pressure, the iPad's keyboard and trackpad, and the PC's sound.
- **Quick.** Capture and encoding stay on the graphics card; nothing waits in a queue.
- **In your language.** English, German, Spanish, French, Italian, Portuguese (Brazil), Dutch, Polish, Japanese, Korean and
  Simplified Chinese. No native speaker has checked the translations yet; corrections are welcome.
- **Private.** No account, no cloud, no tracking. Free and open source.

> [!NOTE]
> AirBridge is young. It has been used on one PC with an NVIDIA card, one iPad and one Apple TV. See
> [what is not tested yet](#limits), and please [tell us how it runs on yours](https://github.com/dynnx/AirBridge/issues/new?template=works.yml).

## Install

### Windows

Open **PowerShell** and paste:

```powershell
irm https://raw.githubusercontent.com/dynnx/AirBridge/main/install.ps1 | iex
```

[The script](install.ps1) downloads the latest release (about 60 MB), checks it, installs it for your user and starts it.
It needs no administrator rights. Run it again to update; your settings and paired devices stay.

<details>
<summary>Without PowerShell, uninstall</summary>

**By hand.** Download `AirBridge-2.3.0-win64.zip` from [Releases](https://github.com/dynnx/AirBridge/releases), unpack it anywhere
and run `AirBridge.exe`. The files are not signed, so Windows may say *Windows protected your PC*: choose *More info → Run anyway*.
To check the download first, compare `Get-FileHash <file>` with `SHA256SUMS.txt`. With an empty folder named `data` next to
`AirBridge.exe`, the settings stay in that folder too.

**Uninstall.**

```powershell
irm https://raw.githubusercontent.com/dynnx/AirBridge/main/uninstall.ps1 | iex
```

This also deletes your settings; `$env:AIRBRIDGE_KEEP_DATA = '1'` keeps them. The display driver for extra
screens is listed separately in Windows as *Parsec Virtual Display Driver*.

</details>

### iPad

The app is not in the App Store. Download `AirBridge-2.4.0-unsigned.ipa` from [Releases](https://github.com/dynnx/AirBridge/releases)
and install it with AltStore, SideStore or Sideloadly, which sign it with your own Apple ID:
**[step-by-step guide](docs/IPAD-INSTALL.md)**. With a free Apple ID you have to refresh it every 7 days; that is Apple's rule.

It is an iPad app. It does not install on an iPhone.

No app? An iPad can also [open the picture in Safari](#cable-wi-fi-apple-tv-or-safari).

### Apple TV

Nothing to install.

## First connection

1. Start AirBridge on the PC. It checks the PC and offers to install what is missing, such as the display
   driver for extra screens.
2. Open AirBridge on the iPad.
   - **With a cable:** plug it in, tap *Trust*, then *Pair* in the app. (The PC needs *Apple Devices* from the Microsoft Store.)
   - **Over Wi-Fi:** choose *Add a device* on the PC, then the iPad, and type the six digits it shows. Once is enough.
3. Choose what to show, *Same as PC*, *Extra screen* or *One window*, and press **Connect**.
4. Drag the screens on the desk to where they really stand, so the mouse crosses over in the right place.

For an **Apple TV**, choose *Add a device*, pick the TV and type the code it shows, or its AirPlay password if it has one.

Next time, opening the iPad app is enough. AirBridge keeps running in the tray, near the clock.

<p align="center">
  <img src="docs/pairing.png" width="330" alt="Typing the iPad's six digits on the PC">
  &nbsp;
  <picture>
    <source media="(prefers-color-scheme: light)" srcset="docs/ipad-pcs-light.png">
    <img src="docs/ipad-pcs.png" width="400" alt="The iPad app: a list of your PCs, connected by cable or Wi-Fi">
  </picture>
</p>

<sub>The pictures show the real apps with example devices.</sub>

## What you need

| | |
|---|---|
| **PC** | Windows 10 or 11, 64-bit |
| **Graphics** | NVIDIA, AMD or Intel with a current driver. Without a usable one, AirBridge uses Windows' own encoder, which can be slower. |
| **iPad** | iPadOS 16 or newer |
| **Apple TV** | Apple TV 4K on the same network. Other AirPlay 2 receivers may work but are untested. |
| **Extra screens** | The free, signed [Parsec Virtual Display Driver](https://github.com/nomi-san/parsec-vdd). AirBridge offers to install it; that step needs an administrator. |
| **Cable** | *Apple Devices* from the Microsoft Store, or iTunes |

## Cable, Wi-Fi, Apple TV or Safari?

| | iPad app, cable | iPad app, Wi-Fi | Apple TV | Safari page |
|---|---|---|---|---|
| **Best for** | drawing, games, no Wi-Fi | everyday use | films, presentations | borrowed devices |
| **Delay** | lowest | low, depends on the Wi-Fi | fixed 40, 75 or 150 ms | highest |
| **Set up once** | tap *Trust* and *Pair* | type six digits | type the TV's code | turn it on, then scan a code each time |
| **Touch, Pencil, keyboard** | yes | yes | no | no |
| **Sound** | yes | yes | experimental | no |
| **Encrypted** | stays in the cable | yes | yes | only on its https page |

If the cable is plugged in, it is used; unplug it and the picture moves to Wi-Fi.
The Safari page is off until you allow it in *Settings*. [More about it](docs/SAFARI.md).

## Touch, Pencil, keyboard and sound

- **Touch and Pencil** are off until you allow them for that iPad on the PC. Fingers then work as Windows touch and the
  Pencil as a Windows pen with pressure and tilt.
- **Keyboards and trackpads** connected to the iPad control the PC under the same permission. The iPad app also has an on-screen keyboard.
- **Tap the top of the screen**, or anywhere with three fingers, for the bar with touch, keyboard, sound and disconnect.
- **Clipboard and files** can go both ways once you switch them on for that iPad on the PC, and in the app for what the PC
  sends. Copy on the PC and paste on the iPad; use *Share* in the bar for the other way. Files can be dropped on either side and
  land in *Downloads\AirBridge* or in the *Files* app. What password managers mark as private is left out.
- **Sound** plays the PC's sound on the iPad as well. For an Apple TV there is an experimental switch, not yet proven on a real one.
- Windows does not let programs like AirBridge control windows that run **as administrator**, or its permission prompts.

## If something does not work

Open **Check my setup** first. It tests graphics, driver, network, firewall and cable, and says what to do.

| What you see | What helps |
|---|---|
| **The iPad is not found, or cannot be reached** | Both must be on the same network. **Look at the iPad's Wi-Fi: it may have joined a phone's hotspot by itself.** Guest Wi-Fi and VPNs often keep devices apart too. The cable works in all these cases. |
| Still not found | On the iPad: *Settings → Privacy & Security → Local Network → AirBridge* must be on. |
| The cable is not noticed | Install *Apple Devices*, unlock the iPad, tap *Trust*, and keep the AirBridge app open. Some cables only charge. |
| The code is refused | Close the pairing screen on the iPad and open it again for a new code. |
| The iPad app no longer opens | Its 7 days are over. [Refresh it](docs/IPAD-INSTALL.md#every-7-days). |
| "Update AirBridge on the …" | The PC and iPad versions speak different versions of their protocol; update the one it names. (Windows 2.3.0 and iPad 2.4.0 belong together.) |
| The extra screen is empty | That is how a new screen looks. Drag a window onto it. |
| Stutter | Prefer the cable, or Ethernet for the PC and 5 GHz Wi-Fi. Then choose the picture *Fastest*. For a TV, choose a longer delay. |
| Blurry text | Choose the picture *Sharpest*. |
| A film stays black | Copy-protected video cannot be captured. That is by design. |
| The TV is not listed | Same network? You can also add it by its address (*Settings → Network* on the TV). |
| The TV does not answer | It may still be ending an earlier session; give it 30 seconds. |

Not solved? [Open an issue](https://github.com/dynnx/AirBridge/issues/new/choose). AirBridge can make a report for it with
names, addresses and keys removed; you see it before you share it.

It works? That helps too: *Check my setup → Report how it runs* sums up your graphics card, speed and delay,
without names or addresses, to post [here](https://github.com/dynnx/AirBridge/issues/new?template=works.yml) yourself.

## Privacy

- The picture goes straight from your PC to your device. There is no server in between, no account and no statistics.
- Over Wi-Fi the app's picture, sound and input are encrypted, with a separate key for each iPad. *Forget* one without affecting the others.
- The PC shows which devices can see your screen. *Pause* hides it without disconnecting.
- AirBridge goes online only to look for updates on GitHub, which you can switch off, and to fetch the display driver when you ask for it.
- The plain Safari page is **not** encrypted. Use it only on networks you trust.

Found a security problem? [Report it privately](SECURITY.md).

## Limits

**Tried on real devices:** an iPad (A16) that pairs, reconnects by itself and works as an extra screen over Wi-Fi, and a picture
on an Apple TV. All on one PC with an NVIDIA card, with earlier versions. The finished Windows app also passed its own
self-test on a laptop with Intel graphics, without a device.

**Not tested yet, or not enough:**

- On a real iPad: touch, Apple Pencil, sound, the cable, and switching between cable and Wi-Fi. They pass tests with a stand-in iPad.
- On real devices at all: the shared clipboard, files between the PC and the iPad, and the sound on an Apple TV
- Other iPads: older ones, 120 Hz ones, and iPadOS versions other than the newest
- Several real devices at once
- Intel graphics with a real device, PCs with only an AMD card, laptops with two graphics cards, and Windows 10
- The Safari page

On Wi-Fi the PC sometimes lowers the quality for a moment because the network cannot keep up, more often with the Apple TV.

**By design, for now:**

- Up to eight devices and four different pictures at once. In practice, the Wi-Fi decides.
- An Apple TV gets at most 1080p at 60 frames a second. Sound is an experiment that is off at first.
- It works in your own network or over a cable, not over the internet.
- It sends the PC's screen. It cannot show an iPhone's or iPad's screen on the PC.
- No HDR.

The [roadmap](docs/ROADMAP.md) says what may come next.

## More

- [Install the iPad app](docs/IPAD-INSTALL.md) · [Safari page](docs/SAFARI.md) · [Moonlight](docs/MOONLIGHT.md)
- [Build it yourself](docs/BUILDING.md) · [Contribute](CONTRIBUTING.md) · [Changes](CHANGELOG.md)
- How it works: [the PC and the iPad app](docs/APP-PROTOCOL.md), [AirPlay to a TV](docs/PROTOCOL.md)

[MIT licence](LICENSE). Bundled parts keep their own licences: [third-party notices](THIRD_PARTY_NOTICES.md).
Thanks to [pyatv](https://github.com/postlund/pyatv), [GStreamer](https://gstreamer.freedesktop.org/) and
[open-airplay](https://github.com/parsakhaz/open-airplay).

iPad, Apple TV, AirPlay and Apple Pencil are trademarks of Apple Inc. AirBridge is an independent project, not affiliated
with or endorsed by Apple, and not related to other products named Airbridge.
