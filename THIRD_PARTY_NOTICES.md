# Third-party software

AirBridge itself is MIT-licensed (see `LICENSE`). The Windows release bundles
the following components under their own licenses. The iPad app contains only AirBridge's own code and uses what is part of iPadOS.

| Component | Used for | License |
|---|---|---|
| [pyatv](https://github.com/postlund/pyatv) | HomeKit pairing, encrypted control channel, discovery | MIT |
| [PySide6 / Qt for Python](https://doc.qt.io/qtforpython-6/) | User interface | LGPL-3.0 |
| [Mesa](https://www.mesa3d.org/) llvmpipe with [LLVM](https://llvm.org/) (`opengl32sw.dll`, comes with Qt) | Drawing without a graphics driver | MIT; Apache-2.0 with LLVM exceptions |
| [OpenSSL](https://www.openssl.org/) | Part of Python and cryptography | Apache-2.0 |
| Microsoft Visual C++ runtime (`msvcp140*.dll`, `vcruntime140*.dll`) | Runtime of Python and Qt | Microsoft's redistribution terms |
| [GStreamer](https://gstreamer.freedesktop.org/) core, base and "bad" plugins (d3d11, nvcodec, amfcodec, qsv, mediafoundation, wasapi2, videoparsers, audioconvert, audioresample, audiobuffersplit and others) | Screen and sound capture, encoding | LGPL-2.1-or-later |
| [GCC runtime](https://gcc.gnu.org/) and [MinGW-w64](https://www.mingw-w64.org/) (libgcc, libstdc++, winpthreads) | Runtime of the libraries above | GPL-3.0 with the GCC Runtime Library Exception; MIT and other permissive licenses |
| [GLib](https://gitlab.gnome.org/GNOME/glib) and the other libraries GStreamer depends on (libffi, pcre2, zlib, gettext/libintl, orc, …) | GStreamer runtime | LGPL-2.1-or-later and compatible permissive licenses |
| [cryptography](https://github.com/pyca/cryptography) | ChaCha20-Poly1305, key derivation | Apache-2.0 / BSD-3-Clause |
| [zeroconf](https://github.com/python-zeroconf/python-zeroconf) | mDNS discovery | LGPL-2.1-or-later |
| [srptools](https://github.com/idlesign/srptools) | SRP for HomeKit pairing | BSD-3-Clause |
| Other Python packages that pyatv and AirBridge need (aiohttp, chacha20poly1305-reuseable, ifaddr, miniaudio, protobuf, pydantic, requests and more) | Networking and data formats | MIT, BSD, Apache-2.0, MPL-2.0 and similar; one folder each in `licenses/python` |
| [Python](https://www.python.org/) runtime | Application runtime | PSF-2.0 |

The LGPL components are shipped as separate, replaceable DLLs (`_internal/PySide6`,
`runtime/bin`, `runtime/lib/gstreamer-1.0`); their source code is available from the projects
linked above and, for the exact Windows builds, from [MSYS2](https://packages.msys2.org/).
AirBridge uses the unmodified builds from PyPI (PySide6) and MSYS2 (GStreamer and its libraries).
Licence texts are in the `licenses` folder of the release; the full LGPL-2.1, LGPL-3.0 and GPL-3.0 are also in [licenses](licenses).

**Video patents.** H.264 and HEVC are covered by patents in some countries, separately from the software licences above.
AirBridge ships no video encoder of its own: it uses the one in the graphics driver or in Windows. OpenH264, x264 and x265 are
not included.

**Not bundled:** extra screens use the [Parsec Virtual Display Driver](https://github.com/nomi-san/parsec-vdd)
(proprietary freeware by Parsec Cloud, Inc.). AirBridge only downloads the official installer
from Parsec's servers when you ask it to, and verifies its checksum before running it.
AirBridge contains no code from [Sunshine](https://github.com/LizardByte/Sunshine) (GPL-3.0) or Moonlight.

AirPlay, Apple TV and HomeKit are trademarks of Apple Inc. AirBridge is an independent project
and is not affiliated with, endorsed by, or supported by Apple. It contains no Apple code and
does not implement FairPlay.
