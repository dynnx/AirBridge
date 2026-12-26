"""Sound for an Apple TV: the packets, the timing, and a stand-in receiver for whole sessions."""
import array
import os
import plistlib
import socket
import struct
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305  # noqa: E402

from airbridge.capture import FLAG_KEY, REC_AUDIO, REC_VCODEC, REC_VIDEO, Record  # noqa: E402
from airbridge.sender import audio, session, streamer  # noqa: E402
from airbridge.sender.audio import BLOCK, RATE, SoundStream, Track, pack_alac  # noqa: E402
from airbridge.sender.streamer import MirrorSender, StreamSettings  # noqa: E402
from airbridge.sender.timing import ReceiverClock, SenderClock, Timeline  # noqa: E402

PIECE = 441                                    # 10 ms


def pcm(first, count):
    """Every sample says which one it is."""
    return b"".join(struct.pack("<hh", (first + n) % 30000, -((first + n) % 30000)) for n in range(count))


class BitReader:
    def __init__(self, data):
        self.value, self.left = int.from_bytes(data, "big"), len(data) * 8

    def take(self, bits):
        self.left -= bits
        return self.value >> self.left & ((1 << bits) - 1)


def unpack_alac(data):
    """What a decoder does with an uncompressed block; returns 16-bit little endian samples."""
    bits = BitReader(data)
    assert bits.take(3) == 1, "not a pair of channels"
    bits.take(4 + 12)
    has_size, shifted, plain = bits.take(1), bits.take(2), bits.take(1)
    assert (has_size, shifted, plain) == (1, 0, 1)
    count = bits.take(32)
    out = array.array("h", [((bits.take(16) ^ 0x8000) - 0x8000) for _ in range(count * 2)])
    assert bits.take(3) == 7, "no end"
    assert bits.left < 8 and bits.take(bits.left) == 0
    return out.tobytes()


class Alac(unittest.TestCase):
    def test_a_decoder_gets_the_samples_back(self):
        for data in (pcm(0, BLOCK), bytes(BLOCK * 4), b"\xff\x7f\x00\x80" * BLOCK, os.urandom(BLOCK * 4)):
            block = pack_alac(data)
            self.assertEqual(unpack_alac(block), data)
            self.assertEqual(len(block), 1416)


class Positions(unittest.TestCase):
    def feed(self, track, pieces, start_ns=5_000_000_000, rate=RATE, wobble=lambda n: 0):
        out = []
        for n in range(pieces):
            out += track.add(start_ns + int(n * PIECE * 1e9 / rate) + wobble(n), pcm(n * PIECE, PIECE))
        return out

    def test_nothing_is_lost_or_moved(self):
        out = self.feed(Track(first=7), 1000)
        self.assertEqual([position for position, _ in out], [7 + n * BLOCK for n in range(len(out))])
        self.assertEqual(b"".join(block for _, block in out), pcm(0, len(out) * BLOCK))

    def test_the_position_wraps(self):
        out = self.feed(Track(first=0xFFFFFFFF - 500), 10)
        self.assertTrue(all(0 <= position <= 0xFFFFFFFF for position, _ in out))
        self.assertEqual((out[-1][0] - out[0][0]) & 0xFFFFFFFF, (len(out) - 1) * BLOCK)

    def test_wobbling_times_do_not_matter(self):
        track = Track(first=0)
        out = self.feed(track, 3000, wobble=lambda n: (n * 7919 % 17 - 8) * 1_000_000)
        self.assertEqual([position for position, _ in out], [n * BLOCK for n in range(len(out))])
        self.assertAlmostEqual(track.position(5_000_000_000 + 30_000_000_000), 30 * RATE, delta=RATE * 0.004)

    def test_two_hours_with_a_sound_card_that_is_off(self):
        """100 parts per million: 0.7 s after two hours, if nobody followed."""
        for rate in (RATE * 1.0001, RATE * 0.9999):
            track, start = Track(first=0), 5_000_000_000
            worst, pieces = 0, 2 * 3600 * 100
            with mock.patch.object(Track, "_cut", lambda self, data: setattr(
                    self, "taken", self.taken + len(data) // 4) or []):         # only the timing
                silence = bytes(PIECE * 4)
                for n in range(pieces):
                    now = start + int(n * PIECE * 1e9 / rate)
                    track.add(now, silence)
                    if n > 1000:
                        worst = max(worst, abs(track.position(now) - n * PIECE))
            self.assertEqual(track.taken, pieces * PIECE)               # never thrown away or filled up
            self.assertLess(worst / RATE * 1000, 1.0)                   # ms between sound and picture

    def test_a_hole_becomes_silence(self):
        track = Track(first=0)
        track.add(0, pcm(0, PIECE))
        out = track.add(210_000_000, pcm(0, PIECE))                     # 200 ms are missing
        data = b"".join(block for _, block in out)
        at = data.index(pcm(1, 100)) // 4 - 1 + out[0][0]
        self.assertAlmostEqual(at, 0.21 * RATE, delta=2)

    def test_after_a_long_pause_it_goes_on_at_the_right_place(self):
        track = Track(first=0)
        track.add(0, pcm(0, PIECE))
        out = track.add(3_600_000_000_000, pcm(0, PIECE))               # an hour, e.g. the PC slept
        self.assertLess(len(out), 5)                                    # not an hour of silence
        self.assertEqual(out[-1][1][:400], pcm(0, 100))
        self.assertAlmostEqual(out[-1][0], 3600 * RATE, delta=2)
        self.assertAlmostEqual(track.position(3_600_000_000_000), 3600 * RATE, delta=2)

    def test_what_comes_twice_is_dropped(self):
        track = Track(first=0)
        for n in range(20):
            track.add(n * 10_000_000, pcm(n * PIECE, PIECE))
        before = track.taken
        track.add(100_000_000, pcm(0, PIECE))                           # that time has been sent already
        self.assertEqual(track.taken, before)
        track.add(200_000_000, pcm(0, PIECE))
        self.assertEqual(track.taken, before + PIECE)

    def test_odd_pieces(self):
        track = Track(first=0)
        self.assertEqual(track.add(0, b""), [])
        self.assertIsNone(track.position(0))
        self.assertEqual(track.add(0, b"\1\2\3"), [])
        self.assertEqual(len(track.add(0, bytes(BLOCK * 4 + 3))), 1)


class FakeClock(SenderClock):
    def __init__(self, now=0):
        self.now = now

    def now_ns(self):
        return self.now


class Packets(unittest.TestCase):
    """SoundStream against two sockets that stand for the TV's."""

    def setUp(self):
        self.data, self.control = self.sock(), self.sock()
        self.clock = FakeClock(9_000_000_000)
        self.stream = SoundStream("127.0.0.1", "127.0.0.1", self.clock)
        self.addCleanup(self.stream.close)

    def sock(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("127.0.0.1", 0))
        sock.settimeout(3)
        self.addCleanup(sock.close)
        return sock

    def start(self, timeline):
        self.stream.start(self.data.getsockname()[1], self.control.getsockname()[1], timeline)

    def open(self, packet):
        self.assertEqual(packet[:2], b"\x80\x60")
        sealed, nonce = packet[12:-8], packet[-8:]
        return unpack_alac(ChaCha20Poly1305(self.stream.key).decrypt(bytes(4) + nonce, sealed, packet[4:12]))

    def test_sealed_and_counted(self):
        self.start(Timeline(75))
        for n in range(8):
            self.stream.send(n * 10_000_000, pcm(n * PIECE, PIECE))
        packets = [self.data.recv(4096) for _ in range(10)]
        self.assertEqual(b"".join(map(self.open, packets)), pcm(0, 3520))
        self.assertEqual([struct.unpack(">H", p[2:4])[0] for p in packets], list(range(1, 11)))
        self.assertEqual([struct.unpack("<Q", p[-8:])[0] for p in packets], list(range(10)))
        first = struct.unpack(">I", packets[0][4:8])[0]
        self.assertEqual(struct.unpack(">I", packets[9][4:8])[0], first + 9 * BLOCK & 0xFFFFFFFF)
        self.assertTrue(all(len(p) < 1472 for p in packets), "must fit in one Ethernet frame")

    def test_sync_on_the_receivers_clock(self):
        clock = ReceiverClock(-5)
        clock.offset_ns = 1_000_000_000_000
        self.stream.send(8_900_000_000, bytes(PIECE * 4))               # 100 ms ago
        self.start(Timeline(75, clock))
        packet = self.control.recv(4096)
        self.assertEqual((len(packet), packet[:4]), (28, b"\x90\xd7\x00\x04"))
        position, now, again, identity = struct.unpack(">IQIQ", packet[4:])
        self.assertEqual(now, 1_009_000_000_000)
        self.assertEqual((again, identity), (position, 2 ** 64 - 5))
        # With 75 ms lead, what is heard now was recorded 75 ms ago: 25 ms into the recording.
        self.assertAlmostEqual((position - self.stream.track.first) & 0xFFFFFFFF, 0.025 * RATE, delta=1)

    def test_sync_on_our_clock_and_every_second(self):
        self.stream.send(8_900_000_000, bytes(PIECE * 4))
        self.start(Timeline(75))
        first = self.control.recv(4096)
        self.assertEqual((len(first), first[:4]), (20, b"\x90\xd4\x00\x07"))
        self.assertEqual(struct.unpack(">Q", first[8:16])[0], SenderClock.to_ntp64(9_000_000_000))
        self.clock.now += 1_000_000_000
        second = self.control.recv(4096)
        self.assertEqual(second[:2], b"\x80\xd4")
        moved = struct.unpack(">I", second[4:8])[0] - struct.unpack(">I", first[4:8])[0]
        self.assertAlmostEqual(moved & 0xFFFFFFFF, RATE, delta=1)

    def test_lost_packets_are_sent_again(self):
        self.start(Timeline(75))
        for n in range(8):
            self.stream.send(n * 10_000_000, pcm(n * PIECE, PIECE))
        packets = [self.data.recv(4096) for _ in range(10)]
        ours = ("127.0.0.1", self.stream.control_port)
        self.control.sendto(b"\x80\xd5\x00\x2a" + struct.pack(">HH", 3, 2), ours)
        answers = []
        while len(answers) < 2:
            answer = self.control.recv(4096)
            if answer[1] == 0xD6:
                answers.append(answer)
        self.assertEqual(answers, [b"\x80\xd6\x00\x2a" + packets[2], b"\x80\xd6\x00\x2a" + packets[3]])

    def test_rubbish_and_what_is_gone(self):
        self.start(Timeline(75))
        ours = ("127.0.0.1", self.stream.control_port)
        for data in (b"", b"\x80", b"\x80\xd5\x00\x01", b"\x80\xd3" + bytes(30)):
            self.control.sendto(data, ours)
        self.control.sendto(b"\x80\xd5\x00\x07" + struct.pack(">HH", 65535, 65535), ours)     # wraps, too many
        answers = [self.control.recv(4096) for _ in range(audio.HISTORY)]
        self.assertEqual(answers[0], b"\x80\xd6\x00\x07\xff\xff\x00\x00")
        self.assertEqual(answers[1], b"\x80\xd6\x00\x07\x00\x00\x00\x00")
        self.control.settimeout(0.2)
        with self.assertRaises(socket.timeout):
            self.control.recv(4096)

    def test_the_memory_for_repeats_is_bounded(self):
        self.start(Timeline(75))
        for n in range(1000):
            self.stream.send(n * 10_000_000, bytes(PIECE * 4))
        self.assertEqual(len(self.stream._kept), audio.HISTORY)

    def test_closed_while_sending(self):
        self.start(Timeline(75))
        self.stream.close()
        self.stream.send(0, bytes(BLOCK * 8))
        self.assertTrue(self.stream.failed)


class Asking(unittest.TestCase):
    def test_which_receivers(self):
        self.assertTrue(audio.takes_sound({}))
        self.assertTrue(audio.takes_sound({"supportedFormats": {"screenStream": 21235712}}))
        self.assertFalse(audio.takes_sound({"supportedFormats": {"screenStream": 0x1000000}}))
        self.assertTrue(audio.takes_sound({"supportedFormats": "x"}))

    def test_ports(self):
        stream = {"type": 96, "dataPort": 5, "controlPort": 6}
        self.assertEqual(audio.ports({"streams": [{"type": 110, "dataPort": 1}, stream]}), (5, 6))
        self.assertEqual(audio.ports({"streams": [{"type": 96, "streamConnections": {
            "streamConnectionTypeRTP": {"streamConnectionKeyPort": 7},
            "streamConnectionTypeRTCP": {"streamConnectionKeyPort": 8}}}]}), (7, 8))
        for bad in ({}, {"streams": None}, {"streams": ["x"]}, {"streams": [{"type": 96, "dataPort": 70000}]}):
            self.assertEqual(audio.ports(bad), (0, 0))


class FakeTv:
    """The control connection of an Apple TV without the encryption.  ``sound``: what it does with sound."""

    def __init__(self, sound="ok", features=1 << 41):
        self.sound, self.features = sound, features
        self.requests, self.sessions = [], 0
        self.video = self.listen()
        self.rtsp = self.listen()
        self.port = self.rtsp.getsockname()[1]
        self.sockets = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(2)]
        for sock in self.sockets:
            sock.bind(("127.0.0.1", 0))
            sock.settimeout(5)
        self.stream = {}
        self.open = []
        for target in (self.serve, self.watch):
            threading.Thread(target=target, daemon=True).start()

    @staticmethod
    def listen():
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(5)
        return sock

    def close(self):
        for sock in [self.video, self.rtsp, *self.sockets, *self.open]:
            sock.close()

    def watch(self):
        """Takes the picture and throws it away."""
        while True:
            try:
                conn, _ = self.video.accept()
            except OSError:
                return
            self.open.append(conn)
            if self.sound == "video breaks" and self.stream:
                time.sleep(0.2)
                conn.close()
                continue
            threading.Thread(target=self.drain, args=(conn,), daemon=True).start()

    @staticmethod
    def drain(conn):
        try:
            while conn.recv(65536):
                pass
        except OSError:
            pass

    def serve(self):
        while True:
            try:
                conn, _ = self.rtsp.accept()
            except OSError:
                return
            self.open.append(conn)
            self.sessions += 1
            self.stream = {}
            threading.Thread(target=self.talk, args=(conn,), daemon=True).start()

    def talk(self, conn):
        file = conn.makefile("rb")
        try:
            while True:
                line = file.readline().decode()
                if not line:
                    return
                headers = {}
                while (header := file.readline().decode().strip()):
                    name, _, value = header.partition(":")
                    headers[name.lower()] = value.strip()
                body = file.read(int(headers.get("content-length", 0)))
                body = plistlib.loads(body) if body[:6] == b"bplist" else {}
                answer = self.answer(line.split()[0], line.split()[1], body)
                if answer is None:
                    conn.close()
                    return
                code, value = answer
                data = plistlib.dumps(value, fmt=plistlib.FMT_BINARY) if value else b""
                now = time.perf_counter_ns() // 1_000_000 + 50_000
                conn.sendall((f"RTSP/1.0 {code} X\r\nCSeq: {headers.get('cseq', 0)}\r\n"
                              f"Content-Type: application/x-apple-binary-plist\r\n"
                              f"X-Apple-RequestReceivedTimestamp: {now}\r\n"
                              f"Content-Length: {len(data)}\r\n\r\n").encode() + data)
        except OSError:
            pass

    def answer(self, method, path, body):
        streams = body.get("streams") or []
        kind = streams[0].get("type") if streams else None
        self.requests.append((method, kind if kind else path if method in ("GET", "POST") else ""))
        if method == "GET":
            return 200, {"features": self.features, "sourceVersion": "980.1"}
        if method == "SETUP" and not streams:
            return 200, {"timingPeerInfo": {"ClockID": 77}, "eventPort": 0}
        if method == "SETUP" and kind == 96:
            if self.sound == "no":
                return 400, {}
            if self.sound == "hang up":
                return None
            if self.sound == "no ports":
                return 200, {}
            self.stream = streams[0]
            ports = [sock.getsockname()[1] for sock in self.sockets]
            return 200, {"streams": [{"type": 96, "dataPort": ports[0], "controlPort": ports[1]}]}
        if method == "SETUP":
            return 200, {"streams": [{"type": 110, "dataPort": self.video.getsockname()[1]}]}
        return 200, {}


class FakeCapture:
    """Pictures and sound at the pace of a real one."""

    def __init__(self, sound=False):
        self.sound, self.next, self.stopped, self.count = sound, 0, False, 0

    def start(self):
        self.next = time.perf_counter_ns()

    def request_keyframe(self):
        pass

    def set_bitrate(self, kbps, vbv=None):
        pass

    def stop(self):
        self.stopped = True

    def read_record(self):
        if self.stopped:
            return None
        self.count += 1
        step = 10_000_000 if self.sound else 16_666_667
        time.sleep(max(0, self.next + step - time.perf_counter_ns()) / 1e9)
        at, self.next = self.next, self.next + step
        if self.sound:
            return Record(REC_AUDIO, 0, at, pcm((self.count - 1) * PIECE, PIECE))
        if self.count == 1:
            return Record(REC_VCODEC, 0, 0,
                          b"video/x-h264,width=(int)64,height=(int)64,codec_data=(buffer)01640028")
        return Record(REC_VIDEO, FLAG_KEY, at, b"\0\0\0\2\x65\x01")


class Verifier:
    @staticmethod
    def encryption_keys(*names):
        return bytes(32), bytes(32)


class Sessions(unittest.TestCase):
    """The whole sender against the stand-in."""

    def run_against(self, tv, sound=True, open_audio=lambda: FakeCapture(True)):
        from pyatv.support.http import http_connect

        async def connect(host, credentials, port):
            return await http_connect("127.0.0.1", tv.port), Verifier()

        self.addCleanup(tv.close)
        for target, name, value in ((session, "open_verified_connection", connect),
                                    (streamer, "load_credentials", lambda host: "x"),
                                    (streamer, "load_password", lambda host: None)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.states, self.stats, self.lines = [], [], []
        sender = MirrorSender("127.0.0.1", StreamSettings(sound=sound), open_capture=FakeCapture,
                              open_audio=open_audio, on_state=lambda state, error=None: self.states.append(state),
                              on_stats=self.stats.append, log=self.lines.append)
        sender.start()
        self.addCleanup(sender.stop)
        return sender

    def wait(self, what, seconds=8.0):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if what():
                return
            time.sleep(0.02)
        self.fail(f"did not happen; states {self.states}, log {self.lines}")

    def test_sound_and_picture_stay_together(self):
        """Sound recorded at T is due when the picture of T is: capture time plus the lead."""
        tv = FakeTv()
        opened = []
        sender = self.run_against(tv, open_audio=lambda: opened.append(FakeCapture(True)) or opened[-1])
        packet = tv.sockets[0].recv(4096)
        received = time.perf_counter_ns()
        sync = tv.sockets[1].recv(4096)
        key = tv.stream["shk"]
        block = ChaCha20Poly1305(key).decrypt(bytes(4) + packet[-8:], packet[12:-8], packet[4:12])
        self.assertEqual(unpack_alac(block), pcm(0, BLOCK))
        position, now, _, clock_id = struct.unpack(">IQIQ", sync[4:])
        self.assertEqual(clock_id, 77)
        ahead = ((struct.unpack(">I", packet[4:8])[0] - position + 2 ** 31) & 0xFFFFFFFF) - 2 ** 31
        due = now + ahead * 1e9 / RATE                                  # when the TV plays the first sample
        captured = opened[0].next - opened[0].count * 10_000_000 + 50_000_000_000        # on its clock
        self.assertAlmostEqual((due - captured) / 1e6, 75, delta=15)
        self.assertLess(received, due - 50_000_000_000, "arrived too late")
        self.wait(lambda: self.stats and self.stats[-1].sound == "on" and self.stats[-1].frames_total)
        sender.stop()
        self.assertEqual([r for r in tv.requests if r[0] == "SETUP"], [("SETUP", ""), ("SETUP", 96), ("SETUP", 110)])
        self.assertIn(("TEARDOWN", 110), tv.requests)
        self.assertTrue(opened[0].stopped)
        self.assertEqual(tv.stream["latencyMax"], 3307)
        self.assertEqual(self.states[-1], "stopped")

    def test_newer_receivers_get_their_fields(self):
        tv = FakeTv(features=1 << 41 | 1 << 59)
        self.run_against(tv)
        self.wait(lambda: tv.stream)
        self.assertNotIn("controlPort", tv.stream)
        connections = tv.stream["streamConnections"]
        self.assertGreater(connections["streamConnectionTypeRTCP"]["streamConnectionKeyPort"], 0)

    def test_not_asked_for(self):
        tv = FakeTv()
        self.run_against(tv, sound=False, open_audio=lambda: self.fail("recorded without being asked"))
        self.wait(lambda: self.stats and self.stats[-1].frames_total)
        self.assertNotIn(("SETUP", 96), tv.requests)
        self.assertEqual(self.stats[-1].sound, "")

    def test_a_no_keeps_the_picture(self):
        for answer, sessions in (("no", 1), ("no ports", 1), ("hang up", 2), ("video breaks", 2)):
            with self.subTest(answer):
                tv = FakeTv(answer)
                sender = self.run_against(tv)
                self.wait(lambda: self.stats and self.stats[-1].frames_total > 40
                          and self.stats[-1].sound == "refused")
                self.assertEqual(tv.sessions, sessions)
                self.assertNotIn("error", self.states)
                sender.stop()

    def test_no_free_port_keeps_the_picture(self):
        with mock.patch.object(session.audio, "SoundStream", side_effect=OSError("no buffer space")):
            tv = FakeTv()
            self.run_against(tv)
            self.wait(lambda: self.stats and self.stats[-1].frames_total > 40 and self.stats[-1].sound == "refused")
        self.assertNotIn("error", self.states)

    def test_no_recording_keeps_the_picture(self):
        def broken():
            raise OSError("no sound card")
        tv = FakeTv()
        self.run_against(tv, open_audio=broken)
        self.wait(lambda: self.stats and self.stats[-1].frames_total > 40)
        self.assertEqual(sum("no sound card" in line for line in self.lines), 1)

    def test_the_tv_goes_away_without_a_word(self):
        """After a sleep, or when somebody pulls its plug.  Trying again is up to sessions.py."""
        tv = FakeTv()
        sender = self.run_against(tv, sound=False)
        self.wait(lambda: sender._frames_total > 20)
        for sock in tv.open:
            sock.close()
        self.wait(lambda: self.states[-1] == "error")
        self.assertIn(sender.error, (streamer.CLOSED_MESSAGE, streamer.SILENT_MESSAGE))

    def test_switched_off_quickly(self):
        tv = FakeTv()
        audio_side = []
        sender = self.run_against(
            tv, open_audio=lambda: audio_side.append(FakeCapture(True)) or audio_side[-1])
        self.wait(lambda: audio_side)
        began = time.monotonic()
        sender.stop()
        self.assertLess(time.monotonic() - began, 3)
        self.assertFalse(sender.running)
        self.wait(lambda: not any(t.name in ("airplay-sound", "airbridge-sound") for t in threading.enumerate()))


if __name__ == "__main__":
    unittest.main()
