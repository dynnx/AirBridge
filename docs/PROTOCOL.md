# AirPlay 2 screen mirroring, sender side — field notes

What AirBridge does on the wire, as observed against an Apple TV 4K on tvOS 27. Everything here
uses ordinary HomeKit pairing with a device you own; **no FairPlay** is involved (which is also
why AirBridge can send but not receive).

These are notes from building a working sender, not a specification. Where something was
learned the hard way, it says so.

## 1. Pairing

| | |
|---|---|
| Transient ("zero-touch") pairing | refused with HTTP 470 — use persistent HomeKit pair-setup, then pair-verify for every session |
| `X-Apple-Client-Name` header | required on the pair requests, or the TV shows no code |
| The on-screen code | is the SRP secret **as text**: `"0456"` must not become the number 456 |
| TV has *Require Password* on (mDNS status flag `0x80`) | no code is shown; the AirPlay password is the SRP secret, and the RTSP requests after pair-verify must answer an **HTTP Digest** challenge (realm `airplay`, MD5, no qop; the username is ignored) |

The long-term credentials from pair-setup are stored; the AirPlay password, if any, is kept
encrypted with Windows DPAPI.

## 2. Session setup

All requests travel over the pair-verified (encrypted) control connection on port 7000.

```
SETUP   { isScreenMirroringSession: true, timingProtocol: "NTP", timingPort: <ours>,
          deviceID, sessionUUID, model, name, … }              →  { eventPort }
          open the event channel on eventPort
          (keys from "Events-Salt"; read/write infos swapped — the receiver owns it)
RECORD
SETUP   { streams: [ { type: 110, streamConnectionID: <random 62 bit>,
                       timestampInfo: [SubSu, BePxT, AfPxT, BefEn, EmEnc] } ] }
                                                               →  { streams: [ { dataPort } ] }
          connect TCP to dataPort and start sending video
POST /feedback every 2 s
TEARDOWN
```

**The clock comes first.** As soon as the first `SETUP` is answered, the TV starts sending
32-byte timing requests over UDP to our `timingPort` — from a source port it never announces —
and it answers the *second* `SETUP` only after it got replies. If the requests are dropped (a
firewall with no rule for a freshly installed program is the usual reason) the TV waits about
**30 seconds**, and during that time its AirPlay service answers nothing at all, not even the
pair-verify of a new connection. AirBridge treats "no timing request heard 4 s into the stream
`SETUP`" as a firewall block, and connects patiently afterwards.

## 3. Timing channel

```
request   80 d2 00 07 | 00… (20 bytes) | transmit time (8)
reply     80 d3 <seq> | 00 00 00 00 | origin = request's transmit (8) | receive (8) | transmit (8)
```

Times are big-endian Q32.32. The TV's first request carries seconds = 2208988800 — a clock
that starts at zero, plus the NTP 1900→1970 offset; after our first reply its requests carry
*our* time, which is a handy sign that the replies are understood.

## 4. Video packets

One TCP connection, packets back to back, each a **128-byte header in the clear** plus a body:

| Bytes | Field |
|---|---|
| 0–3 | body size, uint32 LE (for frames: ciphertext + 16-byte tag) |
| 4 | opcode: `0` video frame, `1` video config |
| 5 | `0x10` on key frames |
| 6–7 | `16 01` (H.264) or `1e 01` (HEVC) on config packets |
| 8–15 | timestamp, uint64 LE, Q32.32 — see below |
| 16–23, 40–47, 56–63 | picture width and height as float32 LE (config packets only) |

- **Config body:** the `avcC` record, unencrypted. Sent before the first frame and sharing that
  frame's timestamp.
- **Frame body:** the access unit as 4-byte-length-prefixed NAL units, with SPS/PPS/AUD removed
  (they live in the config packet), sealed with **ChaCha20-Poly1305**:
  - key: HKDF-SHA512 of the pair-verify shared secret, salt `DataStream-Salt<streamConnectionID>`
    (the ID in decimal), info `DataStream-Output-Encryption-Key`
  - nonce: 4 zero bytes + a 64-bit little-endian counter that starts at 0 and counts frames
  - AAD: the 128-byte header
  - the 16-byte tag follows the ciphertext

A wrong key, nonce layout or AAD makes the TV close the connection at exactly the offending
packet, which makes a convenient test oracle (`scripts/probe_cipher.py`).

**Trap 1 — framing.** The data connection is *not* wrapped in the 1024-byte HAP record framing
used by the control and event channels. If you wrap it, the TV keeps the connection open and
swallows the bytes as one enormous bogus body: everything looks fine and the screen stays black.

**Trap 2 — timestamps.** The video timestamp is the sender's clock in Q32.32 **without** the
2208988800-second offset that the timing packets add:

```
sender clock            t  (time since boot, like Apple's own senders)
timing replies          seconds = t + 2208988800
video packet headers    seconds = t
```

Put the offset into the video headers as well and the TV still accepts and decrypts every
frame, shows the first one — and then the picture is **frozen**, because every later frame is
decades away from "now" on its clock. Nothing on the sender side reveals this: the connection
stays up, `/feedback` answers 200 with an empty stream list either way, and no event arrives.
Only a look at the TV does. `tests/test_wire_format.py` pins both encodings for that reason.

## 5. Latency notes

- **Stay on the GPU.** `d3d11screencapturesrc → d3d11convert → nvd3d11h264enc`
  (`preset=p1 tune=ultra-low-latency zerolatency=true`, no B-frames, CBR with a VBV of about
  1.5 frames so every frame can leave within one frame interval). The whole pipeline costs
  ≈2.6 ms at 1080p, the encoder ≈1.7 ms of it.
- **Windows 11 throttles windowless processes.** A helper without a window is "background":
  its `timeBeginPeriod(1)` is ignored and the capture source paces itself on the 64 Hz system
  tick (≈64 fps, +6 ms, sawtooth timestamps). Opting out with
  `SetProcessInformation(ProcessPowerThrottling, EXECUTION_SPEED | IGNORE_TIMER_RESOLUTION)`
  gives an exact 60 fps and ≈1.2 ms from capture to bytes.
- **Stamp frames with their real capture time.** The capture source stamps the start of the
  frame slot, and encoders shift timestamps through the segment — a pad probe on the encoder's
  sink, matched by running time, gives the true value.
- **Never queue.** The Python side forwards each frame the moment it arrives; a small socket
  send buffer lets back-pressure reach the capture source within a few frames, which then just
  grabs a newer image. Delay stays bounded and the bitrate is lowered until the link is calm.
- **Stopping must not hang.** When the reader stops, the helper's streaming thread sits in a
  blocked `WriteFile` on the pipe and the pipeline cannot shut down. `CancelSynchronousIo` on
  that thread unblocks it (`CancelIoEx` on the handle does not, the pipe being synchronous).
