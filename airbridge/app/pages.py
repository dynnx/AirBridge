"""The pages "Check my setup" and "Settings"."""
from __future__ import annotations

import logging
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from PySide6.QtCore import QLocale, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QFont
from PySide6.QtWidgets import (QApplication, QComboBox, QHBoxLayout, QLineEdit, QVBoxLayout, QWidget)

from airbridge import __version__
from airbridge.app import autostart, theme
from airbridge.app.actions import HOTKEYS, hooks, hotkey_title
from airbridge.app.widgets import (Button, Card, Divider, FlowBox, Group, Heading, Icon, Label, Notice, QrCode,
                                   ScrollPage, Segmented, Spinner, SwitchRow, plain_tip)
from airbridge.app.workers import CheckWorker, DriverInstallWorker, Job
from airbridge.model import Check
from airbridge.text import languages, tr

log = logging.getLogger("airbridge")

REPO_URL = "https://github.com/dynnx/AirBridge"
PAGE_WIDTH = 660
CHECK_STAGGER_MS = 130                   # lines that are known at once still appear one by one


class LinkButton(Button):
    """Looks like a link: for what most people don't need."""

    def __init__(self, text: str, on_click: Callable[[], None], parent=None) -> None:
        super().__init__(text, "flat", parent=parent, on_click=on_click)

    def _colours(self) -> Tuple[str, str]:
        fill, text = super()._colours()
        return "", theme.RING if self.isEnabled() else text

    def sizeHint(self) -> QSize:  # noqa: N802
        return super().sizeHint() - QSize(16, 0)


def open_url(url: str) -> None:
    if url.startswith(("https://", "ms-settings:", "ms-windows-store:")):
        QDesktopServices.openUrl(QUrl(url))


# --------------------------------------------------------------------------- check my setup
def check_titles() -> Dict[str, str]:
    """The lines to expect, in the order of checks.run."""
    return {"graphics": tr("Graphics card"), "driver": tr("Display driver"), "network": tr("Network"),
            "firewall": tr("Firewall"), "cable": tr("Cable"), "versions": tr("Versions")}


class CheckLine(QWidget):
    """One check: a mark, what it is about, what was found and perhaps a button that repairs it."""

    fix = Signal(str)

    def __init__(self, title: str, parent=None) -> None:
        super().__init__(parent)
        self.check: Optional[Check] = None
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 10, 0, 10)
        row.setSpacing(12)
        marks = QVBoxLayout()
        marks.setContentsMargins(0, 1, 0, 0)
        self._mark = Icon(theme.G_CHECK, 12)
        self._spinner = Spinner(16)
        marks.addWidget(self._mark)
        marks.addWidget(self._spinner)
        marks.addStretch(1)
        self._title = Label(title, wrap=True)
        self._title.setFixedWidth(130)
        self._text = Label("", "secondary", wrap=True)
        self._button = Button("", on_click=self._pressed)
        row.addLayout(marks)
        row.addWidget(self._title, 0, Qt.AlignTop)
        row.addWidget(self._text, 1, Qt.AlignTop)
        row.addWidget(self._button, 0, Qt.AlignTop)
        self.set_waiting()

    def _pressed(self) -> None:
        if self.check is not None:
            self.fix.emit(self.check.fix)

    def _show(self, mark: str, role: str, text: str, text_role: str = "secondary") -> None:
        self._spinner.hide()
        self._mark.set_glyph(mark, role)
        self._mark.show()
        self._text.setText(text)
        self._text.set_role(text_role)
        self.setAccessibleName(f"{self._title.text()}: {text}")

    def set_waiting(self) -> None:
        self.check = None
        self._show("\ue915", "tertiary", tr("Waiting"), "tertiary")             # a small dot
        self._button.hide()

    def set_running(self, text: str = "") -> None:
        self._mark.hide()
        self._spinner.show()
        self._text.setText(text or tr("Checking…"))
        self._text.set_role("secondary")
        self._button.hide()

    def set_check(self, check: Check) -> None:
        self.check = check
        if check.title:
            self._title.setText(check.title)
        if check.ok is None:
            self._show("\ue915", "tertiary", check.text)
        elif check.ok:
            self._show(theme.G_CHECK, "secondary", check.text)
        else:
            self._show(theme.G_WARNING, "danger", check.text, "")
        self._button.setText(check.fix_label)
        self._button.setVisible(bool(check.fix_label))

    def set_problem(self, text: str) -> None:
        """The repair did not work; the button stays."""
        self._show(theme.G_WARNING, "danger", text, "")
        self._button.setVisible(self.check is not None and bool(self.check.fix_label))


class CheckList(QWidget):
    """The lines of the setup check; fills in one after another and carries out the repairs."""

    finished = Signal(int)               # number of problems
    started = Signal()
    worker_class = CheckWorker

    def __init__(self, manager, parent=None, skip: Sequence[str] = ()) -> None:
        super().__init__(parent)
        self.manager = manager
        self._skip = set(skip)
        self._worker: Optional[CheckWorker] = None
        self._jobs: List[object] = []
        self._pending: List[Check] = []
        self._all_known = True
        self._failure = ""
        self.running = False
        self.unknown = 0                         # lines the last run said nothing about
        self.lines: Dict[str, CheckLine] = {}
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(0)
        for name, title in check_titles().items():
            if name not in self._skip:
                self._add_line(name, title)
        self._reveal = QTimer(self)
        self._reveal.setInterval(CHECK_STAGGER_MS)
        self._reveal.timeout.connect(self._show_next)
        QApplication.instance().aboutToQuit.connect(self.stop)

    def _add_line(self, name: str, title: str) -> CheckLine:
        if self.lines:
            self._layout.addWidget(Divider())
        line = CheckLine(title)
        line.fix.connect(lambda what, name=name: self._fix(name, what))
        self._layout.addWidget(line)
        self.lines[name] = line
        return line

    # ------------------------------------------------------------------ running it
    def run(self) -> None:
        if self.running:
            return
        self.running, self._all_known, self._failure = True, False, ""
        self._pending.clear()
        for line in self.lines.values():
            line.set_waiting()
        self._mark_next()
        self.started.emit()
        worker = self.worker_class(self.manager, self)
        worker.line.connect(self._pending.append)
        worker.failed.connect(self._failed)
        worker.finished.connect(self._known)
        self._worker = worker
        self._reveal.start()
        worker.start()

    def stop(self) -> None:
        self._reveal.stop()
        if self._worker is not None:
            self._worker.requestInterruption()
            self._worker.wait(3000)

    def _failed(self, text: str) -> None:
        self._failure = text

    def _known(self) -> None:
        self._all_known = True

    def _mark_next(self) -> None:
        line = next((line for line in self.lines.values() if line.check is None), None)
        if line is not None:
            line.set_running()

    def _show_next(self) -> None:
        if self._pending:
            check = self._pending.pop(0)
            if check.id not in self._skip:
                (self.lines.get(check.id) or self._add_line(check.id, check.title)).set_check(check)
                self._mark_next()
        elif self._all_known:
            self._reveal.stop()
            self.running = False
            self.unknown = 0
            for line in self.lines.values():
                if line.check is None:
                    self.unknown += 1
                    line.set_check(Check("", "", None, tr("Could not be checked.")))
            if self._failure:
                log.warning("setup check: %s", self._failure)
            self.finished.emit(self.problems())

    def problems(self) -> int:
        return sum(line.check is not None and line.check.ok is False for line in self.lines.values())

    # ------------------------------------------------------------------ repairs
    def _fix(self, name: str, what: str) -> None:
        line = self.lines[name]
        if what.startswith("url:"):
            open_url(what[4:])
        elif what == "add":
            from airbridge.app.dialogs import AddDeviceDialog

            if AddDeviceDialog(self.manager, self.window()).exec():
                self.run()
        elif what == "driver":
            job = DriverInstallWorker(self)
            job.progress.connect(line.set_running)
            job.finished_install.connect(lambda ok, text: self.run() if ok else line.set_problem(text))
            self._start(job, line, tr("Getting the display driver…"))
        elif what == "firewall":
            from airbridge import firewall

            job = Job(firewall.allow_through_firewall, self)
            job.done.connect(lambda ok: self.run() if ok else line.set_problem(
                tr("Windows did not get your permission, so nothing was changed.")))
            job.failed.connect(line.set_problem)
            self._start(job, line, tr("Windows asks for your permission…"))
        elif what == "update":
            check_for_update(self, lambda text: line.set_running(text) if text else line.set_check(line.check))
        else:                                    # "check" and anything newer: look again
            self.run()

    def _start(self, job, line: CheckLine, text: str) -> None:
        line.set_running(text)
        self._jobs.append(job)
        job.finished.connect(lambda: self._jobs.remove(job))
        job.start()


class CheckPage(QWidget):
    def __init__(self, manager, parent=None) -> None:
        super().__init__(parent)
        self.manager = manager
        self._ran = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        page = ScrollPage(margin=24, spacing=12, width=PAGE_WIDTH)
        layout.addWidget(page)
        self.heading = Heading(tr("Check my setup"), theme.LARGE)
        self.summary = Label("", "secondary", wrap=True)
        self.checklist = CheckList(manager)
        self.checklist.started.connect(self._started)
        self.checklist.finished.connect(self._finished)
        self.again = Button(tr("Check again"), "primary", on_click=self.checklist.run)
        self.report = Button(tr("Report a problem"), on_click=self._report)
        self.runs = Button(tr("Report how it runs"), on_click=lambda: self._report(runs=True))
        page.body.addWidget(self.heading)
        page.body.addWidget(self.summary)
        page.body.addSpacing(4)
        self.group = Group()
        self.group.add(self.checklist)
        page.body.addWidget(self.group)
        page.body.addSpacing(10)
        buttons = FlowBox(spacing=10)
        for button in (self.again, self.report, self.runs):
            buttons.add(button)
        page.body.addWidget(buttons)
        page.body.addStretch(1)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if not self._ran:
            self._ran = True
            self.checklist.run()

    def _started(self) -> None:
        self.again.setEnabled(False)
        self.heading.setText(tr("Checking your setup…"))
        self.summary.setText(tr("This takes a few seconds. Nothing on your PC is changed."))

    def _finished(self, problems: int) -> None:
        self.again.setEnabled(True)
        if problems == 0 and self.checklist.unknown:
            self.heading.setText(tr("Not everything could be checked"))
            self.summary.setText(tr("Check again. If it stays like this, please report the problem."))
        elif problems == 0:
            self.heading.setText(tr("Everything is ready"))
            self.summary.setText(tr("AirBridge found nothing that needs your attention."))
        elif problems == 1:
            self.heading.setText(tr("One thing needs your attention"))
            self.summary.setText(tr("Everything else is fine."))
        else:
            self.heading.setText(tr("{count} things need your attention", count=problems))
            self.summary.setText(tr("Start with the first one. The others may depend on it."))

    def _report(self, runs: bool = False) -> None:
        from airbridge.app.dialogs import ReportDialog

        ReportDialog(self.manager, self.window(), runs).exec()


def check_for_update(parent: QWidget, say: Callable[[str], None]) -> Job:
    """Ask GitHub now.  ``say`` gets what to show meanwhile and afterwards; "" = as before."""
    from airbridge import updater

    def found(update) -> None:
        if update is None:
            say(tr("You have the newest version."))
            return
        from airbridge.app.dialogs import UpdateDialog

        say(tr("AirBridge {version} is ready.", version=update.version))
        hooks.update_found(update)
        UpdateDialog(update, parent.window()).exec()

    job = Job(updater.check, parent)
    job.done.connect(found)
    job.failed.connect(lambda _text: say(tr("GitHub could not be reached. Try again later.")))
    say(tr("Looking for updates…"))
    job.start()
    return job


# --------------------------------------------------------------------------- settings
class SettingRow(QWidget):
    """A title on the left, a control on the right; `text` is for what went wrong."""

    def __init__(self, title: str, text: str, control: QWidget, parent=None) -> None:
        super().__init__(parent)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 5, 0, 5)
        row.setSpacing(16)
        texts = QVBoxLayout()
        texts.setSpacing(1)
        self.title = Label(title)
        self.text = Label(text, "secondary", theme.SMALL, wrap=True)
        self.text.setVisible(bool(text))
        texts.addWidget(self.title)
        texts.addWidget(self.text)
        row.addLayout(texts, 1)
        row.addWidget(control, 0, Qt.AlignVCenter)
        if not control.accessibleName():
            control.setAccessibleName(title)

    def set_text(self, text: str) -> None:
        self.text.setText(text)
        self.text.setVisible(bool(text))


def key_name(key: int, virtual_key: int) -> str:
    """The key itself, whatever Shift or AltGr would turn it into; "" for one that can't be used."""
    if 0x30 <= virtual_key <= 0x39 or 0x41 <= virtual_key <= 0x5A:
        return chr(virtual_key)
    if Qt.Key_A <= key <= Qt.Key_Z or Qt.Key_0 <= key <= Qt.Key_9:
        return chr(key)
    if Qt.Key_F1 <= key <= Qt.Key_F24:
        return f"F{key - Qt.Key_F1 + 1}"
    return {Qt.Key_Left: "Left", Qt.Key_Right: "Right", Qt.Key_Up: "Up", Qt.Key_Down: "Down",
            Qt.Key_Home: "Home", Qt.Key_End: "End", Qt.Key_PageUp: "PgUp", Qt.Key_PageDown: "PgDown",
            Qt.Key_Space: "Space", Qt.Key_Insert: "Ins", Qt.Key_Delete: "Del",
            Qt.Key_Pause: "Pause"}.get(key, "")


class ShortcutButton(Button):
    """Shows a shortcut; press it, then press the new keys."""

    chosen = Signal(str)                 # "" = none
    refused = Signal(str)                # why the keys can't be used
    recording = Signal(bool)
    _recording = False                   # here because Qt already sends events while it is being made

    def __init__(self, keys: str, parent=None) -> None:
        super().__init__("", parent=parent)
        self._keys = keys
        self.clicked.connect(lambda _checked=False: self._record(True))
        self.setFixedWidth(210)
        self._show()

    def set_keys(self, keys: str) -> None:
        self._keys = keys
        self._show()

    def _show(self) -> None:
        self.setText(tr("Press the keys…") if self._recording else self._keys or tr("None"))

    def _record(self, on: bool) -> None:
        if on != self._recording:
            self._recording = on
            self._show()
            self.recording.emit(on)

    def event(self, event) -> bool:
        if self._recording and event.type() in (event.Type.ShortcutOverride, event.Type.KeyPress):
            event.accept()
            if event.type() == event.Type.KeyPress:
                self._pressed(event)
            return True                          # Tab and Esc are ours too while recording
        return super().event(event)

    def _pressed(self, event) -> None:
        key, held = event.key(), event.modifiers()
        if key == Qt.Key_Escape and not held & ~Qt.KeypadModifier:
            self._record(False)
            return
        if key in (Qt.Key_Backspace, Qt.Key_Delete) and not held & ~Qt.KeypadModifier:
            self._record(False)
            self.chosen.emit("")
            return
        name = key_name(key, event.nativeVirtualKey())
        if not name:
            return                               # so far only Ctrl, Alt, ...: wait for the rest
        parts = [text for flag, text in ((Qt.ControlModifier, "Ctrl"), (Qt.AltModifier, "Alt"),
                                         (Qt.ShiftModifier, "Shift"), (Qt.MetaModifier, "Win")) if held & flag]
        self._record(False)
        from airbridge import hotkeys

        try:
            self.chosen.emit(hotkeys.normalize("+".join(parts + [name])))
        except ValueError as exc:
            self.refused.emit(str(exc))

    def focusOutEvent(self, event) -> None:  # noqa: N802
        self._record(False)
        super().focusOutEvent(event)


def language_choices() -> List[tuple]:
    """[(name in its own language, code)]"""
    choices = []
    for code in languages():
        name = "English" if code == "en" else QLocale(code).nativeLanguageName() or code
        choices.append((name[:1].upper() + name[1:], code))
    return choices


class SettingsPage(QWidget):
    def __init__(self, manager, parent=None) -> None:
        super().__init__(parent)
        self.manager = manager
        self._job: Optional[Job] = None
        self._encoders_known = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.page = ScrollPage(margin=24, spacing=0, width=PAGE_WIDTH)
        layout.addWidget(self.page)
        app = manager.app
        self._build_general(app)
        self._build_look(app)
        self._build_pc(app)
        self._build_browser(app)
        self._build_shortcuts(app)
        self._build_about()
        self.page.body.addStretch(1)
        self._timer = QTimer(self)               # e.g. the Safari page is ready, or the tray changed something
        self._timer.setInterval(1500)
        self._timer.timeout.connect(self.refresh)
        self.refresh()

    # ------------------------------------------------------------------ building
    def _section(self, title: str) -> None:
        if self.page.body.count():
            self.page.body.addSpacing(22)
        heading = Heading(title, theme.BODY)
        heading.setContentsMargins(14, 0, 0, 7)
        self.page.body.addWidget(heading)
        self.group = Group()
        self.page.body.addWidget(self.group)

    def _switch(self, title: str, text: str, slot: Callable[[bool], None], show: bool = False) -> SwitchRow:
        """``text`` explains the setting: in the tooltip, or below the title when one has to know it."""
        row = SwitchRow(title, text if show else "")
        if not show:
            row.setToolTip(plain_tip(text))
            row.setAccessibleDescription(text)
        row.clicked.connect(slot)
        self.group.add(row)
        return row

    def _row(self, title: str, text: str, control: QWidget) -> SettingRow:
        row = SettingRow(title, "", control)
        row.setToolTip(plain_tip(text))
        control.setAccessibleDescription(text)
        self.group.add(row)
        return row

    def _save(self, **changes) -> None:
        self.manager.update_app(**changes)

    def _build_general(self, app) -> None:
        self._section(tr("General"))
        self.auto = self._switch(tr("Connect known devices by themselves"), tr("As soon as their app is open"),
                                 lambda on: self._save(auto_connect=on))
        self.boot = self._switch(tr("Start with Windows"), tr("Quietly, next to the clock"), self._set_autostart)
        self.updates = self._switch(tr("Look for updates"), tr("Asks before installing"),
                                    lambda on: self._save(check_updates=on))

    def _build_look(self, app) -> None:
        self._section(tr("Appearance"))
        self.theme = Segmented([(tr("Same as Windows"), "system"), (tr("Light"), "light"), (tr("Dark"), "dark")],
                               tr("Theme"))
        self.theme.setFixedWidth(372)
        self.theme.changed.connect(self._set_theme)
        self._row(tr("Theme"), "", self.theme)
        self.language = QComboBox()
        self.language.setMinimumWidth(210)
        self.language.addItem(tr("Same as Windows"), "")
        for name, code in language_choices():
            self.language.addItem(name, code)
        self.language.activated.connect(lambda _index: self._set_language(self.language.currentData()))
        self._row(tr("Language"), "", self.language)
        self.restart = Notice()
        self.group.body.addWidget(self.restart)

    def _build_pc(self, app) -> None:
        self._section(tr("This PC"))
        self.pc_name = QLineEdit()
        self.pc_name.setMaxLength(40)
        self.pc_name.setMinimumWidth(210)
        self.pc_name.setMinimumHeight(32)
        self.pc_name.editingFinished.connect(self._set_name)
        self._row(tr("Name shown on iPads"), tr("So you can tell your PCs apart"), self.pc_name)
        self.encoder = QComboBox()
        self.encoder.setMinimumWidth(210)
        self.encoder.addItem(tr("Automatic"), "")
        self.encoder.activated.connect(lambda _index: self._save(encoder=self.encoder.currentData()))
        self.encoder_row = self._row(tr("Graphics encoder"),
                                     tr("Turns the picture into video. Automatic picks the fastest one."),
                                     self.encoder)

    def _build_browser(self, app) -> None:
        self._section(tr("Without the app"))
        self.browser = self._switch(tr("Allow Safari without the app"),
                                    tr("For a quick look on any iPad. No touch or sound, and not encrypted: "
                                       "use it only on a network you trust."),
                                    self._set_browser, show=True)
        self.browser_blocked = Notice()
        self.group.body.addWidget(self.browser_blocked)
        self.browser_card = Card()
        row = QHBoxLayout()
        row.setSpacing(18)
        self.qr = QrCode("", 132)
        texts = QVBoxLayout()
        texts.setSpacing(4)
        texts.addWidget(Label(tr("Point the iPad's camera here"), weight=QFont.DemiBold, wrap=True))
        self.browser_address = Label("", "secondary", wrap=True)
        self.browser_address.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        self.browser_code = Label("", "secondary", wrap=True)
        texts.addWidget(self.browser_address)
        texts.addWidget(self.browser_code)
        texts.addStretch(1)
        row.addWidget(self.qr)
        row.addLayout(texts, 1)
        self.browser_card.body.addLayout(row)
        self.browser_card.body.setContentsMargins(0, 4, 0, 12)
        self.group.body.addWidget(self.browser_card)

    def _build_shortcuts(self, app) -> None:
        self._section(tr("Shortcuts"))
        note = tr("They work in every program. Press one to change it; Backspace removes it.")
        self.shortcuts: Dict[str, ShortcutButton] = {}
        self._shortcut_rows: Dict[str, SettingRow] = {}
        for action in HOTKEYS:
            button = ShortcutButton("")
            button.chosen.connect(lambda keys, action=action: self._set_shortcut(action, keys))
            button.refused.connect(lambda text, action=action: self._shortcut_note(self._shortcut_rows[action], text))
            button.recording.connect(self._recording)
            self.shortcuts[action] = button
            self._shortcut_rows[action] = self._row(hotkey_title(action), note, button)

    def _build_about(self) -> None:
        self._section(tr("About"))
        card = Card(spacing=6)
        names = QVBoxLayout()
        names.setContentsMargins(0, 6, 0, 0)
        names.setSpacing(2)
        names.addWidget(Label(f"AirBridge {__version__}"))
        self.version_text = Label(tr("Free and open source. No account, no cloud, no tracking."), "secondary",
                                  wrap=True)
        names.addWidget(self.version_text)
        card.body.addLayout(names)
        links = QHBoxLayout()
        links.setSpacing(18)
        links.setContentsMargins(0, 0, 0, 0)
        self.look = LinkButton(tr("Look for updates"), self._look_for_update)
        for button in (self.look, LinkButton(tr("Report a problem"), self._report),
                       LinkButton(tr("Licenses"), self._licences),
                       LinkButton("GitHub", lambda: open_url(REPO_URL))):
            links.addWidget(button)
        links.addStretch(1)
        card.body.addLayout(links)
        self.group.body.addWidget(card)

    # ------------------------------------------------------------------ showing what is set
    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self.boot.set_on(autostart.enabled())
        if not self._encoders_known:
            self._encoders_known = True
            self._find_encoders()
        self.refresh()
        self._timer.start()

    def hideEvent(self, event) -> None:  # noqa: N802
        self._timer.stop()
        super().hideEvent(event)

    def refresh(self) -> None:
        """Show the settings as they are now; the window calls this on changes."""
        app = self.manager.app
        self.auto.set_on(app.auto_connect)
        self.updates.set_on(app.check_updates)
        self.browser.set_on(app.browser_enabled)
        self.theme.set_value(app.theme)
        self._select(self.language, app.language)
        self._select(self.encoder, app.encoder)
        if not self.pc_name.hasFocus() and self.pc_name.text() != app.pc_name:
            self.pc_name.setText(app.pc_name)
        for action, button in self.shortcuts.items():
            button.set_keys(app.hotkeys.get(action, ""))
        info = self.manager.browser_info() if app.browser_enabled else None
        self.browser_card.setVisible(bool(info))
        if info:
            self.qr.set_text(info["url"])
            self.browser_address.setText(tr("or open {address} in Safari", address=info["address"]))
            self.browser_code.setText(tr("and type the code {code}", code=info["code"]))

    @staticmethod
    def _select(combo: QComboBox, value: str) -> None:
        index = combo.findData(value)
        if index >= 0 and index != combo.currentIndex():
            combo.setCurrentIndex(index)

    def _find_encoders(self) -> None:
        def work():
            from airbridge import encoders

            return encoders.available()

        job = Job(work, self)
        job.done.connect(self._show_encoders)
        self._encoder_job = job
        job.start()

    def _show_encoders(self, found) -> None:
        self.encoder.clear()
        first = found[0].name if found else ""
        self.encoder.addItem(tr("Automatic ({name})", name=first) if first else tr("Automatic"), "")
        for item in found:
            self.encoder.addItem(tr("Software (slower)") if item.id == "software" else item.name, item.id)
        chosen = self.manager.app.encoder
        if chosen and self.encoder.findData(chosen) < 0:         # e.g. the other graphics card is gone
            self.encoder.addItem(tr("{name} (not available)", name=chosen.upper()), chosen)
        self._select(self.encoder, chosen)

    # ------------------------------------------------------------------ changing it
    def _set_autostart(self, on: bool) -> None:
        try:
            autostart.set_enabled(on)
        except OSError:
            log.exception("could not change the start-with-Windows setting")
        self.boot.set_on(autostart.enabled())

    def _set_browser(self, on: bool) -> None:
        self._save(browser_enabled=on)
        self.browser_blocked.clear()
        if on:                                   # the iPad calls this PC: Windows may not let it in
            from airbridge import firewall

            job = Job(firewall.ipad_allowed, self)
            job.done.connect(self._browser_allowed)
            self._firewall_job = job
            job.start()

    def _browser_allowed(self, allowed: bool, tried: bool = False) -> None:
        if allowed or not self.manager.app.browser_enabled:
            self.browser_blocked.clear()
            return
        text = (tr("Windows did not get your permission, so Safari can't reach this PC yet.") if tried else
                tr("Windows Firewall keeps Safari out. Allow AirBridge, then choose Yes when Windows asks."))
        self.browser_blocked.set_action_enabled(True)
        self.browser_blocked.show_message("warn", text, tr("Allow"), self._allow_browser)

    def _allow_browser(self) -> None:
        from airbridge import firewall

        self.browser_blocked.set_action_enabled(False)
        job = Job(lambda: firewall.allow_through_firewall(browser=True), self)
        job.done.connect(lambda ok: self._browser_allowed(ok, tried=True))
        job.failed.connect(lambda _text: self._browser_allowed(False, tried=True))
        self._firewall_job = job
        job.start()

    def _set_theme(self, mode: str) -> None:
        self._save(theme=mode)
        theme.apply(mode)

    def _set_language(self, code: str) -> None:
        if code == self.manager.app.language:
            return
        self._save(language=code)
        restart = hooks.restart
        self.restart.show_message("info", tr("The new language appears when AirBridge starts again."),
                                  tr("Restart now") if restart else "", restart)

    def _set_name(self) -> None:
        name = " ".join(self.pc_name.text().split())
        if name and name != self.manager.app.pc_name:
            self._save(pc_name=name)
        self.pc_name.setText(self.manager.app.pc_name)

    def _recording(self, on: bool) -> None:
        """While new keys are pressed the old shortcuts must not act on them."""
        hooks.set_hotkeys({} if on else dict(self.manager.app.hotkeys))

    def _set_shortcut(self, action: str, keys: str) -> None:
        hotkeys = dict(self.manager.app.hotkeys)
        twin = next((other for other, used in hotkeys.items() if keys and used == keys and other != action), None)
        for row in self._shortcut_rows.values():
            self._shortcut_note(row, "")
        if twin:
            self._shortcut_note(self._shortcut_rows[action],
                                tr("{keys} is already used for \"{name}\".", keys=keys, name=hotkey_title(twin)))
            return
        before = dict(hotkeys)
        hotkeys[action] = keys
        if action in hooks.set_hotkeys(dict(hotkeys)):
            hooks.set_hotkeys(before)
            self._shortcut_note(self._shortcut_rows[action],
                                tr("Another program already uses {keys}. Choose different keys.", keys=keys))
            return
        self._save(hotkeys=hotkeys)
        self.shortcuts[action].set_keys(keys)

    @staticmethod
    def _shortcut_note(row: SettingRow, text: str) -> None:
        row.set_text(text)
        row.text.set_role("danger" if text else "secondary")

    # ------------------------------------------------------------------ about
    def _look_for_update(self) -> None:
        def say(text: str) -> None:
            self.version_text.setText(text)

        self.look.setEnabled(False)
        self._job = check_for_update(self, say)
        self._job.finished.connect(lambda: self.look.setEnabled(True))

    def _report(self) -> None:
        from airbridge.app.dialogs import ReportDialog

        ReportDialog(self.manager, self.window()).exec()

    def _licences(self) -> None:
        from airbridge.app.dialogs import LicencesDialog

        LicencesDialog(self.window()).exec()
