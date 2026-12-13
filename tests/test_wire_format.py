"""Pin down what AirBridge puts on the wire.

    .venv\\Scripts\\python.exe -m unittest discover -s tests -v

None of this needs a TV, a GPU or the network (loopback only).  The timestamp tests
matter most: a receiver accepts frames stamped in the wrong encoding without any
complaint and then simply never shows them, so nothing but a test (or a person
looking at the TV) can notice the mistake.
"""
import socket
import struct
import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305  # noqa: E402

from airbridge.capture import FLAG_KEY, REC_VCODEC, REC_VIDEO, Record  # noqa: E402
from airbridge.sender import mirror  # noqa: E402
from airbridge.sender.mirror import HEADER_LEN, MirrorStream, strip_parameter_sets  # noqa: E402
from airbridge.sender.streamer import MirrorSender  # noqa: E402
from airbridge.sender.timing import NTP_EPOCH_OFFSET, SenderClock, TimingResponder  # noqa: E402

NS = 1_000_000_000


def nal(kind: int, body: bytes = b"\x00\x01\x02") -> bytes:
    """One length-prefixed H.264 NAL unit of the given type."""
    data = bytes([kind]) + body
    return len(data).to_bytes(4, "big") + data


class Timestamps(unittest.TestCase):
    def test_clock_counts_from_boot_and_never_goes_back(self):
        clock = SenderClock()
        first, second = clock.now_ns(), clock.now_ns()
        self.assertGreaterEqual(second, first)
        self.assertEqual(clock.from_qpc(first), first)
        self.assertLess(first // NS, 10 * 365 * 86400, "the clock must be uptime, not calendar time")

    def test_the_two_encodings_differ_by_exactly_the_ntp_offset(self):
        for ns in (0, 1, NS // 2, 36_312 * NS + 123_456_789, 4_000_000 * NS + 999_999_999):
            timing, video = SenderClock.to_ntp64(ns), SenderClock.to_stream64(ns)
            self.assertEqual((timing >> 32) - (video >> 32), NTP_EPOCH_OFFSET)
            self.assertEqual(timing & 0xFFFFFFFF, video & 0xFFFFFFFF)

    def test_video_timestamps_are_plain_q32_32(self):
        self.assertEqual(SenderClock.to_stream64(0), 0)
        self.assertEqual(SenderClock.to_stream64(NS + NS // 2), (1 << 32) | 0x80000000)
        self.assertEqual(SenderClock.to_stream64(7 * NS) >> 32, 7)

    def test_frames_are_stamped_with_the_video_encoding(self):
        """The regression that froze the picture: frames stamped with the timing encoding."""
        capture_time = 36_312 * NS + 250_000_000

        class FakeCapture:
            def __init__(self):
                config = struct.pack("<IIII", 1920, 1080, 60, 1) + b"\x01\x64\x00\x28\xff\xe1\x00\x00\x01\x00\x00"
                self.records = [Record(REC_VCODEC, 0, capture_time, config),
                                Record(REC_VIDEO, FLAG_KEY, capture_time, nal(5)),
                                Record(REC_VIDEO, 0, capture_time + NS // 60, nal(1))]

            def read_record(self):
                return self.records.pop(0) if self.records else None

            def set_bitrate(self, *args):
                pass

        class FakeStream:
            last_send_seconds = 0.0

            def __init__(self):
                self.sent = []

            def send_config(self, codec_data, width, height, hevc, ts64):
                self.sent.append(("config", ts64))

            def send_frame(self, access_unit, keyframe, ts64):
                self.sent.append(("key" if keyframe else "delta", ts64))

        sender = MirrorSender("192.0.2.1")
        stream = FakeStream()
        sender._pump(FakeCapture(), stream, SenderClock())

        self.assertEqual([kind for kind, _ in stream.sent], ["config", "key", "delta"])
        config_ts, key_ts, delta_ts = (ts for _, ts in stream.sent)
        self.assertEqual(key_ts, SenderClock.to_stream64(capture_time))
        self.assertEqual(config_ts, key_ts, "the config packet shares the first frame's timestamp")
        self.assertEqual(delta_ts, SenderClock.to_stream64(capture_time + NS // 60))
        self.assertEqual(key_ts >> 32, 36_312, "seconds must NOT include the 1900->1970 offset")

    def test_timing_replies_use_the_timing_encoding(self):
        clock = SenderClock()
        responder = TimingResponder(clock, "127.0.0.1")
        responder.start()
        try:
            client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            client.settimeout(3.0)
            transmit = bytes.fromhex("83aa7e80deadbeef")
            before = clock.now_ns()
            client.sendto(b"\x80\xd2\x00\x07" + bytes(20) + transmit, ("127.0.0.1", responder.port))
            reply, _ = client.recvfrom(64)
            after = clock.now_ns()
            client.close()
        finally:
            responder.stop()
        self.assertEqual(len(reply), 32)
        self.assertEqual(reply[:2], b"\x80\xd3")
        self.assertEqual(reply[2:4], b"\x00\x07")
        self.assertEqual(reply[8:16], transmit, "origin = the request's transmit time")
        received, sent = struct.unpack(">QQ", reply[16:32])
        self.assertGreaterEqual(received, SenderClock.to_ntp64(before))
        self.assertLessEqual(received, sent)
        self.assertLessEqual(sent, SenderClock.to_ntp64(after))
        self.assertEqual(responder.requests, 1)


class VideoPackets(unittest.TestCase):
    def setUp(self):
        self.key = bytes(range(32))
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        self.stream = MirrorStream("127.0.0.1", listener.getsockname()[1], self.key)
        self.peer, _ = listener.accept()
        self.peer.settimeout(3.0)
        listener.close()

    def tearDown(self):
        self.stream.close()
        self.peer.close()

    def read(self, count: int) -> bytes:
        data = b""
        while len(data) < count:
            chunk = self.peer.recv(count - len(data))
            self.assertTrue(chunk, "connection closed early")
            data += chunk
        return data

    def test_config_packet(self):
        avcc = b"\x01\x64\x00\x28\xff\xe1\x00\x04abcd\x01\x00\x02ef"
        ts = SenderClock.to_stream64(5 * NS)
        self.stream.send_config(avcc, 1920, 1080, False, ts)
        head = self.read(HEADER_LEN)
        size, opcode, flags, codec, one, stamp = struct.unpack_from("<IBBBBQ", head, 0)
        self.assertEqual((size, opcode, flags, codec, one), (len(avcc), 1, 0, 0x16, 0x01))
        self.assertEqual(stamp, ts)
        self.assertEqual(struct.unpack_from("<ff", head, 16), (1920.0, 1080.0))
        self.assertEqual(struct.unpack_from("<ff", head, 40), (1920.0, 1080.0))
        self.assertEqual(struct.unpack_from("<ff", head, 56), (1920.0, 1080.0))
        self.assertEqual(self.read(size), avcc, "the config body travels in the clear")

    def test_frames_are_sealed_per_frame_with_a_counting_nonce(self):
        frames = [(nal(5, b"key frame"), True), (nal(1, b"delta one"), False), (nal(1, b"delta two"), False)]
        for index, (unit, keyframe) in enumerate(frames):
            self.stream.send_frame(unit, keyframe, SenderClock.to_stream64((10 + index) * NS))
        aead = ChaCha20Poly1305(self.key)
        for index, (unit, keyframe) in enumerate(frames):
            head = self.read(HEADER_LEN)
            size, opcode, flags, option0, option1, stamp = struct.unpack_from("<IBBBBQ", head, 0)
            self.assertEqual(size, len(unit) + 16, "size covers ciphertext + 16-byte tag")
            self.assertEqual((opcode, option0, option1), (0, 0, 0))
            self.assertEqual(flags, 0x10 if keyframe else 0)
            self.assertEqual(stamp >> 32, 10 + index)
            self.assertEqual(head[16:], bytes(HEADER_LEN - 16))
            nonce = bytes(4) + index.to_bytes(8, "little")
            self.assertEqual(aead.decrypt(nonce, self.read(size), head), unit, "AAD is the header")

    def test_concurrent_senders_never_interleave_or_reuse_a_nonce(self):
        threads = [threading.Thread(target=lambda: [self.stream.send_frame(nal(1), False, 0)
                                                    for _ in range(25)]) for _ in range(4)]
        for thread in threads:
            thread.start()
        aead = ChaCha20Poly1305(self.key)
        for index in range(100):
            head = self.read(HEADER_LEN)
            sealed = self.read(struct.unpack_from("<I", head, 0)[0])
            aead.decrypt(bytes(4) + index.to_bytes(8, "little"), sealed, head)
        for thread in threads:
            thread.join()


class AccessUnits(unittest.TestCase):
    def test_parameter_sets_and_delimiters_are_removed(self):
        sps, pps, aud, sei, idr = nal(7), nal(8), nal(9), nal(6), nal(5, b"slice data")
        self.assertEqual(strip_parameter_sets(aud + sps + pps + sei + idr), sei + idr)

    def test_plain_slices_pass_through_untouched(self):
        unit = nal(1, b"p") + nal(1, b"q")
        self.assertEqual(strip_parameter_sets(unit), unit)

    def test_hevc_uses_its_own_nal_types(self):
        def hevc_nal(kind):
            data = bytes([kind << 1, 1]) + b"\x00"
            return len(data).to_bytes(4, "big") + data

        vps, sps, pps, slice_ = hevc_nal(32), hevc_nal(33), hevc_nal(34), hevc_nal(19)
        self.assertEqual(strip_parameter_sets(vps + sps + pps + slice_, hevc=True), slice_)

    def test_a_truncated_unit_does_not_raise(self):
        self.assertEqual(strip_parameter_sets(b"\x00\x00\x00\x09\x65"), b"\x00\x00\x00\x09\x65")

    def test_header_constants(self):
        self.assertEqual((mirror.HEADER_LEN, mirror.TAG_LEN), (128, 16))


if __name__ == "__main__":
    unittest.main(verbosity=2)
