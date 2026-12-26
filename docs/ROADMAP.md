# Roadmap

No dates: this is a spare-time project. Votes and test reports on
[GitHub](https://github.com/dynnx/AirBridge/issues) move things up.

## Still to prove

The tests cover much of this with stand-ins: two simulated hours at 60 frames a second, a slow or broken network, a PC that
sleeps and wakes up, two graphics cards, AMD and Intel encoders, and the sizes and speeds of other iPads. A stand-in is not a
device, so what is missing is somebody who runs it. *Check my setup → Report how it runs* makes a report out of that.

- Reports from real AMD and Intel graphics, laptops with two graphics cards, and Windows 10
- An older iPad on iPadOS 16, an iPad mini, and a 120 Hz iPad Pro
- Two real hours at 1080p and 60 frames a second without a drop, over the cable and over good Wi-Fi
- Delay measured by filming both screens, so the number is real
- The clipboard and files between a real PC and a real iPad
- Sound on Apple TV: written and tested against a stand-in, off unless you switch it on. It needs a real TV to be proven
- The translations, read by people who speak the language

Pairing, touch input and the updater have been gone through as an attacker would, and what turned up is fixed (see
[the changes](../CHANGELOG.md)). An AI model did that, not a person who does it for a living, so another look is still welcome.

## Not planned for now

- **Signed Windows files:** a certificate costs money every year. Until then Windows may warn before the first start
- **HDR, and more work on 4K:** there is no hardware here to test it with
- **Android tablets as screens, and Linux or Mac as the sender:** large pieces of work; [the protocol](APP-PROTOCOL.md) is
  written down for anybody who wants to try

## Left out on purpose

- Accounts, a cloud relay, or use away from home
- Showing an iPhone's or iPad's screen on the PC: that needs Apple's protected technology
- Copy-protected video: it stays black
- App Store and paid versions
