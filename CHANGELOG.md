# Changes

## 2.3.0 (2026-12-26)

The files are Windows 2.3.0 and iPad 2.4.0. The clipboard, files and sound on an Apple TV have passed tests with stand-ins, but have
never run on a real iPad or Apple TV.

**New**

- Shared clipboard, for text and pictures, and files in both directions between the PC and the iPad app. Off until you
  switch it on for an iPad, with one switch per direction on the PC and one in the app. Needs Windows 2.3.0 and iPad 2.4.0
- **Experimental:** the PC's sound on an Apple TV, switched on per TV. It has never been tried on a real one: if the TV does
  not accept it, or keeps ending the picture because of it, the picture goes on without
- *Check my setup* can sum up how the picture ran: speed, delay, interruptions and graphics card, without names or addresses,
  for you to post on GitHub if you like
- Seven more languages in both apps: Italian, Portuguese (Brazil), Dutch, Polish, Japanese, Korean and Simplified Chinese.
  No native speaker has checked them yet

**Safer** (after going through pairing, input and updates as an attacker would)

- An iPad that is paired again has to be allowed again to control the PC. Before, another iPad that used the
  same id could take over that permission, and over the cable the PC did not even ask. It now also says so when one is paired by cable.
- A window title or a device's name that looks like HTML is shown as text. Before, Windows could be made to contact a stranger's server.
- The driver's installer is checked once more right before it is started as administrator, and a command that a
  program left for every command window no longer runs along when AirBridge changes the firewall as administrator
- Guessing the code of the Safari page takes longer after each round of wrong ones
- The iPad app takes only small messages from a PC that has not proved itself yet
- `install.ps1` and `uninstall.ps1` refuse a folder like Downloads, whose other files they would have deleted

**Fixed**

- Some Intel graphics drivers (Core Ultra and Arc, 32.0.101.8000 to 9032) damage the memory of the capture helper as soon as
  Intel's encoder is looked at, so the picture sometimes did not start or ended. AirBridge now uses Windows' own way to the
  same chip with them; a newer driver removes the cause. A helper that crashes is started again by itself, an encoder that
  crashes is remembered and left alone, and the self-test says so
- Sound for an Apple TV that is switched off and on again quickly gets another try
- In a row of choices a long text gets the room that shorter ones do not need, instead of being cut off
- `AirBridge.exe` shows its version under *Properties → Details*
- Quitting while AirBridge still looks for encoders or updates no longer ends in a crash

## 2.2.0

The first version with the new window, several devices at once and a much larger iPad app. The files are
Windows 2.2.0 and iPad 2.3.2. AMD, Intel and 120 Hz support is new and has been tried on little or no real hardware.

**New on the PC**

- Several iPads and TVs at the same time, each with its own choices: same as the PC, an extra screen, or one window
- A new window: your devices, a desk where you drag the screens to where they stand, and *Check my setup*
- Three pictures to choose from, *Fastest*, *Balanced* and *Sharpest*, with the exact values under *Advanced*
- iPads are paired with a six-digit code, so the cable is no longer needed the first time
- AMD and Intel encoders, and a slower one that works without either
- Up to 120 frames a second, and HEVC where both sides can
- Devices connect again by themselves, and the choices for each are remembered
- Pause, keyboard shortcuts, and light and dark appearance
- A notice when there is a new version on GitHub, and a report for issues without private details

**New on the iPad**

- Touch, Apple Pencil with pressure, keyboard and trackpad, each iPad only after you allow it
- The PC's sound
- A list of your PCs, automatic reconnecting, and a change between cable and Wi-Fi without starting again
- Extra screens in the iPad's own size that turn with it
- A bar with touch, keyboard, sound and disconnect: tap the top of the screen, or anywhere with three fingers

**Changed**

- iPads from the earlier test versions have to be paired once more. Paired TVs are kept.
- The Safari page is off until you allow it in *Settings*.
- The PC and iPad apps have their own version numbers. They work together as long as neither asks for an update.
- The window has no Moonlight switch any more. [What to do instead](docs/MOONLIGHT.md)

## 1.2 and 1.3 (not published)

- The PC's screen on an iPad: first as a page in Safari, then with an app of its own over the cable and Wi-Fi

## 1.1.0 (2026-12-12)

- Extend the desktop over Moonlight, with less delay than AirPlay
- Fixed a possible crash when an extra screen was stopped and started quickly
- Opening a new version while an old one runs offers to restart it

## 1.0.1 (2026-12-12)

- Smooth video on Apple TV: every frame is stamped on the TV's own clock, ahead of time
- A choice of delay: 40, 75 or 150 ms
- The installer no longer needs administrator rights or a firewall rule

## 1.0.0 (2026-12-12)

- Mirror the PC's screen to an Apple TV, or use the TV as an extra screen
