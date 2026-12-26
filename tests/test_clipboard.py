"""Windows' clipboard, with Qt's stand-in for it and made-up marks of password managers."""
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ.setdefault("AIRBRIDGE_HOME", tempfile.mkdtemp(prefix="airbridge-test-"))
sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]

from PySide6.QtCore import QMimeData, Qt, QUrl  # noqa: E402
from PySide6.QtGui import QImage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from airbridge.app import clipboard  # noqa: E402

app = QApplication.instance() or QApplication([])


class Marks:
    hidden = False
    count = 5

    def number(self): return self.count
    def private(self): return self.hidden


class Manager:
    wanted = True

    def __init__(self): self.sent = []
    def wants_clipboard(self): return self.wanted
    def copied(self, kind, make): self.sent.append((kind, make()))


class Copying(unittest.TestCase):
    def setUp(self):
        app.clipboard().clear()
        self.manager, self.marks = Manager(), Marks()
        self.clipboard = clipboard.Clipboard(self.manager, self.marks)
        self.addCleanup(self.clipboard.close)

    def settle(self):
        end = time.monotonic() + clipboard.SETTLE_MS / 1000 + 0.1
        while time.monotonic() < end:
            app.processEvents()
            time.sleep(0.005)

    def copy(self, text):
        self.marks.count += 1
        app.clipboard().setText(text)
        self.settle()

    def test_text_and_pictures(self):
        self.copy("Grüße\n")
        image = QImage(30, 20, QImage.Format_RGB32)
        image.fill(Qt.red)
        self.marks.count += 1
        app.clipboard().setImage(image)
        self.settle()
        (_, text), (kind, data) = self.manager.sent
        self.assertEqual((text, kind), ("Grüße\n".encode(), "image"))
        self.assertEqual(clipboard.picture(data).size(), image.size())

    def test_what_is_marked_as_private_or_not_wanted_is_never_read(self):
        self.marks.hidden = True
        self.copy("hunter2")
        self.marks.hidden, self.manager.wanted = False, False
        self.copy("private")
        self.assertEqual(self.manager.sent, [])

    def test_copied_files_stay_here(self):
        data = QMimeData()
        data.setUrls([QUrl.fromLocalFile("/a/secret.txt")])
        data.setText("/a/secret.txt")
        self.marks.count += 1
        app.clipboard().setMimeData(data)
        self.settle()
        self.assertEqual(self.manager.sent, [])

    def test_what_an_ipad_sent_is_not_sent_back(self):
        thread = threading.Thread(target=lambda: self.manager.on_clipboard("text", "日本\0".encode()))
        thread.start()
        thread.join()
        self.settle()
        self.assertEqual(app.clipboard().text(), "日本")
        self.assertEqual(self.manager.sent, [])
        self.copy("next")
        self.assertEqual(self.manager.sent, [("text", b"next")])

    def test_the_same_text_copied_later_is_a_new_copy(self):
        self.manager.on_clipboard("text", b"A")
        self.settle()
        picture = QImage(4, 4, QImage.Format_RGB32)
        picture.fill(0x123456)
        app.clipboard().setImage(picture)
        self.settle()
        self.copy("A")
        self.assertEqual([kind for kind, _ in self.manager.sent], ["image", "text"])

    def test_a_flood_from_an_ipad_shows_only_the_newest(self):
        puts = []
        with mock.patch.object(self.clipboard, "_put_now", side_effect=lambda *what: puts.append(what)):
            for number in range(500):
                self.manager.on_clipboard("text", str(number).encode())
            self.settle()
        self.assertEqual(puts, [("text", b"499")])

    def test_a_picture_that_is_none(self):
        app.clipboard().setText("before")
        bomb = clipboard.png(QImage(8, 8, QImage.Format_RGB32))
        bomb = bomb[:16] + (60_000).to_bytes(4, "big") * 2 + bomb[24:]            # says that it is enormous
        for data in (b"", b"GIF89a", b"<svg/>", bomb):
            self.manager.on_clipboard("image", data)
        self.settle()
        self.assertEqual(app.clipboard().text(), "before")

    @unittest.skipUnless(sys.platform == "win32", "Windows' own clipboard")
    def test_the_marks_of_windows(self):
        self.assertIsInstance(clipboard.Marks().number(), int)


if __name__ == "__main__":
    unittest.main()
