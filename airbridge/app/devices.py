"""The device list on the left and the panel with the choices of the selected device."""
from __future__ import annotations

import logging
import time
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from PySide6.QtCore import QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QFontMetricsF, QPainter
from PySide6.QtWidgets import (QComboBox, QFrame, QHBoxLayout, QLineEdit, QListView, QMenu,
                               QSizePolicy, QSlider, QVBoxLayout, QWidget)

from airbridge import model
from airbridge.app import theme
from airbridge.app.files import FilesPanel, dropped
from airbridge.app.widgets import (Button, Card, Disclosure, Divider, ElidedLabel, Group, Heading, IconButton,
                                   Label, ListRow, Notice, QrCode, ScrollPage, Segmented, Spinner, SwitchRow,
                                   ask, painter, plain_tip)
from airbridge.model import BALANCED, CUSTOM, EXTEND, FAST, MIRROR, SHARP, WINDOW, Device, DeviceView
from airbridge.text import tr

log = logging.getLogger("airbridge")

SAFARI = "browser"                                       # the list row and Device.id of the Safari page
CONTROL_WIDTH = 372
SCALES = (100, 125, 150, 175, 200, 225, 250, 300)        # what Windows offers, in percent
PANEL_WIDTH = 760                                        # controls get no wider than this


# --------------------------------------------------------------------------- words
def show_name(show: str) -> str:
    return {MIRROR: tr("Same as PC"), EXTEND: tr("Extra screen"), WINDOW: tr("One window")}.get(show, show)


def route_name(route: str) -> str:
    """A route as the person's language writes it."""
    return {"Cable": tr("Cable"), "Wi-Fi": tr("Wi-Fi")}.get(route, route)


def over(route: str) -> str:
    """How it is connected, to go into a sentence."""
    if route == "Cable":
        return tr("over the cable")
    return tr("over {route}", route=route_name(route)) if route else ""


def list_line(view: DeviceView) -> Tuple[str, str]:
    """(the word under the name in the list, its role)"""
    if view.state == model.LIVE:
        return tr("Connected"), "live"
    if view.state == model.PAUSED:
        return tr("Paused"), ""
    if view.state == model.CONNECTING:
        return tr("Connecting…"), ""
    if view.state == model.ERROR:
        return tr("Needs your attention"), "danger"
    if not view.paired:
        return tr("Pair it again"), "warn"
    if view.state == model.READY:
        return route_name(view.route) or tr("Ready"), ""
    return tr("Not connected"), ""


def headline(view: DeviceView) -> str:
    """The sentence under the name in the panel."""
    if view.state == model.LIVE:
        fps = round(view.stats.fps)
        parts = [tr("Live, {fps} fps", fps=fps) if fps else tr("Live"), over(view.route)]
        text = " ".join(part for part in parts if part)
        return f"{text}. {view.detail}" if view.detail else text
    if view.state == model.PAUSED:
        return tr("Paused. The device shows a neutral picture.")
    if view.state == model.CONNECTING:
        return view.detail or tr("Connecting…")
    if view.state == model.ERROR:
        return tr("Not connected")
    if view.state == model.READY:
        return " ".join(part for part in (tr("Ready to connect"), over(view.route)) if part)
    return view.detail or {
        model.IPAD: tr("Open AirBridge on the iPad."),
        model.TV: tr("Turn on the Apple TV. It must be on the same network."),
    }.get(view.device.kind, tr("Open the address below in Safari."))


def clock(seconds: float) -> str:
    seconds = max(0, int(seconds))
    hours, minutes = seconds // 3600, seconds // 60 % 60
    return f"{hours}:{minutes:02}:{seconds % 60:02}" if hours else f"{minutes}:{seconds % 60:02}"


def picture_values(device: Device) -> Tuple[int, int, int]:
    """(largest height or 0 for its own size, fps, Mbit/s) that the chosen preset stands for."""
    if device.picture == CUSTOM:
        values = device.max_height, device.fps, device.bitrate_mbps
    else:
        values = {FAST: (1080, min(120, max(60, device.refresh)), 20), SHARP: (0, 60, 50)}.get(
            device.picture, (0, 60, 30))
    if device.kind == model.TV:
        return min(values[0] or 1080, 1080), min(values[1], 60), values[2]
    return values


def size_name(height: int) -> str:
    return {0: tr("Own size"), 2160: "4K"}.get(height, f"{height}p")


# --------------------------------------------------------------------------- list
class DeviceList(QFrame):
    chosen = Signal(str)
    add = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("sidebar")
        self.setFixedWidth(216)
        self._rows: Dict[str, ListRow] = {}
        self._order: List[str] = []
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 12)
        layout.setSpacing(8)
        self._scroll = ScrollPage(margin=8, spacing=2)
        self._scroll.set_margins(8, 8, 8, 4)
        self._scroll.setAccessibleName(tr("Devices"))
        layout.addWidget(self._scroll, 1)
        foot = QVBoxLayout()
        foot.setContentsMargins(8, 0, 8, 0)
        foot.setSpacing(6)
        self.nearby = Label("", "secondary", theme.SMALL, wrap=True)
        self.nearby.setContentsMargins(10, 0, 0, 0)
        self.nearby.hide()
        self.add_button = Button(tr("Add a device"), on_click=self.add.emit)
        foot.addWidget(self.nearby)
        foot.addWidget(self.add_button)
        layout.addLayout(foot)

    def set_content(self, views: Sequence[DeviceView], selected: str, nearby: int, safari: bool) -> None:
        items = [(view.id, view.device.name, *list_line(view)) for view in views]
        if safari and not any(view.id == SAFARI for view in views):
            items.append((SAFARI, tr("Safari page"), tr("Ready"), ""))
        order = [item[0] for item in items]
        for gone in set(self._rows) - set(order):
            row = self._rows.pop(gone)
            row.hide()
            row.deleteLater()
        for index, (key, name, line, role) in enumerate(items):
            row = self._rows.get(key)
            if row is None:
                row = self._rows[key] = ListRow()
                row.clicked.connect(lambda _on=False, key=key: self.chosen.emit(key))
            if self._order[index:index + 1] != [key] or self._scroll.body.indexOf(row) != index:
                self._scroll.body.insertWidget(index, row)
            row.set_texts(name, line, role)
            row.setChecked(key == selected)
        if order != self._order:
            before: QWidget = self._scroll
            for key in order:                            # Tab goes through the rows from top to bottom
                QWidget.setTabOrder(before, self._rows[key])
                before = self._rows[key]
            QWidget.setTabOrder(before, self.add_button)
        self._order = order
        self.nearby.setText(tr("1 new device nearby") if nearby == 1 else
                            tr("{count} new devices nearby", count=nearby))
        self.nearby.setVisible(nearby > 0)

    def row(self, key: str) -> Optional[ListRow]:
        return self._rows.get(key)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        """Up and Down walk through the list."""
        step = {Qt.Key_Up: -1, Qt.Key_Down: 1}.get(Qt.Key(event.key()))
        focused = next((key for key, row in self._rows.items() if row.hasFocus()), None)
        if step and focused is not None:
            index = self._order.index(focused) + step
            if 0 <= index < len(self._order):
                row = self._rows[self._order[index]]
                row.setFocus(Qt.TabFocusReason)
                self._scroll.ensureWidgetVisible(row)
                self.chosen.emit(self._order[index])
            return
        super().keyPressEvent(event)


# --------------------------------------------------------------------------- pieces of the panel
class StatsLine(QWidget):
    """Live numbers on one line; what does not fit is left out, least important first."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._parts: List[str] = []
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setFixedHeight(QFontMetrics(theme.font(theme.SMALL)).height() + 4)

    def set_parts(self, parts: List[str]) -> None:
        if parts != self._parts:
            self._parts = parts
            self.setAccessibleName(", ".join(parts))
            self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = painter(self)
        font = theme.font(theme.SMALL)
        metrics = QFontMetricsF(font)
        p.setFont(font)
        x = 0.0
        for index, part in enumerate(self._parts):
            width = metrics.horizontalAdvance(part)
            if x + width + (17 if index else 0) > self.width():
                break
            if index:
                p.setPen(QColor(theme.STROKE_STRONG))
                middle = round(self.height() / 2)
                p.drawLine(round(x + 8), middle - 5, round(x + 8), middle + 5)
                x += 17
            p.setPen(QColor(theme.TEXT_2))
            p.drawText(QRectF(x, 0, width + 2, self.height()), int(Qt.AlignVCenter | Qt.AlignLeft), part)
            x += width


class Picker(QComboBox):
    """A drop-down that asks for its entries when it is opened and reports only the person's choice."""

    picked = Signal(object)

    def __init__(self, name: str, parent=None) -> None:
        super().__init__(parent)
        self.setAccessibleName(name)
        self.setFont(theme.font())
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setMinimumContentsLength(8)
        self.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.setMaxVisibleItems(12)
        self.setView(QListView())                        # the built-in list ignores our row height
        self.refill: Optional[Callable[[], None]] = None
        self.open = False
        self.activated.connect(lambda _index: self.picked.emit(self.currentData()))

    def set_entries(self, entries: Sequence[Tuple[str, object]], value) -> None:
        if self.open:
            return
        if [(self.itemText(i), self.itemData(i)) for i in range(self.count())] != list(entries):
            self.clear()
            for text, data in entries:
                self.addItem(text, data)
        index = next((i for i, (_, data) in enumerate(entries) if data == value), -1)
        if index != self.currentIndex():
            self.setCurrentIndex(index)

    def showPopup(self) -> None:  # noqa: N802
        if self.refill is not None:
            self.refill()
        self.open = True
        super().showPopup()

    def hidePopup(self) -> None:  # noqa: N802
        super().hidePopup()
        self.open = False

    def wheelEvent(self, event) -> None:  # noqa: N802
        event.ignore()                                   # scrolling the page must not change a choice


class _Slider(QSlider):
    def wheelEvent(self, event) -> None:  # noqa: N802
        event.ignore()


class Row(QWidget):
    """A label on the left and its control on the right, with a thin line above."""

    def __init__(self, text: str, control: QWidget, parent=None) -> None:
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 5, 0, 5)
        layout.setSpacing(16)
        self.label = Label(text)
        layout.addWidget(self.label, 1)
        control.setFixedWidth(CONTROL_WIDTH)
        layout.addWidget(control)

    def paintEvent(self, event) -> None:  # noqa: N802
        if self.y() > 10:                                # not above the first one
            QPainter(self).fillRect(0, 0, self.width(), 1, QColor(theme.STROKE))


class LineSwitch(SwitchRow):
    """A switch as a row of the panel, with the same line above it."""

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        if self.y() > 10:                                # not above the first one
            QPainter(self).fillRect(0, 0, self.width(), 1, QColor(theme.STROKE))


class SafariCard(Card):
    """The address and the code for a device without the app."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        row = QHBoxLayout()
        row.setSpacing(18)
        self.code = QrCode()
        self.code.setAccessibleName(tr("QR code with the address"))
        texts = QVBoxLayout()
        texts.setSpacing(6)
        texts.addWidget(Heading(tr("Watch in Safari"), theme.BODY + 1))
        texts.addWidget(Label(tr("Scan this with the camera of the iPad or phone. It must be on the same "
                                 "network as this PC."), "secondary", wrap=True))
        self.address = Label("", weight=QFont.DemiBold, wrap=True)
        self.address.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        self.digits = Label("", weight=QFont.DemiBold)
        self.digits.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        texts.addWidget(self.address)
        texts.addWidget(self.digits)
        texts.addWidget(Label(tr("This page is not encrypted. Turn it off in Settings when you don't need "
                                 "it."), "secondary", theme.SMALL, wrap=True))
        texts.addStretch(1)
        row.addWidget(self.code, 0, Qt.AlignTop)
        row.addLayout(texts, 1)
        self.body.addLayout(row)

    def set_info(self, info: Optional[dict]) -> None:
        self.setVisible(bool(info))
        if info:
            self.code.set_text(str(info.get("url", "")))
            self.address.setText(tr("Or open {address}", address=info.get("address", "")))
            code = str(info.get("code", ""))
            self.digits.setText(tr("Code: {code}", code=f"{code[:3]} {code[3:]}" if len(code) == 6 else code))
            self.digits.setVisible(bool(code))


class EmptyState(QWidget):
    """What a new user sees first."""

    add = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(40, 48, 40, 40)
        layout.setSpacing(8)
        title = Heading(tr("Put this PC on your iPad or TV"), theme.LARGE)
        self.text = Label("", "secondary", wrap=True)
        self.text.setFixedWidth(440)
        self.button = Button(tr("Add a device"), "primary", on_click=self.add.emit)
        layout.addWidget(title)
        layout.addWidget(self.text)
        layout.addSpacing(10)
        layout.addWidget(self.button, 0, Qt.AlignLeft)
        layout.addStretch(1)
        self.set_nearby(0)

    def set_nearby(self, count: int) -> None:
        self.text.setText(
            tr("Open AirBridge on the iPad, or turn on the Apple TV. "
               "Both must be on the same network as this PC.")
            if not count else
            tr("One device was found nearby. Add it to begin.") if count == 1 else
            tr("{count} devices were found nearby. Add one to begin.", count=count))
        self.text.setFixedHeight(self.text.heightForWidth(440))  # centred, it asks for one line only


# --------------------------------------------------------------------------- panel
class DevicePanel(QWidget):
    """Everything about one device.  Shows a DeviceView; sends choices straight to the manager."""

    problem = Signal(str)                                # a sentence to show
    pair = Signal(str)                                   # device id: pair it again
    fix = Signal(str, str)                               # device id, error kind
    advanced_opened = Signal(bool)

    def __init__(self, manager, parent=None) -> None:
        super().__init__(parent)
        self.manager = manager
        self.view: Optional[DeviceView] = None
        self._monitors: List[Tuple[str, str]] = []
        self._ask_window = ""                            # device whose "One window" still needs a window
        self._window_entries: List[Tuple[str, object]] = []
        self._loading = False
        self._bitrate_timer = QTimer(self)
        self._bitrate_timer.setSingleShot(True)
        self._bitrate_timer.setInterval(400)
        self._bitrate_timer.timeout.connect(self._send_bitrate)

        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        column = QWidget()
        column.setMaximumWidth(PANEL_WIDTH)
        outer.addWidget(column, 1)
        self.body = QVBoxLayout(column)
        self.body.setContentsMargins(0, 0, 0, 0)
        self.body.setSpacing(0)
        self._build_head()
        self._build_choices()
        self._build_advanced()
        self._build_files()
        self.body.addStretch(1)

    # ---- construction
    def _build_head(self) -> None:
        head = QHBoxLayout()
        head.setSpacing(8)
        texts = QVBoxLayout()
        texts.setSpacing(1)
        self.name = ElidedLabel("", points=theme.TITLE, weight=QFont.DemiBold)
        self.name_edit = QLineEdit()
        self.name_edit.setAccessibleName(tr("Name of the device"))
        self.name_edit.setMaxLength(40)
        self.name_edit.setFont(theme.font(theme.BODY))
        self.name_edit.editingFinished.connect(self._renamed)
        self.name_edit.hide()
        line = QHBoxLayout()
        line.setSpacing(8)
        self.spinner = Spinner(16)
        self.spinner.hide()
        self.status = Label("", "secondary", wrap=True)
        line.addWidget(self.spinner)
        line.addWidget(self.status, 1)
        texts.addWidget(self.name)
        texts.addWidget(self.name_edit)
        texts.addLayout(line)
        self.more = IconButton(theme.G_MORE, tr("More"), on_click=self._more_menu)
        self.connect_button = Button(tr("Connect"), "primary", on_click=self._connect_pressed)
        self.connect_button.setMinimumWidth(112)
        head.addLayout(texts, 1)
        head.addWidget(self.more)
        head.addWidget(self.connect_button)
        self.body.addLayout(head)
        self.body.addSpacing(4)
        self.stats = StatsLine()
        self.body.addWidget(self.stats)
        self.notice = Notice()
        self.body.addWidget(self.notice)
        self.body.addSpacing(10)

    def _build_choices(self) -> None:
        self.show_choice = Segmented([(show_name(show), show) for show in (MIRROR, EXTEND, WINDOW)],
                                     tr("Show"))
        self.show_choice.changed.connect(self._show_changed)
        self.group = Group()
        self.body.addWidget(self.group)
        rows = self.group.body
        rows.addWidget(Row(tr("Show"), self.show_choice))
        self.monitor = Picker(tr("Which monitor"))
        self.monitor.picked.connect(lambda value: self._update(monitor=value))
        self.monitor_row = Row(tr("Which monitor"), self.monitor)
        rows.addWidget(self.monitor_row)
        self.window_pick = Picker(tr("Which window"))
        self.window_pick.setPlaceholderText(tr("Choose a window"))
        self.window_pick.refill = self._fill_windows
        self.window_pick.picked.connect(self._window_picked)
        self.window_row = Row(tr("Which window"), self.window_pick)
        rows.addWidget(self.window_row)
        self.picture = Segmented([(tr("Fastest"), FAST), (tr("Balanced"), BALANCED), (tr("Sharpest"), SHARP)],
                                 tr("Picture"))
        self.picture.changed.connect(lambda value: self._update(picture=value))
        rows.addWidget(Row(tr("Picture"), self.picture))

        self.touch = LineSwitch(tr("Touch and Pencil"))
        self.touch.setToolTip(plain_tip(tr("Lets this iPad control the PC with fingers, Pencil and keyboard.")))
        self.sound = LineSwitch(tr("Sound here"))
        self.sound.setToolTip(plain_tip(tr("Plays the sound of the PC on this iPad.")))
        self.tv_sound = LineSwitch(tr("Sound on the TV (experimental)"))
        self.tv_sound.setToolTip(plain_tip(tr(
            "Plays the sound of the PC on the TV as well. New, and not yet proven on a real Apple TV. If the TV "
            "does not accept it, the picture goes on without. Changing this connects again.")))
        self.auto = LineSwitch(tr("Connect automatically"))
        self.auto.setToolTip(plain_tip(tr("Connects as soon as the app is open.")))
        self.share_out = LineSwitch(tr("Clipboard and files to this iPad"))
        self.share_out.setToolTip(plain_tip(tr(
            "What you copy on this PC can be pasted on the iPad, while it shows a picture. Passwords from "
            "password managers are left out. You can also send files.")))
        self.share_in = LineSwitch(tr("Clipboard and files from this iPad"))
        self.share_in.setToolTip(plain_tip(tr(
            "The AirBridge app can send its clipboard and files to this PC. Files are saved in Downloads and "
            "never opened.")))
        for switch, name in ((self.touch, "touch"), (self.sound, "sound"), (self.tv_sound, "sound"),
                             (self.auto, "auto"), (self.share_out, "share_out"), (self.share_in, "share_in")):
            switch.clicked.connect(lambda on, name=name: self._update(**{name: on}))
            rows.addWidget(switch)

    def _build_files(self) -> None:
        self.files = FilesPanel()
        self.files.chosen.connect(self._send_files)
        self.files.cancelled.connect(lambda number: self.call(
            lambda: self.manager.cancel_transfer(self.view.id, number)))
        self.files.cleared.connect(lambda: self.call(lambda: self.manager.clear_transfers(self.view.id)))
        self.body.addSpacing(10)
        self.body.addWidget(self.files)
        self.files.hide()
        self.setAcceptDrops(True)

    def _send_files(self, paths: List[str]) -> None:
        self.call(lambda: self.manager.send_files(self.view.id, paths))

    def _takes_files(self) -> bool:
        return self.view is not None and self.view.device.share_out and self.view.can_share

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if self._takes_files() and dropped(event.mimeData()):
            event.setDropAction(Qt.CopyAction)               # never moves the file away
            event.accept()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:  # noqa: N802
        paths = dropped(event.mimeData())
        if self._takes_files() and paths:
            event.setDropAction(Qt.CopyAction)
            event.accept()
            self._send_files(paths)

    def _build_advanced(self) -> None:
        self.advanced = Disclosure(tr("Advanced"))
        self.group.body.addWidget(Divider())
        self.advanced.toggled.connect(self._advanced_toggled)
        self.group.body.addWidget(self.advanced)
        self.advanced_box = QWidget()
        box = QVBoxLayout(self.advanced_box)
        box.setContentsMargins(0, 0, 0, 0)
        box.addWidget(Divider())
        box.setSpacing(0)
        self.size = Segmented([(size_name(0), 0)], tr("Resolution"))
        self.size.changed.connect(lambda value: self._custom(max_height=value))
        self.fps = Segmented([("60 fps", 60)], tr("Frame rate"))
        self.fps.changed.connect(lambda value: self._custom(fps=value))
        bitrate = QWidget()
        line = QHBoxLayout(bitrate)
        line.setContentsMargins(0, 4, 0, 4)
        line.setSpacing(12)
        self.bitrate = _Slider(Qt.Horizontal)
        self.bitrate.setRange(2, 80)
        self.bitrate.setPageStep(10)
        self.bitrate.setAccessibleName(tr("Bitrate"))
        self.bitrate.valueChanged.connect(self._bitrate_moved)
        self.bitrate_label = Label("")
        self.bitrate_label.setFixedWidth(82)
        self.bitrate_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        line.addWidget(self.bitrate, 1)
        line.addWidget(self.bitrate_label)
        self.delay = Segmented([(tr("Lowest"), "low"), (tr("Normal"), "normal"), (tr("Smoothest"), "smooth")],
                               tr("TV delay"))
        self.delay.changed.connect(lambda value: self._update(delay=value))
        self.scale = Picker(tr("Size of text and apps"))
        self.scale.set_entries([(tr("Automatic"), 0)] + [(f"{n} %", n) for n in SCALES], 0)
        self.scale.picked.connect(lambda value: self._update(scale=value))
        self.delay_row = Row(tr("TV delay"), self.delay)
        self.scale_row = Row(tr("Text size"), self.scale)
        for row in (Row(tr("Resolution"), self.size), Row(tr("Frame rate"), self.fps),
                    Row(tr("Bitrate"), bitrate), self.delay_row, self.scale_row):
            box.addWidget(row)
        self.advanced_box.hide()
        self.group.body.addWidget(self.advanced_box)

    # ---- showing
    def set_monitors(self, monitors: List[Tuple[str, str]]) -> None:
        """[(name, display name)] of the real monitors, main display first."""
        self._monitors = monitors

    def set_view(self, view: DeviceView) -> None:
        changed_device = self.view is None or self.view.id != view.id
        if changed_device:
            self._finish_editing()
            self._bitrate_timer.stop()
            self._ask_window = ""
        self.view = view
        device = view.device
        self._loading = True
        try:
            self._show_head(view)
            self._show_problem(view)
            self._show_choices(device)
            self._show_advanced(device)
            self.files.setVisible(device.kind == model.IPAD and bool(
                device.share_out or device.share_in or view.transfers))
            self.files.set_view(view)
        finally:
            self._loading = False

    def _show_head(self, view: DeviceView) -> None:
        self.name.setText(view.device.name)
        self.status.setText(headline(view))
        self.spinner.setVisible(view.state == model.CONNECTING)
        button = self.connect_button
        if view.active:
            button.setText(tr("Cancel") if view.state == model.CONNECTING else tr("Disconnect"))
            button.set_kind("secondary")
        else:
            button.setText(tr("Pair again") if not view.paired else
                           tr("Try again") if view.state == model.ERROR else tr("Connect"))
            button.set_kind("primary")
        # a TV may still wake up when asked; an iPad without the app cannot be reached at all
        button.setEnabled(view.state != model.OFFLINE or view.device.kind == model.TV or not view.paired)
        self.show_stats(view)

    def show_stats(self, view: DeviceView) -> None:
        live = view.state == model.LIVE
        stats, parts = view.stats, []
        if live:
            if stats.mbps:
                parts.append(tr("{number} Mbit/s", number=f"{stats.mbps:.1f}"))
            if stats.delay_ms:
                parts.append(tr("{number} ms delay", number=round(stats.delay_ms)))
            if stats.width:
                parts.append(f"{stats.width} × {stats.height}")
            if view.live_since:
                parts.append(clock(time.monotonic() - view.live_since))
            if stats.codec:
                parts.append(", ".join(part for part in (stats.codec, stats.encoder) if part))
        self.stats.set_parts(parts)
        self.stats.setVisible(bool(parts))

    def _show_problem(self, view: DeviceView) -> None:
        if view.state != model.ERROR:
            self.notice.clear()
            return
        titles = {
            model.ERR_PASSWORD: (tr("The TV asks for a password"), tr("Enter password")),
            model.ERR_UNPAIRED: (tr("It has to be paired again"), tr("Pair again")),
            model.ERR_FIREWALL: (tr("Windows Firewall is in the way"), tr("Fix this")),
            model.ERR_DRIVER: (tr("The display driver is missing"), tr("Fix this")),
            model.ERR_ENCODER: (tr("The graphics card can't make the picture"), tr("Check my setup")),
            model.ERR_UPDATE: (tr("The iPad app needs an update"), tr("Get the update")),
            model.ERR_NETWORK: (tr("It can't be reached"), tr("Check my setup")),
        }
        title, action = titles.get(view.error_kind, (tr("That didn't work"), tr("Check my setup")))
        device_id, kind = view.id, view.error_kind
        self.notice.show_message("error", view.detail, action, lambda: self.fix.emit(device_id, kind), title)

    def _show_choices(self, device: Device) -> None:
        asking = self._ask_window == device.id
        shown = WINDOW if asking else device.show
        self.show_choice.set_value(shown)
        self.monitor_row.setVisible(shown == MIRROR and len(self._monitors) > 1)
        main = self._monitors[0][1] if self._monitors else ""
        names = [data for _, data in self._monitors]
        self.monitor.set_entries(self._monitors, device.monitor if device.monitor in names else main)
        self.window_row.setVisible(shown == WINDOW)
        if shown == WINDOW:
            entries = self._with_current(device, self._window_entries)
            self.window_pick.set_entries(entries, device.window or None)
        self.picture.set_value(device.picture)
        ipad = device.kind == model.IPAD
        self.touch.setVisible(ipad)
        self.sound.setVisible(ipad)
        self.tv_sound.setVisible(device.kind == model.TV)
        self.tv_sound.set_on(device.sound)
        self.auto.setVisible(device.kind != model.BROWSER)
        self.touch.set_on(device.touch)
        self.sound.set_on(device.sound)
        self.auto.set_on(device.auto)
        for switch, on in ((self.share_out, device.share_out), (self.share_in, device.share_in)):
            switch.setVisible(ipad)
            switch.set_on(on)

    def _show_advanced(self, device: Device) -> None:
        height, fps, mbps = picture_values(device)
        tv = device.kind == model.TV
        sizes = (720, 1080) if tv else (720, 1080, 1440, 2160, 0)
        self.size.set_options([(size_name(n), n) for n in sizes])
        self.size.set_value(height)
        rates = [30, 60] + ([120] if not tv and (device.refresh > 60 or fps > 60) else [])
        self.fps.set_options([(f"{n} fps", n) for n in rates])
        self.fps.set_value(fps)
        if not self.bitrate.isSliderDown() and not self._bitrate_timer.isActive():
            self.bitrate.setValue(mbps)
            self._bitrate_text(mbps)
        self.delay_row.setVisible(tv)
        self.delay.set_value(device.delay)
        self.scale_row.setVisible(device.show == EXTEND)
        if self.scale.currentData() != device.scale and not self.scale.open:
            self.scale.setCurrentIndex(self.scale.findData(device.scale))
        parts = [size_name(height), f"{fps} fps", tr("{number} Mbit/s", number=mbps)]
        self.advanced.set_summary((tr("Your own: ") if device.picture == CUSTOM else "") + ", ".join(parts))

    def _bitrate_text(self, value: int) -> None:
        self.bitrate_label.setText(tr("{number} Mbit/s", number=value))

    # ---- choices of the person
    def _update(self, **changes) -> None:
        if self.view is None or self._loading:
            return
        self.call(lambda: self.manager.update(self.view.id, **changes))

    def call(self, action: Callable[[], object]) -> None:
        """Ask the manager for something; a refusal becomes a sentence instead of a crash."""
        try:
            action()
        except Exception as exc:  # noqa: BLE001
            log.exception("the manager refused")
            self.problem.emit(str(exc) or tr("That didn't work"))

    def _custom(self, **changes) -> None:
        """An exact value turns the preset into the person's own picture, starting from what it had."""
        height, fps, mbps = picture_values(self.view.device)
        self._update(**{"picture": CUSTOM, "max_height": height, "fps": fps, "bitrate_mbps": mbps, **changes})

    def _bitrate_moved(self, value: int) -> None:
        self._bitrate_text(value)
        if not self._loading:
            self._bitrate_timer.start()

    def _send_bitrate(self) -> None:
        if self.bitrate.isSliderDown():
            self._bitrate_timer.start()                  # still being dragged
        elif self.view is not None and picture_values(self.view.device)[2] != self.bitrate.value():
            self._custom(bitrate_mbps=self.bitrate.value())

    def _show_changed(self, show: str) -> None:
        device = self.view.device
        self._ask_window = ""
        if show == WINDOW:
            self._fill_windows()
            if not device.window:                        # nothing to show yet: ask first
                self._ask_window = device.id
                self._loading = True
                self._show_choices(device)
                self._loading = False
                self.window_pick.setFocus()
                return
        if show != device.show:
            self._update(show=show)
        else:
            self.set_view(self.view)

    def _with_current(self, device: Device, entries: List[Tuple[str, object]]) -> List[Tuple[str, object]]:
        """The chosen window stays in the list when it is closed or has another title now."""
        if device.window and not any(data == device.window for _, data in entries):
            title = device.window.partition("|")[2] or device.window
            return [(title, device.window)] + entries
        return entries

    def _fill_windows(self) -> None:
        try:
            from airbridge import windows
            found = windows.list_windows()
        except Exception:  # noqa: BLE001
            log.exception("could not list the windows")
            found = []
        titles = [info.title for info in found]
        self._window_entries = [
            (info.title if titles.count(info.title) == 1 else f"{info.title} ({info.program})", info.key)
            for info in found]
        if self.view is not None:
            device = self.view.device
            self.window_pick.set_entries(self._with_current(device, self._window_entries),
                                         device.window or None)

    def _window_picked(self, key) -> None:
        if key:
            self._ask_window = ""
            self._update(show=WINDOW, window=key)

    def _advanced_toggled(self, on: bool) -> None:
        self.advanced_box.setVisible(on)
        self.advanced_opened.emit(on)

    def _connect_pressed(self) -> None:
        view = self.view
        if view is None:
            return
        if view.active:
            self.call(lambda: self.manager.disconnect(view.id))
        elif not view.paired:
            self.pair.emit(view.id)
        elif self._ask_window == view.id:
            self.problem.emit(tr("Choose the window to show first."))
        else:
            self.call(lambda: self.manager.connect(view.id))

    # ---- rename and forget
    def _more_menu(self) -> None:
        menu = QMenu(self)
        menu.addAction(tr("Rename"), self.rename)
        menu.addSeparator()
        menu.addAction(tr("Forget this device"), self.forget)
        menu.exec(self.more.mapToGlobal(self.more.rect().bottomLeft()))
        menu.deleteLater()

    def rename(self) -> None:
        self.name_edit.setText(self.view.device.name)
        self.name.hide()
        self.name_edit.show()
        self.name_edit.selectAll()
        self.name_edit.setFocus()

    def _finish_editing(self) -> None:
        self.name_edit.blockSignals(True)                # hiding it ends the editing once more
        self.name_edit.hide()
        self.name_edit.blockSignals(False)
        self.name.show()

    def _renamed(self) -> None:
        if self.name_edit.isHidden():
            return
        name = " ".join(self.name_edit.text().split())
        self._finish_editing()
        if name and name != self.view.device.name:
            self._update(name=name)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key_Escape and not self.name_edit.isHidden():
            self._finish_editing()
        elif event.key() == Qt.Key_F2 and self.view is not None:
            self.rename()
        else:
            super().keyPressEvent(event)

    def forget(self) -> None:
        view = self.view
        if ask(self, tr("Forget {name}?", name=view.device.name),
               tr("Its choices are deleted, and it has to be paired again before it can show this PC."),
               tr("Forget"), tr("Cancel"), danger=True):
            self.call(lambda: self.manager.forget(view.id))
