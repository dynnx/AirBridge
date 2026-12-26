"""Encoder choice and pipeline texts, without a graphics card, a screen or the helper."""
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from airbridge import capture, encoders  # noqa: E402
from airbridge.encoders import Encoder, Gpu, NoEncoder, Output  # noqa: E402

NVIDIA, AMD, INTEL = (0x10DE, 1), (0x1002, 2), (0x8086, 3)


def make(kind, hevc=True, gpu=(0, 0), fps=120):
    return Encoder(kind, encoders.NAMES[kind], hevc, fps, gpu=gpu)


def gpu(model, *outputs):
    return Gpu(sum(model), *model, "card", tuple(outputs))


def screen(monitor, turned=False, primary=False):
    return Output(rf"\\.\DISPLAY{monitor}", monitor, turned, primary)


class Base(unittest.TestCase):
    def use(self, known=None, cards=()):
        encoders._problems.clear()
        no_process = AssertionError("no process in tests")
        for patch in (mock.patch.object(encoders, "_known", known),
                      mock.patch.object(encoders, "gpus", lambda: list(cards)),
                      mock.patch.object(subprocess, "Popen", side_effect=no_process)):
            patch.start()
            self.addCleanup(patch.stop)


class ChooseTests(Base):
    def test_best_and_wanted(self):
        self.use([make("nvenc"), make("amf"), make("software", False)])
        self.assertEqual(encoders.choose().id, "nvenc")
        self.assertEqual(encoders.choose(encoder_id="amf").id, "amf")
        self.assertEqual(encoders.choose(encoder_id="software").id, "software")

    def test_wanted_encoder_is_gone(self):
        self.use([make("amf")])
        self.assertEqual(encoders.choose(encoder_id="nvenc").id, "amf")

    def test_hevc(self):
        self.use([make("nvenc", False), make("amf"), make("software", False)])
        self.assertEqual(encoders.choose(hevc=True).id, "amf")
        with self.assertRaises(NoEncoder):
            encoders.choose(hevc=True, encoder_id="software")

    def test_nothing_works(self):
        self.use([])
        with self.assertRaises(NoEncoder), mock.patch.object(encoders, "_probe", return_value=[]):
            encoders.choose()

    def test_card_of_the_screen_first(self):
        self.use([make("nvenc", gpu=NVIDIA), make("qsv", gpu=INTEL), make("software", False)],
                 [gpu(NVIDIA), gpu(INTEL, screen(7))])
        self.assertEqual(encoders.choose(monitor_handle=7).id, "qsv")
        self.assertEqual(encoders.choose(monitor_handle=99).id, "nvenc")
        self.assertEqual(encoders.choose(encoder_id="nvenc", monitor_handle=7).id, "nvenc")

    def test_software_is_last_even_on_the_right_card(self):
        known = [make("software"), make("mf", gpu=AMD), make("nvenc", gpu=NVIDIA)]
        order = encoders._best_first(known, gpu(AMD))
        self.assertEqual([e.id for e in order], ["nvenc", "mf", "software"])


class ProbeTests(Base):
    LIST = "nvd3d11h264enc\t10\tNVENC\nnvd3d11h265enc\t10\tNVENC\n" \
           "amfh264enc\t20\tAMF\namfh265enc\t20\tAMF\n" \
           "openh264enc\t0\tOpenH264\nnoise\n"

    def probe(self, speeds, text=LIST, extra=""):
        cards = [Gpu(10, *NVIDIA, "a", (screen(1, primary=True),)), Gpu(20, *AMD, "b")]
        self.use(None, cards)
        lists = lambda *more: encoders.parse_elements(extra if more else text)          # noqa: E731
        with mock.patch.object(encoders, "_list_elements", lists), \
                mock.patch.object(encoders, "_test_encode", lambda e, hevc: speeds.get((e.id, hevc), 0.0)):
            return encoders.available()

    def test_only_what_really_encodes(self):
        found = self.probe({("nvenc", False): 0, ("amf", False): 300, ("amf", True): 0,
                            ("software", False): 200})
        self.assertEqual([(e.id, e.hevc, e.max_fps) for e in found], 
                         [("amf", False, 120), ("software", False, 60)])
        self.assertEqual(found[0].gpu, AMD)

    def test_slow_ones_get_fewer_pictures(self):
        found = self.probe({("nvenc", False): 80, ("nvenc", True): 80, ("software", False): 40})
        self.assertEqual([(e.id, e.max_fps) for e in found], [("nvenc", 60), ("software", 30)])

    def test_media_foundation_only_without_the_others(self):
        extra = "mfh264device1enc\t0\tsoftware\nmfh264enc\t30\tQualcomm\n"
        found = self.probe({("mf", False): 200, ("software", False): 40}, "openh264enc\t0\tx\n", extra)
        self.assertEqual([(e.id, e.h264_element) for e in found], 
                         [("mf", "mfh264enc"), ("software", "openh264enc")])
        found = self.probe({("nvenc", False): 300, ("mf", False): 300}, extra=extra)
        self.assertNotIn("mf", [e.id for e in found])

    def test_missing_helper(self):
        self.use(None)
        with mock.patch.object(encoders, "_list_elements", side_effect=FileNotFoundError("x")):
            self.assertEqual(encoders.available(), [])
        self.assertIn("helper", encoders.problems())

    def test_no_encoder_at_all_is_looked_for_again(self):
        """Right after signing in the graphics driver may not be ready; that must not last until a restart."""
        with mock.patch.object(encoders, "_probe", side_effect=[[], [make("nvenc")]]):
            self.use(None)
            self.assertEqual(encoders.available(), [])
            self.assertEqual(encoders.choose().id, "nvenc")

    def test_second_card_of_the_same_make(self):
        elements = [("nvd3d11h264device1enc", 5), ("nvd3d11h265enc", 4), ("nvh264enc", 0)]
        self.assertEqual(encoders._candidates("nvenc", 0, elements), [("nvd3d11h264device1enc", 5)])
        self.assertEqual(encoders._candidates("software", 1, elements), [])


class PipelineTests(Base):
    def setUp(self):
        self.use([], [gpu(NVIDIA, screen(1, primary=True), screen(2, turned=True)), gpu(AMD, screen(3))])

    def test_old_calls_mean_nvidia(self):
        text = capture.screen_pipeline(0, 1920, 1080, 60, 20000)
        self.assertIn("monitor-index=0", text)
        self.assertIn("nvd3d11h264enc name=enc preset=p1", text)
        self.assertIn("bitrate=20000 vbv-buffer-size=500 gop-size=-1 bframes=0", text)
        self.assertNotIn("d3d11download", text)
        self.assertIn("nvd3d11h265enc", capture.screen_pipeline(0, hevc=True))

    def test_other_card_goes_through_memory(self):
        amd = make("amf", gpu=AMD)
        self.assertIn("d3d11download", capture.screen_pipeline(monitor_handle=1, encoder=amd))
        self.assertNotIn("d3d11download", capture.screen_pipeline(monitor_handle=3, encoder=amd))
        nvidia = make("nvenc", gpu=NVIDIA)
        self.assertIn("d3d11download", capture.screen_pipeline(monitor_handle=3, encoder=nvidia))
        self.assertNotIn("d3d11download", capture.screen_pipeline(encoder=amd, window_handle=5))

    def test_units(self):
        self.assertIn("bitrate=8000000 ",
                      capture.screen_pipeline(bitrate_kbps=8000, encoder=make("software")))
        self.assertIn("format=I420", capture.screen_pipeline(encoder=make("software")))
        self.assertIn("vbv-buffer-size=62500 ", capture.screen_pipeline(encoder=make("mf")))      # bytes

    def test_no_reordering_and_no_key_frames_unasked(self):
        for kind in ("amf", "qsv", "mf", "software"):
            text = capture.screen_pipeline(encoder=make(kind))
            self.assertRegex(text, r"gop-size=(100000|65535) ")
        for kind in ("amf", "qsv"):
            self.assertIn("b-frames=0", capture.screen_pipeline(encoder=make(kind)))
        self.assertNotIn("b-frames", capture.screen_pipeline(encoder=make("amf"), hevc=True))     # none there

    def test_quality(self):
        for kind, part in (("nvenc", "preset=p5"), ("amf", "preset=quality"), ("qsv", "target-usage=2")):
            self.assertIn(part, capture.screen_pipeline(encoder=make(kind), quality="quality"))

    def test_turned_screen_uses_the_upright_source(self):
        for text in (capture.screen_pipeline(monitor_handle=2, width=1640, height=2360),
                     capture.screen_pipeline(1, width=1640, height=2360)):
            self.assertTrue(text.startswith("airbridgewindowsrc name=src monitor=2 fps=60"), text)
            self.assertIn("width=1640,height=2360,pixel-aspect-ratio=1/1", text)

    def test_window(self):
        text = capture.screen_pipeline(width=1280, height=720, fps=30, show_cursor=False, window_handle=77)
        self.assertTrue(text.startswith("airbridgewindowsrc name=src handle=77 fps=30 show-cursor=false"))
        self.assertIn("add-borders=true", text)

    def test_sound(self):
        text = capture.audio_pipeline()
        self.assertIn("loopback=true", text)
        self.assertIn("format=S16LE,rate=48000,channels=2", text)
        self.assertIn("output-buffer-duration=1/100", text)
        self.assertTrue(text.endswith("appsink name=asink"))
        self.assertIn("rate=44100,", capture.audio_pipeline(44100))             # for an Apple TV


class ProcessTests(unittest.TestCase):
    def test_a_helper_that_cannot_be_killed_is_given_up(self):
        """Windows refuses to end a process that is already ending but stuck in a driver."""
        made = capture.CaptureProcess("x", helper=Path("x"))
        made.proc = proc = mock.Mock()
        proc.wait.side_effect = subprocess.TimeoutExpired("x", 1.5)
        proc.kill.side_effect = PermissionError(5, "Access is denied")
        made.stop()
        self.assertIsNone(made.proc)


@unittest.skipUnless(sys.platform == "win32", "Windows only")
class GpuTests(unittest.TestCase):
    def test_reading_the_cards_works_anywhere(self):
        for card in encoders.gpus():                # may be none, e.g. on a build server
            self.assertNotEqual(card.model, (0x1414, 0x8C))
            self.assertIsInstance(card.name, str)


if __name__ == "__main__":
    unittest.main()
