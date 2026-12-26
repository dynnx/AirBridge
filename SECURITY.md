# Security

## Reporting a problem

Please report it privately: on GitHub, open the **Security** tab of this project and choose
[**Report a vulnerability**](https://github.com/dynnx/AirBridge/security/advisories/new). Do not open a public issue.

Say what an attacker needs (the same network? a paired device?), what they gain, and how to repeat it. Leave out real keys and
pairing files. This is a spare-time project without a promised response time or a reward, but security reports go first, and
you will be named in the notes if you like.

Fixes are made for the newest release only.

## What AirBridge is meant to protect

- **Only paired devices see the screen.** Over Wi-Fi, an iPad is paired once by comparing six digits; each has its own key.
- **Someone in the same network** can neither read nor change the picture, sound or input between the PC and the app
  (X25519, HKDF-SHA256, ChaCha20-Poly1305; the details are in [docs/APP-PROTOCOL.md](docs/APP-PROTOCOL.md)).
- **Control is a separate permission**, off by default for each iPad, and does not reach windows that run as administrator.
- **The clipboard and files** are separate permissions too, one for each direction and off by default. What is copied from a
  password manager that marks it as private is not sent. A file that arrives never replaces another and is never opened.
- **Updates** are installed only after you agree and only if their SHA-256 matches the one published with the release. That
  protects against a damaged or swapped download, not against somebody who controls the GitHub project. The files are not code-signed.

## What it does not protect against

- Programs already running as you on the PC, or somebody holding your unlocked iPad.
- Somebody watching the plain Safari page's traffic. It is not encrypted, and off by default.
- The cable: whoever can plug in and be trusted by your iPad or PC can use it.
- Somebody in your network disturbing or blocking the connection.
