"""Windows' clipboard: what is copied goes to the iPads that may have it, and what they send comes in.

What a password manager copies is never read: such programs put a mark next to it, the same one that
keeps it out of Windows' own clipboard history.
"""
from __future__ import annotations

import ctypes
import logging
import sys
import threading
from typing import Optional, Tuple

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QObject, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication, QImage, QImageReader

log = logging.getLogger("airbridge")
SETTLE_MS = 150                              # programs that copy often do it in several steps
LARGEST_SIDE = 16384                         # pixels
LONGEST_TEXT = 1 << 20                       # characters; share.py has the exact limit

# There = keep out; the value does not matter ...
_NEVER = ("ExcludeClipboardContentFromMonitorProcessing", "Clipboard Viewer Ignore")
# ... and these hold a number: 0 = keep out
_ZERO = ("CanIncludeInClipboardHistory", "CanUploadToCloudClipboard")


class Marks:
    """The programs' marks on what is in the clipboard."""

    def __init__(self) -> None:
        user32, kernel32 = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32")
        register = user32.RegisterClipboardFormatW
        register.argtypes, register.restype = [ctypes.c_wchar_p], ctypes.c_uint
        user32.IsClipboardFormatAvailable.argtypes = [ctypes.c_uint]
        user32.OpenClipboard.argtypes = [ctypes.c_void_p]
        user32.GetClipboardData.argtypes, user32.GetClipboardData.restype = [ctypes.c_uint], ctypes.c_void_p
        user32.GetClipboardSequenceNumber.argtypes, user32.GetClipboardSequenceNumber.restype = [], ctypes.c_uint
        for name in ("GlobalLock", "GlobalUnlock"):
            getattr(kernel32, name).argtypes = [ctypes.c_void_p]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalSize.argtypes, kernel32.GlobalSize.restype = [ctypes.c_void_p], ctypes.c_size_t
        self._user32, self._kernel32 = user32, kernel32
        self._never = [register(name) for name in _NEVER]
        self._zero = [register(name) for name in _ZERO]

    def number(self) -> int:
        """Changes with every copy."""
        return self._user32.GetClipboardSequenceNumber()

    def private(self) -> bool:
        """Whether this must not be passed on.  Also True when that cannot be found out."""
        there = self._user32.IsClipboardFormatAvailable
        if any(there(mark) for mark in self._never):
            return True
        return any(there(mark) and self._value(mark) != 1 for mark in self._zero)

    def _value(self, mark: int) -> Optional[int]:
        if not self._user32.OpenClipboard(None):
            return None                              # another program has it open just now
        try:
            handle = self._user32.GetClipboardData(mark)
            if not handle or self._kernel32.GlobalSize(handle) < 4:
                return None
            place = self._kernel32.GlobalLock(handle)
            if not place:
                return None
            try:
                return ctypes.c_uint32.from_address(place).value
            finally:
                self._kernel32.GlobalUnlock(handle)
        finally:
            self._user32.CloseClipboard()


class NoMarks:
    """Where there is no Windows (tests)."""

    def number(self) -> int:
        return 0

    def private(self) -> bool:
        return False


def png(image: QImage) -> bytes:
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.WriteOnly)
    return bytes(data) if image.save(buffer, "PNG") else b""


def picture(data: bytes) -> QImage:
    """A PNG from an iPad, empty if it is anything else or too large to unpack."""
    buffer = QBuffer()
    buffer.setData(QByteArray(data))
    buffer.open(QIODevice.ReadOnly)
    reader = QImageReader(buffer, b"png")
    reader.setAutoDetectImageFormat(False)
    size: QSize = reader.size()
    if not (0 < size.width() <= LARGEST_SIDE and 0 < size.height() <= LARGEST_SIDE):
        return QImage()
    return reader.read()                             # refuses what needs more than Qt's 256 MB


class Clipboard(QObject):
    """Connects Windows' clipboard with the manager.  Lives on the window's thread."""
    _came = Signal()

    def __init__(self, manager, marks=None, parent=None) -> None:
        super().__init__(parent)
        self.manager = manager
        self._marks = marks or (Marks() if sys.platform == "win32" else NoMarks())
        self._clipboard = QGuiApplication.clipboard()
        # What an iPad sent, which is not sent back.  Compared by content: Windows counts it as another change
        # when a program takes what we put there.
        self._own_text, self._own_image = "", QImage()
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(SETTLE_MS)
        self._timer.timeout.connect(self._read)
        self._clipboard.dataChanged.connect(self._changed)
        self._came.connect(self._put, Qt.QueuedConnection)
        self._newest: Optional[Tuple[str, bytes]] = None
        self._guard = threading.Lock()
        manager.on_clipboard = self._bring

    def close(self) -> None:
        self._timer.stop()
        self._clipboard.dataChanged.disconnect(self._changed)
        self.manager.on_clipboard = lambda kind, data: None

    def _bring(self, kind: str, data: bytes) -> None:
        """From another thread; Qt carries it over to this one.  Many at once are one: only the last counts."""
        with self._guard:
            first, self._newest = self._newest is None, (kind, data)
        if first:
            self._came.emit()

    def _put(self) -> None:
        with self._guard:
            newest, self._newest = self._newest, None
        if newest is not None:
            self._put_now(*newest)

    def _changed(self) -> None:
        self._timer.start()

    def _read(self) -> None:
        try:
            number = self._marks.number()
            if not self.manager.wants_clipboard() or self._marks.private():
                return
            data = self._clipboard.mimeData()
            if data is None or data.hasUrls() and any(url.isLocalFile() for url in data.urls()):
                return                               # files are only sent when somebody drops them
            text = data.text() if data.hasText() else ""
            image = self._clipboard.image() if not text and data.hasImage() else QImage()
            if number != self._marks.number():       # changed while it was read; the next call has the new one
                return
        except Exception:  # noqa: BLE001  - another program's clipboard must not end this one
            log.exception("the clipboard could not be read")
            return
        if text:
            if text == self._own_text:
                return
            self._own_text, self._own_image = "", QImage()
            self.manager.copied("text", lambda: text[:LONGEST_TEXT + 1].encode("utf-8", "replace"))
        elif not image.isNull() and image != self._own_image:
            self._own_text, self._own_image = "", QImage()
            self.manager.copied("image", lambda: png(image))

    def _put_now(self, kind: str, data: bytes) -> None:
        try:
            if kind == "text":
                text = data.decode("utf-8", "replace").replace("\0", "").replace("\r\n", "\n")
                self._own_text = text
                self._clipboard.setText(text)
            else:
                image = picture(data)
                if image.isNull():
                    log.info("a picture from an iPad could not be read")
                    return
                self._own_image = image
                self._clipboard.setImage(image)
        except Exception:  # noqa: BLE001
            log.exception("the clipboard could not be changed")
