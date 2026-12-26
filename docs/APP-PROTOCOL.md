# How AirBridge on the PC talks to the AirBridge app (version 2)

The app listens; the PC connects. All integers are little endian unless noted.

| Way in | Where the app listens | Protection |
|---|---|---|
| USB cable | port 47810 on the iPad's own loopback address (reached through Apple's usbmux service) | ChaCha20-Poly1305; pairing over the cable is plain |
| Wi-Fi | port 47811, announced with Bonjour as `_airbridge._tcp` | ChaCha20-Poly1305 |

Bonjour: service name = the iPad's name, TXT `id=<app id>`, `v=2`. Announcing needs the Local Network
permission; accepting connections does not, so the PC also remembers each iPad's last address.

**Ids.** The app id is a random UUID (lower-case text), made at first start. The PC id is 16 random bytes.

## Opening a connection: the first four bytes

### `ABW2` - a paired PC, over Wi-Fi **and** over the cable
    PC -> app   "ABW2" + PC id (16) + PC public key (32)
    app -> PC   u8 1 + app public key (32)        or   u8 0 and close: this PC is not known
    shared      X25519(own private key, other public key); an all-zero result is refused
    keys        HKDF-SHA256(ikm = shared + secret, salt = PC public key + app public key, length 32)
                info "airbridge 2 pc to app" and "airbridge 2 app to pc"
Then encrypted records. Both X25519 keys are new for each connection, so a secret that leaks later does not
open old recordings. Each side's first message is HELLO, sent at once. Opening it proves that the other side knows
the secret; before that neither side acts on anything, shows or sends video, or takes input.

### `ABC2` - pairing over the cable
Used only by a PC that has no secret for this iPad, or whose `ABW2` over the cable was answered with 0. Plain
messages: PC -> app "ABC2" then HELLO; app -> PC HELLO. The app asks the person "Pair with <PC name>?" and sends
PAIR_OK on yes, or closes on no (and does not ask again for that PC until the cable was unplugged or its pairing
screen is opened). Only after PAIR_OK does the PC send SECRET (32 random bytes); the app stores it under the PC id,
answers SECRET_STORED, and the PC stores it too. The connection closes and an ordinary `ABW2` one follows over
the cable. Nothing else is accepted on an `ABC2` connection: no video, no input. A PC id that the app already knows
is asked about in the same way, never replaced silently. One question at a time: the app closes other `ABC2` connections
meanwhile, and after a "no" it closes those of every PC until the cable was unplugged or the pairing screen is opened.

### `ABP2` - pairing over Wi-Fi with a code
The iPad invents the code and shows it; the person types it on the PC; each side then proves to the other that it
knows the code without revealing it (the numeric scheme of Bluetooth "Passkey Entry": 20 rounds of
commit and reveal, one bit each). Somebody in the network has one chance in a million to guess it. Somebody between the two devices, who can use what a failed attempt with one gives away
against the other, has about 1 in 50,000 per typed code, as long as **no code is typed twice**. The PC therefore refuses a
code that was tried in the last 10 minutes, also after its pairing window was closed, without sending anything ("wait for
the new code on the iPad"), and the app never repeats one while its pairing screen is open.

    PC -> app   "ABP2" + PC public key (32)
    app -> PC   u8 1 + app public key (32)        or   u8 0 and close: not in pairing mode, or busy
                The app makes a new random code 000000-999999 for every attempt and shows it. The PC waits for
                the person. The app closes after 180 s.
    then for i = 0 .. 19, with bit = (code >> i) & 1 as one byte (0 or 1) and new 32-byte random nonces each round
    PC -> app   Cp = HMAC-SHA256(key = Np, "ABP2 pc"  + PC public key + app public key + u8 i + u8 bit)
    app -> PC   Ca = HMAC-SHA256(key = Na, "ABP2 app" + PC public key + app public key + u8 i + u8 bit)
    PC -> app   Np (32)      the app checks Cp with its own bit; wrong: closes at once, without sending Na
    app -> PC   Na (32)      the PC checks Ca in the same way; wrong: closes at once
    shared      X25519(own private key, other public key); an all-zero result is refused
    salt        SHA-256("ABP2" + PC public key + app public key)
    secret      HKDF-SHA256(shared, salt, info "airbridge 2 pair secret", 32)
    keys        HKDF-SHA256(shared, salt, info "airbridge 2 pair pc to app" / "airbridge 2 pair app to pc", 32)

Encrypted records follow; each side's first message is HELLO. The app then sends PAIR_OK, the PC stores the secret and
answers PAIR_OK, and the app stores it and shows "Paired with <PC name>". The connection closes and an ordinary `ABW2`
one follows. A code is good for one attempt: after a wrong one the connection is closed, the PC connects again and the
iPad shows a new code. After 5 failed attempts the app leaves pairing mode. X25519 keys are new for each attempt. The app
is in pairing mode only while its pairing screen is open; one attempt at a time.

### Limits
Before a connection has proved itself the app gives it 10 s (ABP2: 180 s, ABC2: until the person answers), accepts at most
two such connections per address and six in all on Wi-Fi, and counts the cable separately.

### Encrypted records
`u32 length` + ChaCha20-Poly1305 ciphertext and 16-byte tag. Associated data = the 4 length bytes, nonce =
4 zero bytes + u64 record counter (per direction, from 0). One record holds exactly one message. Length is
32 to 16 MiB, for the first record from the PC and all from the app at most 64 KiB. A record that cannot be opened ends the connection.

## Messages
Same layout in both directions: `u32 payload length, u8 type, u8 flags, u16 0, u64 time` + payload.
Unknown types are skipped. JSON is UTF-8; unknown fields are ignored. Input payloads are at most 64 KiB.

| Type | Name | From | Payload |
|---|---|---|---|
| 1 | CONFIG | PC | u16 width, height, fps, codec (0 = H.264, 1 = HEVC) + avcC / hvcC record |
| 2 | FRAME | PC | one access unit, NAL units with 4-byte lengths; flag 1 = key frame; time = capture time in us |
| 3 | PING | both | empty, once a second when there is nothing else; 6 s of silence ends the connection |
| 5 | AUDIO | PC | 48 kHz stereo signed 16-bit PCM, 10 ms; time = capture time in us |
| 7 | END | PC | JSON `{"reason": "stopped" / "paused" / "replaced" / "quit", "text": "..."}`: the picture ends, the connection stays |
| 16 | HELLO | both | JSON, below |
| 17 | SECRET | PC | 32 bytes; ABC2 only |
| 18 | PAIR_OK | both | empty; ABP2 and ABC2 only |
| 19 | STATE | PC | JSON `{"live": bool, "show": "mirror/extend/window", "touch": bool, "sound": bool, "title": "...", "accepts": bool}`; sent on every change. `touch` = input is allowed, `accepts` = the clipboard and files from the app are |
| 32 | SHOWN | app | empty; time = capture time of a frame just shown (about 10 a second) |
| 33 | NEED_KEY | app | empty; the decoder needs a key frame |
| 34 | SECRET_STORED | app | empty |
| 35 | REQUEST | app | JSON `{"action": "start" / "stop" / "set", "sound": bool}` |
| 36 | TOUCH | app | u8 count, then per finger: u8 id 0-9, u8 phase (0 down, 1 move or still, 2 up, 3 cancelled), u16 x, u16 y. Every message lists **all** fingers on the glass plus those just lifted |
| 37 | PEN | app | u8 phase (0 down, 1 move, 2 up, 3 hover, 4 left), u8 buttons (1 barrel, 2 eraser), u16 x, u16 y, u16 pressure 0-1024, i8 tilt x, i8 tilt y in degrees |
| 38 | POINTER | app | u8 buttons held (1 left, 2 right, 4 middle), u8 0, u16 x, u16 y |
| 39 | SCROLL | app | i16 dx, i16 dy in 1/120 wheel notches (positive dy = wheel up, dx = right), u16 x, u16 y |
| 40 | KEY | app | u16 USB HID usage (keyboard page 7), u8 1 = down / 0 = up |
| 41 | TEXT | app | UTF-8 text from the on-screen keyboard |
| 42 | SIZE | app | JSON `{"width": px, "height": px}`: the iPad was rotated or its window changed |
| 48 to 52 | OFFER, GOT, CHUNK, CANCEL, ACCEPTS | see below | [clipboard and files](#clipboard-and-files) |

x and y run from 0 to 65535 across the **picture** (not the glass, which may have black bars).

**Held input is repeated.** While anything is held the app sends it again at least every 0.5 s, even if nothing
changed: TOUCH with phase 1 (every 50 ms), PEN with phase 1 or 3, POINTER with the same buttons, KEY with 1 = down.
The PC releases everything after 1.5 s without an input message; PING does not count. A repeated KEY "down" means
"still held", never a second press: the PC makes the typing repeat itself.

HELLO from the app: `{"v": 2, "app": "2.2.0", "id": "<app id>", "name": "...", "model": "iPad15,7",
"width": 2360, "height": 1640, "fps": 60, "hevc": true, "address": "192.168.1.20", "share": 1}`
(size in pixels as held now; fps = the screen's maximum; address = its Wi-Fi IPv4 address or "").
HELLO from the PC: `{"v": 2, "app": "2.2.0", "id": "<PC id, 32 hex digits>", "name": "DESKTOP-1", "share": 1}`.
If `v` differs, the side that is newer says so to the person ("Update AirBridge on the ...") and stays idle.

A connection stays open while the app is open, also without a picture: that is how the PC knows that an iPad
is ready and how the iPad can ask for a picture. An app may hold connections to several PCs but shows one.
If both ways exist for the same PC, the cable wins: the PC opens the cable connection, moves the picture to it,
then closes the Wi-Fi one.

## Clipboard and files
Newer than the rest of version 2. A side that knows it puts `"share": 1` into its HELLO; the types 48 to 52 are sent only if
both did, so older versions on either side go on working and never see them. Only on `ABW2` connections, never while pairing.

| Type | Name | From | Payload |
|---|---|---|---|
| 48 | OFFER | both | JSON `{"id": n, "kind": "text" / "image" / "file", "size": bytes, "name": "..."}` |
| 49 | GOT | both | u32 id, u64 bytes received so far |
| 50 | CHUNK | both | u32 id, then the next 1 to 32,768 bytes |
| 51 | CANCEL | both | JSON `{"id": n, "reason": "cancelled" / "off" / "too_big" / "busy" / "no_space" / "failed"}` |
| 52 | ACCEPTS | app | JSON `{"on": bool}`: the person lets PCs send to this iPad; after the PC's HELLO and on every change |

**Two people's yes.** The PC has two switches for each iPad, one per direction, and the app has one for what PCs send. All are
off at first. The receiver checks its own switch for each OFFER and answers CANCEL "off", whatever the other side believes.

**A transfer.** The sender offers. The receiver answers GOT 0 to accept, or CANCEL. The sender then sends CHUNKs with at most
131,072 bytes not yet confirmed; the receiver answers each with GOT. GOT with the whole size is sent only once everything is
stored, and ends the transfer; for a size of 0 that is the first GOT. Either side may send CANCEL at any time. Messages for an
id that is not (or no longer) under way are skipped. More bytes than offered, or a GOT for bytes that were never sent, cancels it.
Ids are odd from the PC and even from the app, and only grow on one connection; a lower one is skipped.

**Limits.** Text is UTF-8 of at most 1 MiB, an image a PNG of at most 32 MiB, a file at most 4 GiB. One of
them from the clipboard and one file at a time in each direction. 60 s without progress cancels. A transfer does not
survive its connection, also when the cable takes over from Wi-Fi.

**Files.** The name in an OFFER is a suggestion. The receiver keeps only its last part, removes what means something to a file
system or turns text around, shortens it, and adds a number instead of replacing a file (examples in
`protocol-vectors.json`). It never opens a file, and the PC marks it as coming from elsewhere.

**Clipboard.** The PC sends a new copy by itself while its picture is on the iPad; the app sends only when the person asks for it.
Nothing goes out that a password manager marked as private (on Windows `ExcludeClipboardContentFromMonitorProcessing`,
`Clipboard Viewer Ignore`, and `CanIncludeInClipboardHistory` or `CanUploadToCloudClipboard` with 0; on the iPad
`org.nspasteboard.ConcealedType`).
