"""Devices, shared pictures and settings, with a pretended PC, iPads and TV."""
from __future__ import annotations

import dataclasses
import json
import os
import random
import struct
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

HOME = Path(tempfile.mkdtemp(prefix="airbridge-test-"))
os.environ["AIRBRIDGE_HOME"] = str(HOME)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from airbridge import model, pool as pool_mod, sessions, settings  # noqa: E402
from airbridge.capture import FLAG_KEY, REC_VCODEC, REC_VIDEO, Record  # noqa: E402
from airbridge.ipad.protocol import KEY, PEN, POINTER, TOUCH  # noqa: E402
from airbridge.model import (CONNECTING, ERROR, EXTEND, IPAD, LIVE, MIRROR, OFFLINE, PAUSED,  # noqa: E402
                             READY, TV, WINDOW, Device)
from airbridge.pool import CapturePool, StreamSpec  # noqa: E402
from airbridge.sender.streamer import CLOSED_MESSAGE, SILENT_MESSAGE, MirrorSender, StreamStats  # noqa: E402
from airbridge.vdisplay import DriverMissing, NoLongerWanted  # noqa: E402


def wait_for(condition, seconds=4.0):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        if condition():
            return True
        time.sleep(0.005)
    return bool(condition())


# --------------------------------------------------------------------------- pretended parts
class FakeProcess:
    """A capture helper: format, key frame, then a frame every few milliseconds."""
    running_now = set()

    def __init__(self, key, bitrate, interval=0.003):
        self.key, self.interval = key, interval
        self.bitrates, self.key_requests = [bitrate], 0
        self.count, self.want_key = 0, False
        self.quit = threading.Event()
        self.readers = 0

    def start(self):
        FakeProcess.running_now.add(self)

    @property
    def running(self):
        return not self.quit.is_set()

    def read_record(self):
        self.readers += 1
        assert self.readers == 1, "two threads read the helper at once"
        try:
            if self.count and self.quit.wait(self.interval) or self.quit.is_set():
                return None
            self.count += 1
            if self.count == 1:
                return Record(REC_VCODEC, 0, 0, b"format")
            key = self.count == 2 or self.want_key
            if key:
                self.want_key = False
            return Record(REC_VIDEO, FLAG_KEY if key else 0, self.count, b"frame")
        finally:
            self.readers -= 1

    def request_keyframe(self):
        self.key_requests += 1
        self.want_key = True

    def set_bitrate(self, kbps, vbv=None):
        self.bitrates.append(kbps)

    def stop(self):
        self.quit.set()
        FakeProcess.running_now.discard(self)


class FakeSender:
    """Reads its capture on a thread of its own, like the real ones."""
    everyone = []

    def __init__(self, open_capture, settings, on_state, on_stats, log=None):
        self.settings, self.open_capture = settings, open_capture
        self.on_state, self.on_stats = on_state, on_stats
        self.stopping = threading.Event()
        self.frames, self.reconfigured, self.bitrates, self.sound = 0, 0, [], None
        self.stop_reason = None
        self.crash = ""
        self.capture = None
        self.thread = None
        FakeSender.everyone.append(self)

    def start(self):
        self.on_state("connecting", None)
        self.thread = threading.Thread(target=self.run, name="fake-sender", daemon=True)
        self.thread.start()

    def run(self):
        try:
            while not self.stopping.is_set():
                source = self.open_capture
                self.capture = self.source_capture = source()
                self.capture.start()
                try:
                    while not self.stopping.is_set() and source is self.open_capture and not self.crash:
                        record = self.capture.read_record()
                        if record is None:
                            break
                        if record.type == REC_VIDEO:
                            self.frames += 1
                            if self.frames == 1:
                                self.on_state("streaming", None)
                                self.on_stats(StreamStats(fps=60, bitrate_kbps=9000, latency_ms=5,
                                                          encoder_bitrate_kbps=self.settings.bitrate_kbps))
                finally:
                    self.capture.stop()
                if self.crash:
                    raise RuntimeError(self.crash)
                if source is self.open_capture and not self.stopping.is_set():
                    raise RuntimeError("screen capture stopped (test)")
            self.on_state("stopped", None)
        except Exception as exc:
            self.on_state("error", str(exc))

    def stop(self, wait=6.0, reason=None):
        self.stop_reason = reason
        self.stopping.set()
        if self.thread is not None and self.thread is not threading.current_thread():
            self.thread.join(wait)


class FakeAppSender(FakeSender):
    def reconfigure(self, settings, open_capture):
        self.reconfigured += 1
        self.settings, self.open_capture = settings, open_capture

    def set_sound(self, on):
        self.sound = on


class FakeTvSender(FakeSender):
    def __init__(self, open_capture, settings, open_audio=None, **callbacks):
        super().__init__(open_capture, settings, **callbacks)
        self.open_audio = open_audio

    def set_bitrate(self, kbps):
        self.bitrates.append(kbps)

    def stop(self, wait=6.0):
        super().stop(wait)


@dataclasses.dataclass(frozen=True)
class Presence:
    id: str
    name: str = "iPad"
    model: str = "iPad (A16)"
    route: str = "Wi-Fi"
    width: int = 2360
    height: int = 1640
    fps: int = 60
    hevc: bool = True
    app: str = "2.2.0"
    address: str = "192.168.1.60"
    old: bool = False
    share: int = 1


class FakeHub:
    def __init__(self, events, **arguments):
        self.events, self.arguments = events, arguments
        self.here, self.strangers, self.states, self.stopped = {}, [], [], False

    def start(self): pass
    def stop(self): self.stopped = True
    def present(self): return list(self.here.values())
    def unpaired(self): return list(self.strangers)
    def send_state(self, id, state): self.states.append((id, state))
    def pair(self, found_id): return ("attempt", found_id)

    def appear(self, presence):
        self.here[presence.id] = presence
        self.events.presence_changed()

    def leave(self, id):
        self.here.pop(id, None)
        self.events.presence_changed()


@dataclasses.dataclass
class Monitor:
    handle: int
    device: str
    x: int
    y: int
    width: int
    height: int
    refresh: int = 60
    primary: bool = False
    label: str = "Display"


class FakeInjector:
    def __init__(self, rect):
        self.rect, self.calls, self.closed = rect, [], False

    def handle(self, kind, payload): self.calls.append((kind, payload, self.rect()))
    def release_all(self): self.calls.append("release")
    def close(self): self.closed = True


class FakeDisplay:
    def __init__(self, pc):
        self.pc, self.monitor = pc, None

    def busy(self, action):
        with self.pc.guard:
            self.pc.plugging += 1
            self.pc.overlaps += self.pc.plugging > 1
        try:
            time.sleep(self.pc.plug_time)
            return action()
        finally:
            with self.pc.guard:
                self.pc.plugging -= 1

    def create(self, width, height, refresh, wanted=lambda: True):
        def plug():
            if self.pc.driver_missing:
                raise DriverMissing("no driver")
            with self.pc.guard:
                self.pc.number += 1
                self.monitor = Monitor(self.pc.number, rf"\\.\DISPLAY{self.pc.number}", 2560, 0,
                                       width, height, refresh)
                self.pc.screens.append(self.monitor)
        if not wanted():
            raise NoLongerWanted("stopped")
        self.busy(plug)
        if not wanted():
            self.destroy()
            raise NoLongerWanted("stopped")
        return self.monitor

    def resize(self, width, height, refresh=60):
        def change():
            self.monitor.width, self.monitor.height = width, height
            self.pc.resized += 1
            return self.monitor
        return self.busy(change)

    def destroy(self):
        def unplug():
            if self.monitor in self.pc.screens:
                self.pc.screens.remove(self.monitor)
        self.busy(unplug)


class FakeShare:
    def __init__(self, **arguments):
        self.arguments, self.allowed, self.calls = arguments, {}, []

    def allow(self, id, out, into): self.allowed[id] = (out, into)
    def forget(self, id): self.allowed.pop(id, None)
    def link(self, id, up): self.calls.append(("link", id, up))
    def message(self, id, message): return True
    def send_files(self, id, paths): self.calls.append(("files", id, paths))
    def send_clip(self, id, kind, make): self.calls.append(("clip", id, kind))
    def view(self, id): return ()
    def close(self): self.calls.append("close")


class FakePc(sessions.Parts):
    def share(self, **arguments):
        self.the_share = FakeShare(**arguments)
        return self.the_share

    def __init__(self):
        self.guard = threading.Lock()
        self.screens = [Monitor(1, r"\\.\DISPLAY1", 0, 0, 2560, 1440, primary=True)]
        self.number, self.plugging, self.overlaps, self.resized, self.plug_time = 10, 0, 0, 0, 0.002
        self.driver_missing, self.missing_modes, self.asked_modes, self.modes_ok = False, [], [], True
        self.placed, self.scales = [], []
        self.senders, self.injectors = [], []
        self.window = types.SimpleNamespace(handle=77, title="Notes", key="notepad.exe|Notes")
        self.rect, self.on_top, self.window_exists = (100, 100, 800, 600), True, True
        self.receivers, self.paired_tvs = [], {"192.168.1.50"}

    def pool(self): return CapturePool(lambda key, kbps: self.launch(key, kbps))

    def launch(self, key, kbps):
        process = FakeProcess(key, kbps)
        process.start()
        return process, "NVIDIA"

    def hub(self, **arguments):
        self.the_hub = FakeHub(**arguments)
        return self.the_hub

    def keep(self, thing, where):
        where.append(thing)
        return thing

    def app_sender(self, hub, device_id, settings, open_capture, open_audio=None, **callbacks):
        return self.keep(FakeAppSender(open_capture, settings, **callbacks), self.senders)

    def tv_sender(self, address, app, settings, open_capture, **callbacks):
        return self.keep(FakeTvSender(open_capture, settings, **callbacks), self.senders)

    browser_sender = None
    def injector(self, rect, log): return self.keep(FakeInjector(rect), self.injectors)

    def encoder(self, hevc, encoder_id, monitor_handle=0):
        return types.SimpleNamespace(hevc=True, max_fps=120)

    def virtual_display(self): return FakeDisplay(self)
    def screens_in_use(self): return len(self.screens) > 1
    def modes_missing(self, modes): return [m for m in modes if m in self.missing_modes]

    def add_modes(self, modes):
        self.asked_modes.append(modes)
        return self.modes_ok

    def monitors(self):
        with self.guard:
            return [dataclasses.replace(m) for m in self.screens]

    def set_position(self, device, x, y):
        self.placed.append((device, x, y))
        for monitor in self.screens:
            if monitor.device == device:
                monitor.x, monitor.y = x, y
        return True

    def set_scale(self, device, percent): self.scales.append((device, percent)); return True
    def find_window(self, key): return self.window if key == self.window.key else None
    def window_rect(self, handle): return self.rect
    def window_open(self, handle): return self.window_exists
    def window_at(self, handle, x, y): return self.on_top
    def window_focused(self, handle): return self.on_top
    def scan(self, known): return self.receivers
    def tv_paired(self, address): return address in self.paired_tvs
    def forget_tv(self, address): self.paired_tvs.discard(address)
    def addresses(self): return ["192.168.1.20"]


def ipad(number, **changes):
    return Device(f"ipad:{number}", IPAD, f"iPad {number}", secret="x",
                  **{"width": 2360, "height": 1640, **changes})


def tv(**changes):
    return Device("tv:192.168.1.50", TV, "Living Room", address="192.168.1.50", **{"show": MIRROR, **changes})


# --------------------------------------------------------------------------- the pool
class PoolTest(unittest.TestCase):
    def setUp(self):
        self.made = []

        def launch(key, kbps):
            self.made.append(FakeProcess(key, kbps))
            self.made[-1].start()
            return self.made[-1], "NVIDIA"
        self.pool = CapturePool(launch)
        self.addCleanup(self.pool.close)

    def open(self, spec=StreamSpec(), kbps=20000):
        subscriber = self.pool.open(spec, kbps)
        subscriber.start()
        return subscriber

    def test_one_reader_reads_the_helper_itself(self):
        one = self.open()
        self.assertEqual([one.read_record().type for _ in range(3)], [REC_VCODEC, REC_VIDEO, REC_VIDEO])
        count = self.made[0].count
        time.sleep(0.05)
        self.assertEqual(self.made[0].count, count)             # back-pressure: nobody reads ahead
        self.assertEqual(len(one.queue), 0)
        one.stop()
        self.assertIsNone(one.read_record())
        self.assertFalse(self.made[0].running)
        self.assertEqual(self.pool.running, 0)

    def dying(self, a, crashed=True):
        """Make the helper of ``a`` end by itself."""
        process = self.made[-1]
        process.kind, process.crashed, process.exit_code = "qsv", crashed, 0xC0000374
        process.died = lambda: True
        process.quit.set()

    def test_a_helper_that_dies_is_started_again_under_its_readers(self):
        a, b = self.open(kbps=20000), self.open(kbps=15000)
        for one in (a, b):
            while not one.read_record().keyframe:
                pass
        with mock.patch("airbridge.pool._note_crash") as note:
            self.dying(a)
            seen = {}
            for one in (a, b):
                records = seen[one] = []
                while len(self.made) < 2 or not records or not records[-1].keyframe:
                    records.append(one.read_record())
                    self.assertIsNotNone(records[-1])
        note.assert_called_once_with("qsv")
        for records in seen.values():
            self.assertEqual([r.type for r in records][-2:], [REC_VCODEC, REC_VIDEO])
        self.assertEqual(self.made[1].bitrates[0], 15000)
        self.assertEqual((self.pool.deaths, self.pool.running), (1, 1))
        a.stop()
        b.stop()
        self.assertFalse(self.made[1].running)

    def test_a_helper_that_keeps_dying_is_given_up(self):
        a = self.open()
        with mock.patch("airbridge.pool._note_crash"):
            while True:
                self.dying(a)
                if a.read_record() is None:
                    break
                self.assertLess(len(self.made), 20)
        self.assertEqual(len(self.made), 1 + 3)
        self.assertFalse(a.running)

    def test_a_helper_that_cannot_be_started_again_ends_the_picture(self):
        a = self.open()
        a.read_record()
        self.pool._launch = mock.Mock(side_effect=OSError("x"))
        with mock.patch("airbridge.pool._note_crash"):
            self.dying(a)
            self.assertIsNone(a.read_record())

    def test_a_wish_during_the_new_start_is_not_lost(self):
        a, b = self.open(kbps=20000), self.open(kbps=5000)
        a.read_record()
        launch = self.pool._launch

        def slow(key, kbps):
            made = launch(key, kbps)
            b.stop()
            return made
        self.pool._launch = slow
        with mock.patch("airbridge.pool._note_crash"):
            self.dying(a)
            a.need_key = False
            while len(self.made) < 2:
                self.assertIsNotNone(a.read_record())
        self.assertEqual(self.made[1].bitrates, [5000, 20000])

    def test_stopped_while_the_dead_helper_is_replaced(self):
        a = self.open()
        a.read_record()
        launch, inside, go = self.pool._launch, threading.Event(), threading.Event()

        def slow(key, kbps):
            inside.set()
            go.wait(5)
            return launch(key, kbps)
        self.pool._launch = slow
        got = []
        with mock.patch("airbridge.pool._note_crash"):
            self.dying(a)
            reader = threading.Thread(target=lambda: got.append(a.read_record()))
            reader.start()
            self.assertTrue(inside.wait(5))
            began = time.monotonic()
            a.stop()                                            # quitting does not wait for it
            self.assertLess(time.monotonic() - began, 1)
            go.set()
            reader.join(5)
        self.assertEqual(got, [None])
        self.assertFalse(self.made[-1].running)
        self.assertEqual(self.pool.running, 0)

    def test_same_picture_is_shared_and_others_are_not(self):
        a, b, c = self.open(), self.open(), self.open(StreamSpec(width=1280))
        self.assertEqual(len(self.made), 2)
        a.stop()
        self.assertTrue(self.made[0].running)
        b.stop()
        self.assertFalse(self.made[0].running)
        self.assertTrue(c.running)

    def test_a_newcomer_gets_the_format_and_then_a_key_frame(self):
        a = self.open()
        for _ in range(5):
            a.read_record()
        b = self.open()
        got = []
        reader = threading.Thread(target=lambda: got.extend(b.read_record() for _ in range(2)))
        reader.start()
        while reader.is_alive():
            a.read_record()
        self.assertEqual(got[0].type, REC_VCODEC)
        self.assertTrue(got[1].keyframe)
        self.assertGreaterEqual(self.made[0].key_requests, 1)

    def test_a_slow_one_skips_to_a_key_frame_and_does_not_hold_up_the_other(self):
        fast, slow = self.open(), self.open()
        self.assertEqual(slow.read_record().type, REC_VCODEC)
        self.assertTrue(slow.read_record().keyframe)
        began = time.monotonic()
        last = [fast.read_record() for _ in range(40)][-1]
        self.assertLess(time.monotonic() - began, 1.5)
        self.assertLessEqual(len(slow.queue), slow.limit)
        while True:
            record = slow.read_record()
            if record.ts_ns > last.ts_ns:
                break
        self.assertTrue(record.keyframe)

    def test_the_lowest_bitrate_wins(self):
        a, b = self.open(kbps=30000), self.open(kbps=20000)
        self.assertEqual(self.made[0].bitrates[-1], 20000)
        b.set_bitrate(5000)
        self.assertEqual(self.made[0].bitrates[-1], 5000)
        a.set_bitrate(10000)
        self.assertEqual(self.made[0].bitrates[-1], 5000)
        b.stop()
        self.assertEqual(self.made[0].bitrates[-1], 10000)

    def test_stop_while_another_thread_reads(self):
        for both in (False, True):
            a = self.open(StreamSpec(fps=30))
            others = [self.open(StreamSpec(fps=30))] if both else []
            result = []

            def read():
                while (record := a.read_record()) is not None:
                    result.append(record)
            thread = threading.Thread(target=read)
            thread.start()
            time.sleep(0.02)
            a.stop()
            a.stop()
            thread.join(2)
            self.assertFalse(thread.is_alive())
            for other in others:
                self.assertIsNotNone(other.read_record())
                other.stop()
        self.assertEqual(self.pool.running, 0)

    def test_a_helper_that_cannot_start_leaves_nothing(self):
        def launch(key, kbps):
            time.sleep(0.02)
            raise RuntimeError("no encoder")
        pool = CapturePool(launch)
        errors = []

        def start():
            try:
                pool.open(StreamSpec(), 1).start()
            except RuntimeError as exc:
                errors.append(str(exc))
        threads = [threading.Thread(target=start) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, ["no encoder"] * 3)
        self.assertEqual(pool.running, 0)

    def test_an_ended_helper_is_replaced(self):
        a = self.open()
        self.made[0].stop()
        while a.read_record() is not None:
            pass
        b = self.open()
        self.assertEqual(b.read_record().type, REC_VCODEC)
        a.stop()
        self.assertTrue(b.running)

    def test_stop_during_start(self):
        for _ in range(50):
            subscriber = self.pool.open(StreamSpec(), 1)
            thread = threading.Thread(target=subscriber.start)
            thread.start()
            subscriber.stop()
            thread.join()
        self.assertEqual(self.pool.running, 0)
        self.assertFalse([p for p in self.made if p.running])

    def test_pipelines_are_built_for_every_kind(self):
        encoder = types.SimpleNamespace(name="NVIDIA")
        with mock.patch.object(pool_mod.capture_mod, "screen_pipeline", return_value="p") as screen:
            pool_mod.build_pipeline(StreamSpec(monitor_handle=5), 1000, encoder)
            self.assertEqual(screen.call_args.args[8], 5)
            pool_mod.build_pipeline(StreamSpec("window", window_handle=7), 1000, encoder)
            self.assertEqual(screen.call_args.kwargs["window_handle"], 7)
        self.assertIn("videotestsrc", pool_mod.build_pipeline(StreamSpec("test"), 1000, None))


# --------------------------------------------------------------------------- settings
class SettingsTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="airbridge-test-"))
        for name, value in (("SETTINGS_FILE", self.home / "settings.json"),
                            ("CRED_FILE", self.home / "credentials.json")):
            patcher = mock.patch.object(settings, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_round_trip(self):
        app = settings.load()
        self.assertRegex(app.pc_id, "^[0-9a-f]{32}$")
        app.devices = [ipad(1, position=[-5, 7], touch=True), tv()]
        app.theme = "dark"
        settings.save(app)
        self.assertEqual(settings.load(), app)
        self.assertEqual([p.name for p in self.home.iterdir()], ["settings.json"])

    def test_1x_file(self):
        settings.CRED_FILE.write_text(json.dumps({
            "192.168.1.50": {"credentials": "abc", "name": "AirBridge"},
            "192.168.1.51": {"credentials": "abc", "name": "Bedroom"}, "192.168.1.52": {"name": "half"}}))
        settings.SETTINGS_FILE.write_text(json.dumps({
            "last_host": "192.168.1.50", "last_name": "Living Room", "mode": "extend",
            "device_id": "02:00:00:00:00:01", "ipad_key": "k", "resolution": "720p", "fps": 30,
            "bitrate_mbps": 12, "delay": "low", "ipad_paired": True,
            "show_cursor": False, "ipad_secret": "zzz"}))
        app = settings.load()
        self.assertEqual([(d.id, d.name, d.show) for d in app.devices], [
            ("tv:192.168.1.50", "Living Room", EXTEND), ("tv:192.168.1.51", "Bedroom", MIRROR)])
        first = app.devices[0]
        self.assertEqual((first.picture, first.max_height, first.fps, first.bitrate_mbps, first.delay),
                         ("custom", 720, 30, 12, "low"))
        self.assertEqual((app.device_id, app.ipad_key, app.show_cursor), ("02:00:00:00:00:01", "k", False))
        self.assertTrue((self.home / "settings.1x.json").exists())
        self.assertEqual(settings.load(), app)

    def test_damaged_file_is_kept_and_replaced(self):
        for text in ('{"devices": [', "[]", "", "\0\0\0"):
            settings.SETTINGS_FILE.write_text(text)
            app = settings.load()
            self.assertEqual(app.devices, [])
            self.assertEqual((self.home / "settings.damaged.json").read_text(), text)
            self.assertEqual(settings.load().pc_id, app.pc_id)

    def test_bad_values_do_not_spoil_the_rest(self):
        settings.SETTINGS_FILE.write_text(json.dumps({
            "version": 2, "theme": 5, "pc_id": "short", "hotkeys": {"pause": "", "evil": "x"},
            "devices": [{"id": "ipad:1", "kind": "ipad", "name": "A", "fps": 7, "bitrate_mbps": 900,
                         "touch": "yes", "position": [1]},
                        {"id": "ipad:1", "kind": "ipad"}, {"kind": "tv"}, 5]}))
        app = settings.load()
        self.assertEqual(len(app.devices), 1)
        device = app.devices[0]
        self.assertEqual((device.fps, device.bitrate_mbps, device.touch, device.position),
                         (60, 80, False, None))
        self.assertEqual((app.theme, len(app.pc_id), app.hotkeys["pause"]), ("system", 32, ""))
        self.assertNotIn("evil", app.hotkeys)

    def test_a_file_that_cannot_be_read_now_is_not_replaced(self):
        app = settings.load()
        app.devices = [ipad(1)]
        settings.save(app)
        before = settings.SETTINGS_FILE.read_text()
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("in use")), \
                mock.patch.object(settings.shutil, "copy2", side_effect=PermissionError("in use")), \
                mock.patch.object(settings.time, "sleep"):
            fresh = settings.load()
            self.assertEqual(settings.SETTINGS_FILE.read_bytes().decode().replace("\r\n", "\n"), before)
            with self.assertRaises(OSError):
                settings.save(fresh)
        settings.save(fresh)                                         # readable again: a copy is kept first
        self.assertEqual((self.home / "settings.damaged.json").read_text(), before)

    def test_a_crash_while_saving_keeps_the_old_file(self):
        app = settings.load()
        before = settings.SETTINGS_FILE.read_text()
        with mock.patch.object(settings.os, "replace", side_effect=OSError("power cut")):
            with self.assertRaises(OSError):
                settings.save(app)
        self.assertEqual(settings.SETTINGS_FILE.read_text(), before)

    @unittest.skipUnless(sys.platform == "win32", "DPAPI")
    def test_secrets_are_sealed(self):
        secret = bytes(range(32))
        sealed = settings.seal(secret)
        self.assertNotIn(secret.hex(), sealed)
        self.assertEqual(settings.unseal(sealed), secret)
        self.assertEqual((settings.unseal(""), settings.unseal("AAAA")), (b"", b""))


# --------------------------------------------------------------------------- what is sent
class PlanTest(unittest.TestCase):
    ENCODER = types.SimpleNamespace(hevc=True, max_fps=120)

    def plan(self, device, width=2360, height=1640, encoder=ENCODER):
        plan = sessions.make_plan(device, sessions.Source("screen", 9, width, height),
                                  settings.AppSettings(), encoder)
        spec = plan.spec
        return spec.width, spec.height, spec.fps, plan.bitrate_kbps, spec.quality, spec.hevc

    def test_pictures(self):
        self.assertEqual(self.plan(ipad(1, picture="fast", refresh=120)),
                         (1554, 1080, 120, 20000, "speed", False))
        self.assertEqual(self.plan(ipad(1, picture="fast", width=1640, height=2360), 1640, 2360)[:2],
                         (1080, 1554))
        self.assertEqual(self.plan(ipad(1)), (2360, 1640, 60, 30000, "speed", False))
        self.assertEqual(self.plan(ipad(1, picture="sharp", hevc=True)),
                         (2360, 1640, 60, 50000, "quality", True))
        self.assertFalse(self.plan(ipad(1, picture="sharp"))[5])
        self.assertEqual(self.plan(ipad(1, picture="custom", max_height=720, fps=120, bitrate_mbps=7,
                                        refresh=60))[1:4],
                         (720, 60, 7000))
        slow = types.SimpleNamespace(hevc=False, max_fps=30)
        self.assertEqual(self.plan(ipad(1, picture="sharp", hevc=True), encoder=slow)[2::3], (30, False))

    def test_tv_gets_at_most_1080p60_h264(self):
        for picture in ("fast", "balanced", "sharp", "custom"):
            width, height, fps, _, _, hevc = self.plan(tv(picture=picture, fps=120, max_height=0, hevc=True,
                                                          refresh=120), 3840, 2160)
            self.assertEqual((width, height, fps, hevc), (1920, 1080, 60, False))

    def test_sentences(self):
        kinds = {DriverMissing("x"): "driver", "the TV needs its password": "password", CLOSED_MESSAGE: "",
                 "this Apple TV is not paired yet": "unpaired", SILENT_MESSAGE: "network",
                 sessions.FIREWALL_MESSAGE: "firewall", sessions.NO_ENCODER_MESSAGE: "encoder",
                 "This PC has no working video encoder.": "encoder"}
        for error, kind in kinds.items():
            self.assertEqual(sessions.explain(error, "TV").kind, kind, error)


class WindowInputTest(unittest.TestCase):
    """An 800x600 window in a 1600x900 picture: 1200 wide, 200 black on each side."""
    def setUp(self):
        self.covered = self.focused = True
        self.window = sessions.WindowInput(1, lambda x, y: self.covered, lambda: self.focused)

    def send(self, kind, payload):
        return self.window.translate(kind, payload, (100, 100, 800, 600), 1600, 900)

    def touch(self, *fingers):
        data = self.send(TOUCH, bytes([len(fingers)]) + b"".join(
            struct.pack("<BBHH", n, phase, round(x / 1600 * 65535), round(y / 900 * 65535))
            for n, phase, x, y in fingers))
        if data is None:
            return None
        return [struct.unpack_from("<BBHH", data, 1 + 6 * i) for i in range(data[0])]

    def test_places_are_taken_from_the_window(self):
        for x, expected in ((200, 0), (800, 32768), (1400, 65535)):
            self.assertAlmostEqual(self.touch((x // 200, 0, x, 450))[0][2], expected, delta=60)

    def test_bars_take_no_input(self):
        self.assertIsNone(self.touch((0, 0, 100, 450)))
        self.assertIsNone(self.touch((0, 1, 800, 450)))                  # still: it began on the bar
        self.assertIsNone(self.touch((0, 2, 800, 450)))
        self.assertEqual(len(self.touch((0, 0, 800, 450))), 1)
        self.assertEqual(self.touch((0, 1, 50, 450))[0][2], 0)           # held at the edge
        self.assertEqual(self.touch((0, 2, 50, 450))[0][1], 2)
        self.assertIsNone(self.send(POINTER, struct.pack("<BBHH", 1, 0, 0, 0)))
        self.assertIsNone(self.send(POINTER, struct.pack("<BBHH", 1, 0, 32768, 32768)))
        self.assertIsNotNone(self.send(POINTER, struct.pack("<BBHH", 0, 0, 32768, 32768)))
        self.assertEqual(self.send(PEN, struct.pack("<BBHHHbb", 0, 0, 10, 10, 500, 0, 0))[0], 4)
        self.assertIsNone(self.touch())

    def test_a_vanished_finger_is_reported(self):
        self.touch((3, 0, 800, 450))
        self.assertEqual(self.touch(), [])
        self.assertIsNone(self.touch())

    def test_another_program_on_top_gets_nothing(self):
        self.covered = self.focused = False
        self.assertIsNone(self.touch((0, 0, 800, 450)))
        self.assertIsNone(self.send(KEY, struct.pack("<HB", 4, 1)))
        self.assertIsNotNone(self.send(KEY, struct.pack("<HB", 4, 0)))
        self.assertIsNone(self.send(TOUCH, b"\x05\0"))

    def test_another_window_of_the_same_program_is_not_the_shared_one(self):
        """Two Store apps, or two Explorer windows, have one process; a menu or dialog still counts."""
        user32 = mock.Mock()
        user32.GetAncestor.side_effect = lambda handle, _: handle

        def process(_handle, pointer):
            pointer._obj.value = 5
        user32.GetWindowThreadProcessId.side_effect = process
        with mock.patch("airbridge.windows.stands_alone", lambda handle: handle == 3):
            self.assertTrue(sessions._same_program(user32, 1, 1))
            self.assertTrue(sessions._same_program(user32, 1, 2))
            self.assertFalse(sessions._same_program(user32, 1, 3))


# --------------------------------------------------------------------------- the manager
class ManagerTest(unittest.TestCase):
    def setUp(self):
        FakeSender.everyone.clear()
        FakeProcess.running_now.clear()
        self.pc = FakePc()
        self.manager = None
        for name, value in (("RETRIES", (0.02, 0.02, 0.02)), ("SETTLE", 0.02)):
            patcher = mock.patch.object(sessions, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(sessions.settings_mod, "unseal",
                                    lambda token: b"s" * 32 if token else b"")
        patcher.start()
        self.addCleanup(patcher.stop)

    def start(self, *devices, **app):
        self.changes = []
        self.app = settings.AppSettings(devices=list(devices), **app)
        self.locked = []

        def on_change():
            # nobody may hold the lock while the window is called
            free = []
            manager = self.manager               # the test may start another one meanwhile

            def try_lock():
                free.append(manager._lock.acquire(timeout=2))
                if free[0]:
                    manager._lock.release()
            thread = threading.Thread(target=try_lock)
            thread.start()
            thread.join()
            if free != [True]:
                self.locked.append("held")
            self.changes.append(1)
        self.told = []
        self.manager = sessions.DeviceManager(self.app, on_change, self.told.append, parts=self.pc)
        self.addCleanup(self.manager.shutdown)
        self.manager.start_services()
        self.hub = self.pc.the_hub

    def state(self, id): return self.manager.view(id).state

    def expect(self, id, state, seconds=4.0):
        ok = wait_for(lambda: self.state(id) == state, seconds)
        view = self.manager.view(id)
        self.assertTrue(ok, f"{id} is {view.state} ({view.detail}), not {state}")
        return view

    def live(self, number=1, **changes):
        self.start(ipad(number, **changes))
        self.hub.appear(Presence(f"ipad:{number}"))
        return self.expect(f"ipad:{number}", LIVE)

    def nothing_left(self):
        self.assertTrue(wait_for(lambda: len(self.pc.screens) == 1 and not FakeProcess.running_now))
        self.assertTrue(wait_for(lambda: all(run.thread is None for run in self.manager._runs.values())))

    # ---- everyday
    def test_opening_the_app_is_enough(self):
        view = self.live()
        self.assertEqual((view.route, view.rect[2:], view.stats.encoder), ("Wi-Fi", (2360, 1640), "NVIDIA"))
        self.assertTrue(wait_for(lambda: self.hub.states and self.hub.states[-1][1]["live"]))
        self.assertTrue(wait_for(lambda: self.changes))
        self.assertEqual(self.pc.scales[-1][1], 0)
        self.manager.shutdown()
        self.nothing_left()
        self.assertEqual(self.pc.senders[0].stop_reason, "quit")
        self.assertTrue(self.hub.stopped)
        self.assertEqual(self.locked, [])

    def test_no_auto_connect_when_not_wanted(self):
        self.start(ipad(1, auto=False), ipad(2))
        self.hub.appear(Presence("ipad:1"))
        self.expect("ipad:1", READY)
        self.hub.appear(Presence("ipad:2"))
        self.expect("ipad:2", LIVE)
        self.manager.disconnect("ipad:2")
        self.assertEqual(self.state("ipad:2"), READY)
        self.hub.leave("ipad:2")                              # a short interruption is not "opened again"
        self.expect("ipad:2", OFFLINE)
        self.hub.appear(Presence("ipad:2"))
        self.expect("ipad:2", READY)
        time.sleep(0.1)
        self.assertEqual((self.state("ipad:1"), self.state("ipad:2")), (READY, READY))
        with mock.patch.object(sessions, "REOPENED", 0.0):
            self.hub.leave("ipad:2")
            self.expect("ipad:2", OFFLINE)
            self.hub.appear(Presence("ipad:2"))
            self.expect("ipad:2", LIVE)

    def test_start_and_stop_from_the_ipad(self):
        self.live()
        self.hub.events.request("ipad:1", {"action": "stop"})
        self.expect("ipad:1", READY)
        self.nothing_left()
        self.hub.events.request("ipad:1", {"action": "start"})
        self.expect("ipad:1", LIVE)
        self.hub.events.request("ipad:1", {"action": "set", "sound": True})
        self.assertTrue(wait_for(lambda: self.pc.senders[-1].sound is True))
        self.assertEqual(self.pc.senders[-1].reconfigured, 0)

    def test_connecting_an_absent_ipad_says_what_to_do(self):
        self.start(ipad(1))
        self.assertEqual(self.state("ipad:1"), OFFLINE)
        self.manager.connect("ipad:1")
        self.assertIn("Open AirBridge", self.expect("ipad:1", ERROR).detail)

    def test_old_app_and_forgotten_pc(self):
        self.start(ipad(1), ipad(2))
        self.hub.appear(Presence("ipad:1", old=True))
        self.assertEqual(self.expect("ipad:1", ERROR).error_kind, "update")
        self.hub.strangers = [model.Found("ipad:2", IPAD, "iPad 2")]
        self.hub.events.presence_changed()
        view = self.expect("ipad:2", ERROR)
        self.assertEqual((view.error_kind, view.paired), ("unpaired", False))
        self.assertEqual([f.id for f in self.manager.found()], ["ipad:2"])

    def test_pairing_connects_and_stores_at_once(self):
        self.start()
        with mock.patch.object(sessions.settings_mod, "seal", return_value="sealed"), \
                mock.patch.object(sessions.settings_mod, "save") as save:
            self.hub.here["ipad:7"] = Presence("ipad:7", name="New")
            self.hub.events.paired("ipad:7", Presence("ipad:7", name="New"), b"k" * 32)
            self.assertTrue(save.called)
            self.expect("ipad:7", LIVE)
        self.assertEqual(self.hub.arguments["secrets"](), {"ipad:7": b"k" * 32})
        self.assertEqual(self.app.devices[0].secret, "sealed")

    def test_a_device_that_is_paired_anew_has_to_be_allowed_again(self):
        """An iPad's id is no secret: a visitor's device could use it, and over the cable only that device asks."""
        self.start(ipad(1, touch=True, sound=True, show=MIRROR, auto=False, share_out=True, share_in=True),
                   ipad(2, touch=True))
        with mock.patch.object(sessions.settings_mod, "seal", return_value="sealed"), \
                mock.patch.object(sessions.settings_mod, "save"):
            self.hub.here["ipad:1"] = Presence("ipad:1")
            self.hub.events.paired("ipad:1", Presence("ipad:1", route="Cable"), b"k" * 32)
        first, second = (self.manager.view(f"ipad:{number}").device for number in (1, 2))
        self.assertEqual((first.touch, first.sound, first.show), (False, False, sessions.EXTEND))
        self.assertEqual((first.share_out, first.share_in, self.pc.the_share.allowed["ipad:1"]),
                         (False, False, (False, False)))
        self.assertTrue(second.touch)
        self.assertTrue(wait_for(lambda: any("cable" in text for text in self.told)))

    # ---- clipboard and files
    def test_the_switches_for_clipboard_and_files(self):
        self.start(ipad(1), ipad(2, share_out=True), tv())
        shared = self.pc.the_share
        self.assertEqual(shared.allowed, {"ipad:1": (False, False), "ipad:2": (True, False)})
        self.manager.update("ipad:1", share_in=True)
        self.assertEqual(shared.allowed["ipad:1"], (False, True))
        self.hub.appear(Presence("ipad:1"))
        self.expect("ipad:1", LIVE)
        self.assertTrue(wait_for(lambda: any(s["accepts"] for id, s in self.hub.states if id == "ipad:1")))
        self.assertTrue(self.manager.view("ipad:1").can_share)
        self.assertFalse(self.manager.view("ipad:2").can_share)
        self.manager.forget("ipad:1")
        self.assertNotIn("ipad:1", shared.allowed)

    def test_the_clipboard_goes_only_where_the_picture_goes(self):
        self.start(ipad(1, share_out=True), ipad(2, share_in=True), ipad(3, share_out=True, auto=False))
        for number in (1, 2, 3):
            self.hub.appear(Presence(f"ipad:{number}"))
        self.assertFalse(self.manager.wants_clipboard())
        for number in (1, 2):
            self.expect(f"ipad:{number}", LIVE)
        self.assertTrue(self.manager.wants_clipboard())
        self.manager.copied("text", lambda: b"x")
        self.assertEqual(self.pc.the_share.calls, [("clip", "ipad:1", "text")])
        self.manager.pause_all(True)
        self.assertFalse(self.manager.wants_clipboard())

    def test_what_came_from_an_ipad(self):
        self.start(ipad(1, share_in=True), ipad(2))
        came = []
        self.manager.on_clipboard = lambda kind, data: came.append((kind, data))
        for id in ("ipad:1", "ipad:2", "ipad:9"):
            self.pc.the_share.arguments["clip"](id, "text", b"x")
        self.assertEqual(came, [("text", b"x")])
        for name in ("a.txt", "b.txt"):
            self.pc.the_share.arguments["arrived"]("ipad:1", Path(name))
        self.pc.the_share.arguments["changed"]()
        self.assertTrue(wait_for(lambda: self.told))
        self.assertIn(len(self.told), (1, 2))                        # told together when they come together

    # ---- changes while it runs
    def test_turning_keeps_session_and_screen(self):
        self.live()
        process = next(iter(FakeProcess.running_now))
        self.hub.events.size("ipad:1", 1640, 2360)
        self.assertTrue(wait_for(lambda: self.pc.senders[0].settings.height == 2360
                                 and self.pc.senders[0].reconfigured))
        self.assertTrue(wait_for(lambda: not process.running))
        self.expect("ipad:1", LIVE)
        self.assertEqual((len(self.pc.senders), len(self.pc.screens), self.pc.resized), (1, 2, 1))
        self.assertEqual(self.manager.view("ipad:1").rect[2:], (1640, 2360))

    def test_only_what_must_restarts(self):
        self.start(ipad(1), tv())
        self.hub.appear(Presence("ipad:1"))
        self.expect("ipad:1", LIVE)
        self.manager.connect("tv:192.168.1.50")
        self.expect("tv:192.168.1.50", LIVE)
        pad, screen = self.pc.senders
        self.manager.update("ipad:1", position=[-2360, 0], name="Desk", scale=175)
        self.assertTrue(wait_for(lambda: self.pc.placed and self.pc.scales[-1][1] == 175))
        self.manager.update("tv:192.168.1.50", picture="sharp")
        self.assertTrue(wait_for(lambda: len(self.pc.senders) == 3))
        self.expect("tv:192.168.1.50", LIVE)
        self.assertEqual(pad.reconfigured, 0)
        self.assertIsNone(pad.stop_reason)
        self.assertTrue(screen.stopping.is_set())
        self.manager.update("tv:192.168.1.50", picture="custom", bitrate_mbps=10)
        self.assertTrue(wait_for(lambda: len(self.pc.senders) == 4))
        self.manager.update("tv:192.168.1.50", bitrate_mbps=12)
        self.assertTrue(wait_for(lambda: self.pc.senders[-1].bitrates == [12000]))
        self.assertEqual(len(self.pc.senders), 4)
        with self.assertRaises(ValueError):
            self.manager.update("ipad:1", fps=61)
        with self.assertRaises(ValueError):
            self.manager.update("ipad:1", secret="x")

    def test_from_extra_screen_to_mirror_and_back(self):
        self.live()
        self.manager.update("ipad:1", show=MIRROR)
        self.assertTrue(wait_for(lambda: len(self.pc.screens) == 1))
        self.assertIsNone(self.expect("ipad:1", LIVE).rect)
        self.manager.update("ipad:1", show=EXTEND)
        self.assertTrue(wait_for(lambda: len(self.pc.screens) == 2 and self.pc.senders[0].reconfigured == 2))
        self.assertEqual(len(self.pc.senders), 1)

    def test_two_devices_share_one_helper(self):
        self.start(ipad(1, show=MIRROR), ipad(2, show=MIRROR))
        for number in (1, 2):
            self.hub.appear(Presence(f"ipad:{number}"))
            self.expect(f"ipad:{number}", LIVE)
        self.assertEqual(len(FakeProcess.running_now), 1)
        self.manager.disconnect("ipad:1")
        frames = self.pc.senders[1].frames
        self.assertTrue(wait_for(lambda: self.pc.senders[1].frames > frames + 5))
        self.assertEqual(self.state("ipad:2"), LIVE)

    def test_place_moved_in_windows_is_remembered(self):
        self.live()
        self.pc.screens[1].x = -2360
        self.assertTrue(wait_for(lambda: self.manager.view("ipad:1").rect[0] == -2360))
        self.manager.disconnect("ipad:1")
        self.nothing_left()
        self.assertEqual(self.app.devices[0].position, [-2360, 0])

    def test_pause(self):
        self.live(touch=True)
        self.assertTrue(wait_for(lambda: self.pc.injectors))
        self.manager.pause_all(True)
        self.assertTrue(self.manager.paused)
        self.expect("ipad:1", PAUSED)
        self.assertTrue(wait_for(lambda: not FakeProcess.running_now))
        self.assertEqual((self.pc.senders[0].stop_reason, len(self.pc.screens)), ("paused", 2))
        self.hub.leave("ipad:1")
        self.hub.appear(Presence("ipad:1"))
        time.sleep(0.1)
        self.assertEqual(self.state("ipad:1"), PAUSED)               # not by itself
        self.manager.pause_all(False)
        self.expect("ipad:1", LIVE)
        self.assertFalse(self.manager.paused)
        self.assertEqual(len(self.pc.screens), 2)

    def test_off_and_on_again_while_its_worker_is_busy(self):
        """The sender that is still there has reported "streaming" already and will not do it again."""
        def pause():
            self.manager.pause_all(True)
            self.manager.pause_all(False)

        def reconnect():
            self.manager.disconnect("ipad:1")
            self.manager.connect("ipad:1")

        def reconnect_after_an_error():
            self.manager.disconnect("ipad:1")
            self.pc.senders[-1].crash = "screen capture stopped (x)"
            self.assertTrue(wait_for(lambda: not self.pc.senders[-1].thread.is_alive(), 0.2))
            self.manager.connect("ipad:1")
        self.live()
        for turn, action in enumerate((pause, reconnect, reconnect_after_an_error)):
            self.pc.plug_time = 0.3
            self.hub.events.size("ipad:1", 1640 + 2 * turn, 2360)
            self.assertTrue(wait_for(lambda: self.pc.plugging))
            action()
            self.expect("ipad:1", LIVE)
            self.assertTrue(wait_for(lambda: self.manager._runs["ipad:1"].thread is None))
            frames = self.pc.senders[-1].frames
            self.assertTrue(wait_for(lambda: self.pc.senders[-1].frames > frames, 1), action)
        self.pc.plug_time = 0

    # ---- touch
    def test_everything_held_is_released(self):
        self.live(touch=True)
        self.assertTrue(wait_for(lambda: self.pc.injectors))
        injector = self.pc.injectors[0]
        self.hub.events.input("ipad:1", KEY, b"\4\0\1")
        self.assertEqual(injector.calls, [(KEY, b"\4\0\1", (2560, 0, 2360, 1640))])
        # the connection drops
        self.pc.senders[0].on_state("waiting", None)
        self.assertEqual(injector.calls[-1], "release")
        self.hub.events.input("ipad:1", KEY, b"\4\0\1")
        self.assertEqual(injector.calls[-1], "release")
        self.pc.senders[0].on_state("streaming", None)
        # the app is gone
        injector.calls.clear()
        self.hub.leave("ipad:1")
        self.assertTrue(wait_for(lambda: injector.calls == ["release"]))
        self.hub.appear(Presence("ipad:1"))
        # touch is switched off
        injector.calls.clear()
        self.manager.update("ipad:1", touch=False)
        self.assertEqual(injector.calls[0], "release")
        self.assertTrue(wait_for(lambda: injector.closed))
        self.hub.events.input("ipad:1", KEY, b"\4\0\1")
        self.assertNotIn((KEY, b"\4\0\1", (2560, 0, 2360, 1640)), injector.calls)
        # paused, then disconnected
        for stop in (lambda: self.manager.pause_all(True), lambda: self.manager.disconnect("ipad:1")):
            self.manager.pause_all(False)
            self.manager.update("ipad:1", touch=True)
            self.expect("ipad:1", LIVE)
            self.assertTrue(wait_for(lambda: not self.pc.injectors[-1].closed))
            injector = self.pc.injectors[-1]
            stop()
            self.assertEqual(injector.calls[0], "release")
            self.assertTrue(wait_for(lambda: injector.closed))

    def test_no_touch_unless_allowed(self):
        self.live()
        self.hub.events.input("ipad:1", KEY, b"\4\0\1")
        self.assertEqual(self.pc.injectors, [])

    def test_window(self):
        self.live(show=WINDOW, window="notepad.exe|Notes", touch=True)
        self.assertTrue(wait_for(lambda: self.pc.injectors))
        self.assertEqual(self.manager.view("ipad:1").rect, None)
        self.hub.events.input("ipad:1", TOUCH, b"\1" + struct.pack("<BBHH", 0, 0, 32768, 32768))
        self.assertEqual(self.pc.injectors[0].calls[0][2], (100, 100, 800, 600))
        self.pc.rect = (100, 100, 900, 600)
        self.assertTrue(wait_for(lambda: self.pc.senders[0].reconfigured == 1, 6))
        self.pc.rect, self.pc.window_exists = None, False
        self.assertIn("closed", self.expect("ipad:1", ERROR).detail)
        self.nothing_left()

    # ---- trouble
    def test_an_error_is_tried_again_a_few_times(self):
        self.live()
        for turn in range(1, 4):
            self.pc.senders[-1].crash = "screen capture stopped (x)"
            self.assertTrue(wait_for(lambda: len(self.pc.senders) == turn + 1
                                     and self.pc.senders[-1].frames), turn)
            self.expect("ipad:1", LIVE)
        self.assertEqual(self.pc.number, 11)                         # the extra screen stayed
        self.pc.senders[-1].crash = "screen capture stopped (x)"
        self.expect("ipad:1", ERROR)
        self.nothing_left()
        self.hub.leave("ipad:1")
        self.hub.appear(Presence("ipad:1"))
        time.sleep(0.1)
        self.assertEqual((self.state("ipad:1"), len(self.pc.senders)), (ERROR, 4))
        self.manager.connect("ipad:1")
        self.expect("ipad:1", LIVE)

    def test_tv_errors(self):
        self.start(tv())
        id = "tv:192.168.1.50"
        self.manager.connect(id)
        self.expect(id, LIVE)
        self.pc.senders[-1].crash = SILENT_MESSAGE
        self.assertTrue(wait_for(lambda: len(self.pc.senders) == 2))
        self.expect(id, LIVE)
        self.pc.senders[-1].crash = CLOSED_MESSAGE                    # somebody pressed Menu on the TV
        self.assertEqual(self.expect(id, ERROR).error_kind, "")
        time.sleep(0.1)
        self.assertEqual(len(self.pc.senders), 2)
        self.pc.paired_tvs.clear()
        self.manager.connect(id)
        view = self.expect(id, ERROR)
        self.assertEqual((view.error_kind, view.paired), ("unpaired", False))

    def test_how_a_device_ran_is_kept(self):
        self.live()
        id, sender = "ipad:1", self.pc.senders[-1]
        for _ in range(3):
            time.sleep(0.02)
            sender.on_stats(StreamStats(fps=60, bitrate_kbps=9000, latency_ms=8, encoder_bitrate_kbps=9000))
        history = self.manager.view(id).history
        self.assertGreater(history.seconds, 0.05)
        self.assertEqual((history.interruptions, history.wanted_fps, history.routes), (0, 60, ("Wi-Fi",)))
        sender.on_state("waiting", None)
        sender.on_state("waiting", None)
        sender.on_state("streaming", None)
        self.assertEqual(self.manager.view(id).history.interruptions, 1)
        self.manager.disconnect(id)                                    # wanted, so nothing to count
        self.assertTrue(wait_for(lambda: self.manager.view(id).state != LIVE))
        self.assertEqual(self.manager.view(id).history.interruptions, 1)
        self.manager.connect(id)
        self.expect(id, LIVE)
        self.assertTrue(self.manager.view(id).history is None or self.manager.view(id).history.interruptions == 0)

    def test_tv_sound_belongs_to_the_session(self):
        self.start(tv())
        id = "tv:192.168.1.50"
        self.manager.connect(id)
        self.expect(id, LIVE)
        self.assertFalse(self.pc.senders[-1].settings.sound)           # off until somebody switches it on
        self.manager.update(id, sound=True)
        self.assertTrue(wait_for(lambda: len(self.pc.senders) == 2))
        self.expect(id, LIVE)
        sender = self.pc.senders[-1]
        self.assertTrue(sender.settings.sound)
        self.assertEqual(sender.open_audio().key, pool_mod.AUDIO_TV)
        self.assertEqual(self.manager.view(id).detail, "")
        sender.on_stats(StreamStats(fps=60, sound="refused"))
        view = self.manager.view(id)
        self.assertEqual((view.state, view.detail), (LIVE, "The TV did not accept the sound."))
        self.manager.update(id, sound=False)
        self.assertTrue(wait_for(lambda: len(self.pc.senders) == 3))
        self.expect(id, LIVE)
        self.assertEqual(self.manager.view(id).detail, "")

    def test_a_tv_that_ends_sessions_with_sound_gets_the_picture_alone(self):
        """Some time after the start, so the sender's own second try is over."""
        id = "tv:192.168.1.50"
        for message in ("the Apple TV stopped responding", "the Apple TV closed the connection"):
            with self.subTest(message), mock.patch.object(sessions, "RETRIES", (0.05, 0.05, 0.05)):
                self.start(tv(sound=True))
                self.manager.connect(id)
                self.expect(id, LIVE)
                count = len(self.pc.senders)
                self.pc.senders[-1].on_state("error", message)
                self.assertTrue(wait_for(lambda: len(self.pc.senders) == count + 1))
                self.expect(id, LIVE)
                sender = self.pc.senders[-1]
                self.assertFalse(sender.settings.sound)
                sender.on_stats(StreamStats(fps=60))
                self.assertEqual(self.manager.view(id).detail, "The TV did not accept the sound.")
                time.sleep(0.2)
                self.assertEqual(len(self.pc.senders), count + 1)      # and it stays that way
                self.manager.update(id, sound=False)
                self.manager.update(id, sound=True)                    # the person wants another try
                self.assertTrue(wait_for(lambda: self.pc.senders[-1].settings.sound))
                self.manager.disconnect(id)

    def test_sound_switched_off_and_on_at_once_is_another_try(self):
        """So quickly that the worker never sees it switched off."""
        id = "tv:192.168.1.50"
        with mock.patch.object(sessions, "RETRIES", (0.05, 0.05, 0.05)):
            self.start(tv(sound=True))
            self.manager.connect(id)
            self.expect(id, LIVE)
            self.pc.senders[-1].on_state("error", "the Apple TV stopped responding")
            self.assertTrue(wait_for(lambda: len(self.pc.senders) == 2))
            self.expect(id, LIVE)
            self.assertFalse(self.pc.senders[-1].settings.sound)
            with self.manager._lock:
                self.manager.update(id, sound=False)
                self.manager.update(id, sound=True)
            self.assertTrue(wait_for(lambda: self.pc.senders[-1].settings.sound))

    def test_a_tv_that_never_answered_is_not_tried_again(self):
        self.start(tv())
        with mock.patch.object(FakeTvSender, "run",
                               lambda s: s.on_state("error", "the Apple TV did not respond")):
            self.manager.connect("tv:192.168.1.50")
            self.assertEqual(self.expect("tv:192.168.1.50", ERROR).error_kind, "network")
        self.assertEqual(len(self.pc.senders), 1)

    def test_no_driver(self):
        self.pc.driver_missing = True
        self.start(ipad(1))
        self.hub.appear(Presence("ipad:1"))
        self.assertEqual(self.expect("ipad:1", ERROR).error_kind, "driver")

    def test_lost_extra_screen(self):
        with mock.patch.object(sessions, "GONE_TICKS", 1):
            self.live()
            del self.pc.screens[1]
            self.assertIn("disconnected", self.expect("ipad:1", ERROR).detail)

    def test_closed_app_loses_its_screen_later(self):
        self.live()
        self.hub.leave("ipad:1")
        time.sleep(0.05)
        self.assertEqual(len(self.pc.screens), 2)
        with mock.patch.object(sessions, "AWAY", 0.0):
            self.expect("ipad:1", OFFLINE)
        self.nothing_left()
        self.hub.appear(Presence("ipad:1"))
        with mock.patch.object(sessions, "REOPENED", 0.0):
            self.expect("ipad:1", LIVE)

    def test_at_most_four_pictures(self):
        self.start(*(ipad(n) for n in range(5)))
        for n in range(4):
            self.hub.appear(Presence(f"ipad:{n}"))
            self.expect(f"ipad:{n}", LIVE)
        self.hub.appear(Presence("ipad:4"))
        self.assertIn("4 different", self.expect("ipad:4", ERROR).detail)
        self.assertEqual(len(self.pc.screens), 5)

    def test_disconnect_while_the_screen_is_being_added(self):
        self.pc.plug_time = 0.1
        self.start(ipad(1, auto=False))
        self.hub.appear(Presence("ipad:1"))
        self.expect("ipad:1", READY)
        self.manager.connect("ipad:1")
        self.assertTrue(wait_for(lambda: self.pc.plugging))
        self.manager.disconnect("ipad:1")
        self.assertEqual(self.state("ipad:1"), READY)
        self.nothing_left()
        self.assertEqual(self.pc.senders, [])

    def test_sizes_are_asked_for_once_and_only_by_a_person(self):
        self.pc.missing_modes, self.pc.modes_ok = [(2360, 1640, 60)], False
        self.start(ipad(1), ipad(2, width=2266, height=1488))
        self.hub.appear(Presence("ipad:1"))
        self.expect("ipad:1", LIVE)
        self.assertEqual(self.pc.asked_modes, [])
        for _ in range(2):
            self.manager.disconnect("ipad:1")
            self.nothing_left()
            self.manager.connect("ipad:1")
            self.expect("ipad:1", LIVE)
        self.assertEqual(self.pc.asked_modes, [[(2360, 1640, 60), (2266, 1488, 60)]])

    def test_one_narrow_ipad_does_not_spoil_the_sizes_of_the_others(self):
        self.pc.missing_modes = [(2360, 1640, 60)]
        self.start(ipad(1, auto=False), ipad(2, width=320, height=1488))
        self.hub.appear(Presence("ipad:1"))
        self.expect("ipad:1", READY)
        self.manager.connect("ipad:1")
        self.expect("ipad:1", LIVE)
        self.assertEqual(self.pc.asked_modes, [[(2360, 1640, 60)]])

    def test_a_bitrate_chosen_while_connecting_reaches_the_encoder(self):
        sender = MirrorSender("192.0.2.1")
        sender.set_bitrate(7000)
        capture = mock.Mock(**{"read_record.return_value": None})
        sender._pump(capture, mock.Mock(), None, None)
        self.assertEqual(capture.set_bitrate.call_args[0][0], 7000)

    # ---- what other threads do in the same moment
    def test_the_newest_settings_are_the_ones_saved(self):
        self.start(ipad(1))
        written, first = [], threading.Event()

        def save(app):
            if not first.is_set():
                first.set()
                time.sleep(0.2)                                      # an older copy, on its way to the disk
            written.append(app.theme)
        with mock.patch.object(sessions.settings_mod, "save", save):
            self.app.theme = "light"
            slow = threading.Thread(target=self.manager._save)
            slow.start()
            first.wait(2)
            self.app.theme = "dark"
            self.manager._save()
            slow.join()
        self.assertEqual(written[-1], "dark")

    def test_a_change_during_the_report_of_the_last_one_is_not_lost(self):
        self.start()
        news = []

        class Watched(sessions.DeviceManager):
            @property
            def _changed(self):
                value = self.__dict__.get("changed", False)
                if not value and not news:                           # just read, not yet written back
                    news.append(threading.Thread(target=self._notify))
                    news[0].start()
                    news[0].join(0.2)
                return value

            @_changed.setter
            def _changed(self, value):
                self.__dict__["changed"] = value
        manager = Watched(settings.AppSettings(), parts=self.pc)
        manager._tell_window()
        news[0].join()
        self.assertTrue(manager.__dict__["changed"])

    def test_auto_connect_does_not_undo_a_disconnect(self):
        self.live()
        self.manager.disconnect("ipad:1")
        self.manager._connect("ipad:1", here=False, automatic=True)  # decided on a moment earlier
        self.assertEqual(self.state("ipad:1"), READY)

    # ---- the list
    def test_tvs_and_forgetting(self):
        self.pc.receivers = [types.SimpleNamespace(name="Living Room", address="192.168.1.50",
                                                   description="Apple TV 4K (gen 3), tvOS 27",
                                                   supports_mirroring=True),
                             types.SimpleNamespace(name="Speaker", address="192.168.1.9", description="",
                                                   supports_mirroring=False)]
        self.start()
        self.manager.rescan()
        self.assertTrue(wait_for(lambda: self.manager.found()))
        found = self.manager.found()
        self.assertEqual([(f.id, f.model) for f in found], [("tv:192.168.1.50", "Apple TV 4K (gen 3)")])
        self.manager.add_tv("192.168.1.50", "Living Room")
        self.expect("tv:192.168.1.50", READY)
        self.assertEqual(self.manager.found(), [])
        self.manager.connect("tv:192.168.1.50")
        self.expect("tv:192.168.1.50", LIVE)
        self.assertGreater(self.manager.network_load()[0], 0)
        self.manager.forget("tv:192.168.1.50")
        self.assertEqual((self.manager.views(), self.pc.paired_tvs), ([], set()))
        self.assertTrue(wait_for(lambda: not self.manager._runs and not FakeProcess.running_now))

    def test_same_methods_as_the_fake_the_window_is_built_with(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import inspect
        from fake_manager import FakeManager
        for name, fake in vars(FakeManager).items():
            if name.startswith("_") or not callable(fake):
                continue
            real = getattr(sessions.DeviceManager, name)
            wanted = [p for p in inspect.signature(fake).parameters.values() if p.name != "self"]
            got = [p for p in inspect.signature(real).parameters.values() if p.name != "self"]
            self.assertGreaterEqual(len(got), len(wanted), name)
            self.assertTrue(all(p.default is not p.empty or p.kind is p.VAR_KEYWORD
                                for p in got[len(wanted):]), name)

    # ---- everything at once
    def test_storm(self):
        """4 iPads and a TV, started, stopped, turned, paused, broken and carried away at random."""
        ids = [f"ipad:{n}" for n in range(4)] + ["tv:192.168.1.50"]
        self.start(*(ipad(n, touch=True) for n in range(4)), tv())
        dice = random.Random(int(os.environ.get("STORM_SEED", "2")))
        self.addCleanup(lambda: setattr(self.pc, "plug_time", 0))

        def play(seed):
            own = random.Random(seed)
            until = time.monotonic() + 3.0
            while time.monotonic() < until:
                id, pick = own.choice(ids), own.randrange(12)
                if pick < 3:
                    self.manager.connect(id)
                elif pick < 5:
                    self.manager.disconnect(id)
                elif pick == 5 and id != ids[4]:
                    self.hub.leave(id)
                elif pick in (6, 7) and id != ids[4]:
                    self.hub.appear(Presence(id))
                elif pick == 8 and id != ids[4]:
                    self.hub.events.size(id, *own.choice([(2360, 1640), (1640, 2360)]))
                elif pick == 9:
                    self.manager.update(id, show=own.choice([EXTEND, MIRROR]),
                                        picture=own.choice(["fast", "sharp"]))
                elif pick == 10 and self.pc.senders:
                    own.choice(self.pc.senders).crash = own.choice(["screen capture stopped (x)",
                                                                    CLOSED_MESSAGE])
                elif pick == 11:
                    self.manager.pause_all(own.random() < 0.3)
                self.hub.events.input(id, KEY, b"\4\0\1")
                self.manager.views()
                time.sleep(own.random() * 0.02)
        players = [threading.Thread(target=play, args=(dice.random(),)) for _ in range(3)]
        for player in players:
            player.start()
        for player in players:
            player.join()
        self.assertGreater(len(self.pc.senders), 10)

        # nobody was left in a state that does not work any more
        self.manager.pause_all(False)
        self.manager.stop_all()
        self.nothing_left()
        for number in range(4):
            self.manager.update(ids[number], show=EXTEND)
            self.hub.appear(Presence(ids[number]))
            self.manager.connect(ids[number])
            self.expect(ids[number], LIVE)
        self.assertEqual((len(self.pc.screens), len(FakeProcess.running_now)), (5, 4))

        self.manager.shutdown()
        self.assertEqual(len(self.pc.screens), 1)
        self.assertEqual(FakeProcess.running_now, set())
        self.assertEqual((self.pc.overlaps, self.locked), (0, []))
        self.assertTrue(all(injector.closed for injector in self.pc.injectors))
        self.assertTrue(all(not sender.thread or not sender.thread.is_alive()
                            for sender in FakeSender.everyone))
        self.assertTrue(wait_for(lambda: not [t for t in threading.enumerate()
                                              if t.name.startswith(("airbridge", "fake"))]))


if __name__ == "__main__":
    unittest.main()
