# Contributing

Thank you for helping. The most useful thing right now needs no code: tell us
[how AirBridge runs on your hardware](https://github.com/dynnx/AirBridge/issues/new?template=works.yml), above all with AMD or
Intel graphics, Windows 10, or an older or 120 Hz iPad.

## Changing something

1. For anything larger than a fix, open an [idea](https://github.com/dynnx/AirBridge/issues/new?template=idea.yml) first,
   so nobody works for nothing. The [roadmap](docs/ROADMAP.md) lists what is planned and what is left out on purpose.
2. Set up the project as in [docs/BUILDING.md](docs/BUILDING.md). For Python-only changes, the first part is enough.
3. Keep the change small, and add a test where one is possible. Tests must run without a TV, iPad, graphics card or network.
4. Run `.venv\Scripts\python -m unittest discover -s tests` and open a pull request. Say what you tried on real hardware and what you did not.

## Style

- Python 3.12, typed, lines up to 110 characters. Comments say why, not what.
- Text for people is plain: "iPad" and "PC", not "sink" and "host". In Python it goes through `tr("…")`, so it can be translated.
- Swift: iPadOS 16, no packages.
- The messages between the PC and the iPad are described in [docs/APP-PROTOCOL.md](docs/APP-PROTOCOL.md). Change the document
  and both sides together.
- No new dependency without a good reason; its licence must fit [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Translations

Texts are in `airbridge/locales/<language>.json`, with the English text as the key. Keep `{placeholders}` as they are.
The iPad app's texts are in `ipad-app/AirBridge/Localizable.xcstrings`. After a change of texts, `python scripts/extract_texts.py --update de`
adds the new ones to a file, and `python scripts/check_layout.py de` lists what no longer fits. The tests want every language complete.

## Keep private things out

Before you push, look for names, IP addresses, device ids, keys, pairing files and your Apple team ID
(`DEVELOPMENT_TEAM` in the Xcode project). Screenshots count too.

Security problems do not belong in issues or pull requests: see [SECURITY.md](SECURITY.md).

Contributions are under the project's [MIT licence](LICENSE). Do not add Apple code, FairPlay or anything that
gets around copy protection.
