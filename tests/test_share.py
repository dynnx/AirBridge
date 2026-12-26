"""The clipboard and files between the PC and iPads, through real connections to the stand-in app."""
import asyncio
import os
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]

import test_ipad  # noqa: E402
from airbridge.ipad import protocol as p  # noqa: E402
from airbridge.ipad import share  # noqa: E402
from airbridge.ipad.channel import Message  # noqa: E402
from airbridge.ipad.outbox import BULK_TURN, Outbox  # noqa: E402


class Names(unittest.TestCase):
    def test_nothing_special_is_left_in_a_name(self):
        for name, wanted in (
                ("Notes.txt", "Notes.txt"), ("../../Windows/win.ini", "win.ini"), (r"C:\x\a.txt", "a.txt"),
                ("..", "file"), ("", "file"), (None, "file"), (7, "file"), ("CON", "_CON"), ("con.txt", "_con.txt"),
                ("COM¹.log", "_COM¹.log"), ("nul .txt", "_nul.txt"), ("a:stream", "a_stream"), ("end. . ", "end"),
                ("photo\u202egnp.exe", "photognp.exe"), ("a\x00b\nc", "ab c"), ("x.lnk", "x.lnk.txt"),
                ("Desktop.ini", "Desktop.ini.txt"), ("evil.library-ms", "evil.library-ms.txt")):
            self.assertEqual(share.safe_name(name), wanted, repr(name))
        long = share.safe_name("x" * 400 + ".jpeg")
        self.assertEqual((len(long), long[-5:]), (120, ".jpeg"))
        self.assertLessEqual(len(share.safe_name("日" * 400 + ".jpeg").encode()), 200)

    def test_nothing_is_replaced(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            (folder / "a.txt").write_text("mine")
            (folder / "b").mkdir()
            names = []
            for name in ("a.txt", "a.txt", "b", ".x"):
                temporary = folder / "t.part"
                temporary.write_text("new")
                names.append(share.place(folder, name, temporary).name)
            self.assertEqual(names, ["a (2).txt", "a (3).txt", "b (2)", ".x"])
            self.assertEqual((folder / "a.txt").read_text(), "mine")
            self.assertFalse(temporary.exists())


class Order(unittest.TestCase):
    def test_a_file_uses_the_time_between_pictures(self):
        async def run():
            box = Outbox(6)
            box.put_bulk(b"piece 1")
            box.put_bulk(b"piece 2")
            box.push(b"xxxx\x02", True)
            box.put(b"control")
            self.assertEqual([await box.next(1) for _ in range(4)], [b"control", b"xxxx\x02", b"piece 1", b"piece 2"])
            box.put_bulk(b"piece 3")                         # with never a moment between the pictures
            await asyncio.sleep(BULK_TURN + 0.02)
            box.push(b"xxxx\x02", True)
            self.assertEqual(await box.next(1), b"piece 3")
        asyncio.run(run())


class Sharing(test_ipad.HubCase):
    def setUp(self):
        super().setUp()
        place = tempfile.TemporaryDirectory()
        self.addCleanup(place.cleanup)
        self.home = Path(place.name)
        self.folder = self.home / "Downloads" / "AirBridge"
        self.clips, self.arrived = [], []
        self.now = 0.0                                       # added to the clock
        self.begin()
        self.share = share.Share(self.hub.send_share, lambda: self.folder, lambda *what: self.clips.append(what),
                                 lambda id, path: self.arrived.append(path), log=self.log.append,
                                 clock=lambda: time.monotonic() + self.now)
        self.addCleanup(self.share.close)
        self.hub.events.share, self.hub.events.share_link = self.share.message, self.share.link

    def connected(self, out=True, into=True, accepts=True, **options):
        ipad = self.ipad(known=True, **options)
        ipad.accepts = accepts
        ipad.listen()
        self.id = "ipad:" + ipad.id
        self.share.allow(self.id, out, into)
        self.announce(ipad)
        self.until(lambda: self.route(ipad) == "Wi-Fi")
        time.sleep(0.05)
        return ipad

    def file(self, name, data):
        path = self.home / name
        path.write_bytes(data)
        return path

    def states(self):
        return [(t.name, t.state) for t in self.share.view(self.id)]

    def ends(self, *states):
        self.until(lambda: [state for _, state in self.states()] == list(states))

    # ---- to the iPad
    def test_files_and_copied_things_reach_the_ipad(self):
        ipad = self.connected()
        big = os.urandom(1_000_000)
        self.share.send_files(self.id, [self.file("Holiday.jpg", big), self.file("empty.txt", b"")])
        self.share.send_clip(self.id, "text", lambda: "Grüße".encode())
        self.ends("done", "done")
        self.until(lambda: len(ipad.received) == 3 and all(len(o["data"]) == o["size"] for o in ipad.received.values()))
        got = {offer["kind"] + offer["name"]: offer["data"] for offer in ipad.received.values()}
        self.assertEqual(got, {"fileHoliday.jpg": big, "fileempty.txt": b"", "text": "Grüße".encode()})
        self.assertEqual(ipad.problems, [])

    def test_never_more_on_the_way_than_agreed(self):
        ipad = self.connected()
        ipad.answers = False
        self.share.send_files(self.id, [self.file("a", os.urandom(1_000_000))])
        self.until(lambda: ipad.received)
        number = next(iter(ipad.received))
        ipad.send(p.pack(p.GOT, struct.pack("<IQ", number, 0)))
        time.sleep(0.3)
        self.assertEqual(len(ipad.received[number]["data"]), share.WINDOW)
        self.now = share.PATIENCE + 1                        # and then it never says another word
        self.ends("failed")
        self.until(lambda: number in ipad.cancelled)

    def test_nothing_leaves_unless_both_sides_want_it(self):
        path = self.file("secret.txt", b"secret")
        for out, accepts in ((False, True), (True, False)):
            with self.subTest(out=out, accepts=accepts):
                ipad = self.connected(out=out, accepts=accepts)
                self.share.send_files(self.id, [path])
                self.share.send_clip(self.id, "text", lambda: self.fail("it was even read"))
                self.ends("failed")
                self.assertEqual((ipad.received, ipad.problems), ({}, []))

    def test_an_app_from_before_hears_nothing_of_it(self):
        ipad = self.ipad(known=True)
        ipad.share = 0
        ipad.listen()
        self.id = "ipad:" + ipad.id
        self.share.allow(self.id, True, True)
        self.announce(ipad)
        self.until(lambda: self.route(ipad) == "Wi-Fi")
        self.assertEqual(self.hub.present()[0].share, 0)
        self.share.send_files(self.id, [self.file("a", b"a")])
        self.share.send_clip(self.id, "text", lambda: b"x")
        self.ends("failed")
        ipad.send(p.pack_json(p.OFFER, {"id": 2, "kind": "text", "size": 1}))          # not announced: not heard
        time.sleep(0.1)
        self.assertEqual((ipad.problems, self.clips), ([], []))
        self.assertFalse(set(ipad.connections[0].kinds) & p.SHARING)

    def test_folders_large_and_missing_files(self):
        ipad = self.connected()
        with mock.patch.dict(share.LARGEST, {"file": 10, "text": 10}):
            self.share.send_files(self.id, [self.home, self.home / "gone", self.file("big", b"x" * 11)])
            self.share.send_clip(self.id, "text", lambda: b"x" * 11)
            self.ends("failed", "failed", "failed", "failed")
        self.assertEqual(ipad.received, {})
        self.assertEqual(len({t.detail for t in self.share.view(self.id)}), 3)

    def test_a_file_that_shrinks_on_the_way(self):
        ipad = self.connected()
        ipad.answers = False
        path = self.file("a", b"x" * 500_000)
        self.share.send_files(self.id, [path])
        self.until(lambda: ipad.received)
        path.write_bytes(b"short")
        ipad.send(p.pack(p.GOT, struct.pack("<IQ", next(iter(ipad.received)), 0)))
        self.ends("failed")

    def test_cancelling_on_either_side_goes_on_with_the_next(self):
        ipad = self.connected()
        ipad.answers = False
        self.share.send_files(self.id, [self.file(name, b"x" * 500_000) for name in ("a", "b", "c", "d")])
        self.until(lambda: ipad.received)
        first, second, third, fourth = (t.number for t in self.share.view(self.id))
        self.share.cancel(self.id, first)
        self.until(lambda: second in ipad.received)
        self.assertEqual(ipad.cancelled, {first: "cancelled"})
        self.share.cancel(self.id, third)                    # has not begun
        ipad.answers = True
        ipad.send(p.pack_json(p.CANCEL, {"id": second, "reason": "cancelled"}))
        self.ends("cancelled", "cancelled", "cancelled", "done")
        self.share.clear(self.id)
        self.ends()

    def test_only_the_newest_copy_counts(self):
        ipad = self.connected()
        ipad.answers = False
        self.share.send_clip(self.id, "text", lambda: b"old")
        self.until(lambda: ipad.received)
        ipad.answers = True
        self.share.send_clip(self.id, "text", lambda: b"new")
        self.until(lambda: len(ipad.received) == 2 and list(ipad.received.values())[1]["data"] == b"new")
        self.assertEqual(list(ipad.cancelled.values()), ["cancelled"])

    # ---- from the iPad
    def test_things_from_the_ipad(self):
        ipad = self.connected()
        data = os.urandom(700_000)
        self.folder.mkdir(parents=True)
        (self.folder / "Plan.pdf").write_bytes(b"mine")
        left = self.folder / ".airbridge-0123456789abcdef.part"
        left.write_bytes(b"from a crash")
        self.assertTrue(ipad.give(2, "file", data, "../Plan.pdf"))
        self.assertTrue(ipad.give(4, "text", "日本".encode()))
        self.assertTrue(ipad.give(6, "file", b"", "nothing"))
        self.until(lambda: len(self.arrived) == 2 and self.clips)
        self.assertEqual(self.clips, [(self.id, "text", "日本".encode())])
        self.assertEqual(sorted(entry.name for entry in self.folder.iterdir()), ["Plan (2).pdf", "Plan.pdf", "nothing"])
        self.assertEqual(self.arrived[0].read_bytes(), data)
        self.assertEqual((self.folder / "Plan.pdf").read_bytes(), b"mine")
        self.assertEqual(self.states(), [("Plan (2).pdf", "done"), ("nothing", "done")])

    def test_what_is_not_allowed_or_too_large(self):
        ipad = self.connected(into=False)
        self.assertFalse(ipad.give(2, "text", b"x"))
        self.share.allow(self.id, False, True)
        ipad.offer(4, "text", share.LARGEST["text"] + 1)
        ipad.offer(6, "file", share.LARGEST["file"] + 1, "a")
        with mock.patch.object(share.shutil, "disk_usage", return_value=mock.Mock(free=share.SPARE)):
            ipad.offer(8, "file", 1, "a")
            self.until(lambda: len(ipad.cancelled) == 4)
        self.assertEqual(ipad.cancelled, {2: "off", 4: "too_big", 6: "too_big", 8: "no_space"})
        self.assertEqual((self.clips, list(self.folder.iterdir()) if self.folder.exists() else []), ([], []))

    def test_nonsense_harms_nobody(self):
        ipad = self.connected()
        for value in ({}, {"id": 3, "kind": "text", "size": 1}, {"id": True, "kind": "text", "size": 1},
                      {"id": 2, "kind": "program", "size": 1}, {"id": 2, "kind": "text", "size": -1},
                      {"id": 2, "kind": ["text"], "size": 1}, {"id": 2, "kind": "text", "size": 1e3}):
            ipad.send(p.pack_json(p.OFFER, value))
        for kind in p.SHARING:
            ipad.send(p.pack(kind, b"\xff\x00"))
        ipad.piece(77, b"never offered")
        ipad.offer(10, "file", 3, "a")
        self.until(lambda: 10 in ipad.confirmed)
        ipad.offer(8, "text", 1)                             # a number from before: used up
        ipad.piece(10, b"four")                              # more than it said
        self.until(lambda: ipad.cancelled.get(10) == "failed")
        self.assertTrue(ipad.give(12, "text", b"still works"))
        self.assertNotIn(8, ipad.confirmed)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_a_connection_that_breaks_leaves_nothing_behind(self):
        ipad = self.connected()
        ipad.offer(2, "file", 100_000, "a.bin")
        self.until(lambda: 2 in ipad.confirmed)
        ipad.piece(2, b"x" * 1000)
        self.until(lambda: ipad.confirmed[2] == 1000)
        ipad.answers = False
        self.share.send_files(self.id, [self.file("b", b"b")])
        self.until(lambda: ipad.received)
        self.assertEqual(len(list(self.folder.iterdir())), 1)
        ipad.leave()
        self.ends("failed", "failed")
        self.until(lambda: list(self.folder.iterdir()) == [])
        ipad.answers, ipad.received = True, {}
        ipad.listen()
        self.announce(ipad)
        self.until(lambda: self.route(ipad) == "Wi-Fi")
        time.sleep(0.05)                                     # the app has to know of it as well
        self.assertTrue(ipad.give(2, "text", b"again"))      # the app counts from the beginning again

    def test_switching_it_off_stops_what_is_under_way(self):
        ipad = self.connected()
        ipad.offer(2, "file", 100_000, "a.bin")
        self.until(lambda: 2 in ipad.confirmed)
        ipad.answers = False
        self.share.send_files(self.id, [self.file("b", b"b")])
        self.until(lambda: ipad.received)
        self.share.allow(self.id, False, False)
        self.ends("failed", "cancelled")
        self.until(lambda: len(ipad.cancelled) == 2)
        self.assertEqual(list(self.folder.iterdir()), [])
        self.share.allow(self.id, True, True)
        ipad.accept(False)                                   # and by the switch in the app
        time.sleep(0.1)
        self.share.send_files(self.id, [self.file("c", b"c")])
        self.until(lambda: self.states()[-1] == ("c", "failed"))
        self.assertEqual(len(ipad.received), 1)

    def test_a_flood_ends_the_connection_and_not_the_memory(self):
        ipad = self.connected()
        hold = threading.Event()
        self.share._jobs.put(hold.wait)                      # the disk takes its time
        ipad.offer(2, "file", 1 << 30, "a")
        for _ in range(share.BACKLOG + 5):
            ipad.piece(2, b"x" * 30_000)
        self.until(lambda: not ipad.open)
        hold.set()

    def test_its_folder_cannot_be_used(self):
        ipad = self.connected()
        self.folder.parent.write_bytes(b"a file is in the way")
        self.assertFalse(ipad.give(2, "file", b"x", "a"))
        self.assertEqual(ipad.cancelled, {2: "failed"})
        self.assertTrue(ipad.give(4, "text", b"x"))

    def test_the_cable_takes_over_in_the_middle(self):
        ipad = self.connected()
        ipad.offer(2, "file", 100_000, "a.bin")
        self.until(lambda: 2 in ipad.confirmed)
        self.usb.plug(1, ipad)
        self.until(lambda: self.route(ipad) == "Cable")
        self.ends("failed")
        self.assertEqual(list(self.folder.iterdir()), [])
        self.until(lambda: len(ipad.open) == 1)
        self.assertTrue(ipad.give(2, "file", b"now over the cable", "a.bin"))


class Direct(unittest.TestCase):
    def test_a_full_disk_ends_it_for_the_ipad_too(self):
        sent = []
        with tempfile.TemporaryDirectory() as folder:
            one = share.Share(lambda *what: sent.append(what), lambda: Path(folder), lambda *what: None,
                              lambda *what: None, lambda: None)
            self.addCleanup(one.close)
            one.allow("ipad:1", True, True)
            one.link("ipad:1", True)
            offer = p.pack_json(p.OFFER, {"id": 2, "kind": "file", "size": 5000, "name": "a"})[p.HEADER.size:]
            one.message("ipad:1", Message(p.OFFER, 0, 0, offer))
            end = time.monotonic() + 5
            while not one._peer("ipad:1").receiving and time.monotonic() < end:
                time.sleep(0.01)
            receiving = one._peer("ipad:1").receiving[True]
            receiving.target.close()
            full = mock.Mock()
            full.write.side_effect = full.close.side_effect = OSError(28, "No space left on device")
            receiving.target = full
            one.message("ipad:1", Message(p.CHUNK, 0, 0, struct.pack("<I", 2) + b"x" * 1024))
            while one.view("ipad:1")[0].state != "failed" and time.monotonic() < end:
                time.sleep(0.01)
            self.assertEqual(one.view("ipad:1")[0].state, "failed")
            self.assertEqual(list(Path(folder).iterdir()), [])
            self.assertEqual([data[4] for _, data, _ in sent].count(p.CANCEL), 1)

    def test_a_slow_drive_does_not_end_the_others(self):
        """What came meanwhile waits in the line; only silence of the other side counts."""
        now = [0.0]
        with tempfile.TemporaryDirectory() as folder:
            one = share.Share(lambda *what: None, lambda: Path(folder), lambda *what: None, lambda *what: None,
                              lambda: None, clock=lambda: now[0])
            self.addCleanup(one.close)
            one.allow("ipad:1", True, True)
            one.link("ipad:1", True)
            offer = p.pack_json(p.OFFER, {"id": 2, "kind": "file", "size": 5000, "name": "a"})[p.HEADER.size:]
            one.message("ipad:1", Message(p.OFFER, 0, 0, offer))
            end = time.monotonic() + 5
            while not one.view("ipad:1") and time.monotonic() < end:
                time.sleep(0.01)

            def slow():
                now[0] += share.PATIENCE + 30
            one._jobs.put(slow)
            time.sleep(1.3)
            state = one.view("ipad:1")[0].state
            one.close()                                   # it still has the file open; Windows keeps it until then
            self.assertEqual(state, "running")

    def test_progress_is_not_told_for_every_piece(self):
        told, sent = [], []
        with tempfile.TemporaryDirectory() as folder:
            one = share.Share(lambda *what: sent.append(what), lambda: Path(folder), lambda *what: None,
                              lambda *what: None, lambda: told.append(1))
            one.allow("ipad:1", True, True)
            one.link("ipad:1", True)
            size = 2000 * 1024
            offer = p.pack_json(p.OFFER, {"id": 2, "kind": "file", "size": size, "name": "a"})[p.HEADER.size:]
            self.assertTrue(one.message("ipad:1", Message(p.OFFER, 0, 0, offer)))
            for _ in range(2000):
                while not one.message("ipad:1", Message(p.CHUNK, 0, 0, struct.pack("<I", 2) + b"x" * 1024)):
                    time.sleep(0.001)
            end = time.monotonic() + 5
            while not (one.view("ipad:1") and one.view("ipad:1")[0].state == "done") and time.monotonic() < end:
                time.sleep(0.01)
            one.close()
            self.assertEqual(one.view("ipad:1")[0].done, size)
        self.assertLess(len(told), 40)


if __name__ == "__main__":
    unittest.main()
