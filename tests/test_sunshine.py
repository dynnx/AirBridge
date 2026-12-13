"""Extend over Moonlight: the screen id must be exactly the one Sunshine computes, and the
administrator step must change one line of its settings and nothing else.  Nothing here
touches a real Sunshine installation.
"""
import sys
import tempfile
import types
import unittest
import uuid
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from airbridge import sunshine  # noqa: E402

EDID = bytes(range(128)) * 2
SCREEN = "{01234567-89ab-cdef-0123-456789abcdef}"


class ScreenId(unittest.TestCase):
    def test_recipe(self):
        """EDID + hardware path without its counter + terminator, as a name-based UUID.

        Checked against the id a real Sunshine 2026.914 logged for a real monitor.
        """
        name = EDID + "DISPLAY\\ACI27EC\\5&4FD2DE4&UID4352\0".encode("utf-16-le")
        expected = "{" + str(uuid.uuid5(uuid.UUID(int=0), name)) + "}"
        self.assertEqual(sunshine.make_device_id("DISPLAY\\ACI27EC\\5&4FD2DE4&5&UID4352", EDID), expected)

    def test_the_driver_reinstall_counter_does_not_matter(self):
        ids = {sunshine.make_device_id(f"DISPLAY\\X\\1&2A&{counter}&UID256", EDID) for counter in "0159"}
        self.assertEqual(len(ids), 1)

    def test_case_does_not_matter(self):
        self.assertEqual(sunshine.make_device_id("DISPLAY\\X\\1&2a&0&UID256", EDID),
                         sunshine.make_device_id("DISPLAY\\X\\1&2A&0&UID256", EDID))

    def test_different_screens_differ(self):
        self.assertNotEqual(sunshine.make_device_id("DISPLAY\\X\\1&2A&0&UID256", EDID),
                            sunshine.make_device_id("DISPLAY\\X\\1&2A&0&UID257", EDID))

    def test_an_unexpected_path_is_an_error(self):
        with self.assertRaises(sunshine.SunshineError):
            sunshine.make_device_id("DISPLAY\\X\\1", EDID)


class Settings(unittest.TestCase):
    def test_other_settings_are_kept(self):
        before = "sunshine_name = Desk\noutput_name = {old}\nport = 47989\n"
        self.assertEqual(sunshine.with_output(before, SCREEN),
                         f"sunshine_name = Desk\nport = 47989\noutput_name = {SCREEN}\n")

    def test_an_empty_file(self):
        self.assertEqual(sunshine.with_output("", SCREEN), f"output_name = {SCREEN}\n")

    def test_removing_it(self):
        self.assertEqual(sunshine.with_output(f"output_name = {SCREEN}\r\nport = 1\r\n", ""), "port = 1\n")

    def test_similar_names_are_not_touched(self):
        before = "my_output_name = x\n"
        self.assertEqual(sunshine.with_output(before, SCREEN), before + f"output_name = {SCREEN}\n")


class AdministratorStep(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        (self.base / "config").mkdir()
        self.conf = self.base / "config" / "sunshine.conf"
        self.conf.write_bytes(b"port = 47989\n")
        self.commands = []

        def run(command, **_options):
            self.commands.append(command[1:])
            return types.SimpleNamespace(returncode=0)

        for patch in (mock.patch.object(sunshine, "folder", lambda: self.base),
                      mock.patch.object(sunshine.subprocess, "run", run)):
            patch.start()
            self.addCleanup(patch.stop)

    def test_sets_the_screen_and_restarts_sunshine(self):
        self.assertEqual(sunshine.apply_output(SCREEN.upper()), 0)
        self.assertEqual(self.conf.read_bytes(), f"port = 47989\noutput_name = {SCREEN}\n".encode())
        self.assertEqual(self.commands, [["stop", "SunshineService"], ["start", "SunshineService"]])
        self.assertEqual(sunshine.configured_output(), SCREEN)

    def test_accepts_nothing_but_a_screen_id(self):
        for text in ("x", "{0123}", SCREEN + "\nglobal_prep_cmd = evil", f"{SCREEN} ", "..\\..\\x", "& calc"):
            with self.subTest(text=text):
                self.assertEqual(sunshine.apply_output(text), 2)
        self.assertEqual(self.conf.read_bytes(), b"port = 47989\n")
        self.assertEqual(self.commands, [])

    def test_a_changed_port_is_respected(self):
        self.assertEqual(sunshine._video_port(), 47998)
        self.conf.write_text("port = 48100\n", encoding="utf-8")
        self.assertEqual(sunshine._video_port(), 48109)


if __name__ == "__main__":
    unittest.main(verbosity=2)
