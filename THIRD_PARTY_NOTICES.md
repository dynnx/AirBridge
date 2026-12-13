# Third-party software

AirBridge itself is MIT-licensed (see `LICENSE`). Release builds bundle, or the app uses at
run time, the following components under their own licenses.

| Component | Used for | License |
|---|---|---|
| [pyatv](https://github.com/postlund/pyatv) | HomeKit pairing, encrypted control channel, discovery | MIT |
| [PySide6 / Qt for Python](https://doc.qt.io/qtforpython-6/) | User interface | LGPL-3.0 |
| [GStreamer](https://gstreamer.freedesktop.org/) core, base and "bad" plugins (d3d11, nvcodec, videoparsers) | Screen capture and hardware encoding | LGPL-2.1-or-later |
| [GLib](https://gitlab.gnome.org/GNOME/glib) and the other libraries GStreamer depends on (libffi, pcre2, zlib, gettext/libintl, orc, …) | GStreamer runtime | LGPL-2.1-or-later and compatible permissive licenses |
| [cryptography](https://github.com/pyca/cryptography) | ChaCha20-Poly1305, key derivation | Apache-2.0 / BSD-3-Clause |
| [zeroconf](https://github.com/python-zeroconf/python-zeroconf) | mDNS discovery | LGPL-2.1-or-later |
| [srptools](https://github.com/idlesign/srptools) | SRP for HomeKit pairing | BSD-3-Clause |
| [Python](https://www.python.org/) runtime | Application runtime | PSF-2.0 |

The LGPL components are shipped as separate, replaceable DLLs (`_internal/PySide6`,
`runtime/bin`, `runtime/lib/gstreamer-1.0`); their source code is available from the projects
linked above and, for the exact Windows builds, from [MSYS2](https://packages.msys2.org/).

**Not bundled:** *Extend* mode uses the [Parsec Virtual Display Driver](https://github.com/nomi-san/parsec-vdd)
(proprietary freeware by Parsec Cloud, Inc.). AirBridge only downloads the official installer
from Parsec's servers when you ask it to, and verifies its checksum before running it.
*Extend over Moonlight* works with [Sunshine](https://github.com/LizardByte/Sunshine) (GPL-3.0) if you
have installed it; AirBridge contains none of its code and only sets one of its options.

AirPlay, Apple TV and HomeKit are trademarks of Apple Inc. AirBridge is an independent project
and is not affiliated with, endorsed by, or supported by Apple. It contains no Apple code and
does not implement FairPlay.
