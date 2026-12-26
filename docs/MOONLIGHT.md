# Moonlight on an Apple TV

AirPlay makes a TV hold every picture until a set moment, 40 to 150 ms after it was captured.
[Moonlight](https://moonlight-stream.org/), a free game-streaming app that also runs on Apple TV, shows each picture as soon as it
is decoded. Its PC half is [Sunshine](https://github.com/LizardByte/Sunshine), a separate free program.

**For an iPad you do not need this:** the AirBridge app has no such fixed delay.

## AirBridge 1.1

*Extend desktop → Send with: Moonlight* plugged in an extra screen and set one option in Sunshine, *Display Id*,
so that Sunshine sends that screen instead of the main one.

## AirBridge 2.2

The new window has no switch for this. To play on a TV with the least delay, use Sunshine and Moonlight on their own:

1. Install Sunshine on the PC and Moonlight on the TV.
2. Moonlight shows a PIN; type it on Sunshine's page at `https://localhost:47990`.
3. In Moonlight, choose the PC and then **Desktop**.

Good to know:

- Sunshine sends the main screen unless *Display Id* names another one that is present. If AirBridge 1.1 set it and you
  want the main screen every time, clear *Display Id* on Sunshine's *Audio/Video* page.
- Moonlight moves the PC's sound to the TV. *Play Audio on Host PC* in its settings keeps it on the PC.
- If you miss the old switch, say so in an [idea](https://github.com/dynnx/AirBridge/issues/new?template=idea.yml).
