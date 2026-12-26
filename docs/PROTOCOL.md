# AirPlay 2 screen mirroring, sender side — field notes

What AirBridge does on the wire, as observed against an Apple TV 4K on tvOS 27. Everything here
uses ordinary HomeKit pairing with a device you own; **no FairPlay** is involved (which is also
why AirBridge can send but not receive).

These are notes from building a working sender, not a specification. Where something was
learned the hard way, it says so.

The timing part (section 3) was worked out with the help of
[open-airplay](https://github.com/parsakhaz/open-airplay), whose notes on the receiver's clock
and the presentation lead explained what we could not see from the sender. No code was taken
from it; AirBridge's implementation is its own.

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
GET /info                                       →  features, sourceVersion
SETUP   { isScreenMirroringSession: true, deviceID, sessionUUID, model, name, …,
          timingProtocol: "PTP", timingPeerInfo: { ID, Addresses, … } }
                                                →  { eventPort, skipRecord,
                                                     timingPeerInfo: { ClockID, … } }
          open the event channel on eventPort
          (keys from "Events-Salt"; read/write infos swapped — the receiver owns it)
SETUP   { streams: [ { type: 110, streamConnectionID: <random 62 bit>, latencyMs: 75,
                       timestampInfo: [SubSu, BePxT, AfPxT, BefEn, EmEnc] } ] }
                                                →  { streams: [ { dataPort } ] }
          connect TCP to dataPort
RECORD    only if the first SETUP did not answer skipRecord: true
          send video; POST /feedback right away and then every 2 s
TEARDOWN
```

## 3. When is a frame due?

Every video packet carries the moment its picture should appear. This is the part that goes
wrong silently: the receiver accepts and decrypts any timestamp, the connection stays up,
`/feedback` answers 200 with an empty stream list, no event arrives — and the picture on the TV
is **frozen**. Only someone looking at the TV can tell. Three things have to be right.

### Whose clock

**The receiver's, if it offers one** (AirPlay feature bit 41 and source version ≥ 354.54.6; the
Apple TV 4K does). Ask for `timingProtocol: "PTP"`; the answer names the clock
(`timingPeerInfo.ClockID`), and *every* RTSP response tells the time on it:

```
X-Apple-RequestReceivedTimestamp: 86400250      ms since the receiver booted
X-Apple-ProcessingTime: 2                       ms until it answered
```

The sum is the receiver's time when the response left. No PTP packets have to be exchanged. Each
reading is late by the network delay and never early, so the largest offset among the recent
readings is the best one; repeated with every `/feedback`, they agree to about 0.2 ms here and
follow clock drift. Nothing is ever sent back to the PC, so **no firewall opening is needed**.

**Otherwise the sender's.** With `timingProtocol: "NTP"` and a `timingPort`, the receiver polls
the sender over UDP:

```
request   80 d2 00 07 | 00… (20 bytes) | transmit time (8)
reply     80 d3 <seq> | 00 00 00 00 | origin = request's transmit (8) | receive (8) | transmit (8)
```

Times are big-endian Q32.32 with the NTP 1900→1970 offset (2208988800 s) added — but the
timestamps in the *video* packets must be **without** that offset. The receiver answers the
stream `SETUP` only after its requests got replies; if a firewall drops them it waits about
**30 seconds** and its AirPlay service answers nothing else meanwhile. AirBridge treats "no
timing request heard after 4 s" as a firewall block, and connects patiently afterwards.

### How far ahead

A frame must arrive *before* it is due. Stamped with its bare capture time it is late by
definition — it still has to be encoded, sent and decoded. So a frame is due at

```
capture time  +  lead          (75 ms by default; AirBridge offers 40 / 75 / 150)
```

and `latencyMs` in the stream `SETUP` tells the receiver the same number. The lead *is* the
delay you see on the TV. Lower is snappier; too low, and frames miss their moment whenever the
network hiccups.

### On which clock, per packet

Frame headers carry the `ClockID` next to the timestamp (0 for the sender's own clock). If the
receiver changes clocks it says so on the event channel:
`{ type: "updateTimingPeerInfo", value: { ClockID, … } }`.

`tests/test_wire_format.py` pins all of this, because nothing else would notice a mistake.

## 4. Video packets

One TCP connection, packets back to back, each a **128-byte header in the clear** plus a body:

| Bytes | Field |
|---|---|
| 0–3 | body size, uint32 LE (for frames: ciphertext + 16-byte tag) |
| 4 | opcode: `0` video frame, `1` video config, `2` heartbeat |
| 5 | `0x10` on key frames |
| 6–7 | `16 01` (H.264) or `1e 01` (HEVC) on config packets, `1e 00` on heartbeats |
| 8–15 | when the picture is due, uint64 LE, Q32.32 seconds (section 3) |
| 16–23, 40–47, 56–63 | config packets: picture width and height as float32 LE |
| 40–47 | frames: `ClockID` of the clock the timestamp is on, uint64 LE |

- **Config body:** the `avcC` record, unencrypted. Sent before the first frame and sharing that
  frame's timestamp.
- **Frame body:** the slices of one picture as 4-byte-length-prefixed NAL units (parameter sets,
  SEI and delimiters removed), sealed with **ChaCha20-Poly1305**:
  - key: HKDF-SHA512 of the pair-verify shared secret, salt `DataStream-Salt<streamConnectionID>`
    (the ID in decimal), info `DataStream-Output-Encryption-Key`
  - nonce: 4 zero bytes + a 64-bit little-endian counter that starts at 0 and counts frames
  - AAD: the 128-byte header
  - the 16-byte tag follows the ciphertext
- **Heartbeat:** once a second, a header with no body. Not sealed, not counted.

A wrong key, nonce layout or AAD makes the TV close the connection at exactly the offending
packet, which makes a convenient test oracle (`scripts/probe_cipher.py`).

**Trap — framing.** The data connection is *not* wrapped in the 1024-byte HAP record framing
used by the control and event channels. If you wrap it, the TV keeps the connection open and
swallows the bytes as one enormous bogus body: everything looks fine and the screen stays black.

## 5. Sound (experimental)

**Not verified.** Everything above was checked against a real Apple TV. This section was put together from public
descriptions of the protocol and other people's reports, and has only met the stand-in receiver in
`tests/test_tv_sound.py`. It is off unless *Sound on the TV (experimental)* is switched on.

**Asking.** One more `SETUP`, between the session's and the picture's, with a stream of type 96: `ct` 2 (ALAC),
`audioFormat` 0x40000, `sr` 44100, `spf` 352, `usingScreen` true, `shk` = 32 random bytes (the key), `latencyMin` 0 and
`latencyMax` = the picture's lead in samples. Our UDP port for control packets goes in `controlPort`; with feature bit 59 it
goes in `streamConnections`, together with `isMedia` false. The answer has the receiver's `dataPort` and `controlPort`.
`/info` lists the formats in `supportedFormats.screenStream`; without 0x40000 in there AirBridge does not ask.

**Sound packets** (UDP, to `dataPort`): `80 60`, sequence number u16, RTP time u32, 4 zero bytes; then the ALAC block of 352
samples sealed with ChaCha20-Poly1305 (key `shk`, nonce 4 zero bytes + 64-bit little-endian counter, AAD = bytes 4 to 11),
its 16-byte tag, and the 8 counter bytes. The block is ALAC's uncompressed form: 55 header bits, the samples big endian, 3 bits end.

**Timing.** Once a second, and first of all, a sync packet to `controlPort`: this RTP time is to be heard at this time.

| Bytes | Receiver's clock (28 bytes) | Sender's clock (20 bytes) |
|---|---|---|
| 0-3 | `90 D7 00 04`, later `80 D7 00 04` | `90 D4 00 07`, later `80 D4 00 07` |
| 4-7 | RTP time that is due now | the same |
| 8-15 | now, in nanoseconds | now, as in the timing packets |
| 16-19 | RTP time again | RTP time again |
| 20-27 | `ClockID` | |

"Due now" is what was recorded one lead ago. The picture of the same moment is due then as well, on the same clock, so the two
belong together by construction. The sound card's clock drifts against the PC's; the recording times say by how much, and the
sync packets follow slowly.

**Lost packets.** The receiver asks on our control port: `80 D5`, number u16, first missing u16, count u16. The answer is
`80 D6`, that number, and the original packet; for one that is gone, `80 D6`, number, missing number, `00 00`.

**The picture comes first.** If the receiver says no, the session goes on without sound. If it hangs up, or the session ends within
ten seconds, AirBridge connects once more without asking for sound.

**If a real TV stays silent**, look at these first: whether it wants `SET_PARAMETER` with `volume: 0.0` after `RECORD` (AirBridge
leaves the volume alone, because full volume on a connected HomePod is no way to find out), whether it takes the
uncompressed form of ALAC in a mirroring session, and the last field of the 20-byte sync packet, which sources disagree about.

## 6. Latency notes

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
