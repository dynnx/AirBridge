"""The iPad side: connections over cable and Wi-Fi, pairing, what is sent, and that delay stays bounded.

Runs the real hub, sender and page server on this PC against the stand-in app (scripts/fake_ipad.py) and
a stand-in for the capture helper, so no GPU, network or iPad is needed.
"""
import asyncio
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import aiohttp

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import fake_ipad  # noqa: E402
import make_vectors  # noqa: E402

from airbridge.capture import FLAG_KEY, REC_AUDIO, REC_VCODEC, REC_VIDEO, Record  # noqa: E402
from airbridge.ipad import channel, hello, hub, links, pairing, qr, sender, server, usb, wifi  # noqa: E402
from airbridge.ipad import protocol as p  # noqa: E402
from airbridge.ipad.outbox import Outbox  # noqa: E402
from airbridge.sender.streamer import StreamSettings  # noqa: E402
from airbridge.sender.timing import qpc_ns  # noqa: E402

AVCC = bytes.fromhex("0142c02affe1")
PC_ID = "00112233445566778899aabbccddeeff"


class FakeCapture:
    """Produces a configuration, then 60 small frames a second; every 10th, or when asked, a key frame."""

    running = 0
    lock = threading.Lock()

    def __init__(self, size=(1280, 720), frame=100, burst=0, ends_after=0, every=10):
        self._size, self._frame, self._burst, self._ends_after = size, frame, burst, ends_after
        self._every = every
        self._count, self._stopped, self._key = 0, threading.Event(), True
        self.bitrates = []

    def start(self):
        with FakeCapture.lock:
            FakeCapture.running += 1

    def stop(self):
        with FakeCapture.lock:
            if not self._stopped.is_set():
                self._stopped.set()
                FakeCapture.running -= 1

    def request_keyframe(self):
        self._key = True

    def set_bitrate(self, kbps, _vbv=None):
        self.bitrates.append(kbps)

    def read_record(self):
        if self._count > self._burst and self._stopped.wait(1 / 60) or self._stopped.is_set():
            return None
        self._count += 1
        if self._count == 1:
            return Record(REC_VCODEC, 0, 0, struct.pack("<IIII", *self._size, 60, 1) + AVCC)
        if self._ends_after and self._count > self._ends_after:
            return None
        key, self._key = self._key or self._count % self._every == 2, False
        return Record(REC_VIDEO, FLAG_KEY if key else 0, qpc_ns(), os.urandom(4) + bytes(self._frame))


class FakeSound(FakeCapture):
    def read_record(self):
        return None if self._stopped.wait(0.01) else Record(REC_AUDIO, 0, qpc_ns(), bytes(1920))


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Server(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.states = []
        self.addCleanup(self.folder.cleanup)
        self.sender = server.BrowserSender(
            StreamSettings(), FakeCapture, key="s3cret-key", bind="127.0.0.1",
            cert_file=Path(self.folder.name) / "page.pem", http_port=free_port(), https_port=free_port(),
            on_state=lambda state, error: self.states.append((state, error)))
        self.sender.start()
        self.addCleanup(self.sender.stop)
        self.wait_for("ready")

    def wait_for(self, state):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if self.sender.state == state:
                return
            time.sleep(0.02)
        self.fail(f"never became {state}: {self.states}")

    def ask(self, method, path, *, secure=False, **kwargs):
        async def run():
            async with aiohttp.ClientSession() as session:
                port = self.sender.https_port if secure else self.sender.http_port
                url = f"{'https' if secure else 'http'}://127.0.0.1:{port}{path}"
                async with session.request(method, url, ssl=False, **kwargs) as answer:
                    return answer.status, await answer.text()
        return asyncio.run(run())

    def watch(self, messages, secure=False):
        async def run():
            async with aiohttp.ClientSession() as session:
                port = self.sender.https_port if secure else self.sender.http_port
                url = f"{'https' if secure else 'http'}://127.0.0.1:{port}/stream"
                got = []
                async with session.get(url, headers={"X-Key": "s3cret-key"}, ssl=False) as answer:
                    while len(got) < messages:
                        size, kind, flags, _, ts = struct.unpack("<IBBHQ", await answer.content.readexactly(16))
                        got.append((kind, flags, ts, await answer.content.readexactly(size)))
                return got
        return asyncio.run(run())

    def test_the_page_holds_no_secret_and_everything_else_needs_the_key(self):
        status, page = self.ask("GET", "/")
        self.assertEqual(status, 200)
        self.assertNotIn("s3cret-key", page)
        self.assertNotIn(self.sender.code, page)
        for headers in ({}, {"X-Key": "wrong"}):
            self.assertEqual(self.ask("GET", "/stream", headers=headers)[0], 403)
            self.assertEqual(self.ask("POST", "/shown", headers=headers, data="1")[0], 403)
        self.assertEqual(FakeCapture.running, 0)

    def test_the_code_is_exchanged_for_the_key_and_guessing_changes_it(self):
        code = self.sender.code
        self.assertEqual(self.ask("POST", "/code", data=code), (200, "s3cret-key"))
        for _ in range(server.MAX_WRONG_CODES):
            self.assertEqual(self.ask("POST", "/code", data="nope")[0], 403)
        self.assertNotEqual(self.sender.code, code)

    def test_a_million_codes_cannot_be_tried_in_a_row(self):
        for _ in range(server.MAX_WRONG_CODES):
            self.ask("POST", "/code", data="nope")
        self.assertEqual(self.ask("POST", "/code", data=self.sender.code)[0], 429)
        with mock.patch.object(server, "CODE_PAUSE", 0.0):
            self.assertEqual(self.ask("POST", "/code", data=self.sender.code), (200, "s3cret-key"))

    def test_a_viewer_gets_the_configuration_then_a_key_frame(self):
        for secure in (False, True):
            with self.subTest(secure=secure):
                got = self.watch(5, secure)
                self.assertEqual(got[0][0], p.CONFIG)
                self.assertEqual(struct.unpack_from("<HHHH", got[0][3]), (1280, 720, 60, 0))
                self.assertEqual(got[0][3][8:], AVCC)
                self.assertEqual([kind for kind, *_ in got[1:]], [p.FRAME] * 4)
                self.assertEqual([flags for _, flags, *_ in got[1:]], [1, 0, 0, 0])

    def test_the_screen_is_captured_only_while_watched(self):
        self.assertEqual(FakeCapture.running, 0)
        self.watch(3)
        self.wait_for("ready")
        time.sleep(sender.LINGER + 0.5)
        self.assertEqual(FakeCapture.running, 0)
        self.assertEqual(self.sender.state, "ready")

    def test_stop_ends_the_session(self):
        self.watch(2)
        self.sender.stop()
        self.assertEqual(self.states[-1], ("stopped", None))
        self.assertEqual(FakeCapture.running, 0)


class NoFinder:
    """Bonjour without a network: a test says what is announced."""

    def __init__(self, on_change):
        self.on_change = on_change

    def close(self):
        pass


class HubCase(unittest.TestCase):
    """A hub with its events noted, one loop for all stand-in iPads and a pretend Apple service."""

    def setUp(self):
        for module, name, value in ((hub, "POLL", 0.15), (hub, "CABLE_RETRY", 0.1), (hub, "MOVE", 0.2),
                                    (sender, "LINGER", 0.6)):                # as in real life, only quicker
            patch = mock.patch.object(module, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.loop = fake_ipad.Loop()
        self.addCleanup(self.loop.close)
        self.usb = fake_ipad.FakeUsb(self.loop)
        self.secrets, self.addresses = {}, {}
        self.log, self.got, self.presences = [], [], []
        self.senders = []
        self.hub = None

    def begin(self, wifi_port=1):
        def paired(id, presence, secret):
            self.secrets[id] = secret
            self.addresses[id] = presence.address
            self.got.append(("paired", id))

        def finder(on_change):
            self.finder = NoFinder(on_change)
            return self.finder

        def changed():
            self.presences.append([(entry.name, entry.route) for entry in self.hub.present()])

        self.hub = hub.Hub(
            PC_ID, "DESKTOP-1", lambda: dict(self.secrets), lambda: dict(self.addresses),
            hub.Events(presence_changed=changed, paired=paired,
                       request=lambda id, value: self.got.append(("request", id, value)),
                       input=lambda id, kind, payload: self.got.append(("input", kind, payload)),
                       size=lambda id, width, height: self.got.append(("size", id, width, height))),
            self.log.append, usb_service=self.usb.address, wifi_port=wifi_port, finder=finder)
        self.hub.start()
        self.addCleanup(self.hub.stop)
        self.until(lambda: hasattr(self, "finder"))
        return self.hub

    def ipad(self, name="Studio", known=False, **options):
        ipad = fake_ipad.FakeIpad(self.loop, name, **options)
        if known:
            secret = os.urandom(32)
            ipad.pcs[PC_ID] = secret
            self.secrets["ipad:" + ipad.id] = secret
        return ipad

    def announce(self, *ipads, version=2, with_id=True):
        self.finder.on_change([wifi.Sighting(i.name, i.id if with_id else "", version, (("127.0.0.1", i.port),))
                               for i in ipads])

    def send(self, ipad, capture=FakeCapture, settings=None, **options):
        self.states = []
        made = sender.AppSender(self.hub, "ipad:" + ipad.id, settings or StreamSettings(), capture,
                                on_state=lambda state, error: self.states.append((state, error)),
                                log=self.log.append, **options)
        self.senders.append(made)
        self.addCleanup(made.stop)
        made.start()
        return made

    def until(self, condition, wait=6.0):
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(0.01)
        self.fail(f"it did not happen; log: {self.log}, events: {self.got[-5:]}")

    def route(self, ipad):
        return next((entry.route for entry in self.hub.present() if entry.id == "ipad:" + ipad.id), "")


class Connections(HubCase):
    def test_what_is_missing_on_the_cable_is_reported(self):
        self.begin()
        self.until(lambda: self.hub.usb_status == usb.NO_IPAD)
        self.usb.plug(7, None)
        self.until(lambda: self.hub.usb_status == usb.NO_APP)
        self.assertNotIn(90, [asked.get("DeviceID") for asked in self.usb.asked])     # seen over Wi-Fi only

    def test_without_apples_driver(self):
        self.usb.close()
        self.begin()
        time.sleep(0.8)
        self.assertEqual(self.hub.usb_status, usb.NO_DRIVER)

    def test_several_ipads_on_the_cable_are_paired_by_it(self):
        ipads = [self.ipad(f"iPad {n}", address=f"192.168.1.{n}") for n in (1, 2, 3)]
        for number, ipad in enumerate(ipads):
            self.usb.plug(number, ipad)
        self.begin()
        self.until(lambda: len(self.secrets) == 3 and len(self.hub.present()) == 3)
        self.assertEqual(self.hub.usb_status, usb.CONNECTED)
        self.assertEqual({ipad.pcs[PC_ID] for ipad in ipads}, set(self.secrets.values()))
        self.assertEqual([ipad.asked for ipad in ipads], [1, 1, 1])
        self.assertEqual(len(set(self.secrets.values())), 3)                 # each has its own
        first = next(entry for entry in self.hub.present() if entry.id == "ipad:" + ipads[0].id)
        self.assertEqual((first.name, first.model, first.route, first.width, first.height, first.fps, first.hevc,
                          first.app, first.address, first.old),
                         ("iPad 1", "iPad (A16)", "Cable", 2360, 1640, 60, True, "2.2.0", "192.168.1.1", False))
        self.assertEqual(ipads[0].pc_names[PC_ID], "DESKTOP-1")
        self.assertEqual(ipads[0].states[0]["live"], False)

    def test_wifi_by_announcement_and_by_the_last_address(self):
        announced, remembered = self.ipad("A", known=True), self.ipad("B", known=True)
        _, port = remembered.listen()
        announced.listen()
        self.addresses["ipad:" + remembered.id] = "127.0.0.1"
        self.begin(wifi_port=port)
        self.until(lambda: self.route(remembered) == "Wi-Fi")
        self.assertEqual(self.route(announced), "")
        self.announce(announced)
        self.until(lambda: self.route(announced) == "Wi-Fi", 1.5)
        self.assertEqual((announced.arrivals, len(announced.open)), (1, 1))

    def test_an_announcement_that_is_out_of_date_leads_to_the_fixed_port(self):
        ipad = self.ipad(known=True)
        _, port = ipad.listen()
        self.begin(wifi_port=port)
        self.finder.on_change([wifi.Sighting("Studio", ipad.id, 2, (("127.0.0.1", free_port()),))])
        self.until(lambda: self.route(ipad) == "Wi-Fi", 8)

    def test_an_address_that_does_not_answer_does_not_slow_the_others(self):
        lost, near = self.ipad("lost", known=True), self.ipad("near", known=True)
        near.listen()
        self.addresses["ipad:" + lost.id] = "192.0.2.7"                      # leads nowhere, by definition
        self.begin()
        time.sleep(0.2)
        began = time.monotonic()
        self.announce(near)
        self.until(lambda: self.route(near) == "Wi-Fi")
        self.assertLess(time.monotonic() - began, 1.0)

    def test_a_stranger_who_announces_a_known_id_gets_nothing_and_does_not_block_the_real_one(self):
        ipad = self.ipad(known=True)
        stranger = self.ipad("Stranger", app_id=ipad.id, pcs={PC_ID: b"x" * 32})
        ipad.listen(), stranger.listen()
        self.begin()
        self.send(ipad)
        self.announce(stranger)
        self.until(lambda: stranger.arrivals)
        time.sleep(0.3)
        self.assertEqual((self.hub.present(), stranger.frames, stranger.configs, stranger.states), ([], 0, 0, []))
        self.finder.on_change([wifi.Sighting("x", ipad.id, 2, (("127.0.0.1", stranger.port), ("127.0.0.1", ipad.port)))])
        self.until(lambda: ipad.frames > 3)
        self.assertEqual((stranger.frames, stranger.states), (0, []))

    def test_one_ipad_cannot_pass_for_another(self):
        ipad = self.ipad(known=True)
        ipad.listen()
        self.begin()
        ipad.id, claimed = "99999999-2222-3333-4444-555555555555", ipad.id
        self.finder.on_change([wifi.Sighting("x", claimed, 2, (("127.0.0.1", ipad.port),))])
        self.until(lambda: any("another iPad" in line for line in self.log))
        self.assertEqual(self.hub.present(), [])

    def test_an_ipad_that_forgot_this_pc_can_be_paired_again(self):
        ipad = self.ipad(known=True)
        ipad.listen()
        ipad.forget(PC_ID)
        self.begin()
        self.announce(ipad)
        self.until(lambda: self.hub.unpaired())
        self.assertIn("Pair it again", self.hub.unpaired()[0].detail)
        self.usb.plug(7, ipad)                                               # the cable mends it too
        self.until(lambda: PC_ID in ipad.pcs)
        self.assertEqual(ipad.pcs[PC_ID], self.secrets["ipad:" + ipad.id])
        self.until(lambda: not self.hub.unpaired())

    def test_an_ipad_that_is_forgotten_here_is_let_go(self):
        ipad = self.ipad(known=True)
        ipad.listen()
        self.begin()
        self.announce(ipad)
        self.until(lambda: self.route(ipad))
        self.secrets.clear()
        self.until(lambda: not self.hub.present() and self.hub.unpaired())
        self.assertEqual(self.hub.unpaired()[0].id, "ipad:" + ipad.id)

    def test_older_and_newer_apps(self):
        old, newer = self.ipad("Old", old=True), self.ipad("Newer", version=3, known=True)
        old.listen(), newer.listen()
        self.usb.plug(7, old)
        self.begin()
        self.until(lambda: self.hub.usb_status == usb.OLD_APP)
        self.until(lambda: self.hub.unpaired())
        self.assertTrue(self.hub.unpaired()[0].old)
        self.usb.unplug(7)
        self.announce(old, version=1, with_id=False)
        self.until(lambda: any(found.name == "Old" for found in self.hub.unpaired()))
        self.announce(newer)
        self.until(lambda: self.route(newer) == "Wi-Fi")
        presence = self.hub.present()[0]
        self.assertTrue(presence.old)
        self.assertIn("this PC", presence.detail)
        self.send(newer)
        time.sleep(0.3)
        self.assertEqual((newer.configs, FakeCapture.running), (0, 0))

    def test_silence_ends_a_connection_but_a_ping_keeps_it(self):
        quiet, lively = self.ipad("quiet", known=True), self.ipad("lively", known=True)
        quiet.pings = False
        quiet.listen(), lively.listen()
        before, hub.SILENCE = hub.SILENCE, 1.6
        self.addCleanup(setattr, hub, "SILENCE", before)
        self.begin()
        self.announce(quiet, lively)
        self.until(lambda: len(self.hub.present()) == 2)
        self.until(lambda: any("quiet left" in line and "silent" in line for line in self.log), 4)
        self.assertFalse(any("lively left" in line for line in self.log))
        self.assertIn(p.PING, lively.open[0].kinds)

    def test_an_app_that_hangs_up_at_once_is_not_called_in_a_tight_loop(self):
        """Two AirBridge with the same PC id do that to each other: the app keeps the newest connection."""
        ipad = self.ipad(known=True)

        async def hang_up(*_):
            raise channel.Closed("enough")
        ipad._handle = hang_up
        ipad.listen()
        self.begin()
        self.announce(ipad)
        self.until(lambda: ipad.arrivals)
        time.sleep(1.5)
        self.assertLessEqual(ipad.arrivals, 5)

    def test_addresses_that_cannot_be_read_end_nothing(self):
        ipad = self.ipad(known=True)
        self.usb.plug(7, ipad)
        with mock.patch.object(links, "own_addresses", side_effect=OSError("no adapters")):
            self.begin()
            self.until(lambda: self.route(ipad) == "Cable")
            time.sleep(0.3)
        self.assertFalse(any("interrupted" in line for line in self.log), self.log)

    def test_a_running_cable_connection_outlives_odd_answers_of_the_service(self):
        ipad = self.ipad(known=True)
        self.usb.plug(7, ipad)
        self.begin()
        self.until(lambda: self.route(ipad) == "Cable")
        with mock.patch.object(usb, "devices", side_effect=usb.UsbError("busy")) as asked:
            self.until(lambda: asked.call_count >= 4)
        self.assertEqual((self.route(ipad), ipad.arrivals), ("Cable", 1))
        self.usb.unplug(7)
        self.until(lambda: not self.hub.present() and self.hub.usb_status == usb.NO_IPAD)

    def test_a_title_with_half_a_character_arrives(self):
        """Windows lets a window have such a title (UTF-16 cut in the middle)."""
        ipad = self.ipad(known=True)
        self.usb.plug(7, ipad)
        self.begin()
        self.hub.send_state(ipad.id, {"live": True, "title": "a\ud83d"})
        self.until(lambda: ipad.states and ipad.states[-1].get("title") == "a?")

    def test_the_address_that_worked_is_tried_whatever_others_announce(self):
        ipad = self.ipad(known=True)
        self.addresses["ipad:" + ipad.id] = "127.0.0.1"
        self.begin()
        self.finder.on_change([wifi.Sighting(str(n), ipad.id, 2, ((f"192.0.2.{n}", 9),)) for n in range(1, 20)])
        self.until(lambda: len(self.hub.places("ipad:" + ipad.id)) == 20)
        self.assertIn(("127.0.0.1", 1), self.hub.places("ipad:" + ipad.id)[:wifi.MAX_PLACES])

    def test_what_the_person_does_arrives(self):
        ipad = self.ipad(known=True)
        ipad.listen()
        self.begin()
        self.announce(ipad)
        self.until(lambda: self.route(ipad))
        ipad.request("start")
        ipad.request("set", sound=True)
        ipad.request("explode")
        ipad.touch((0, 0, 100, 200), (1, 0, 300, 400))
        ipad.key(4, True)
        ipad.type("Zoë")
        ipad.rotate()
        self.until(lambda: ("size", "ipad:" + ipad.id, 1640, 2360) in self.got)
        self.assertEqual(self.got[:5], [
            ("request", "ipad:" + ipad.id, {"action": "start"}),
            ("request", "ipad:" + ipad.id, {"action": "set", "sound": True}),
            ("input", p.TOUCH, bytes.fromhex("02" "00006400c800" "01002c019001")),
            ("input", p.KEY, bytes.fromhex("040001")), ("input", p.TEXT, "Zoë".encode())])
        self.assertEqual(self.hub.present()[0].width, 1640)
        self.hub.send_state(ipad.id, {"live": True, "touch": True})
        self.until(lambda: ipad.states[-1].get("touch"))


class Hostile(HubCase):
    """Whatever one app sends, the hub and the other iPads go on."""

    BAD_HELLOS = tuple(struct.pack("<IBBHQ", size, kind, 0, 0, 0) for size, kind in (
        (0xFFFFFFFF, p.HELLO), (channel.SMALL + 1, p.HELLO), (0, p.HELLO))) + (
        b"\xff" * 16, p.pack(p.HELLO, b"\xff\xfe"), p.pack(p.HELLO, b"[" * 60000), p.pack(p.HELLO, b"[1]"),
        p.pack(p.HELLO, b'{"v": 2}'), p.pack(p.FRAME, b"x"),
        *(p.pack(p.HELLO, json.dumps({"v": 2, "id": "11111111-2222-3333-4444-555555555555", **odd}).encode())
          for odd in ({"id": "../../etc"}, {"id": 5}, {"v": "2"}, {"v": True}, {"v": 10 ** 400})))

    def test_nonsense_over_the_cable(self):
        good = self.ipad("good", known=True)
        self.usb.plug(1, good)
        for number, bad in enumerate(self.BAD_HELLOS):
            for known in (False, True):                                      # plain, and in a proper record
                ipad = self.ipad(f"bad {number}", known=known)
                ipad.garbage = bad
                self.usb.plug(10 + 2 * number + known, ipad)
        self.usb.plug(9, self.ipad("mute"))
        self.usb.devices[9].silent = True
        self.begin()
        self.until(lambda: len(self.usb.asked) > 90)
        self.assertEqual([entry.name for entry in self.hub.present()], ["good"])
        self.assertEqual(self.hub.unpaired(), [])
        self.assertFalse(any("interrupted" in line for line in self.log), self.log)

    def test_odd_values_are_made_harmless(self):
        about = hello.read(channel.Message(p.HELLO, 0, 0, json.dumps({
            "v": 2, "id": "11111111-2222-3333-4444-55555555555A", "name": "a\nb\u202e" + "c" * 500, "model": 7,
            "width": 10 ** 9, "height": -5, "fps": 1.5, "hevc": "yes", "address": "224.0.0.1"}).encode()))
        self.assertEqual((about.id[-1], about.width, about.height, about.fps, about.hevc, about.address, about.model),
                         ("a", 0, 0, 60, False, "", "iPad"))
        self.assertTrue(about.name.startswith("a b c") and len(about.name) <= 64)

    def test_nonsense_after_the_hello(self):
        good, bad = self.ipad("good", known=True), self.ipad("bad", known=True)
        good.listen()
        self.usb.plug(1, bad)
        self.begin()
        self.announce(good)
        self.send(good)
        self.until(lambda: good.frames > 5 and self.route(bad))
        for message in (p.pack(200, b"unknown"), p.pack(p.SHOWN, time_us=2 ** 64 - 1), p.pack(p.SECRET_STORED),
                        p.pack_json(p.SIZE, {"width": 10 ** 12, "height": "x"}), p.pack(p.TOUCH, bytes(60000)),
                        p.pack(p.NEED_KEY), p.pack(p.SIZE, b"nonsense")):
            bad.send(message)
        self.until(lambda: any("bad left" in line for line in self.log))         # only the unreadable JSON is fatal
        self.assertEqual([event for event in self.got if event[0] == "size"], [])
        self.until(lambda: self.route(bad))
        for _ in range(3):
            bad.send(b"".join(p.pack_json(p.REQUEST, {"action": "start"}) for _ in range(500)))
        before = good.frames
        self.until(lambda: good.frames > before + 10)
        self.assertLessEqual(sum(event[0] == "request" for event in self.got), 2 * hub.REQUESTS)
        self.assertEqual(good.problems, [])

    def test_a_handler_that_fails_ends_nothing(self):
        ipad = self.ipad(known=True)
        ipad.listen()
        self.begin()
        self.hub.events.input = lambda *args: 1 / 0
        self.announce(ipad)
        self.until(lambda: self.route(ipad))
        ipad.key(4, True)
        self.until(lambda: any("ZeroDivisionError" in line for line in self.log))
        self.assertEqual(self.route(ipad), "Wi-Fi")

    def test_no_secret_is_ever_logged(self):
        ipad = self.ipad()
        self.usb.plug(1, ipad)
        self.begin()
        self.until(lambda: self.secrets)
        text = " ".join(self.log) + repr(self.hub.present())
        self.assertNotIn(list(self.secrets.values())[0].hex(), text)


class CablePairing(HubCase):
    def test_nothing_is_given_away_before_the_person_says_yes(self):
        ipad = self.ipad()
        ipad.confirm = None
        self.usb.plug(7, ipad)
        self.begin()
        self.until(lambda: self.hub.unpaired())
        found = self.hub.unpaired()[0]
        self.assertEqual((found.id, found.name, found.model, found.detail, found.asking),
                         ("ipad:" + ipad.id, "Studio", "iPad (A16)", "Tap Pair on the iPad", True))
        self.send(ipad)
        time.sleep(0.3)
        self.assertEqual((ipad.pcs, ipad.configs, self.hub.present(), self.got), ({}, 0, [], []))
        ipad.confirm = True
        self.until(lambda: self.route(ipad) == "Cable" and ipad.frames > 5)
        self.assertEqual((ipad.pcs[PC_ID], ipad.problems, self.hub.unpaired()),
                         (self.secrets["ipad:" + ipad.id], [], []))

    def test_a_no_is_respected_until_the_person_asks_or_replugs(self):
        ipad = self.ipad()
        ipad.confirm = False
        self.usb.plug(7, ipad)
        self.begin()
        self.until(lambda: self.hub.unpaired() and self.hub.unpaired()[0].detail == "Not paired yet")
        arrivals = ipad.arrivals
        time.sleep(0.6)
        self.assertEqual((ipad.arrivals, ipad.asked, ipad.pcs, self.secrets), (arrivals, 1, {}, {}))
        ipad.confirm, ipad.pairing_open = True, True
        done = []
        attempt = self.hub.pair("ipad:" + ipad.id)
        self.assertTrue(attempt.by_cable)
        attempt.start(lambda: done.append("code"), lambda ok, text: done.append(ok), lambda left: None)
        self.until(lambda: self.route(ipad) == "Cable" and done)
        self.assertEqual(done, [True])

    def test_an_app_that_refuses_before_its_hello_is_not_taken_for_an_old_one(self):
        """After "Not now", or after this PC was forgotten on it, the app closes as soon as it sees "ABC2"."""
        ipad = self.ipad()

        async def refuse(_channel):
            return
        ipad._ask = refuse
        self.usb.plug(7, ipad)
        self.begin()
        self.until(lambda: self.hub.usb_status in (usb.CONNECTED, usb.OLD_APP))
        self.assertEqual((self.hub.usb_status, self.hub.unpaired()), (usb.CONNECTED, []))

    def test_replugging_asks_again(self):
        ipad = self.ipad()
        ipad.confirm = False
        self.usb.plug(7, ipad)
        self.begin()
        self.until(lambda: ipad.asked == 1 and ipad.declined)
        self.usb.unplug(7)
        self.until(lambda: self.hub.usb_status == usb.NO_IPAD and not self.hub.unpaired())
        ipad.confirm = True
        self.usb.plug(8, ipad)
        self.until(lambda: self.route(ipad) == "Cable")

    def test_an_app_that_answers_with_something_else_gets_no_secret(self):
        ipad = self.ipad()

        async def cheat(channel_):
            connection = fake_ipad.Connection(channel_, True)
            await ipad._introduce(connection, None)
            await connection.send(ipad._hello() + p.pack(p.SECRET_STORED) + p.pack(p.NEED_KEY))
            ipad.asked = (await channel_.receive()).kind
        ipad._ask = cheat
        self.usb.plug(7, ipad)
        self.begin()
        self.until(lambda: self.hub.unpaired() and self.hub.unpaired()[0].detail == "Not paired yet")
        self.assertEqual((ipad.asked, self.secrets), (0, {}))

    def test_an_ipad_that_is_forgotten_here_is_not_asked_at_once(self):
        ipad = self.ipad(known=True)
        self.usb.plug(7, ipad)
        self.begin()
        self.until(lambda: self.route(ipad) == "Cable")
        self.secrets.clear()
        self.until(lambda: not self.hub.present() and self.hub.unpaired())
        time.sleep(0.6)
        self.assertEqual((ipad.asked, self.hub.unpaired()[0].id), (0, "ipad:" + ipad.id))


class Pairing(HubCase):
    def attempt(self, ipad, found=None):
        self.steps = []
        attempt = self.hub.pair(found or "ipad:" + ipad.id)
        attempt.start(lambda: self.steps.append("ready"), lambda ok, text: self.steps.append((ok, text)),
                      lambda left: self.steps.append(left))
        return attempt

    def found(self, **options):
        ipad = self.ipad("Kitchen", **options)
        ipad.listen()
        self.begin()
        self.announce(ipad)
        self.until(lambda: self.hub.unpaired())
        ipad.pairing_open = True
        return ipad

    def shows(self, ipad, number=1):
        self.until(lambda: self.steps.count("ready") == number and ipad.code)
        return ipad.code

    def nothing_was_agreed(self, ipad):
        self.assertEqual((self.secrets, ipad.pcs, self.got), ({}, {}, []))

    def test_the_code_pairs_and_an_ordinary_connection_follows(self):
        ipad = self.found()
        ipad.pairing_open = False
        attempt = self.attempt(ipad)                                         # before its pairing screen is open
        time.sleep(0.2)
        self.assertFalse(self.steps or attempt.submit("000000"))
        ipad.pairing_open = True
        code = self.shows(ipad)
        self.assertFalse(attempt.submit("12345"))                            # not a code, so it costs nothing
        self.assertTrue(attempt.submit(f" {code[:3]} {code[3:]} "))
        self.until(lambda: self.route(ipad) == "Wi-Fi")
        self.assertEqual(self.steps, ["ready", (True, "")])
        self.assertEqual(ipad.pcs[PC_ID], self.secrets["ipad:" + ipad.id])
        self.assertEqual((self.hub.unpaired(), self.got), ([], [("paired", "ipad:" + ipad.id)]))
        self.assertNotIn(code, " ".join(self.log))

    def test_a_wrong_code_brings_a_new_one_three_times(self):
        ipad = self.found()
        attempt, codes = self.attempt(ipad), []
        for number in range(1, 4):
            codes.append(self.shows(ipad, number))
            self.assertTrue(attempt.submit(f"{(int(codes[-1]) + 1) % 1000000:06d}"))
            self.until(lambda: len(self.steps) >= 2 * number)
        self.until(lambda: isinstance(self.steps[-1], tuple))
        self.assertEqual(self.steps[:-1], ["ready", 2, "ready", 1, "ready"])
        self.assertFalse(self.steps[-1][0])
        self.assertGreater(len(set(codes)), 1)
        self.nothing_was_agreed(ipad)

    def test_a_code_that_was_tried_is_never_proved_again(self):
        ipad = self.found()
        attempt = self.attempt(ipad)
        code = self.shows(ipad)
        wrong = f"{int(code) ^ 1:06d}"
        attempt.submit(wrong)
        second = self.shows(ipad, 2)
        rounds = ipad.rounds
        self.assertTrue(attempt.submit(wrong))                               # the same again: costs no try
        self.until(lambda: self.steps == ["ready", 2, "ready", 2, "ready"])
        self.assertEqual((ipad.rounds, ipad.code), (rounds, second))         # and the iPad has heard nothing
        attempt.cancel()
        self.until(lambda: ipad.code is None)
        attempt = self.attempt(ipad)                                         # the dialog is opened again
        self.shows(ipad)
        attempt.submit(wrong)
        self.until(lambda: self.steps == ["ready", 3, "ready"])
        self.assertEqual(ipad.rounds, rounds)
        attempt.submit(ipad.code)
        self.until(lambda: self.steps[-1] == (True, ""))

    def test_every_connection_has_new_keys(self):
        ipad = self.found()
        attempt = self.attempt(ipad)
        for number in (1, 2):
            attempt.submit(f"{int(self.shows(ipad, number)) ^ number:06d}")
        attempt.submit(self.shows(ipad, 3))
        for connections in (1, 2, 3):
            self.until(lambda: len(ipad.connections) == connections and ipad.open)
            self.loop.loop.call_soon_threadsafe(ipad.open[0].channel.abort)
        self.assertGreaterEqual(len(ipad.pc_keys), 12)                       # three ABP2 and three ABW2, both sides
        self.assertEqual(len(set(ipad.pc_keys)), len(ipad.pc_keys))

    def test_a_wrong_first_or_last_bit_is_noticed(self):
        for bit in (0, 19):
            with self.subTest(bit=bit):
                ipad = self.found() if self.hub is None else ipad            # noqa: F821
                ipad.pairing_open, ipad.next_code = True, "000100"
                attempt = self.attempt(ipad)
                self.shows(ipad)
                attempt.submit(f"{100 ^ 1 << bit:06d}")
                self.until(lambda: 2 in self.steps)
                attempt.cancel()
                self.until(lambda: ipad.code is None)
                self.nothing_was_agreed(ipad)

    def test_a_middle_man_as_the_ipad_who_does_not_know_the_code(self):
        """The person types what the real iPad shows; the one who answers this PC can only guess it."""
        for bit, code in ((0, 100), (19, 200)):
            with self.subTest(bit=bit):
                ipad = self.found() if self.hub is None else ipad            # noqa: F821
                ipad.pairing_open, ipad.careless, ipad.next_code = True, True, f"{code:06d}"
                ipad.believes = f"{code ^ 1 << bit:06d}"
                attempt = self.attempt(ipad)
                self.shows(ipad)
                attempt.submit(ipad.next_code)
                self.until(lambda: 2 in self.steps)
                attempt.cancel()
                self.until(lambda: ipad.code is None)
                self.nothing_was_agreed(ipad)

    def test_a_middle_man_as_the_pc_who_does_not_know_the_code(self):
        """The stand-in app does what ipad-app/ does: it hangs up before it shows its own bit."""
        ipad = self.ipad()
        host, port = ipad.listen()
        ipad.pairing_open, ipad.next_code = True, "000100"

        async def guess(code):
            reader, writer = await asyncio.open_connection(host, port)
            private = os.urandom(32)
            ours = channel.public_key(private)
            writer.write(p.MAGIC_PAIR + ours)
            theirs = (await reader.readexactly(33))[1:]
            seen = 0
            try:
                for number, bit in enumerate(pairing.bits(code)):
                    nonce = os.urandom(32)
                    writer.write(pairing.commitment(nonce, b"pc", ours, theirs, number, bit))
                    await reader.readexactly(32)
                    writer.write(nonce)
                    await reader.readexactly(32)
                    seen += 1
            except (asyncio.IncompleteReadError, ConnectionError):
                pass
            writer.close()
            return seen
        self.assertEqual(self.loop.call(guess("000101")), 0)
        self.until(lambda: ipad.code is None)
        self.assertEqual(self.loop.call(guess(f"{100 ^ 1 << 19:06d}")), 19)
        self.assertEqual(ipad.pcs, {})

    def test_being_paired_cannot_be_claimed(self):
        ipad = self.found()
        ipad.skip_rounds = True
        self.attempt(ipad)
        self.until(lambda: self.steps and self.steps[-1] != "ready")
        self.assertFalse(self.steps[-1][0])
        self.nothing_was_agreed(ipad)

    def test_unusable_public_keys_are_refused(self):
        ipad = self.found()
        for public in (bytes(32), b""):                                      # makes the result zero; this PC's own
            ipad.public, before = public, ipad.arrivals
            attempt = self.attempt(ipad)
            self.until(lambda: ipad.arrivals > before)
            time.sleep(0.2)
            self.assertEqual(self.steps, [])                                 # nobody is asked for a code
            attempt.cancel()
            time.sleep(0.1)
        private = os.urandom(32)
        for public in (bytes(32), channel.public_key(private)):
            with self.assertRaises(channel.ProtocolError):
                channel.exchange(private, public)
        self.nothing_was_agreed(ipad)

    def test_the_ipad_closes_its_pairing_screen(self):
        ipad = self.found()
        self.attempt(ipad)
        self.shows(ipad)

        async def drop():
            for task in asyncio.all_tasks():
                if "_accept" in repr(task.get_coro()) or "_wifi" in repr(task.get_coro()):
                    task.cancel()
        ipad.pairing_open = False
        self.loop.call(drop())
        self.until(lambda: self.steps[-1] != "ready")
        self.assertEqual(self.steps[-1], (False, "The iPad closed its pairing screen. Try again."))

    def test_an_address_and_a_cancelled_attempt(self):
        ipad = self.ipad()
        _, port = ipad.listen()
        self.begin(wifi_port=port)
        ipad.pairing_open = True
        attempt = self.attempt(ipad, "address:127.0.0.1")
        self.shows(ipad)
        attempt.cancel()
        self.until(lambda: ipad.code is None)
        self.assertEqual(self.steps, ["ready"])


class Pictures(HubCase):
    def live(self, capture=FakeCapture, **options):
        ipad = self.ipad(known=True)
        ipad.listen()
        self.begin()
        self.announce(ipad)
        made = self.send(ipad, capture, **options)
        self.until(lambda: ipad.frames > 5)
        return ipad, made

    def test_the_picture_starts_with_a_key_frame_and_stops_with_a_word(self):
        ipad, made = self.live()
        self.assertEqual(ipad.config, (1280, 720, 60, p.CODEC_H264))
        self.until(lambda: made._delay.ms > 0 and made.state == "streaming")
        self.assertLess(made._delay.ms, 500)
        made.stop(reason="paused")
        self.until(lambda: ipad.ends)
        frames = ipad.frames
        time.sleep(0.2)
        self.assertEqual((ipad.ends, ipad.frames, ipad.paused), ([{"reason": "paused", "text": ""}], frames, True))
        self.assertEqual([state for state, _ in self.states], ["waiting", "streaming", "stopped"])
        self.assertEqual((FakeCapture.running, self.route(ipad), ipad.problems), (0, "Wi-Fi", []))
        self.send(ipad)
        self.until(lambda: ipad.frames > frames + 5 and not ipad.paused)
        self.assertEqual(ipad.problems, [])

    def test_the_cable_takes_over_and_gives_back(self):
        ipad, made = self.live()
        self.usb.plug(7, ipad)
        self.until(lambda: ipad.source is not None and ipad.source.cable and ipad.frames > 20)
        self.until(lambda: len(ipad.open) == 1)                              # the Wi-Fi one was closed afterwards
        self.assertEqual((ipad.ends, self.route(ipad)), ([{"reason": "replaced", "text": ""}], "Cable"))
        self.assertNotIn([], self.presences[1:])                             # it was never away
        time.sleep(0.5)
        self.assertEqual(ipad.arrivals, 2)                                   # no Wi-Fi while there is a cable
        frames = ipad.frames
        self.usb.unplug(7)
        self.until(lambda: self.route(ipad) == "Wi-Fi" and ipad.frames > frames + 10)
        self.assertEqual((ipad.problems, FakeCapture.running), ([], 1))      # the same capture all the time
        self.assertNotIn("stopped", [state for state, _ in self.states])

    def test_a_burst_at_the_start_does_not_end_the_connection(self):
        """1.3.1 on the real iPad: "viewer connected", "viewer left" 0.7 s later, when the first frames came."""
        ipad, made = self.live(lambda: FakeCapture(burst=60))
        time.sleep(1.0)
        self.assertEqual((ipad.arrivals, len(ipad.connections), ipad.problems), (1, 1, []))
        self.assertFalse(any("left" in line for line in self.log), self.log)

    def test_the_app_comes_and_goes(self):
        ipad, made = self.live()
        ipad.leave()
        self.until(lambda: made.state == "waiting" and not self.hub.present())
        ipad.listen()
        frames = ipad.frames
        self.announce(ipad)
        self.until(lambda: ipad.frames > frames + 5)
        self.assertEqual(ipad.problems, [])
        ipad.leave()
        self.until(lambda: FakeCapture.running == 0, sender.LINGER + 2)      # nobody watches, nothing is captured

    def test_another_size_without_a_new_connection(self):
        ipad, made = self.live()
        made.reconfigure(StreamSettings(width=720, height=1280), lambda: FakeCapture((720, 1280)))
        self.until(lambda: ipad.config[:2] == (720, 1280) and not ipad.waiting_for_key)
        self.assertEqual((ipad.arrivals, ipad.problems, ipad.ends), (1, [], []))
        self.until(lambda: FakeCapture.running == 1)

    def test_several_ipads_at_once_and_a_slow_one_alone_is_slow(self):
        ipads = [self.ipad(f"iPad {n}", known=True) for n in range(4)]
        for ipad in ipads:
            ipad.listen()
        ipads[0].reading_pause = 0.12
        self.begin()
        self.announce(*ipads)
        settings = StreamSettings(bitrate_kbps=20000)
        made = [self.send(ipad, lambda: FakeCapture(frame=40000), settings) for ipad in ipads]
        self.until(lambda: made[0]._picture._kbps < 20000, 8)
        self.until(lambda: all(ipad.frames > 40 for ipad in ipads[1:]))
        self.assertEqual([m._picture._kbps for m in made[1:]], [20000] * 3)
        self.assertEqual([ipad.problems for ipad in ipads], [[]] * 4)        # it skips only to key frames
        self.until(lambda: ipads[0].keys > 1)
        self.assertLess(ipads[0].frames, ipads[1].frames / 2)

    def test_a_capture_that_ends_is_started_again_but_not_for_ever(self):
        ipad = self.ipad(known=True)
        ipad.listen()
        self.begin()
        self.announce(ipad)
        self.send(ipad, lambda: FakeCapture(ends_after=8))
        self.until(lambda: self.states[-1][0] == "error")
        self.assertEqual((ipad.configs, ipad.problems), (sender.RESTARTS + 1, []))
        self.assertIn("picture stopped", self.states[-1][1])
        self.until(lambda: ipad.ends and "picture stopped" in ipad.ends[-1]["text"])

        def broken():
            raise RuntimeError("no encoder was found")
        self.send(ipad, broken)
        self.until(lambda: self.states[-1] == ("error", "no encoder was found"))

    def test_sound_comes_along_only_when_wanted(self):
        ipad, made = self.live(open_audio=FakeSound)
        time.sleep(0.1)
        self.assertEqual(ipad.sound_bytes, 0)
        made.set_sound(True)
        self.until(lambda: ipad.sound_bytes > 1920 * 10)
        made.set_sound(False)
        self.until(lambda: FakeCapture.running == 1)

    def test_the_hub_says_goodbye(self):
        ipad, made = self.live()
        self.hub.stop()
        self.until(lambda: ipad.ends)
        self.assertEqual(ipad.ends[-1]["reason"], "quit")
        self.assertEqual(ipad.arrivals, 1)                                   # and does not come back at once
        self.assertEqual(self.hub.present(), [])
        self.assertFalse(self.hub._thread.is_alive())


class Queue(unittest.TestCase):
    def test_an_overflowing_queue_is_dropped_until_the_next_key_frame(self):
        async def run():
            box = Outbox(3)
            frame = lambda name: p.pack(p.FRAME, name)                       # noqa: E731
            box.configure(p.pack(p.CONFIG))
            self.assertTrue(box.push(frame(b"early"), False))                # ignored: no key frame yet
            for name, key in ((b"K1", True), (b"a", False)):
                self.assertTrue(box.push(frame(name), key))
            self.assertFalse(box.push(frame(b"b"), False))                   # full
            self.assertTrue(box.push(frame(b"c"), False))                    # still waiting
            self.assertTrue(box.push(frame(b"K2"), True))
            self.assertEqual(await box.next(1), p.pack(p.CONFIG))            # had not left yet, so it stays
            self.assertEqual(await box.next(1), frame(b"K2"))
            self.assertEqual(await box.next(0.01), p.pack(p.PING))
        asyncio.run(run())

    def test_a_queue_that_is_emptied_while_somebody_waits(self):
        async def run():
            box = Outbox(3)
            waiting = asyncio.create_task(box.next(5))
            await asyncio.sleep(0.01)
            box.push(b"xxxx\x02", True)
            box.clear_video()
            await asyncio.sleep(0.05)
            self.assertFalse(waiting.done())
            box.put(b"end")
            self.assertEqual(await waiting, b"end")
        asyncio.run(run())

    def test_sound_goes_before_pictures_and_old_sound_is_dropped(self):
        async def run():
            box = Outbox(3)
            box.push(b"xxxx\x02", True)
            for number in range(20):
                box.push_sound(b"%d" % number)
            self.assertEqual(await box.next(1), b"10")
            await asyncio.sleep(0.15)
            self.assertEqual(await box.next(1), b"xxxx\x02")
        asyncio.run(run())


class Formats(unittest.TestCase):
    def test_the_vectors_for_the_app_are_up_to_date(self):
        """The Swift side is checked against the same file; see ipad-app/Tests/VectorCheck."""
        stored = json.loads((ROOT / "docs" / "protocol-vectors.json").read_text(encoding="utf-8"))
        self.assertEqual(make_vectors.vectors(), stored)
        self.assertEqual(stored["wifi"]["key_pc_to_app"][:8], hkdf_by_hand(
            bytes.fromhex(stored["wifi"]["shared"] + stored["wifi"]["secret"]),
            bytes.fromhex(stored["wifi"]["pc_public"] + stored["wifi"]["app_public"]), b"airbridge 2 pc to app").hex()[:8])

    def test_a_record_that_was_changed_repeated_or_moved_is_refused(self):
        async def run(change):
            pipe = asyncio.StreamReader()
            out = channel.Channel(None, make_vectors._NoWriter(), b"k" * 32, b"k" * 32)
            records = [out.seal(p.pack(p.PING)), out.seal(p.pack(p.NEED_KEY))]
            pipe.feed_data(b"".join(change(records)))
            pipe.feed_eof()
            there = channel.Channel(pipe, make_vectors._NoWriter(), b"k" * 32, b"k" * 32)
            return [(await there.receive()).kind for _ in range(2)]
        self.assertEqual(asyncio.run(run(lambda r: r)), [p.PING, p.NEED_KEY])
        flip = lambda data: data[:9] + bytes([data[9] ^ 1]) + data[10:]      # noqa: E731
        for change in (lambda r: [flip(r[0]), r[1]], lambda r: [r[0], r[0]], lambda r: [r[1], r[0]],
                       lambda r: [struct.pack("<I", 2 ** 31), r[0]], lambda r: [struct.pack("<I", 31) + bytes(31)]):
            with self.assertRaises(channel.ProtocolError):
                asyncio.run(run(change))

    def test_announcements_are_read_carefully(self):
        name = "Zoë's iPad." + p.SERVICE
        good = wifi.sighting(name, 5, ["10.0.0.2"], {b"id": b"11111111-2222-3333-4444-555555555555", b"v": b"2"})
        self.assertEqual(good, wifi.Sighting("Zoë's iPad", "11111111-2222-3333-4444-555555555555", 2, (("10.0.0.2", 5),)))
        for properties in ({}, {b"v": None, b"id": None}, {b"v": b"\xff", b"id": b"\xff" * 900}):
            odd = wifi.sighting(name, 5, [], properties)
            self.assertEqual((odd.version, odd.app_id, odd.places), (1, "", ()))


class Bonjour(unittest.TestCase):
    """The real Finder with zeroconf replaced, so that nothing is announced or asked in the network."""

    def test_apps_appear_and_disappear_and_a_silent_one_holds_up_nobody(self):
        never = threading.Event()
        self.addCleanup(never.set)

        def info(_kind, name, _patience):
            if name.startswith("silent"):
                never.wait(5)
                return None
            return mock.Mock(port=5000, properties={b"id": b"11111111-2222-3333-4444-555555555555", b"v": b"2"},
                             parsed_addresses=lambda _version: ["10.0.0.2"])
        seen = []
        with mock.patch.object(wifi, "Zeroconf") as zeroconf, mock.patch.object(wifi, "ServiceBrowser"):
            zeroconf.return_value.get_service_info.side_effect = info
            finder = wifi.Finder(lambda found: seen.append([entry.name for entry in found]))
            finder.add_service(None, None, "silent." + p.SERVICE)
            finder.add_service(None, None, "Studio." + p.SERVICE)
            deadline = time.monotonic() + 3
            while not seen and time.monotonic() < deadline:
                time.sleep(0.01)
            finder.remove_service(None, None, "Studio." + p.SERVICE)
            for number in range(500):                                        # somebody floods the network
                finder.add_service(None, None, f"silent {number}." + p.SERVICE)
            self.assertLessEqual(len(finder._seen), wifi.MAX_NAMES)
            finder.close()
        self.assertEqual(seen, [["Studio"], []])


def hkdf_by_hand(key, salt, info):
    import hashlib
    import hmac
    first = hmac.new(salt, key, hashlib.sha256).digest()
    return hmac.new(first, info + b"\x01", hashlib.sha256).digest()


class Links(unittest.TestCase):
    def test_usb_is_recognised_and_unreachable_adapters_are_left_out(self):
        found = links.classify([
            ("Tailscale Tunnel", ["100.64.0.1"]), ("Hyper-V Virtual Ethernet Adapter", ["172.17.0.1"]),
            ("Realtek Ethernet", ["10.0.0.5"]), ("Intel Wi-Fi", ["192.168.1.7", "169.254.3.3"]),
            ("Apple Mobile Device Ethernet #2", ["172.20.10.2"])], default="192.168.1.7")
        self.assertEqual(links.pick(found, usb=False), links.Link("192.168.1.7", False))
        self.assertEqual(links.pick(found, usb=True), links.Link("172.20.10.2", True))
        self.assertEqual(len(found), 3)


class QrCode(unittest.TestCase):
    def test_format_bits_and_size(self):
        self.assertEqual(qr._format_bits(0), 0b111011111000100)       # from the QR specification
        self.assertEqual(qr._format_bits(4), 0b110011000101111)
        self.assertEqual(len(qr.encode("http://192.168.1.50:47800/?k=AbCdEfGhIjKlMnOp")), 29)
        with self.assertRaises(ValueError):
            qr.encode("x" * 107)


if __name__ == "__main__":
    unittest.main(verbosity=2)
