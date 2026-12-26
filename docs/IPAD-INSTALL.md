# Installing the iPad app

AirBridge is not in the App Store. Apple lets you install such an app if it is signed with **your own Apple ID**.
The file on the [Releases](https://github.com/dynnx/AirBridge/releases) page, `AirBridge-…-unsigned.ipa`, is
unsigned on purpose: one of the tools below signs it for you.

| Way | You need | It lasts |
|---|---|---|
| [AltStore](#altstore) | a PC, a free Apple ID | 7 days, then a refresh; AltStore can do it over Wi-Fi |
| [SideStore](#sidestore) | a PC once, a free Apple ID | 7 days, then a refresh; SideStore does it on the iPad |
| [Sideloadly](#sideloadly) | a PC, a free Apple ID | 7 days, then a refresh |
| [Xcode](#xcode) | a Mac | 7 days with a free Apple ID |
| Any of these with a paid Apple developer account | Apple's yearly fee | about a year |
| [Safari page](SAFARI.md) | nothing | always, but without touch or sound, and with more delay |

Apple's rules for a free Apple ID: the app stops opening after **7 days**, and an iPad can have at most **three** such
apps at a time. AltStore or SideStore itself counts as one.

The app is for iPads. It does not install on an iPhone.

AltStore, SideStore and Sideloadly are made by other people, not by this project. They ask for your Apple ID and password to get a
certificate from Apple. If you would rather not use your main account, make a second Apple ID for this. Get the
tools only from their own sites: [altstore.io](https://altstore.io), [sidestore.io](https://sidestore.io) and [sideloadly.io](https://sideloadly.io).
Their windows change now and then; if a step looks different, their own guide is right.

## Before you start

1. Update the iPad to iPadOS 16 or newer.
2. Download `AirBridge-…-unsigned.ipa`. Do not unpack it.
3. Connect the iPad to the PC with a cable, unlock it and tap *Trust*.

## AltStore

1. Install *AltServer* for Windows from [altstore.io](https://altstore.io). Its guide says which version of iTunes and
   iCloud it needs; the ones from the Microsoft Store may not work with it.
2. Click the AltServer icon near the clock, choose *Install AltStore*, then your iPad, and sign in with your Apple ID.
3. On the iPad, do the [two permissions](#the-two-permissions) below.
4. Copy the `.ipa` to the iPad, for example with iCloud Drive.
5. Open AltStore on the iPad, choose *My Apps*, then **+**, and pick the file.

## SideStore

1. Follow the guide on [sidestore.io](https://sidestore.io). A PC is needed only this first time.
2. On the iPad, do the [two permissions](#the-two-permissions) below.
3. Copy the `.ipa` to the iPad, open SideStore, choose *My Apps*, then **+**, and pick the file.

## Sideloadly

1. Install Sideloadly from [sideloadly.io](https://sideloadly.io). It also says which iTunes it needs.
2. Start it, choose your iPad, and drag the `.ipa` into its window.
3. Enter your Apple ID and press **Start**.
4. On the iPad, do the [two permissions](#the-two-permissions) below.

## Xcode

1. On a Mac with a current Xcode, get the source and open `ipad-app/AirBridge.xcodeproj`.
2. Choose your Apple ID under *Signing & Capabilities → Team*. If Xcode says the bundle identifier is taken, change it to
   something of your own.
3. Connect the iPad, choose it at the top and press **Run**.
4. On the iPad, do the two permissions below, then press **Run** again.

Do not commit your team ID if you send a change to this project.

## The two permissions

iPadOS asks for these once:

1. ***Settings → Privacy & Security → Developer Mode***: turn it on. The iPad restarts. The switch only appears after a tool
   has tried to install an app.
2. ***Settings → General → VPN & Device Management***: tap your Apple ID and *Trust*.

When AirBridge first opens, also allow it to use the **local network**. Without that, the PC cannot find it over Wi-Fi.

This is what a new install shows:

<picture>
  <source media="(prefers-color-scheme: light)" srcset="ipad-start-light.png">
  <img src="ipad-start.png" width="480" alt="The iPad app on first start, with three steps and the button Add a PC">
</picture>

## Every 7 days

- **AltStore:** open it on the iPad while AltServer runs on a PC in the same network, and tap *Refresh All*. It also tries to do so by itself.
- **SideStore:** open it on the iPad and refresh there; no PC is needed.
- **Sideloadly:** install the same file again. It can also refresh by itself while its program runs on the PC.
- **Xcode:** press **Run** again.

Install over the old app and do not delete it first; then its pairing stays. Use the same Apple ID each time.

## Updating

Install the new `.ipa` the same way, over the old one. The PC and iPad apps have their own version
numbers. If one is too old for the other, AirBridge says which one to update.

## If it does not install

| Message | What helps |
|---|---|
| *Untrusted Developer* | The second permission above |
| *Unable to verify app* | The iPad must be online once, so Apple can check the signature |
| The app closes at once, or *is no longer available* | The 7 days are over: refresh it |
| *Maximum number of apps* | Remove one of the three sideloaded apps |
| The iPad is not listed | Unlock it, tap *Trust*, try another cable |
