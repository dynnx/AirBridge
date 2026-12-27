"""Setup check, report, updater, shortcuts, texts and self-test.  Nothing here reaches the internet,
registers a real shortcut or starts an installer."""
import contextlib
import hashlib
import http.server
import importlib.util
import io
import ipaddress
import json
import os
import plistlib
import re
import socket
import dataclasses
import struct
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
if "AIRBRIDGE_HOME" not in os.environ:
    _home = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    os.environ["AIRBRIDGE_HOME"] = _home.name

from fake_manager import FakeManager  # noqa: E402

from airbridge import __version__ as airbridge_version  # noqa: E402
from airbridge import checks, firewall, hotkeys, report, selftest, text, updater, vdisplay  # noqa: E402
from airbridge.model import (ERR_FIREWALL, ERR_UPDATE, EXTEND, IPAD, LIVE, MIRROR, OFFLINE, READY, TV,  # noqa: E402
                             Check, Device, DeviceView, Found, History, Stats)


def setUpModule():
    text.set_language("en")                              # whatever this Windows speaks


def encoders(*ids):
    names = {"nvenc": "NVIDIA", "qsv": "Intel", "software": "Software"}
    found = [types.SimpleNamespace(id=i, name=names[i], hevc=i != "software", max_fps=120) for i in ids]
    fake = types.ModuleType("airbridge.encoders")
    fake.available = lambda refresh=False: found
    return fake


@contextlib.contextmanager
def fake_module(name, module):
    """Stand-in for airbridge.<name>, whether the real one is loaded or not."""
    import airbridge
    with mock.patch.dict(sys.modules, {f"airbridge.{name}": module}), \
            mock.patch.object(airbridge, name, module, create=True):
        yield


# --------------------------------------------------------------------------- check my setup
class SetupCheck(unittest.TestCase):
    HOME = [ipaddress.ip_interface("192.168.1.20/24")]

    def ipad(self, address="", state=OFFLINE, route="", name="Studio iPad", **more):
        return DeviceView(Device("ipad:1", IPAD, name, address=address), state, route=route, **more)

    def network(self, *views, networks=None, name="Home"):
        return checks._network(views, self.HOME if networks is None else networks, lambda: name)

    def test_ipad_on_a_phone_hotspot(self):
        line = self.network(self.ipad("172.20.10.3"))
        self.assertIs(line.ok, False)
        for part in ("Studio iPad", "hotspot", '"Home"', "cable"):
            self.assertIn(part, line.text)

    def test_ipad_on_a_hotspot_works_by_cable(self):
        line = self.network(self.ipad("172.20.10.3", LIVE, "Cable"))
        self.assertIsNone(line.ok)
        self.assertIn("works by cable", line.text)
        self.assertIn("hotspot", line.text)

    def test_other_network_that_is_no_known_hotspot(self):
        line = self.network(self.ipad("10.0.0.7"), name="")
        self.assertIs(line.ok, False)
        self.assertIn("another network", line.text)
        self.assertIn("same Wi-Fi as this PC", line.text)

    def test_the_pc_is_the_one_on_the_hotspot(self):
        line = self.network(self.ipad(), networks=[ipaddress.ip_interface("172.20.10.2/28")])
        self.assertIs(line.ok, False)
        self.assertIn("This PC is on a phone's hotspot", line.text)

    def test_closed_app_is_not_a_fault(self):
        for address in ("192.168.1.30", "", "nonsense"):
            line = self.network(self.ipad(address))
            self.assertIsNone(line.ok)
            self.assertIn("Open AirBridge", line.text)

    def test_devices_that_answer_are_fine_whatever_their_address(self):
        self.assertIs(self.network(self.ipad("10.9.9.9", READY, "Wi-Fi")).ok, True)
        self.assertIs(self.network(self.ipad("192.168.1.30", LIVE, "Cable")).ok, True)
        self.assertIs(self.network().ok, True)

    def test_tv(self):
        tv = DeviceView(Device("tv:1", TV, "Living Room", address="192.168.7.5"))
        line = self.network(tv)
        self.assertIs(line.ok, False)
        self.assertNotIn("cable", line.text)
        tv.device.address = "192.168.1.5"
        self.assertIn("Turn it on", self.network(tv).text)

    def test_no_network(self):
        self.assertIs(self.network(networks=[]).ok, False)
        self.assertIsNone(self.network(self.ipad("", LIVE, "Cable"), networks=[]).ok)

    def test_own_networks_leave_out_vpn_and_cable(self):
        def adapter(name, address):
            ip = types.SimpleNamespace(ip=address, network_prefix=24, is_IPv4=True)
            return types.SimpleNamespace(nice_name=name, ips=[ip])
        found = [adapter("Intel Wi-Fi 6", "192.168.1.20"), adapter("Tailscale Tunnel", "100.64.0.1"),
                 adapter("Apple Mobile Device Ethernet", "172.20.10.2"), adapter("Loopback", "127.0.0.1"),
                 adapter("Realtek", "169.254.3.4")]
        with mock.patch.object(checks.ifaddr, "get_adapters", return_value=found):
            self.assertEqual(checks.pc_networks(), self.HOME)

    def run_all(self, manager, found=("nvenc",), driver=True, cable="no-ipad", allowed=True):
        with fake_module("encoders", encoders(*found)), \
                mock.patch.object(vdisplay, "driver_installed", return_value=driver), \
                mock.patch.object(checks, "pc_networks", return_value=self.HOME), \
                mock.patch.object(checks, "network_name", return_value="Home"), \
                mock.patch.object(checks, "cable_status", return_value=cable), \
                mock.patch.object(checks, "graphics_cards", return_value=[("NVIDIA GeForce", "32.0")]), \
                mock.patch.object(firewall, "ipad_allowed", return_value=allowed):
            return {line.id: line for line in checks.run(manager)}

    def test_all_lines_in_order_and_fixes(self):
        manager = FakeManager()
        lines = self.run_all(manager)
        self.assertEqual(list(lines), ["graphics", "driver", "network", "firewall", "cable", "versions"])
        self.assertTrue(all(line.text and line.title for line in lines.values()))
        self.assertIs(lines["graphics"].ok, True)
        manager._views = [v for v in manager._views if v.route != "Cable"]
        lines = self.run_all(manager, found=(), driver=False, cable="no-driver")
        self.assertEqual((lines["graphics"].ok, lines["graphics"].fix), (False, "url:https://www.nvidia.com/drivers"))
        self.assertEqual((lines["driver"].ok, lines["driver"].fix), (False, "driver"))
        self.assertEqual((lines["cable"].ok, lines["cable"].fix), (None, "url:" + checks.APPLE_DEVICES))
        self.assertIsNone(self.run_all(manager, found=("software",))["graphics"].ok)

    def test_driver_is_optional_without_extra_screens(self):
        self.assertIsNone(self.with_views([DeviceView(Device("tv:1", TV, "TV", show=MIRROR))], driver=False)
                          ["driver"].ok)

    def with_views(self, views, found=(), **options):
        manager = FakeManager()
        manager._views, manager.found = list(views), lambda: list(found)
        return self.run_all(manager, **options)

    def test_firewall_only_matters_for_safari(self):
        manager = FakeManager()
        manager.app.browser_enabled = False
        self.assertIs(self.run_all(manager, allowed=False)["firewall"].ok, True)
        manager.app.browser_enabled = True
        line = self.run_all(manager, allowed=False)["firewall"]
        self.assertEqual((line.ok, line.fix), (False, "firewall"))
        self.assertIs(self.run_all(manager)["firewall"].ok, True)
        blocked = DeviceView(Device("tv:1", TV, "Old TV"), "error", error_kind=ERR_FIREWALL)
        self.assertIn("Old TV", self.with_views([blocked])["firewall"].text)

    def test_cable_asks_the_apple_service(self):
        for devices, expected in (([], "no-ipad"), ([{"DeviceID": 4}], "ipad")):
            with socket.create_server(("127.0.0.1", 0)) as server:
                def answer():
                    with server.accept()[0] as peer:
                        size = struct.unpack("<I", peer.recv(4))[0] - 4
                        while size > 0:
                            size -= len(peer.recv(size))
                        body = plistlib.dumps({"DeviceList": devices})
                        peer.sendall(struct.pack("<IIII", len(body) + 16, 1, 8, 1) + body)
                threading.Thread(target=answer, daemon=True).start()
                self.assertEqual(checks.cable_status(server.getsockname()), expected)
        self.assertEqual(checks.cable_status(("127.0.0.1", 1)), "no-driver")

    def test_versions(self):
        old = self.ipad(error_kind=ERR_UPDATE, detail="Update AirBridge on the iPad.")
        self.assertEqual(self.with_views([old])["versions"].text, "Update AirBridge on the iPad.")
        found = Found("ipad:2", IPAD, "Kitchen", detail="Has an older AirBridge app", old=True)
        self.assertIs(self.with_views([], [found])["versions"].ok, False)

    def test_one_broken_check_does_not_hide_the_others(self):
        manager = FakeManager()
        manager.found = mock.Mock(side_effect=RuntimeError)
        with self.assertLogs("airbridge.checks", "WARNING"):
            lines = self.run_all(manager)
        self.assertEqual(len(lines), 6)
        self.assertIsNone(lines["versions"].ok)


# --------------------------------------------------------------------------- report
class Report(unittest.TestCase):
    NASTY = [
        ("could not open C:\\Users\\Zoë Müller\\Desktop\\Tax 2025\\list.txt", ["Zoë", "Müller", "Tax", "list"]),
        ("copy to C:/Users/bob/x failed", ["bob"]), ("path 'C:\\\\Users\\\\bob\\\\secret plan'", ["bob", "plan"]),
        (r"\\?\C:\Users\bob\a", ["bob"]), (r"\\NAS-SMITH\share\private film.mkv", ["SMITH", "film"]),
        ("no answer from 192.168.1.57:7000", ["192.168", "7000"]),
        ("no answer from fe80::1c2d:3e4f:5a6b:7c8d%12: gone", ["fe80", "7c8d", "%12"]),
        ("address 2001:db8::7 used", ["2001", "db8"]), ("::ffff:192.168.1.5 x", ["192", "1.5"]),
        ("device AA:BB:CC:0D:EE:FF and aa-bb-cc-0d-ee-ff", ["AA:BB", "aa-bb", "FF", "ff"]),
        ("id 0f8fad5b-d9cb-469f-a165-70867728950e", ["0f8fad5b", "950e"]),
        ("pc " + "a1" * 16, ["a1a1"]), ("udid 00008110-001A2B3C4D5E6F70", ["00008110", "6F70"]),
        ("the page http://192.168.1.20:47800/?k=AbCdEf12 opened", ["192", "AbCdEf"]),
        ("the code 482913 did not match", ["482913"]), ("the code 482 913 did not match", ["482", "913"]),
        ("PIN 1234 wrong, pin=9876", ["1234", "9876"]), ("password: hunter two", ["hunter", "two"]),
        ('window "Letter to my doctor - Word" closed', ["Letter", "doctor"]),
        ("window 'Mum's birthday' closed", ["Mum", "birthday"]), ("window “Diary” closed", ["Diary"]),
        ("mail anna.k@example.org", ["anna", "example"]),
        ("Schlafzimmer von Jan._airplay._tcp.local. vanished", ["Schlafzimmer", "Jan"]),
        ("host Annas-iPad.local is gone", ["Annas"]), ("found Peter's iPad and Eva Lind’s Apple TV", ["Peter", "Eva", "Lind"]),
        ("DESKTOP-Q7X1 busy, desktop_q7x1 busy", ["Q7X1", "q7x1"]), ("Bob’s Studio iPad left", ["Bob", "Studio"]),
        ("BOBS-STUDIO-IPAD.lan", ["BOB", "STUDIO"]), ("user bob_backup and Bob", ["bob", "Bob"]),
        ("notes.exe with My Diary 2025", ["Diary", "notes"]), ("key Zx9-abcdefghijkl", ["abcdef"]),
    ]
    PRIVATE = ["DESKTOP-Q7X1", "bob", "Bob's Studio iPad", "notes.exe", "My Diary 2025", "iPad", "", "x"]

    def test_a_huge_log_line_does_not_hang_the_app(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(report, "APP_DIR", Path(folder)):
            (Path(folder) / "airbridge.log").write_text(
                "2026-01-01 10:00:00,000 ERROR capture: " + "a-" * 60_000 + "\n")
            began = time.monotonic()
            self.assertEqual(len(report._log_lines(report.Scrubber(self.PRIVATE))), 1)
            self.assertLess(time.monotonic() - began, 2.0)

    def test_nasty_samples(self):
        scrub = report.Scrubber(self.PRIVATE)
        for sample, secrets in self.NASTY:
            for secret in secrets:
                self.assertNotIn(secret, scrub(sample), sample)

    def test_useful_things_stay(self):
        scrub = report.Scrubber(self.PRIVATE)
        for sample in ("iPad15,7 stopped at 12:30:45 after 60 pictures", r"screen \\.\DISPLAY18 is gone",
                       "NvEncoder error 0x80070005, exit code 3", "2360x1640 at 120 Hz, 30 Mbit/s", "can't and won't",
                       "std::vector too long", "the iPad didn't answer, it's asleep"):
            self.assertEqual(scrub(sample), sample)
        self.assertEqual(scrub('File "C:\\Users\\bob\\AirBridge\\airbridge\\pool.py", line 20, in run'),
                         "File pool.py line 20, in run")

    def test_whole_report(self):
        app = FakeManager().app
        app.pc_name, app.ipad_key, app.browser_enabled = "GRETAS-PC", "qwertyuiopASDFGH", True
        app.receiver_names = {"192.168.1.9": "Gretas Schlafzimmer"}
        views = [DeviceView(Device("ipad:0f8fad5b-d9cb-469f-a165-70867728950e", IPAD, "Greta’s Tablet", "iPad (A16)",
                                   "192.168.1.60", "c2VjcmV0c2VjcmV0", show=EXTEND, window="word.exe|Love letter",
                                   width=2360, height=1640),
                            "error", "Greta's Tablet at 192.168.1.60 left. ```\n<img src=x> @octocat", "network",
                            stats=Stats(60, 14.2, 9.4, 2360, 1640, "H.264", "NVIDIA"))]
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "airbridge.log").write_text(
                "2026-12-25 12:00:00,000 INFO Uncle Tom found\n"
                "2026-12-25 12:00:01,000 WARNING Gretas Schlafzimmer (192.168.1.9) gone, Love letter too ```\n"
                "2026-12-25 12:00:02,000 ERROR unhandled exception\nTraceback (most recent call last):\n"
                '  File "C:\\Users\\greta\\airbridge\\pool.py", line 7, in run\nOSError: C:\\Users\\greta\\x\n'
                "2026-12-25 12:00:03,000 INFO key qwertyuiopASDFGH\n", encoding="utf-8")
            with mock.patch.object(report, "APP_DIR", Path(folder)), fake_module("encoders", encoders("nvenc")), \
                    mock.patch.object(report, "_about_this_pc", return_value=["greta"]), \
                    mock.patch.object(checks, "graphics_cards", return_value=[("NVIDIA GeForce RTX 4070", "32.0.15.6")]):
                made = report.build(app, views, [Check("network", "Network", False, "Greta's Tablet is lost")])
        for secret in ("greta", "192.168", "0f8fad5b", "c2vjcm", "love", "word.exe", "qwerty", "uncle",
                       "schlafzimmer", "<img", "@octocat"):
            self.assertNotIn(secret, made.lower())
        for useful in ("iPad (A16)", "2360x1640", "14.2 Mbit/s", "RTX 4070, driver 32.0.15.6", "NVIDIA + HEVC",
                       "File pool.py line 7", "network PROBLEM", "OSError", "Safari page: on"):
            self.assertIn(useful, made)
        self.assertEqual(made.count("```"), 2)

    def test_how_it_runs(self):
        app = FakeManager().app
        app.pc_name = "GRETAS-PC"
        views = [DeviceView(Device("ipad:0f8fad5b", IPAD, "Greta’s Tablet", "iPad (A16)", "192.168.1.60", "c2VjcmV0",
                                   show=EXTEND, window="word.exe|Love letter", width=2360, height=1640, sound=True)),
                 DeviceView(Device("ipad:2", IPAD, "Kitchen", "Greta’s Tablet `x` <b>", window="")),
                 DeviceView(Device("ipad:3", IPAD, "Never Seen"), detail="Greta's Tablet at 192.168.1.60 left")]
        first = views[0].history = History()
        good = Stats(60, 14.2, 9.0, 2360, 1640, "HEVC", "Intel")
        first.add(1.0, Stats(5, 1, 400, 2360, 1640, "HEVC", "Intel"), 60, 30000, 30000, "Wi-Fi")    # just starting
        for _ in range(7198):
            first.add(1.0, good, 60, 30000, 30000, "Wi-Fi")
        first.add(1.0, dataclasses.replace(good, fps=41, delay_ms=88), 60, 9000, 30000, "Cable")
        first.interruptions = 2
        views[1].history = History()
        views[1].history.add(1.0, good, 60, 0, 30000, "")
        with fake_module("encoders", encoders("qsv")), \
                mock.patch.object(report, "_about_this_pc", return_value=["greta"]), \
                mock.patch.object(checks, "graphics_cards", return_value=[("Intel(R) Iris(R) Xe Graphics", "32.0.1")]):
            made = report.how_it_runs(app, views)
        for secret in ("greta", "192.168", "0f8fad5b", "c2vjcm", "love", "word.exe", "kitchen", "never seen", "<b>"):
            self.assertNotIn(secret, made.lower())
        for useful in ("iPad (A16)", "2360x1640 HEVC by Intel", "over Wi-Fi and Cable", "ran for 2 h 0 min",
                       "interruptions: 2", "60.0 of 60", "41 in the worst second", "1 s below nine tenths",
                       "9 ms on average, 88 ms at worst", "30 Mbit/s wanted, 9 at the lowest", "Iris", "sound"):
            self.assertIn(useful, made)
        self.assertIn("Nothing was shown", report.how_it_runs(app, views[2:]))
        frozen = History()
        for fps in (60, 60, 60, 60, 0, 0, 60):
            frozen.add(1.0, dataclasses.replace(good, fps=fps), 60, 0, 30000, "")
        self.assertEqual(frozen.lowest_fps, 0)

    def test_works_when_everything_else_is_broken(self):
        broken = types.ModuleType("airbridge.encoders")
        with fake_module("encoders", broken), mock.patch.object(report, "APP_DIR", Path("does/not/exist")):
            made = report.build(FakeManager().app, [])
        self.assertIn("AttributeError", made)
        self.assertIn("None added.", made)


# --------------------------------------------------------------------------- updater
class Releases(http.server.BaseHTTPRequestHandler):
    files = {}

    def do_GET(self):
        answer = self.files.get(self.path)
        if isinstance(answer, str):
            self.send_response(302)
            self.send_header("Location", answer)
            self.end_headers()
        elif answer is None:
            self.send_error(404)
        else:
            self.send_response(200)
            self.send_header("Content-Length", str(len(answer)))
            self.end_headers()
            with contextlib.suppress(OSError):
                self.wfile.write(answer)

    def log_message(self, *args):
        pass


class Updater(unittest.TestCase):
    PROGRAM = b"MZ" + bytes(range(256)) * 3000

    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Releases)
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"
        threading.Thread(target=cls.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        patches = [mock.patch.object(updater, "APP_DIR", Path(folder.name)),
                   mock.patch.object(updater.os, "startfile")]
        self.started = [patch.start() for patch in patches][1]
        for patch in patches:
            self.addCleanup(patch.stop)
        self.name = "AirBridge-2.3.0-setup.exe"
        self.release = {"tag_name": "v2.3.0", "body": "Better.", "assets": [
            {"name": name, "browser_download_url": f"{self.base}/{name}"}
            for name in (self.name, updater.SUMS, "AirBridge-2.3.0-win64.zip")]}
        self.serve(hashlib.sha256(self.PROGRAM).hexdigest())

    def serve(self, digest):
        Releases.files = {"/latest": json.dumps(self.release).encode(), f"/{self.name}": "/real",
                          "/real": self.PROGRAM,
                          f"/{updater.SUMS}": f"{'0' * 64}  AirBridge-2.3.0-win64.zip\n{digest} *{self.name}\n".encode()}

    def allowed(self, url):
        return url.startswith(self.base + "/")

    def check(self, current="2.2.0", installed=True):
        return updater.check(api=self.base + "/latest", allowed=self.allowed, current=current, installed=installed)

    def test_from_check_to_start(self):
        update = self.check()
        self.assertEqual((update.version, update.notes, update.can_install), ("2.3.0", "Better.", True))
        seen = []
        path = updater.download(update, lambda done, total: seen.append((done, total)), allowed=self.allowed)
        self.assertEqual(path.read_bytes(), self.PROGRAM)
        self.assertEqual(seen[-1], (len(self.PROGRAM), len(self.PROGRAM)))
        self.assertTrue(updater.install(path))
        self.assertEqual(self.started.call_args[0][0], str(path))

    def test_the_versions_in_use_are_offered_this_one(self):
        self.release["tag_name"] = f"v{airbridge_version}"
        self.serve(hashlib.sha256(self.PROGRAM).hexdigest())
        for before in ("2.2.0", "2.2.0.1"):
            for installed in (True, False):                  # by the setup program, or from the zip
                with self.subTest(before, installed=installed):
                    update = self.check(current=before, installed=installed)
                    self.assertEqual((update.version, update.can_install), (airbridge_version, installed))
        self.assertIsNone(self.check(current=airbridge_version))

    def test_wrong_checksum(self):
        self.serve("1" * 64)
        with self.assertRaises(updater.UpdateError):
            updater.download(self.check(), allowed=self.allowed)
        self.assertEqual(list((updater.APP_DIR / "updates").iterdir()), [])
        self.started.assert_not_called()

    def test_only_a_checked_unchanged_file_is_started(self):
        path = updater.download(self.check(), allowed=self.allowed)
        other = path.with_name("other.exe")
        other.write_bytes(self.PROGRAM)
        path.write_bytes(b"MZ something else")
        with self.assertLogs("airbridge.updater", "WARNING"):
            self.assertFalse(updater.install(path))
            self.assertFalse(updater.install(other))
            self.assertFalse(updater.install(path.with_name("missing.exe")))
        self.started.assert_not_called()

    def test_a_copy_without_installer_gets_the_page(self):
        update = self.check(installed=False)
        self.assertFalse(update.can_install)
        self.assertEqual(update.url, "https://github.com/dynnx/AirBridge/releases/tag/v2.3.0")
        with self.assertRaises(updater.UpdateError):
            updater.download(update, allowed=self.allowed)
        self.assertFalse(updater.installed_build())

    def test_missing_or_ambiguous_checksum_means_the_page(self):
        Releases.files[f"/{updater.SUMS}"] = f"{'1' * 64}  other.exe\n".encode()
        self.assertFalse(self.check().can_install)
        Releases.files[f"/{updater.SUMS}"] = f"{'1' * 64}  {self.name}\n{'2' * 64}  {self.name}\n".encode()
        self.assertFalse(self.check().can_install)

    def test_hostile_answers_neither_hang_nor_surprise(self):
        began = time.monotonic()
        self.assertEqual(updater._sum_for("a" * 64 + " x" + " " * 1_000_000 + "y", "z"), "")
        self.assertLess(time.monotonic() - began, 1.0)
        update = updater.Update("2.3.0", "", self.base + "/a b.exe", "0" * 64)
        with self.assertRaises(updater.UpdateError):
            updater.download(update, allowed=self.allowed)

    def test_quiet_when_there_is_nothing(self):
        self.assertIsNone(self.check(current="2.3.0"))
        self.assertIsNone(self.check(current="2.10.0"))
        for answer in (None, b"", b"[]", b"{}", b"\xff", b'{"tag_name": "../../evil"}', b"x" * (updater.MAX_TEXT + 1)):
            Releases.files["/latest"] = answer
            self.assertIsNone(self.check())
        self.release["prerelease"] = True
        self.serve("1" * 64)
        self.assertIsNone(self.check())
        self.assertIsNone(updater.check(api="http://127.0.0.1:1/", allowed=lambda url: True))

    def test_redirect_to_a_stranger(self):
        update = self.check()
        Releases.files[f"/{self.name}"] = self.base.replace("127.0.0.1", "localhost") + "/real"
        with self.assertRaisesRegex(updater.UpdateError, "unknown address"):
            updater.download(update, allowed=self.allowed)

    def test_size_limit(self):
        update = self.check()
        with mock.patch.object(updater, "MAX_INSTALLER", 1000), self.assertRaisesRegex(updater.UpdateError, "large"):
            updater.download(update, allowed=self.allowed)

    def test_hosts(self):
        for url in ("https://github.com/x", "https://api.github.com/x", "https://objects.githubusercontent.com/x",
                    "https://release-assets.githubusercontent.com:443/x"):
            self.assertTrue(updater.url_allowed(url), url)
        for url in ("http://github.com/x", "https://github.com.evil.org/", "https://evilgithub.com/", "file:///c:/x",
                    "https://github.com@evil.org/", "https://x@github.com/", "https://github.com:8443/",
                    "https://github.io/", "https://[bad", "", "https://github.com:x/"):
            self.assertFalse(updater.url_allowed(url), url)

    def test_versions(self):
        ordered = ["1.9.9", "2.0", "2.2.0-alpha", "2.2.0-beta.2", "2.2.0-beta.10", "2.2.0", "v2.2.1", "2.10.0"]
        for index, lower in enumerate(ordered):
            for higher in ordered[index + 1:]:
                self.assertTrue(updater.newer(higher, lower), (higher, lower))
                self.assertFalse(updater.newer(lower, higher), (lower, higher))
        self.assertFalse(updater.newer("2.0.0", "v2.0"))
        for bad in ("", "latest", "2", "2.2.0; rm", "../2.2.0", "2..0"):
            self.assertIsNone(updater.version_key(bad))


# --------------------------------------------------------------------------- shortcuts
class Shortcuts(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(hotkeys.parse(" alt+CTRL + a"), (3, 0x41, "Ctrl+Alt+A"))
        self.assertEqual(hotkeys.normalize("shift+meta+PageDown"), "Shift+Win+PgDown")
        self.assertEqual(hotkeys.parse("ctrl+F9")[1], 0x78)
        for bad in ("", "A", "Ctrl", "Ctrl+", "Shift+A", "Ctrl+C", "Ctrl+Alt+A+B", "Ctrl+Alt+Del", "Alt+F4", "F5",
                    "Shift+F5", "Ctrl+Alt+ß", "Ctrl+Alt+Home+"):
            with self.assertRaises(ValueError, msg=bad):
                hotkeys.parse(bad)

    def test_register_press_replace_close(self):
        pressed, active, happened = [], {}, threading.Event()

        def register(number, modifiers, key):
            if key == ord("T"):                          # "taken by another program"
                return False
            active[number] = key
            return True

        def on_press(action):
            pressed.append(action)
            happened.set()

        keys = hotkeys.Hotkeys(on_press, register, lambda number: active.pop(number))
        self.addCleanup(keys.close)

        def press(number):
            happened.clear()
            keys._user32.PostThreadMessageW(keys._thread_id, hotkeys._WM_HOTKEY, number, 0)

        self.assertEqual(keys.set({}), [])
        self.assertIsNone(keys._thread)
        refused = keys.set({"pause": "Ctrl+Alt+P", "stop_all": "Ctrl+Alt+T", "connect_last": "junk",
                            "send_window": "", "fly": "Ctrl+Alt+F"})
        self.assertEqual(refused, ["stop_all", "connect_last", "fly"])
        old = next(iter(active))
        press(old)
        self.assertTrue(happened.wait(2))
        self.assertEqual(keys.set({"pause": "Ctrl+Alt+X", "stop_all": "Alt+Ctrl+X"}), ["stop_all"])
        self.assertEqual(list(active.values()), [ord("X")])
        press(old)                                       # a late press of a shortcut that is gone
        press(next(iter(active)))
        self.assertTrue(happened.wait(2))
        self.assertEqual(pressed, ["pause", "pause"])
        thread = keys._thread
        keys.close()
        self.assertFalse(thread.is_alive())
        self.assertEqual(active, {})
        self.assertEqual(keys.set({"pause": "Ctrl+Alt+P"}), [])


# --------------------------------------------------------------------------- texts
class Texts(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        patch = mock.patch.object(text, "LOCALES", self.folder)
        patch.start()
        self.addCleanup(lambda: (patch.stop(), text.set_language("en")))

    def write(self, code, data):
        (self.folder / f"{code}.json").write_text(
            data if isinstance(data, str) else json.dumps(data), encoding="utf-8")

    def test_translation_and_fallback(self):
        self.write("de", {"Stop": "Stopp", "Hi {name}": "Hallo {name}", "Bye {name}": "Tschüss {nam}", "Empty": "",
                          "Bad": 5})
        self.write("template", {})
        self.assertEqual(text.set_language("de-AT"), "de")
        self.assertEqual(text.tr("Stop"), "Stopp")
        self.assertEqual(text.tr("Hi {name}", name="{x}"), "Hallo {x}")
        self.assertEqual(text.tr("Bye {name}", name="Bo"), "Bye Bo")
        for same in ("Empty", "Bad", "Unknown"):
            self.assertEqual(text.tr(same), same)
        self.assertEqual(text.languages(), ["de", "en"])
        self.assertEqual(text.set_language("fr"), "en")
        self.assertEqual(text.tr("Stop"), "Stop")

    def test_windows_language(self):
        self.write("de", {"Stop": "Stopp"})
        with mock.patch.object(text, "windows_language", return_value="de-DE"):
            self.assertEqual(text.set_language(), "de")
        self.assertRegex(text.windows_language(), r"^[a-z]{2,3}(-|$)")

    def test_values(self):
        self.assertEqual(text.tr("{a} of {b}", a=1), "1 of {b}")
        self.assertEqual(text.tr("{n:.1f} {n:d}", n=1.25), "1.2 1.25")
        self.assertEqual(text.tr("{text}", text="x"), "x")
        self.assertEqual(text.tr("{a.__class__} {{b}}", a=1), "{a.__class__} {b}")

    def test_broken_file(self):
        for data in ("{", "[1]", ""):
            self.write("de", data)
            with self.assertLogs("airbridge.text", "WARNING"):
                self.assertEqual(text.set_language("de"), "en")

    def test_collecting(self):
        spec = importlib.util.spec_from_file_location("extract_texts", ROOT / "scripts" / "extract_texts.py")
        extract = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(extract)
        found = list(extract.find('tr("a" "b", x=1)\ntext.tr("c" if x else "d")\ntr(name)\nother("e")\n'))
        self.assertEqual(found, [(1, ["ab"]), (2, ["c", "d"]), (3, None)])
        self.assertEqual(len(extract.problems_of({"{a}": "{b}", "{c}": "{c}", "{d}": ""})), 1)
        self.write("de", {extract.collect(ROOT / "airbridge")[0][0]: "kept", "unused": "x"})
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            extract.main(["--update", "de"])
        data = json.loads((self.folder / "de.json").read_text(encoding="utf-8"))
        self.assertNotIn("unused", data)
        self.assertIn("kept", data.values())
        self.assertIn("Firewall", data)

    def test_own_texts_can_be_collected(self):
        for name in ("checks", "hotkeys", "updater"):
            source = (ROOT / "airbridge" / f"{name}.py").read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"\btr\(\s*f[\"']", source))


# --------------------------------------------------------------------------- self-test
class SelfTest(unittest.TestCase):
    def test_pool_check(self):
        from airbridge.capture import REC_VCODEC, REC_VIDEO
        from airbridge.model import dataclass
        pool = types.ModuleType("airbridge.pool")

        class Subscription:
            def __init__(self, first):
                self.stopped = False
                self.records = [types.SimpleNamespace(type=kind, keyframe=key) for kind, key in first]

            def start(self): pass
            def stop(self): self.stopped = True

            def read_record(self):
                if self.records:
                    return self.records.pop(0)
                while not self.stopped:
                    time.sleep(0.005)
                return None

        @dataclass(frozen=True)
        class StreamSpec:
            kind: str; monitor_handle: int; window_handle: int; width: int; height: int; fps: int  # noqa: E702
            hevc: bool; quality: str; show_cursor: bool  # noqa: E702

        good = [(REC_VCODEC, False), (REC_VIDEO, True), (REC_VIDEO, False)]
        for second, ok in ((good, True), (good[::-1], False), ([], False)):
            starts = [good, second]
            pool.StreamSpec = StreamSpec
            pool.CapturePool = lambda: types.SimpleNamespace(open=lambda spec, kbps: Subscription(starts.pop(0)))
            with fake_module("pool", pool):
                self.assertIs(selftest._pool_check(0.04)["ok"], ok)

    def test_a_crash_of_the_helper_is_never_ok(self):
        from airbridge import capture, encoders as real
        from airbridge.capture import REC_VIDEO, Record

        class Process:
            def __init__(self, pipeline):
                self.exit_code, self.crashed, self.running, self.left = None, False, True, 5

            def start(self): pass
            def died(self, wait): return not self.running

            def read_record(self):
                self.left -= 1
                if self.left > 0:
                    return Record(REC_VIDEO, 0, 0, b"")
                if how == "while recording":
                    self.running, self.crashed, self.exit_code = False, True, 0xC0000374
                return None

            def stop(self):
                self.running = False
                if how == "at the end":
                    self.crashed, self.exit_code = True, 0xC0000374

        for how in ("while recording", "at the end", "not at all"):
            with self.subTest(how), mock.patch.object(capture, "CaptureProcess", Process), \
                    mock.patch.object(capture, "screen_pipeline", return_value="x"), \
                    mock.patch.object(real, "choose"):
                result = selftest._capture_check(0.05)
                self.assertEqual(result["frames"], 4)
                self.assertIs(result["ok"], how == "not at all")
                self.assertEqual(result.get("crashed"), None if how == "not at all" else "0xc0000374")

    def test_a_crash_while_looking_is_a_warning(self):
        parts = {name: {"ok": True} for name in ("_encoder_check", "_capture_check", "_pool_check", "_stream_check",
                                                 "_ui_check")}
        parts["_encoder_check"]["crashes"] = {"qsv": 1}
        with tempfile.TemporaryDirectory() as folder, contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(selftest, "APP_DIR", Path(folder)))
            for name, value in parts.items():
                stack.enter_context(mock.patch.object(selftest, name, return_value=value))
            self.assertEqual(selftest.run(network=False), 0)
            self.assertEqual(json.loads((Path(folder) / "selftest.json").read_text())["warnings"],
                             ["the capture helper crashed 1 times with qsv"])

    def test_result_needs_every_part(self):
        good = {"_encoder_check": {"ok": True}, "_capture_check": {"ok": True, "frames": 5}, "_pool_check": {"ok": True},
                "_stream_check": {"ok": True}, "_ui_check": {"ok": True}}
        for broken in (None, *good):
            with tempfile.TemporaryDirectory() as folder, contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.object(selftest, "APP_DIR", Path(folder)))
                for name, value in good.items():
                    how = {"side_effect": OSError("x")} if name == broken else {"return_value": value}
                    stack.enter_context(mock.patch.object(selftest, name, **how))
                self.assertEqual(selftest.run(network=False), 1 if broken else 0)
                self.assertNotIn("mirror", json.loads((Path(folder) / "selftest.json").read_text()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
