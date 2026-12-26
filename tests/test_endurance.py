"""Long runs, bad networks, sleep, and graphics drivers this project has never seen, without any of them.

What is sped up: the clock the frames are stamped with.  What is real: every frame is packed, sealed,
sent through a socket, opened and checked.  So this shows that counters, clocks and memory hold for two
hours; it cannot show that a graphics card, a radio or a TV does.
"""
import asyncio
import json
import os
import random
import re
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305  # noqa: E402

from airbridge import capture, encoders, sessions  # noqa: E402
from airbridge.capture import FLAG_KEY, REC_VCODEC, REC_VIDEO, Record  # noqa: E402
from airbridge.ipad import channel, protocol as p  # noqa: E402
from airbridge.ipad.outbox import Outbox  # noqa: E402
from airbridge.model import EXTEND, IPAD, MIRROR, Device  # noqa: E402
from airbridge.sender import streamer  # noqa: E402
from airbridge.sender.audio import RATE, SoundStream  # noqa: E402
from airbridge.sender.mirror import HEADER_LEN, MirrorStream  # noqa: E402
from airbridge.sender.streamer import MirrorSender, StreamSettings  # noqa: E402
from airbridge.sender.timing import ReceiverClock, SenderClock, Timeline  # noqa: E402
from airbridge.settings import AppSettings  # noqa: E402
import test_ipad  # noqa: E402

NS = 1_000_000_000
FRAMES = 2 * 3600 * 60                         # two hours at 60 frames a second


# --------------------------------------------------------------------------- two hours
class TwoHours(unittest.TestCase):
    def test_apple_tv(self):
        """432 000 frames to a TV whose clock runs 50 parts per million fast (0.36 s after two hours)."""
        listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(listener.close)
        key, start = os.urandom(32), 100_000 * NS
        now = [start]                                       # this PC's clock, moved by the capture
        seen = {"frames": 0, "beats": 0, "early": 1e9, "late": -1e9, "wrong": []}

        def their_time(ours):
            return int(777 * NS + ours * 1.00005)

        def receiver():
            conn, _ = listener.accept()
            aead, last = ChaCha20Poly1305(key), 0
            with conn, conn.makefile("rb", 1 << 20) as file:
                while len(head := file.read(HEADER_LEN)) == HEADER_LEN:
                    size, kind = struct.unpack_from("<IB", head)
                    body = file.read(size)
                    if kind == 2:
                        seen["beats"] += 1
                    if kind != 0:
                        continue
                    number = seen["frames"]
                    stamp = struct.unpack_from("<Q", head, 8)[0]
                    try:
                        unit = aead.decrypt(bytes(4) + number.to_bytes(8, "little"), body, head)
                    except Exception as exc:                # noqa: BLE001
                        seen["wrong"].append((number, repr(exc)))
                        return
                    if int.from_bytes(unit[5:9], "big") != number or stamp <= last:
                        seen["wrong"].append((number, "out of order"))
                    last = stamp
                    captured = start + number * NS // 60
                    lead = (stamp * NS / 2 ** 32 - their_time(captured)) / 1e6
                    seen["early"], seen["late"] = min(seen["early"], lead), max(seen["late"], lead)
                    seen["frames"] += 1

        clock = SenderClock()
        clock.now_ns = lambda: now[0]
        theirs = ReceiverClock(99)
        timeline = Timeline(75, theirs)

        def feedback():
            """Every 2 s; the answer has whole milliseconds and was up to 5 ms on its way."""
            at = now[0] - random.Random(now[0]).randrange(5_000_000)
            theirs.observe({"X-Apple-RequestReceivedTimestamp": str(their_time(at) // 1_000_000)}, now[0])

        blocks = []

        class Capture:
            count = -1

            def read_record(self):
                self.count += 1
                if self.count == 0:
                    feedback()
                    size = struct.pack("<IIII", 1920, 1080, 60, 1)
                    return Record(REC_VCODEC, 0, 0, size + b"\x01\x64\x00\x28")
                number = self.count - 1
                if number == FRAMES:
                    return None
                if number in (FRAMES // 10, FRAMES - 1):
                    blocks.append(sys.getallocatedblocks())
                captured = start + number * NS // 60
                now[0] = captured + 3_000_000
                if number % 120 == 0:
                    feedback()
                return Record(REC_VIDEO, FLAG_KEY if number % 240 == 0 else 0, captured,
                              b"\0\0\0\x15" + b"\x41" + number.to_bytes(4, "big") + bytes(16))

            def set_bitrate(self, *_):
                pass

        thread = threading.Thread(target=receiver, daemon=True)
        thread.start()
        stream = MirrorStream("127.0.0.1", listener.getsockname()[1], key)
        sender = MirrorSender("127.0.0.1", StreamSettings())
        pretend = mock.Mock(wraps=time, monotonic=lambda: now[0] / 1e9)
        with mock.patch.object(streamer, "time", pretend):
            sender._pump(Capture(), stream, clock, timeline)
        stream.close()
        thread.join(30)
        self.assertEqual(seen["wrong"], [])
        self.assertEqual((seen["frames"], sender._frames_total), (FRAMES, FRAMES))
        self.assertAlmostEqual(seen["beats"], 7200, delta=150)
        # Every frame was due about 75 ms after its capture, on the TV's own clock, to the last one.
        self.assertGreater(seen["early"], 65)
        self.assertLess(seen["late"], 80)
        self.assertLess(blocks[1] - blocks[0], 2000, "it keeps something for every frame")

    def test_ipad(self):
        """The same for the app's protocol: queue, sealing and opening, with times beyond 32 bits."""
        class Pipe:
            def __init__(self, reader):
                self.reader, self.transport = reader, self

            def set_write_buffer_limits(self, high):
                pass

            def get_extra_info(self, _name):
                return None

            def write(self, data):
                self.reader.feed_data(data)

            async def drain(self):
                await asyncio.sleep(0)

        async def run():
            reader, key = asyncio.StreamReader(), os.urandom(32)
            out = channel.Channel(None, Pipe(reader), key, key)
            there = channel.Channel(reader, Pipe(asyncio.StreamReader()), key, key)
            box, blocks = Outbox(6), []
            box.configure(p.pack(p.CONFIG))
            self.assertEqual((await self.through(box, out, there)).kind, p.CONFIG)
            for number in range(FRAMES):
                if number in (FRAMES // 10, FRAMES - 1):
                    blocks.append(sys.getallocatedblocks())
                at = 7_000_000_000 + number * 1_000_000 // 60               # us: more than 32 bits
                box.push(p.pack(p.FRAME, number.to_bytes(4, "big"), at, 1 if number % 240 == 0 else 0),
                         number % 240 == 0)
                message = await self.through(box, out, there)
                if (int.from_bytes(message.payload, "big"), message.time_us) != (number, at):
                    self.fail(f"frame {number} came as {message}")
            self.assertLess(blocks[1] - blocks[0], 2000)
        asyncio.run(run())

    @staticmethod
    async def through(box, out, there):
        await out.send(await box.next(1))
        return await there.receive()


# --------------------------------------------------------------------------- bad networks
class BadLink:
    """A network between the PC and an iPad that stalls the way lost packets make a connection stall."""

    def __init__(self, port, seed=1):
        self.target, self.random = port, random.Random(seed)
        self.stall_every, self.kbytes_per_s = 0.0, 0
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.pairs, self.dead = [], False
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                near, _ = self.listener.accept()
            except OSError:
                return
            if self.dead:
                near.close()
                continue
            far = socket.create_connection(("127.0.0.1", self.target))
            for sock in (near, far):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 32768)
            self.pairs.append((near, far))
            threading.Thread(target=self.copy, args=(near, far, True), daemon=True).start()
            threading.Thread(target=self.copy, args=(far, near, False), daemon=True).start()

    def copy(self, source, sink, bad):
        due = time.monotonic() + self.stall_every
        try:
            while data := source.recv(16384):
                if bad and self.kbytes_per_s:
                    time.sleep(len(data) / 1000 / self.kbytes_per_s)
                if bad and self.stall_every and time.monotonic() > due:
                    time.sleep(self.random.uniform(0.05, 0.35))             # sent again, and again
                    due = time.monotonic() + self.random.uniform(0.2, 2) * self.stall_every
                sink.sendall(data)
        except OSError:
            pass
        for sock in (source, sink):
            sock.close()

    def cut(self):
        for pair in self.pairs:
            for sock in pair:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        self.pairs.clear()

    def close(self):
        self.listener.close()
        self.cut()


class LostPackets(test_ipad.HubCase):
    def over(self, link_options, **capture):
        ipad = self.ipad(known=True)
        ipad.listen()
        self.link = BadLink(ipad.port)
        self.addCleanup(self.link.close)
        for name, value in link_options.items():
            setattr(self.link, name, value)
        self.begin()
        real, ipad.port = ipad.port, self.link.port
        self.announce(ipad)
        ipad.port = real
        made = self.send(ipad, lambda: test_ipad.FakeCapture(every=240, **capture))
        self.until(lambda: ipad.frames > 5, 10)
        return ipad, made

    def test_stalls_do_not_break_the_picture_or_pile_up_delay(self):
        ipad, made = self.over({"stall_every": 0.4}, frame=20000)
        delays, end = [], time.monotonic() + 8
        while time.monotonic() < end:
            time.sleep(0.05)
            delays.append(made._delay.ms)
        self.assertEqual(ipad.problems, [])                                 # every frame could be decoded
        self.assertEqual(ipad.arrivals, 1)
        self.assertGreater(ipad.frames, 150)
        self.assertLess(max(delays), 1000)
        self.link.stall_every = 0.0
        time.sleep(1.5)
        self.assertLess(made._delay.ms, 100)                                # and it recovers

    def test_a_link_that_is_too_slow_gets_a_smaller_picture(self):
        ipad, made = self.over({"kbytes_per_s": 600}, frame=20000)          # wants 1200
        self.until(lambda: made._picture._kbps < 15000, 10)
        self.assertEqual((ipad.problems, ipad.arrivals), ([], 1))

    def test_cut_off_again_and_again(self):
        ipad, made = self.over({})
        for _ in range(5):
            frames = ipad.frames
            self.link.cut()
            self.until(lambda: ipad.frames > frames + 5, 10)
        self.assertEqual(ipad.problems, [])
        self.assertNotIn("error", [state for state, _ in self.states])

    def test_the_pc_slept(self):
        """An hour passes in one moment, and the network needs a while to come back."""
        ipad, made = self.over({})
        real, jump = time.monotonic, [0.0]
        with mock.patch.object(time, "monotonic", lambda: real() + jump[0]):
            self.link.dead = True
            jump[0] = 3600.0
            self.link.cut()
            self.until(lambda: made.state == "waiting")
            time.sleep(1.0)
            frames, self.link.dead = ipad.frames, False
            self.until(lambda: ipad.frames > frames + 30, 15)
            self.assertEqual((made.state, ipad.problems), ("streaming", []))
            self.until(lambda: made._delay.ms < 200)


class LostSound(unittest.TestCase):
    def test_a_tenth_of_the_packets_is_lost(self):
        """The TV asks for what is missing and gets it in time: everything arrives, once, in order."""
        chance = random.Random(3)
        data, control = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(2)]
        for sock in (data, control):
            sock.bind(("127.0.0.1", 0))
            sock.settimeout(1)
            self.addCleanup(sock.close)
        stream = SoundStream("127.0.0.1", "127.0.0.1", SenderClock())
        self.addCleanup(stream.close)
        stream.start(data.getsockname()[1], control.getsockname()[1], Timeline(75))
        ours, got, lost, expected = ("127.0.0.1", stream.control_port), {}, 0, 1
        for piece in range(1000):                                           # ten seconds of sound
            stream.send(piece * 10_000_000, bytes(RATE // 100 * 4))
            for _ in range(stream.sent - (expected - 1)):
                packet = data.recv(4096)
                number = struct.unpack(">H", packet[2:4])[0]
                self.assertEqual(number, expected)
                expected += 1
                if chance.random() >= 0.1:
                    got[number] = packet
                    continue
                lost += 1
                control.sendto(b"\x80\xd5\0\1" + struct.pack(">HH", number, 1), ours)
                while True:
                    answer = control.recv(4096)
                    if answer[1] == 0xD6:
                        got[struct.unpack(">H", answer[6:8])[0]] = answer[4:]
                        break
        self.assertGreater(lost, 50)
        self.assertEqual(sorted(got), list(range(1, expected)))
        self.assertEqual((stream.repeated, stream.failed), (lost, 0))
        times = [struct.unpack(">I", got[n][4:8])[0] for n in sorted(got)]
        self.assertEqual({b - a & 0xFFFFFFFF for a, b in zip(times, times[1:])}, {352})


# --------------------------------------------------------------------------- drivers of other makers
HELPER = r'''
import json, os, re, struct, sys, time
how = json.loads(os.environ["FAKE_DRIVERS"])
def crash(what):
    """The first times, as often as "crash" says; each start leaves a line in the log."""
    with open(os.environ["FAKE_LOG"], "a+") as log:
        log.write(what + "\n"); log.flush(); log.seek(0)
        if log.read().split("\n").count(what) <= how["does"].get("crash", {}).get(what, 0):
            os._exit(-1073740940) if os.name == "nt" else os.kill(os.getpid(), 11)
if sys.argv[1] == "--encoders":
    crash("list " + (sys.argv[2] if len(sys.argv) > 2 else "all"))
    first = {"nvenc": "nvd3d11", "amf": "amf", "qsv": "qsv", "mf": "mf", "software": "openh264"}[sys.argv[2]]
    for name, luid in how["elements"]:
        if name.startswith(first):
            print(f"{name}\t{luid}\tx")
    sys.exit()
element = next(e for e in re.findall(r"\w+enc", sys.argv[1]) if "h26" in e)
does = how["does"].get(element, "ok")
crash("use " + element[:3])
def put(kind, flags, payload):
    head = b"AB" + struct.pack("<BBIQ", kind, flags, len(payload), time.perf_counter_ns())
    sys.stdout.buffer.write(head + payload)
    sys.stdout.buffer.flush()
if does == "broken":
    put(9, 0, b"ERROR: the driver said no"); sys.exit(1)
if does == "hangs":
    time.sleep(60)
put(1, 0, struct.pack("<IIII", 1920, 1080, 60, 1) + b"\x01\x64\x00\x28")
for number in range(60):
    if does == "slow":
        time.sleep(0.0125)
    put(2, 1 if number == 0 else 0, b"\0\0\0\2\x65\x01")
'''
NVIDIA, AMD, INTEL = (0x10DE, 1), (0x1002, 2), (0x8086, 3)
ALL = [("nvd3d11h264enc", 10), ("nvd3d11h265enc", 10), ("amfh264enc", 20), ("amfh265enc", 20),
       ("qsvh264enc", 30), ("qsvh265enc", 30), ("mfh264enc", 30), ("mfh265enc", 30), ("openh264enc", 0)]


class Drivers(unittest.TestCase):
    """The real search for an encoder, with a real process per test encode; only the driver is played."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        script = Path(folder.name) / "helper.py"
        script.write_text(HELPER, encoding="utf-8")
        real = subprocess.Popen

        class Popen(real):
            def __init__(self, args, *more, **options):
                super().__init__([sys.executable, *args], *more, **options)

        self.log = Path(folder.name) / "log"
        for kept in (encoders._problems, encoders._crashes, encoders._off):
            kept.clear()
            self.addCleanup(kept.clear)
        for target, name, value in ((subprocess, "Popen", Popen), (encoders, "_known", None),
                                    (encoders, "TEST_SECONDS", 5.0), (encoders, "APP_DIR", Path(folder.name)),
                                    (capture, "helper_path", lambda: script),
                                    (capture, "helper_environment", lambda intel=False: dict(os.environ))):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def pc(self, cards, driver="", **does):
        """``cards``: (LUID, vendor and model, screens on it as numbers; the first of all is the main one)."""
        luids = {luid for luid, _, _ in cards} | {0}
        elements = [entry for entry in ALL if entry[1] in luids]
        main = next(screen for _, _, screens in cards for screen in screens)
        found = [encoders.Gpu(luid, *model, "card", tuple(
            encoders.Output(rf"\\.\DISPLAY{n}", n, False, n == main) for n in screens), driver)
            for luid, model, screens in cards]
        for patch in (mock.patch.object(encoders, "gpus", lambda: found),
                      mock.patch.dict(os.environ, FAKE_LOG=str(self.log),
                                      FAKE_DRIVERS=json.dumps({"elements": elements, "does": does}))):
            patch.start()
            self.addCleanup(patch.stop)
        return [(e.id, e.hevc) for e in encoders.available(refresh=True)]

    def test_a_laptop_with_intel_graphics(self):
        self.assertEqual(self.pc([(30, INTEL, [1])]), [("qsv", True), ("software", False)])
        chosen = encoders.choose(hevc=True, monitor_handle=1)
        self.assertEqual((chosen.name, chosen.element(True), chosen.gpu), ("Intel", "qsvh265enc", INTEL))

    def test_an_older_intel_without_hevc(self):
        self.assertEqual(self.pc([(30, INTEL, [1])], qsvh265enc="broken"), [("qsv", False), ("software", False)])
        device = Device("ipad:1", IPAD, "iPad", picture="sharp", hevc=True, width=2360, height=1640, show=MIRROR)
        plan = sessions.make_plan(device, sessions.Source("screen", 1, 1920, 1080), AppSettings(),
                                  encoders.choose(monitor_handle=1))
        self.assertFalse(plan.spec.hevc)

    def test_intel_whose_own_way_is_broken_goes_through_windows(self):
        self.assertEqual(self.pc([(30, INTEL, [1])], qsvh264enc="broken"), [("mf", True), ("software", False)])
        self.assertIn("said no", encoders.problems()["qsv"])

    def looks(self, what):
        """How often the helper was started for this since the last call."""
        count = self.log.read_text().split("\n").count(what)
        self.log.write_text("")
        return count

    def test_a_driver_known_to_crash_is_not_even_asked(self):
        self.assertEqual(self.pc([(30, INTEL, [1])], driver="32.0.101.8801"), [("mf", True), ("software", False)])
        self.assertEqual(self.looks("list qsv"), 0)
        self.assertIn("32.0.101.8801", encoders.avoided()["qsv"])
        self.assertEqual(encoders.crashes(), {})
        for driver in ("32.0.101.9033", "32.0.101.7085", "31.0.101.5590", ""):
            with self.subTest(driver):
                self.assertEqual(self.pc([(30, INTEL, [1])], driver=driver)[0][0], "qsv")

    def test_intels_crash_is_remembered(self):
        for where in ("list qsv", "use qsv"):
            with self.subTest(where):
                (self.log.parent / "encoders.json").unlink(missing_ok=True)
                encoders._off.clear()
                encoders._crashes.clear()
                self.log.write_text("")
                pc = lambda driver: self.pc([(30, INTEL, [1])], driver=driver, crash={where: 1})  # noqa: E731
                self.assertEqual(pc("40.1"), [("mf", True), ("software", False)])
                self.assertIn("crash", encoders.problems()["qsv"])
                self.assertEqual((encoders.crashes(), self.looks("list qsv")), ({"qsv": 1}, 1))
                encoders._off.clear()                                     # AirBridge starts anew
                self.assertEqual(self.pc([(30, INTEL, [1])], driver="40.1")[0][0], "mf")
                self.assertEqual(self.looks("list qsv"), 0)
                self.assertEqual(self.pc([(30, INTEL, [1])], driver="40.2")[0][0], "qsv")       # a new driver

    def test_another_crash_is_tried_once_more(self):
        cards = [(20, AMD, [1])]
        self.assertEqual(self.pc(cards, crash={"list amf": 1})[0], ("amf", True))
        self.assertEqual((encoders.crashes(), encoders.avoided()), ({"amf": 1}, {}))
        self.log.write_text("")
        encoders._crashes.clear()
        self.assertEqual(self.pc(cards, crash={"list amf": 9}), [("software", False)])
        self.assertEqual(self.looks("list amf"), 2)
        self.assertEqual(self.pc(cards), [("software", False)])
        encoders._off.clear()
        self.assertEqual(self.pc(cards)[0][0], "amf")

    def test_one_that_crashes_is_better_than_none(self):
        with mock.patch.object(sys.modules[__name__], "ALL", [entry for entry in ALL if entry[0].startswith("qsv")]):
            self.assertEqual(self.pc([(30, INTEL, [1])], driver="32.0.101.8801"), [("qsv", True)])
            encoders.crashed_in_use("qsv")
            self.assertIsNotNone(encoders._known)                   # nothing else to find: no new look

    def test_a_crash_while_sending_changes_the_encoder(self):
        self.pc([(30, INTEL, [1])], driver="40.1")
        self.assertEqual(encoders.choose().id, "qsv")
        encoders.crashed_in_use("qsv")
        self.assertEqual(encoders.choose().id, "mf")
        encoders.crashed_in_use("mf")
        self.assertEqual(encoders.choose().id, "mf")
        encoders.crashed_in_use("mf")
        self.assertEqual(encoders.choose().id, "software")

    def test_a_memory_that_cannot_be_read(self):
        for text in ("", "[]", "{", '{"qsv": 5}'):
            (self.log.parent / "encoders.json").write_text(text)
            self.assertEqual(self.pc([(30, INTEL, [1])])[0][0], "qsv")

    def test_a_pc_with_amd(self):
        self.assertEqual(self.pc([(20, AMD, [1])]), [("amf", True), ("software", False)])
        self.assertEqual(encoders.choose().element(False), "amfh264enc")

    def test_a_slow_card_gets_60(self):
        self.pc([(20, AMD, [1])], amfh264enc="slow")
        self.assertEqual(encoders.choose().max_fps, 60)

    def test_a_driver_that_never_answers(self):
        with mock.patch.object(encoders, "TEST_SECONDS", 1.5):
            began = time.monotonic()
            self.assertEqual(self.pc([(20, AMD, [1]), (30, INTEL, [2])], amfh264enc="hangs"),
                             [("qsv", True), ("software", False)])
        self.assertLess(time.monotonic() - began, 8)

    def test_two_cards(self):
        """A laptop: its own screen on the Intel chip, a socket for another one on the NVIDIA card."""
        self.assertEqual([kind for kind, _ in self.pc([(30, INTEL, [1]), (10, NVIDIA, [2])])],
                         ["qsv", "nvenc", "software"])
        self.assertEqual(encoders.choose(monitor_handle=1).id, "qsv")
        self.assertEqual(encoders.choose(monitor_handle=2).id, "nvenc")
        self.assertEqual(encoders.choose(encoder_id="nvenc", monitor_handle=1).id, "nvenc")   # the person's wish
        text = sessions_pipeline(1, "nvenc")
        self.assertIn("nvd3d11h264enc", text)
        self.assertNotEqual(text, sessions_pipeline(2, "nvenc"))            # the first one crosses the cards

    def test_two_cards_and_the_better_one_is_switched_off(self):
        self.assertEqual([kind for kind, _ in self.pc([(30, INTEL, [1]), (10, NVIDIA, [])],
                                                      nvd3d11h264enc="broken")], ["qsv", "software"])


def sessions_pipeline(monitor, wish):
    from airbridge.pool import StreamSpec, build_pipeline
    spec = StreamSpec(kind="screen", monitor_handle=monitor, window_handle=0, width=1920, height=1080, fps=60,
                      hevc=False, quality="speed", show_cursor=True, encoder=wish)
    return build_pipeline(spec, 20000, encoders.choose(encoder_id=wish, monitor_handle=monitor))


# --------------------------------------------------------------------------- other iPads
class OtherIpads(unittest.TestCase):
    SIZES = {"iPad mini 6 and 7": (2266, 1488, 60), "iPad mini 5": (2048, 1536, 60), "iPad (A16)": (2360, 1640, 60),
             "iPad Pro 11": (2420, 1668, 120), "iPad Pro 13": (2752, 2064, 120), "iPad 7 to 9": (2160, 1620, 60)}

    def test_pictures_fit_every_screen(self):
        encoder = encoders.NVENC
        for name, (width, height, refresh) in self.SIZES.items():
            for turned in (False, True):
                size = (height, width) if turned else (width, height)
                for picture in ("fast", "balanced", "sharp"):
                    for show in (EXTEND, MIRROR):
                        with self.subTest(name, turned=turned, picture=picture, show=show):
                            device = Device("ipad:1", IPAD, name, width=size[0], height=size[1], hevc=True,
                                            refresh=refresh, picture=picture, show=show)
                            extra = sessions.screen_size(device)
                            source = extra[:2] if show == EXTEND else (3840, 2160)
                            spec = sessions.make_plan(device, sessions.Source("screen", 1, *source),
                                                      AppSettings(), encoder).spec
                            self.assertEqual((spec.width % 2, spec.height % 2), (0, 0))
                            self.assertLessEqual((spec.width, spec.height), size)
                            self.assertLessEqual(spec.height, size[1])
                            self.assertAlmostEqual(spec.width / spec.height, source[0] / source[1], delta=0.01)
                            self.assertEqual(extra[2], refresh)
                            self.assertEqual(spec.fps, refresh if picture == "fast" else 60)
                            if picture != "fast" and show == EXTEND:
                                self.assertEqual((spec.width, spec.height), size)       # every pixel of its own


if __name__ == "__main__":
    unittest.main()
