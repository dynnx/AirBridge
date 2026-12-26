"""Every dialog: adding and pairing devices, the first run, updates, the problem report and licences."""
from __future__ import annotations

import ipaddress
import logging
from functools import partial
from typing import Callable, List, Optional, Sequence, Tuple

from PySide6.QtCore import QObject, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QGuiApplication, QPen, QTextCursor, QTextDocument
from PySide6.QtWidgets import (QDialog, QHBoxLayout, QLineEdit, QPlainTextEdit, QProgressBar,
                               QSizePolicy, QStackedWidget, QTextBrowser, QVBoxLayout, QWidget)

from airbridge import __version__
from airbridge.app import theme
from airbridge.app.actions import hooks
from airbridge.app.pages import REPO_URL, CheckList, LinkButton, open_url
from airbridge.app.widgets import Button, Divider, Heading, Label, QrCode, Segmented, Spinner, elided, painter
from airbridge.app.workers import DownloadWorker, Job, PairingWorker
from airbridge.model import (CONNECTING, ERROR, EXTEND, IPAD, LIVE, MIRROR, OFFLINE, PAUSED, TV, DeviceView, Found)
from airbridge.text import tr

log = logging.getLogger("airbridge")

GUIDE_URL = f"{REPO_URL}/blob/main/docs/IPAD-INSTALL.md"
NEW_ISSUE_URL = f"{REPO_URL}/issues/new?template=bug.yml"
WORKS_URL = f"{REPO_URL}/issues/new?template=works.yml"


def quiet_focus(widget: QWidget) -> None:
    """Enter works at once, but the ring only appears when somebody uses the keyboard."""
    widget.setFocus(Qt.ActiveWindowFocusReason)
    widget.setProperty("keyboardFocus", False)   # Qt may have moved the focus here already
    widget.update()


class Dialog(QDialog):
    """Heading, content in `body`, buttons at the bottom right."""

    def __init__(self, title: str, parent=None, width: int = 440) -> None:
        super().__init__(parent)
        self.setWindowTitle("AirBridge")
        self.setAccessibleName(title)
        self.setModal(True)
        self.setFixedWidth(width)
        self.setWindowFlag(Qt.WindowContextHelpButtonHint, False)
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(24, 18, 24, 20)
        self.body.setSpacing(12)
        head = QHBoxLayout()
        head.setSpacing(12)
        self.heading = Heading(title, theme.LARGE)
        self.heading.setWordWrap(True)
        head.addWidget(self.heading, 1)
        self.head = head
        self.body.addLayout(head)
        theme.changed.connect(self._chrome)

    def _chrome(self) -> None:
        theme.apply_chrome(self, theme.BG)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._chrome()
        if self.minimumHeight() != self.maximumHeight():         # exactly as high as the wrapped texts need
            self.resize(self.width(), self.body.heightForWidth(self.width()))

    def buttons(self, *buttons: QWidget, left: Sequence[QWidget] = ()) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(8)
        for button in left:
            row.addWidget(button)
        row.addStretch(1)
        for button in buttons:
            row.addWidget(button)
        self.body.addSpacing(6)
        self.body.addLayout(row)
        return row


# --------------------------------------------------------------------------- entering a code
class CodeEntry(QLineEdit):
    """One text field drawn as separate boxes, so typing, pasting and screen readers just work."""

    completed = Signal(str)
    BOX, HEIGHT, GAP, MIDDLE = 48, 60, 8, 22

    def __init__(self, digits: int = 6, parent=None) -> None:
        super().__init__(parent)
        self.digits = digits
        self._wrong = False
        self.setAccessibleName(tr("Code with {count} digits", count=digits))
        self.setInputMethodHints(Qt.ImhDigitsOnly)
        self.setFixedSize(self._x(digits - 1) + self.BOX, self.HEIGHT)
        self.setFrame(False)
        self.textEdited.connect(self._tidy)
        self.setCursor(Qt.IBeamCursor)
        self._digit_font = theme.font(17, QFont.Normal, display=True)
        self._caret = True
        self._blink = QTimer(self)
        self._blink.setInterval(530)
        self._blink.timeout.connect(self._toggle_caret)

    def _x(self, index: int) -> int:
        middle = self.MIDDLE - self.GAP if self.digits == 6 and index >= 3 else 0
        return index * (self.BOX + self.GAP) + middle

    def _toggle_caret(self) -> None:
        self._caret = not self._caret
        self.update()

    def _tidy(self, text: str) -> None:
        """Keep the digits, also of a pasted "482 913"."""
        digits = "".join(c for c in text if c in "0123456789")[:self.digits]
        self._wrong = False
        self._caret = True
        if digits != text:
            self.setText(digits)
        self.setCursorPosition(len(digits))
        self.update()
        if len(digits) == self.digits:
            self.completed.emit(digits)

    def show_wrong(self) -> None:
        self._wrong = True
        self.update()

    def restart(self) -> None:
        self._wrong = False
        self.clear()
        self.update()

    def focusInEvent(self, event) -> None:  # noqa: N802
        super().focusInEvent(event)
        self._blink.start()
        self._caret = True

    def focusOutEvent(self, event) -> None:  # noqa: N802
        super().focusOutEvent(event)
        self._blink.stop()
        self.update()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        self.setFocus(Qt.MouseFocusReason)       # digits are always added at the end
        self.setCursorPosition(len(self.text()))

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        pass

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        self.selectAll()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() in (Qt.Key_Left, Qt.Key_Right, Qt.Key_Home, Qt.Key_End):
            self.setCursorPosition(len(self.text()))
            return
        super().keyPressEvent(event)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = painter(self)
        text, active = self.text(), min(len(self.text()), self.digits - 1)
        focus = self.hasFocus() and self.isEnabled()
        p.setFont(self._digit_font)
        for index in range(self.digits):
            box = QRectF(self._x(index), 0, self.BOX, self.HEIGHT)
            current = focus and index == active
            selected = self.hasSelectedText() and index < len(text)
            colour = (theme.DANGER if self._wrong else theme.RING if current else
                      theme.STROKE_STRONG if self.isEnabled() else theme.STROKE)
            width = 2 if current or self._wrong else 1
            p.setPen(QPen(QColor(colour), width))
            p.setBrush(QColor(theme.SURFACE_HOVER if selected else theme.GROUP))
            p.drawRoundedRect(box.adjusted(1, 1, -1, -1), 8, 8)
            if index < len(text):
                p.setPen(QColor(theme.TEXT if self.isEnabled() else theme.TEXT_3))
                p.drawText(box, int(Qt.AlignCenter), text[index])
            elif current and self._caret:
                p.setPen(QPen(QColor(theme.TEXT), 1.6))
                middle = box.center()
                p.drawLine(QPointF(middle.x(), middle.y() - 12), QPointF(middle.x(), middle.y() + 12))


class _PairCalls(QObject):
    """Brings the pairing attempt's callbacks to the UI thread."""

    ready = Signal()
    done = Signal(bool, str)
    wrong = Signal(int)                          # tries left


class _PairDialog(Dialog):
    """What both pairings share: a line of advice, a field, an error and Cancel."""

    def __init__(self, title: str, parent=None) -> None:
        super().__init__(title, parent, 440)
        self.info = Label("", "secondary", wrap=True)
        self.body.addWidget(self.info)
        self.fields = QVBoxLayout()
        self.fields.setContentsMargins(0, 6, 0, 2)
        self.fields.setSpacing(12)
        self.body.addLayout(self.fields)
        status = QWidget()                       # always there, so nothing jumps when a text appears
        status.setFixedHeight(46)
        row = QHBoxLayout(status)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(10)
        self.spinner = Spinner(18)
        self.waiting = Label("", "secondary", wrap=True)
        self.error = Label("", "danger", wrap=True)
        self.error.hide()
        row.addWidget(self.spinner)
        row.addWidget(self.waiting, 1)
        row.addWidget(self.error, 1)
        self.body.addWidget(status)
        self.cancel_button = Button(tr("Cancel"), on_click=self.reject)
        self.ok_button = Button(tr("Add"), "primary", on_click=self._primary)
        self.buttons(self.cancel_button, self.ok_button)

    def _primary(self) -> None:
        raise NotImplementedError

    def _wait(self, text: str) -> None:
        if text:
            self.error.hide()
        self.waiting.setText(text)
        self.waiting.setVisible(bool(text))
        self.spinner.setVisible(bool(text))

    def _problem(self, text: str) -> None:
        if text:
            self._wait("")
        self.error.setText(text)
        self.error.setVisible(bool(text))


class PairIpadDialog(_PairDialog):
    """The iPad shows six digits; the person types them here."""

    def __init__(self, manager, found: Found, parent=None) -> None:
        super().__init__(tr("Add {name}", name=found.name), parent)
        self.manager, self.found = manager, found
        self._attempt = None
        self._calls: Optional[_PairCalls] = None
        self._typing = False                     # the code can be typed now
        self.code = CodeEntry(6)
        self.code.completed.connect(lambda _text: self._submit())
        self.fields.addWidget(self.code, 0, Qt.AlignLeft)
        self.code.textChanged.connect(self._update_button)
        self._begin()

    def _begin(self) -> None:
        self._drop()
        self._typing = False
        self._problem("")
        self.code.restart()
        self.code.setEnabled(False)
        self.info.setText(tr("Open AirBridge on the iPad and choose \"Add a PC\". "
                             "Type the six digits it shows."))
        self._wait(tr("Waiting for {name}…", name=self.found.name))
        self.ok_button.setText(tr("Add"))
        self.ok_button.setEnabled(False)
        calls = _PairCalls(self)
        calls.ready.connect(self._ready)
        calls.done.connect(self._done)
        calls.wrong.connect(self._wrong)
        self._calls = calls
        try:
            self._attempt = self.manager.pair_ipad(self.found.id)
            self._attempt.start(calls.ready.emit, calls.done.emit, calls.wrong.emit)
        except Exception as exc:  # noqa: BLE001 - e.g. the iPad has just left the network
            log.warning("pairing could not start: %s", exc)
            self._done(False, tr("{name} does not answer. Is AirBridge open on it?", name=self.found.name))

    def _drop(self) -> None:
        if self._calls is not None:              # an old attempt must not end the new one
            self._calls.blockSignals(True)
        if self._attempt is not None:
            self._attempt.cancel()
        self._attempt = self._calls = None

    def _ready(self) -> None:
        """The iPad shows a code; again with a new one after each wrong try."""
        self._typing = True
        self._wait("")
        self.code.restart()
        self.code.setEnabled(True)
        self.code.setFocus()
        self._update_button()

    def _wrong(self, _tries_left: int) -> None:
        self._typing = False
        self._problem(tr("That code did not match. Type the new code from the iPad."))
        self.code.show_wrong()                   # until the iPad shows the new one

    def _update_button(self, *_args) -> None:
        if self._typing:
            self.ok_button.setEnabled(len(self.code.text()) == self.code.digits)

    def _primary(self) -> None:
        if self._attempt is None:
            self._begin()                        # "Try again"
        else:
            self._submit()

    def _submit(self) -> None:
        if not self._typing or self._attempt is None or len(self.code.text()) != 6:
            return
        self._typing = False
        self._problem("")
        self.code.setEnabled(False)
        self.ok_button.setEnabled(False)
        self._wait(tr("Checking… If the iPad asks, tap Pair on it."))
        self._attempt.submit(self.code.text())   # the answer comes as ready, wrong or done

    def _done(self, ok: bool, text: str) -> None:
        self._attempt = None
        if ok:
            self.accept()
            return
        self._typing = False
        self._wait("")
        self.code.setEnabled(False)
        self._problem(text or tr("Pairing did not work. Try again."))
        self.ok_button.setText(tr("Try again"))
        self.ok_button.setEnabled(True)
        quiet_focus(self.ok_button)

    def done(self, result: int) -> None:
        self._drop()
        super().done(result)


class PairTvDialog(_PairDialog):
    """The TV shows a 4-digit code, or asks for its AirPlay password."""

    worker_class = PairingWorker

    def __init__(self, manager, found: Found, parent=None, use_password: bool = False) -> None:
        super().__init__(tr("Add {name}", name=found.name), parent)
        self.manager, self.found = manager, found
        self._worker: Optional[PairingWorker] = None
        self._typing = False
        self._password = use_password
        self.code = CodeEntry(4)
        self.code.completed.connect(lambda _text: self._submit())
        self.code.textChanged.connect(self._update_button)
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.Password)
        self.password.setPlaceholderText(tr("AirPlay password"))
        self.password.setAccessibleName(tr("AirPlay password"))
        self.password.setMinimumHeight(32)
        self.password.textChanged.connect(self._update_button)
        self.password.returnPressed.connect(self._submit)
        self.switch = LinkButton("", self._switch)
        self.fields.addWidget(self.code, 0, Qt.AlignLeft)
        self.fields.addWidget(self.password)
        self.fields.addWidget(self.switch, 0, Qt.AlignLeft)
        self._begin()

    def _begin(self) -> None:
        self._stop_worker()
        self._typing = False
        self._problem("")
        self.code.clear()
        self.password.clear()
        self.ok_button.setText(tr("Add"))
        self._show_fields()
        self._wait(tr("Contacting {name}…", name=self.found.name))
        worker = self.worker_class(self.found.address, self.manager.app.sender_name, self)
        worker.ready.connect(self._ready)
        worker.succeeded.connect(self._succeeded)
        worker.failed.connect(self._failed)
        self._worker = worker
        worker.start()

    def _show_fields(self) -> None:
        self.code.setVisible(not self._password)
        self.password.setVisible(self._password)
        self.code.setEnabled(self._typing)
        self.password.setEnabled(self._typing)
        self.switch.setVisible(self._typing)
        self.switch.setText(tr("The TV shows a code") if self._password else tr("The TV asks for a password"))
        self.info.setText(tr("Type the AirPlay password that is set on the TV, under Settings, AirPlay and HomeKit.")
                          if self._password else tr("Type the four digits the TV shows now."))
        if self._typing:
            (self.password if self._password else self.code).setFocus()
        self._update_button()

    def _switch(self) -> None:
        self._password = not self._password
        self._show_fields()

    def _update_button(self, *_args) -> None:
        if self._typing or self._worker is not None:
            full = bool(self.password.text()) if self._password else len(self.code.text()) == self.code.digits
            self.ok_button.setEnabled(self._typing and full)

    def _ready(self) -> None:
        self._typing = True
        self._wait("")
        self._show_fields()

    def _primary(self) -> None:
        if self._worker is None:
            self._begin()                        # "Try again"
        else:
            self._submit()

    def _submit(self) -> None:
        secret = self.password.text() if self._password else self.code.text()
        if not self._typing or self._worker is None or not secret or (not self._password and len(secret) < 4):
            return
        self._typing = False
        self._show_fields()
        self._wait(tr("Checking…"))
        self._worker.submit(secret, self._password)

    def _succeeded(self) -> None:
        self.manager.add_tv(self.found.address, self.found.name, self.found.model)
        self.accept()

    def _failed(self, text: str) -> None:
        self._stop_worker()
        self._typing = False
        self._show_fields()
        self._wait("")
        self._problem(text)
        self.ok_button.setText(tr("Try again"))
        self.ok_button.setEnabled(True)
        quiet_focus(self.ok_button)

    def _stop_worker(self) -> None:
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.blockSignals(True)
            worker.cancel()
            if not worker.wait(3000):            # still talking to the TV: let it end by itself
                worker.setParent(None)
                _leftovers.append(worker)
                worker.blockSignals(False)
                worker.finished.connect(lambda: _leftovers.remove(worker))

    def done(self, result: int) -> None:
        self._stop_worker()
        super().done(result)


_leftovers: List[QObject] = []                   # threads that must outlive their dialog


class PasswordDialog(Dialog):
    """Asks for the AirPlay password when a known TV starts requiring it."""

    def __init__(self, name: str, parent=None) -> None:
        super().__init__(tr("{name} asks for its password", name=name), parent, 440)
        self.body.addWidget(Label(tr("It is set on the TV, under Settings, AirPlay and HomeKit."), "secondary",
                                  wrap=True))
        self.entry = QLineEdit()
        self.entry.setEchoMode(QLineEdit.Password)
        self.entry.setPlaceholderText(tr("AirPlay password"))
        self.entry.setAccessibleName(tr("AirPlay password"))
        self.entry.setMinimumHeight(32)
        self.body.addWidget(self.entry)
        ok = Button(tr("Continue"), "primary", on_click=self.accept)
        ok.setEnabled(False)
        self.entry.textChanged.connect(lambda text: ok.setEnabled(bool(text)))
        self.entry.returnPressed.connect(lambda: self.accept() if self.entry.text() else None)
        self.buttons(Button(tr("Cancel"), on_click=self.reject), ok)
        self.entry.setFocus()

    def password(self) -> str:
        return self.entry.text()


def pair_found(manager, found: Found, parent=None) -> bool:
    """Pair with one found device; True when it was added."""
    dialog = PairTvDialog if found.kind == TV else PairIpadDialog
    return dialog(manager, found, parent).exec() == QDialog.Accepted


def pair_again(manager, view: DeviceView, parent=None) -> bool:
    """For a known device that no longer accepts this PC (error_kind "unpaired")."""
    device = view.device
    return pair_found(manager, Found(device.id, device.kind, device.name, device.address, device.model), parent)


# --------------------------------------------------------------------------- finding devices
def asks_on_ipad(found: Found) -> bool:
    """By cable the iPad itself asks "Pair with this PC?": there is no code to type here."""
    return found.asking


class _FoundRow(QWidget):
    def __init__(self, found: Found, on_add: Callable[[Found], None], parent=None) -> None:
        super().__init__(parent)
        self.found = found
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 8, 0, 8)
        row.setSpacing(12)
        texts = QVBoxLayout()
        texts.setSpacing(0)
        texts.addWidget(Label(found.name))
        sub = found.detail or found.model or (tr("Apple TV") if found.kind == TV else tr("iPad"))
        texts.addWidget(Label(sub, "secondary", theme.SMALL))
        row.addLayout(texts, 1)
        if asks_on_ipad(found):
            row.addWidget(Spinner(20))
            return
        button = Button(tr("Add"), on_click=lambda: on_add(found))
        button.setAccessibleName(tr("Add {name}", name=found.name))
        row.addWidget(button)


class DeviceFinder(QWidget):
    """The devices found nearby, kept up to date while it is visible."""

    added = Signal(str)                          # device id

    def __init__(self, manager, parent=None, minimum_rows: int = 2) -> None:
        super().__init__(parent)
        self.manager = manager
        self._shown: Optional[List[Tuple]] = None
        self._known = {view.id for view in manager.views()}
        self._pairing = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        top = QHBoxLayout()
        top.setSpacing(9)
        self.spinner = Spinner(16)
        self.status = Label("", "secondary")
        top.addWidget(self.spinner)
        top.addWidget(self.status, 1)
        layout.addLayout(top)
        self._holder = QWidget()
        self._holder.setMinimumHeight(minimum_rows * 60)
        self._rows = QVBoxLayout(self._holder)
        self._rows.setContentsMargins(0, 0, 0, 0)
        self._rows.setSpacing(0)
        layout.addWidget(self._holder, 1)
        self._timer = QTimer(self)
        self._timer.setInterval(700)
        self._timer.timeout.connect(self.refresh)
        self.refresh()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if not self._timer.isActive():
            self.manager.rescan()
            self._timer.start()

    def hideEvent(self, event) -> None:  # noqa: N802
        self._timer.stop()
        super().hideEvent(event)

    def refresh(self) -> None:
        self._look_for_new()
        found = self.manager.found()             # also a known iPad that has forgotten this PC
        self.status.setText(tr("Found nearby. Still looking…") if found else tr("Looking for iPads and TVs…"))
        now = [(item.id, item.name, item.model, item.detail, item.address) for item in found]
        if now == self._shown:
            return
        self._shown = now
        while self._rows.count():
            widget = self._rows.takeAt(0).widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()
        for index, item in enumerate(found[:5]):
            if index:
                self._rows.addWidget(Divider())
            self._rows.addWidget(_FoundRow(item, self.add))
        if not found:
            empty = Label(tr("Nothing here yet. Open AirBridge on the iPad, or turn the TV on. "
                             "Both need to be on the same Wi-Fi as this PC."), "tertiary", wrap=True)
            self._rows.addWidget(empty, 0, Qt.AlignTop)
        self._rows.addStretch(1)

    def _look_for_new(self) -> None:
        """An iPad on the cable is added without a code: notice that too."""
        ids = {view.id for view in self.manager.views()}
        new = sorted(ids - self._known)
        self._known |= ids
        if new and not self._pairing:
            self.added.emit(new[0])

    def add(self, found: Found) -> None:
        self._pairing = True
        try:
            if not pair_found(self.manager, found, self.window()):
                return
        finally:
            self._pairing = False
        ids = {view.id for view in self.manager.views()}
        new = sorted(ids - self._known)
        self._known |= ids | {found.id}
        self._shown = None
        self.refresh()
        self.added.emit(found.id if found.id in ids or not new else new[0])


class Step(QWidget):
    """A numbered instruction, perhaps with a button."""

    def __init__(self, number: int, text: str, button: Optional[Button] = None, parent=None) -> None:
        super().__init__(parent)
        self._number = str(number)
        row = QHBoxLayout(self)
        row.setContentsMargins(24, 4, 0, 4)
        row.setSpacing(12)
        row.addWidget(Label(text, wrap=True), 1)
        if button is not None:
            row.addWidget(button)
        self.setMinimumHeight(32)

    def paintEvent(self, event) -> None:  # noqa: N802
        p = painter(self)
        p.setPen(QColor(theme.TEXT_2))
        p.setFont(theme.font(theme.BODY))
        p.drawText(QRectF(0, 0, 18, self.height()), int(Qt.AlignVCenter | Qt.AlignLeft), self._number)


class GetApp(QWidget):
    """Three ways to a picture on an iPad that does not have the app."""

    def __init__(self, manager, parent=None) -> None:
        super().__init__(parent)
        self.manager = manager
        self._blocked = False                    # the iPad calls this PC, and Windows may not let it in
        self._job: Optional[Job] = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        layout.addWidget(Label(tr("The app is free, but not in the App Store. You install it from this PC or a Mac "
                                  "with your own Apple ID. The guide goes through it step by step."),
                               "secondary", wrap=True))
        layout.addWidget(Divider())
        for title, text in (
                (tr("From this PC, with AltStore or Sideloadly"),
                 tr("A free Apple ID is enough. Apple then wants it renewed every 7 days.")),
                (tr("From a Mac, with Xcode"),
                 tr("Also 7 days with a free Apple ID, about a year with a paid developer account."))):
            pair = QVBoxLayout()
            pair.setSpacing(2)
            pair.addWidget(Label(title, weight=QFont.DemiBold, wrap=True))
            pair.addWidget(Label(text, "secondary", wrap=True))
            layout.addLayout(pair)
        guide = QHBoxLayout()
        self.guide_button = Button(tr("Open the guide"), "primary", on_click=lambda: open_url(GUIDE_URL))
        guide.addWidget(self.guide_button)
        guide.addStretch(1)
        layout.addSpacing(2)
        layout.addLayout(guide)
        layout.addWidget(Divider())
        layout.addWidget(Label(tr("Without installing anything, in Safari"), weight=QFont.DemiBold, wrap=True))
        self.safari_text = Label("", "secondary", wrap=True)
        self.qr = QrCode("", 120)
        self.safari_button = Button(tr("Allow Safari"), on_click=self._allow)
        row = QHBoxLayout()
        row.setSpacing(14)
        row.addWidget(self.qr)
        texts = QVBoxLayout()
        texts.addWidget(self.safari_text)
        line = QHBoxLayout()
        line.addWidget(self.safari_button)
        line.addStretch(1)
        texts.addLayout(line)
        texts.addStretch(1)
        row.addLayout(texts, 1)
        layout.addLayout(row)
        layout.addStretch(1)
        self.refresh()

    def refresh(self) -> None:
        info = self.manager.browser_info()
        self.qr.setVisible(bool(info) and not self._blocked)
        self.safari_button.setVisible(not info or self._blocked)
        self.safari_button.setText(tr("Allow") if self._blocked else tr("Allow Safari"))
        if self._blocked:
            self.safari_text.setText(tr("Windows Firewall keeps Safari out. Allow AirBridge, then choose Yes when "
                                        "Windows asks."))
        elif info:
            self.qr.set_text(info["url"])
            self.safari_text.setText(tr("Point the iPad's camera at the code, or open {address} and type {code}.",
                                        address=info["address"], code=info["code"]))
        else:
            self.safari_text.setText(tr("For a quick look. No touch or sound, more delay, and not encrypted: "
                                        "only for a network you trust."))

    def _allow(self) -> None:
        from airbridge import firewall

        if self._blocked:
            work: Callable[[], bool] = partial(firewall.allow_through_firewall, browser=True)
        else:
            work = firewall.ipad_allowed
            self.manager.update_app(browser_enabled=True)
        self.safari_button.setEnabled(False)
        self._job = Job(work, self)
        self._job.done.connect(self._answered)
        self._job.failed.connect(lambda _text: self._answered(False))
        self._job.start()

    def _answered(self, allowed: bool) -> None:
        self._blocked = not allowed
        self.safari_button.setEnabled(True)
        self.refresh()
        QTimer.singleShot(1200, self.refresh)    # the page may need a moment to start


class HowTo(QWidget):
    """What to do so that a device appears: for an iPad and for a TV."""

    get_app = Signal()
    address = Signal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        self.kind = Segmented([(tr("iPad"), IPAD), (tr("Apple TV"), TV)], tr("Kind of device"))
        self.kind.changed.connect(lambda kind: self.pages.setCurrentIndex(int(kind == TV)))
        layout.addWidget(self.kind)
        self.pages = QStackedWidget()
        ipad = QWidget()
        steps = QVBoxLayout(ipad)
        steps.setContentsMargins(0, 0, 0, 0)
        steps.setSpacing(2)
        steps.addWidget(Step(1, tr("Install AirBridge on the iPad."),
                             Button(tr("How?"), on_click=self.get_app.emit)))
        steps.addWidget(Step(2, tr("Open it and choose \"Add a PC\".")))
        steps.addWidget(Step(3, tr("The iPad appears above. Choose Add and type its six digits. "
                                   "With the cable, tap Pair on the iPad instead.")))
        steps.addStretch(1)
        tv = QWidget()
        lines = QVBoxLayout(tv)
        lines.setContentsMargins(0, 0, 0, 0)
        lines.setSpacing(2)
        lines.addWidget(Step(1, tr("Turn the TV on. It has to be on the same network as this PC.")))
        lines.addWidget(Step(2, tr("The TV appears above. Choose Add and type the code it shows.")))
        lines.addSpacing(8)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.field = QLineEdit()
        self.field.setPlaceholderText(tr("Not found? Type its address, like 192.168.1.50"))
        self.field.setAccessibleName(tr("Address of the TV"))
        self.field.setMinimumHeight(32)
        self.field.returnPressed.connect(self._send)
        self.field.textChanged.connect(lambda _text: self.wrong.hide())
        row.addWidget(self.field, 1)
        row.addWidget(Button(tr("Add"), on_click=self._send))
        lines.addLayout(row)
        self.wrong = Label(tr("That is not an address. The TV shows it under Settings, Network."), "danger",
                           theme.SMALL, wrap=True)
        self.wrong.hide()
        lines.addWidget(self.wrong)
        lines.addStretch(1)
        self.pages.addWidget(ipad)
        self.pages.addWidget(tv)
        layout.addWidget(self.pages)

    def _send(self) -> None:
        text = self.field.text().strip()
        try:
            address = ipaddress.IPv4Address(text)
            if address.is_multicast or address.is_unspecified or address.is_loopback:
                raise ValueError(text)
        except ValueError:
            self.wrong.show()
            self.field.setFocus()
            return
        self.address.emit(str(address))


def tv_at(address: str) -> Found:
    return Found(f"tv:{address}", TV, address, address, tr("Apple TV"))


class AddDevice(QStackedWidget):
    """Finder and instructions, and behind them the page about getting the app."""

    added = Signal(str)
    page_changed = Signal(bool)                  # True = the page about the app

    def __init__(self, manager, parent=None) -> None:
        super().__init__(parent)
        self.manager = manager
        first = QWidget()
        layout = QVBoxLayout(first)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)
        self.finder = DeviceFinder(manager)
        self.finder.added.connect(self.added)
        self.how = HowTo()
        self.how.get_app.connect(lambda: self.show_app_page(True))
        self.how.address.connect(lambda address: self.finder.add(tv_at(address)))
        layout.addWidget(self.finder, 1)
        layout.addWidget(Divider())
        layout.addWidget(self.how)
        self.addWidget(first)
        self.get_app = GetApp(manager)
        self.addWidget(self.get_app)

    def show_app_page(self, on: bool) -> None:
        self.get_app.refresh()
        self.setCurrentIndex(int(on))
        self.page_changed.emit(on)
        quiet_focus(self.get_app.guide_button if on else self.how.kind)


class AddDeviceDialog(Dialog):
    """`device_id` is what was added after exec() returned Accepted."""

    def __init__(self, manager, parent=None) -> None:
        super().__init__(tr("Add a device"), parent, 520)
        self.setFixedHeight(600)
        self.device_id = ""
        self.content = AddDevice(manager)
        self.content.added.connect(self._added)
        self.content.page_changed.connect(self._page_changed)
        self.body.addWidget(self.content, 1)
        self.back = Button(tr("Back"), on_click=lambda: self.content.show_app_page(False))
        self.back.hide()
        self.buttons(Button(tr("Close"), on_click=self.reject), left=[self.back])

    def _page_changed(self, app_page: bool) -> None:
        self.heading.setText(tr("Get AirBridge for the iPad") if app_page else tr("Add a device"))
        self.back.setVisible(app_page)

    def _added(self, device_id: str) -> None:
        self.device_id = device_id
        self.accept()
        show = getattr(self.parent(), "show_device", None)       # the main window: go to the new device
        if show is not None:
            show(device_id)


# --------------------------------------------------------------------------- first run
class StepBar(QWidget):
    """"1 Check this PC - 2 Add a device - 3 See the picture": done, now and still to come."""

    def __init__(self, titles: Sequence[str], parent=None) -> None:
        super().__init__(parent)
        self._titles = list(titles)
        self.current = 0
        self.setFixedHeight(28)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.set_current(0)

    def set_current(self, index: int) -> None:
        self.current = index
        self.setAccessibleName(tr("Step {number} of {count}: {title}", number=index + 1, count=len(self._titles),
                                  title=self._titles[index]))
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = painter(self)
        x = 0.0
        for index, title in enumerate(self._titles):
            now = index == self.current
            font = theme.font(theme.BODY, QFont.DemiBold if now else QFont.Normal)
            text = f"{index + 1}  {title}"
            width = QFontMetricsF(font).horizontalAdvance(text)
            p.setFont(font)
            p.setPen(QColor(theme.TEXT if now else theme.TEXT_3))
            p.drawText(QRectF(x, 0, width + 2, self.height()), int(Qt.AlignVCenter | Qt.AlignLeft), text)
            x += width + 28


class PictureScene(QWidget):
    """This PC and the device next to it: how it will look, and that it is live."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._view: Optional[DeviceView] = None
        self.setMinimumHeight(196)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

    def set_view(self, view: Optional[DeviceView]) -> None:
        self._view = view
        if view is not None:
            self.setAccessibleName(f"{view.device.name}: {state_text(view)}")
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = painter(self)
        area = QRectF(self.rect())
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(theme.DESK))
        p.drawRoundedRect(area, 10, 10)
        view = self._view
        if view is None:
            return
        live = view.state == LIVE
        height = min(area.height() - 74, 162.0)
        pc = QRectF(0, 0, height * 1.6, height)
        ratio = (view.device.width / view.device.height if view.device.width and view.device.height
                 else 16 / 9 if view.device.kind == TV else 1.44)
        other = QRectF(0, 0, min(height * 0.84 * ratio, height * 1.6), height * 0.84)
        space = 10.0
        left = area.center().x() - (pc.width() + space + other.width()) / 2
        top = area.center().y() - 12 - height / 2
        pc.moveTopLeft(QPointF(left, top))
        other.moveTopLeft(QPointF(pc.right() + space, top + (height - other.height()) / 2))

        def screen(rect: QRectF, fill: str, edge: str, name: str) -> None:
            p.setBrush(QColor(fill) if fill else Qt.NoBrush)
            p.setPen(QPen(QColor(edge), 1))
            p.drawRoundedRect(rect, 7, 7)
            p.setPen(QColor(theme.TEXT if fill else theme.TEXT_2))
            p.setFont(theme.font(theme.BODY))
            p.drawText(rect.adjusted(8, 0, -8, 0), int(Qt.AlignCenter), elided(name, p.font(), rect.width() - 16))

        screen(pc, theme.SCREEN_PC, theme.STROKE_STRONG, tr("This PC"))
        screen(other, theme.SCREEN if live else "", theme.RING if live else theme.STROKE_STRONG,
               view.device.name)


def state_text(view: DeviceView) -> str:
    return {LIVE: tr("Live"), PAUSED: tr("Paused"), CONNECTING: tr("Connecting…"), ERROR: tr("Stopped"),
            OFFLINE: tr("Not here")}.get(view.state, tr("Ready to connect"))


class FirstRun(Dialog):
    """Three steps from a fresh install to a picture.  Can be left at any time."""

    def __init__(self, manager, parent=None) -> None:
        super().__init__(tr("Welcome to AirBridge"), parent, 640)
        self.manager = manager
        self.device_id = ""
        self.setFixedHeight(690)
        self.steps = StepBar([tr("Check this PC"), tr("Add a device"), tr("See the picture")])
        self.body.addSpacing(2)
        self.body.addWidget(self.steps)
        self.body.addWidget(Divider())
        self.pages = QStackedWidget()
        self.body.addWidget(self.pages, 1)

        check = QWidget()
        layout = QVBoxLayout(check)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.check_text = Label("", "secondary", wrap=True)
        self.checklist = CheckList(manager, skip=("versions", "firewall"))
        self.checklist.started.connect(lambda: self.check_text.setText(tr("A quick look at what this PC can do.")))
        self.checklist.finished.connect(self._checked)
        layout.addWidget(self.check_text)
        layout.addWidget(self.checklist)
        layout.addStretch(1)
        self.pages.addWidget(check)

        self.adder = AddDevice(manager)
        self.adder.added.connect(self._added)
        self.adder.page_changed.connect(lambda _on: self._update_buttons())
        self.pages.addWidget(self.adder)

        picture = QWidget()
        layout = QVBoxLayout(picture)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        self.scene = PictureScene()
        layout.addWidget(self.scene, 1)
        self.show_choice = Segmented([(tr("Extra screen"), EXTEND), (tr("Same as PC"), MIRROR)], tr("Show"))
        self.show_choice.changed.connect(lambda value: self.manager.update(self.device_id, show=value))
        layout.addWidget(self.show_choice)
        self.state = Heading("")
        self.detail = Label("", "secondary", wrap=True)
        self.detail.setMinimumHeight(44)
        self.detail.setAlignment(Qt.AlignTop)
        layout.addWidget(self.state)
        layout.addWidget(self.detail)
        self.pages.addWidget(picture)

        self.skip_button = Button(tr("Skip"), on_click=self.reject)
        self.back_button = Button(tr("Back"), on_click=self._back)
        self.next_button = Button(tr("Continue"), "primary", on_click=self._next)
        self.next_button.setMinimumWidth(120)
        self.buttons(self.back_button, self.next_button, left=[self.skip_button])
        self._timer = QTimer(self)
        self._timer.setInterval(300)
        self._timer.timeout.connect(self._refresh_picture)
        self.go(0)
        QTimer.singleShot(0, self.checklist.run)

    def go(self, index: int) -> None:
        self.pages.setCurrentIndex(index)
        self.steps.set_current(index)
        if index == 2:
            self._timer.start()
            self._refresh_picture()
        else:
            self._timer.stop()
        self._update_buttons()
        quiet_focus(self.next_button)

    def _checked(self, problems: int) -> None:
        self.check_text.setText(tr("Not everything could be checked. You can continue anyway.")
                                if self.checklist.unknown and not problems else
                                tr("This PC is ready.") if not problems else
                                tr("Something needs your attention. You can also continue and do it later."))

    def _device(self) -> Optional[DeviceView]:
        views = self.manager.views()
        return (next((view for view in views if view.id == self.device_id), None)
                or next((view for view in views if view.active), None)
                or next((view for view in views if view.state != OFFLINE), None)
                or (views[0] if views else None))

    def _added(self, device_id: str) -> None:
        self.device_id = device_id
        self.go(2)

    def _update_buttons(self) -> None:
        index = self.pages.currentIndex()
        self.back_button.setVisible(index > 0)
        view = self._device()
        if index == 0:
            self.next_button.setText(tr("Continue"))
            self.next_button.setEnabled(True)
        elif index == 1:
            self.next_button.setText(tr("Continue"))
            self.next_button.setEnabled(view is not None)
        else:
            live = view is not None and view.state in (LIVE, PAUSED)
            self.next_button.setText(tr("Done") if live else tr("Connect"))
            self.next_button.setEnabled(view is not None and view.state != CONNECTING
                                        and (live or view.state != OFFLINE))
        self.skip_button.setVisible(not (index == 2 and view is not None and view.active))

    def _back(self) -> None:
        if self.pages.currentIndex() == 1 and self.adder.currentIndex() == 1:
            self.adder.show_app_page(False)
        else:
            self.go(self.pages.currentIndex() - 1)

    def _next(self) -> None:
        if self.pages.currentIndex() < 2:
            self.go(self.pages.currentIndex() + 1)
            return
        view = self._device()
        if view is None:
            return
        if view.state in (LIVE, PAUSED):
            self.accept()
        else:
            self.device_id = view.id
            self.manager.connect(view.id)
            self._refresh_picture()

    def _refresh_picture(self) -> None:
        view = self._device()
        if view is None:
            return
        self.device_id = view.id
        self.scene.set_view(view)
        self.show_choice.set_value(view.device.show)
        self.show_choice.setEnabled(view.state != CONNECTING)
        name = view.device.name
        if view.state == LIVE:
            self.state.setText(tr("You're live on {name}", name=name))
            self.detail.setText(tr("Drag a window over the edge of your screen to move it there. "
                                   "Next time, opening the app is enough.") if view.device.show == EXTEND
                                else tr("It shows what your PC shows. You can change this at any time."))
        elif view.state == CONNECTING:
            self.state.setText(tr("Connecting to {name}…", name=name))
            self.detail.setText(tr("The screen may flicker once while Windows adds the extra screen.")
                                if view.device.show == EXTEND else "")
        elif view.state == ERROR:
            self.state.setText(tr("{name} did not start", name=name))
            self.detail.setText(view.detail or tr("Try again. If it stays like this, look at \"Check my setup\"."))
        elif view.state == OFFLINE:
            self.state.setText(tr("{name} is not here", name=name))
            self.detail.setText(view.detail or tr("Open AirBridge on it."))
        else:
            self.state.setText(tr("{name} is ready", name=name))
            self.detail.setText(tr("Choose what it shows, then connect."))
        self._update_buttons()

    def done(self, result: int) -> None:
        self._timer.stop()
        self.checklist.stop()
        self.manager.update_app(first_run_done=True)
        super().done(result)


# --------------------------------------------------------------------------- updates
class NotesView(QTextBrowser):
    """Markdown from GitHub: shown, but links only open https pages and nothing is loaded."""

    def __init__(self, text: str, parent=None) -> None:
        super().__init__(parent)
        self.setOpenLinks(False)
        self.anchorClicked.connect(lambda url: open_url(url.toString()))
        self.setFont(theme.font(theme.BODY))
        self.document().setMarkdown(text, QTextDocument.MarkdownDialectGitHub | QTextDocument.MarkdownNoHTML)
        self.moveCursor(QTextCursor.Start)

    def loadResource(self, kind, url):  # noqa: N802
        return None                              # no pictures from the network


class UpdateDialog(Dialog):
    worker_class = DownloadWorker

    def __init__(self, update, parent=None) -> None:
        super().__init__(tr("AirBridge {version} is ready", version=update.version), parent, 540)
        self.update_info = update
        self._worker: Optional[DownloadWorker] = None
        self._can_install = bool(getattr(update, "can_install", True))
        self.body.addWidget(Label(tr("You have {version}. Your devices and settings stay as they are.",
                                     version=__version__), "secondary", wrap=True))
        self.notes = NotesView(update.notes or tr("No description."))
        self.notes.setMinimumHeight(250)
        self.notes.setAccessibleName(tr("What is new"))
        self.body.addWidget(self.notes, 1)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.hide()
        self.body.addWidget(self.progress)
        self.status = Label("", "secondary", wrap=True)
        self.body.addWidget(self.status)
        self.status.setText(tr("AirBridge closes for the update and starts again. Pictures on your devices stop "
                               "for a moment.") if self._can_install else
                            tr("This copy was not set up by the installer, so you download the new one yourself."))
        self.later = Button(tr("Later"), on_click=self.reject)
        self.now = Button(tr("Update now") if self._can_install else tr("Open the download page"), "primary",
                          on_click=self._start)
        self.buttons(self.later, self.now)
        quiet_focus(self.now)

    def _start(self) -> None:
        if not self._can_install:
            open_url(getattr(self.update_info, "page", "") or self.update_info.url)
            self.accept()
            return
        self.now.setEnabled(False)
        self.later.setText(tr("Cancel"))
        quiet_focus(self.later)
        self.progress.setRange(0, 0)
        self.progress.show()
        self.status.set_role("secondary")
        self.status.setText(tr("Downloading…"))
        worker = self.worker_class(self.update_info, self)
        worker.progress.connect(self._progress)
        worker.done.connect(self._downloaded)
        worker.failed.connect(self._failed)
        self._worker = worker
        worker.start()

    def _progress(self, done: int, total: int) -> None:
        megabytes = done / 1e6
        if total > 0:
            self.progress.setRange(0, 1000)
            self.progress.setValue(int(done * 1000 / total))
            self.status.setText(tr("Downloading… {done:.0f} of {total:.0f} MB", done=megabytes, total=total / 1e6))
        else:
            self.status.setText(tr("Downloading… {done:.0f} MB", done=megabytes))

    def _downloaded(self, path) -> None:
        from airbridge import updater

        self.status.setText(tr("Starting the installer…"))
        if updater.install(path):
            self.accept()
            hooks.quit()
        else:
            self._failed(tr("The installer could not be started."))

    def _failed(self, text: str) -> None:
        self.progress.hide()
        self.status.set_role("danger")
        self.status.setText(text)
        self.now.setText(tr("Try again"))
        self.now.setEnabled(True)
        self.later.setText(tr("Later"))

    def done(self, result: int) -> None:
        worker, self._worker = self._worker, None
        if worker is not None and worker.isRunning():
            worker.requestInterruption()
            if not worker.wait(2000):
                worker.setParent(None)
                _leftovers.append(worker)
                worker.finished.connect(lambda: _leftovers.remove(worker))
        super().done(result)


# --------------------------------------------------------------------------- report and licences
class ReportDialog(Dialog):
    """Shows the report before anybody else sees it.  Nothing is sent from here.

    ``runs``: not about a problem, but how well it works on this PC.
    """

    def __init__(self, manager, parent=None, runs: bool = False) -> None:
        super().__init__(tr("Report how it runs") if runs else tr("Report a problem"), parent, 600)
        self._url = WORKS_URL if runs else NEW_ISSUE_URL
        self.body.addWidget(Label(
            tr("This tells others whether their PC will do. It has no names, addresses or device names in it. "
               "It says most after a device has been connected for a while. Nothing is sent until you post it on "
               "GitHub yourself.") if runs else
            tr("This is what would help to find the problem. Names, addresses and keys are "
               "taken out. Nothing is sent until you post it on GitHub yourself."), "secondary", wrap=True))
        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        fixed = theme.font(9)
        fixed.setFamilies(["Cascadia Mono", "Consolas"])
        self.text.setFont(fixed)
        self.text.setMinimumHeight(300)
        self.text.setAccessibleName(tr("Report"))
        self.body.addWidget(self.text, 1)
        row = QHBoxLayout()
        row.setSpacing(10)
        self.spinner = Spinner(18)
        self.status = Label(tr("Putting the report together…"), "secondary", wrap=True)
        row.addWidget(self.spinner)
        row.addWidget(self.status, 1)
        self.body.addLayout(row)
        self.copy_button = Button(tr("Copy"), icon=theme.G_COPY, on_click=self._copy)
        self.open_button = Button(tr("Copy and open GitHub"), "primary", on_click=self._open)
        self.buttons(Button(tr("Close"), on_click=self.reject), self.copy_button, self.open_button)
        for button in (self.copy_button, self.open_button):
            button.setEnabled(False)
        quiet_focus(self.open_button)

        def work() -> str:
            from airbridge import checks, report

            if runs:
                return report.how_it_runs(manager.app, manager.views())
            return report.build(manager.app, manager.views(), list(checks.run(manager)))

        self._job = Job(work, self)
        self._job.done.connect(self._built)
        self._job.failed.connect(lambda text: self._ready(tr("The report could not be made: {reason}", reason=text)))
        self._job.start()

    def _built(self, text: str) -> None:
        self.text.setPlainText(text)
        self._ready(tr("Please read it once before you share it."))
        self.copy_button.setEnabled(True)
        self.open_button.setEnabled(True)
        quiet_focus(self.open_button)

    def _ready(self, text: str) -> None:
        self.spinner.hide()
        self.status.setText(text)

    def _copy(self) -> None:
        QGuiApplication.clipboard().setText(self.text.toPlainText())
        self.status.setText(tr("Copied."))

    def _open(self) -> None:
        self._copy()
        self.status.setText(tr("Copied. Paste it into the last field of the form on GitHub."))
        open_url(self._url)                  # the report itself never goes into an address

    def done(self, result: int) -> None:
        if self._job.isRunning():
            self._job.blockSignals(True)
            self._job.setParent(None)
            _leftovers.append(self._job)
        super().done(result)


class LicencesDialog(Dialog):
    def __init__(self, parent=None) -> None:
        super().__init__(tr("Licenses"), parent, 620)
        self.body.addWidget(Label(tr("AirBridge is open source and stands on the work of others."), "secondary",
                                  wrap=True))
        text = licences_text()
        view = NotesView(text)
        view.setMinimumHeight(380)
        view.setAccessibleName(tr("Licenses"))
        self.body.addWidget(view, 1)
        close = Button(tr("Close"), "primary", on_click=self.accept)
        self.buttons(close)
        quiet_focus(close)


def licences_text() -> str:
    from airbridge.paths import PROJECT_ROOT

    parts = []
    for name in ("THIRD_PARTY_NOTICES.md", "LICENSE"):
        try:
            text = (PROJECT_ROOT / name).read_text(encoding="utf-8")
        except OSError:
            continue
        parts.append(text if name.endswith(".md") else "## AirBridge\n\n" + text)
    return "\n\n".join(parts) or tr("The license texts are on GitHub: {url}", url=REPO_URL)
