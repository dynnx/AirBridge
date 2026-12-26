"""The controls every AirBridge page is built from, painted in the colours of theme.py.

    Label, Heading       text in one of the theme's roles
    Button               kind: secondary | primary | danger | flat; optional icon glyph
    IconButton           a square button with only a glyph (always give it a name)
    Segmented            pick one of two to five short choices
    Switch               a switch with a short label, for a row of them
    SwitchRow            a full-width setting: title, explanation, switch
    ListRow              a full-width row that can be pressed: a name and one word below it
    Group                rows on one surface with thin lines between them
    Card, Divider        a group with a `body` layout; a thin line
    Notice               info / warn / error text with an optional button
    Icon                 a glyph as a label; DeviceIcon draws an iPad, a TV or a browser
    QrCode               a QR code that cameras can read in both themes
    Spinner              "working on it"
    FlowBox              puts controls side by side and wraps them: box.add(widget)
    Disclosure           "Advanced": opens and closes what is below it
    ask                  a yes/no question in a small dialog
    ScrollPage           a page that scrolls when the window is small, with a `body` layout

All of them work with the keyboard, show where the focus is and tell screen readers their name.
"""
from __future__ import annotations

import html
import math
from typing import Callable, List, Optional, Sequence, Tuple

from PySide6.QtCore import (QEasingCurve, QEvent, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer,
                            QVariantAnimation, Signal)
from PySide6.QtGui import (QAccessible, QAccessibleEvent, QColor, QFont, QFontMetrics, QFontMetricsF,
                           QPainter, QPainterPath, QPen, QPixmap)
from PySide6.QtWidgets import (QAbstractButton, QDialog, QFrame, QHBoxLayout, QLabel, QLayout, QScrollArea,
                               QSizePolicy, QVBoxLayout, QWidget)

from airbridge.app import theme
from airbridge.ipad import qr

CONTROL_HEIGHT = 32
RADIUS = 7


def painter(widget: QWidget) -> QPainter:
    p = QPainter(widget)
    p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform, True)
    return p


def elided(text: str, font: QFont, width: float) -> str:
    return QFontMetricsF(font).elidedText(text, Qt.ElideRight, max(0.0, width))


def plain_tip(text: str) -> str:
    """For setToolTip: names from the network and titles of windows are only text there too.

    Qt would take one that looks like HTML for HTML, and fetch the pictures in it from wherever it says.
    """
    if "<" not in text and "&" not in text:
        return text
    return f"<qt>{html.escape(text)}</qt>".replace("\n", "<br>")


def keyboard_focus(widget: QWidget) -> bool:
    """Focus that came from the keyboard: only then is the ring useful."""
    return widget.hasFocus() and bool(widget.property("keyboardFocus"))


def _note_focus(widget: QWidget, event) -> None:
    widget.setProperty("keyboardFocus", event.reason() in (Qt.TabFocusReason, Qt.BacktabFocusReason,
                                                           Qt.ShortcutFocusReason, Qt.OtherFocusReason))
    widget.update()


def draw_focus(p: QPainter, rect: QRectF, radius: float, colour: str = "") -> None:
    p.setBrush(Qt.NoBrush)
    p.setPen(QPen(QColor(colour or theme.RING), 2))
    p.drawRoundedRect(rect.adjusted(1, 1, -1, -1), radius, radius)


def set_property(widget: QWidget, name: str, value) -> None:
    """Change a property that the stylesheet looks at."""
    if widget.property(name) != value:
        widget.setProperty(name, value)
        widget.style().unpolish(widget)
        widget.style().polish(widget)


# --------------------------------------------------------------------------- text
class Label(QLabel):
    """role: "" | secondary | tertiary | danger | warn | accent"""

    def __init__(self, text: str = "", role: str = "", points: float = theme.BODY, weight=QFont.Normal,
                 wrap: bool = False, parent=None) -> None:
        super().__init__(text, parent)
        self.setTextFormat(Qt.PlainText)
        self.setFont(theme.font(points, weight, display=points >= theme.TITLE))
        self.setWordWrap(wrap)
        self.setProperty("role", role)

    def set_role(self, role: str) -> None:
        set_property(self, "role", role)

    def setText(self, text: str) -> None:  # noqa: N802
        if text != self.text():
            super().setText(text)


class ElidedLabel(Label):
    """One line that ends in "..." when there is no room; the whole text is in the tooltip."""

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(40, super().minimumSizeHint().height())

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setFont(self.font())
        p.setPen(self.palette().color(self.foregroundRole()))
        short = elided(self.text(), self.font(), self.width())
        p.drawText(self.rect(), int(Qt.AlignVCenter | Qt.AlignLeft), short)
        tip = self.text() if short != self.text() else ""
        if plain_tip(tip) != self.toolTip():
            self.setToolTip(plain_tip(tip))


class Heading(Label):
    def __init__(self, text: str = "", points: float = theme.TITLE, parent=None) -> None:
        super().__init__(text, "", points, QFont.DemiBold, True, parent)


class Icon(QLabel):
    def __init__(self, glyph: str, pixels: int = 16, role: str = "secondary", parent=None) -> None:
        super().__init__(glyph, parent)
        self.setFont(theme.icon_font(pixels))
        self.setProperty("role", role)
        self.setAlignment(Qt.AlignCenter)
        self.setFixedSize(pixels + 4, pixels + 4)
        self.setAccessibleName(" ")                      # decoration: the text beside it says it

    def set_glyph(self, glyph: str, role: str = "secondary") -> None:
        self.setText(glyph)
        set_property(self, "role", role)


# --------------------------------------------------------------------------- buttons
class _Pressable(QAbstractButton):
    """Hover, focus ring and Enter for all painted buttons."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAttribute(Qt.WA_Hover, True)

    def focusInEvent(self, event) -> None:  # noqa: N802
        _note_focus(self, event)
        super().focusInEvent(event)

    def focusOutEvent(self, event) -> None:  # noqa: N802
        self.update()
        super().focusOutEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() in (Qt.Key_Return, Qt.Key_Enter) and not event.isAutoRepeat():
            self.click()
        else:
            super().keyPressEvent(event)

    def changeEvent(self, event) -> None:  # noqa: N802
        if event.type() == QEvent.EnabledChange:
            self.setCursor(Qt.PointingHandCursor if self.isEnabled() else Qt.ArrowCursor)
        super().changeEvent(event)


def _button_font(kind: str) -> QFont:
    return theme.font(theme.BODY, QFont.DemiBold if kind == "primary" else QFont.Normal)


class Button(_Pressable):
    def __init__(self, text: str, kind: str = "secondary", icon: str = "", parent=None,
                 on_click: Optional[Callable[[], None]] = None) -> None:
        super().__init__(parent)
        self._kind, self._icon = kind, icon
        self.setText(text)
        self.setFont(_button_font(kind))
        self.setSizePolicy(QSizePolicy.Minimum, QSizePolicy.Fixed)
        if on_click is not None:
            self.clicked.connect(lambda _checked=False: on_click())

    def set_kind(self, kind: str) -> None:
        if kind != self._kind:
            self._kind = kind
            self.setFont(_button_font(kind))
            self.updateGeometry()
            self.update()

    def setText(self, text: str) -> None:  # noqa: N802
        if text != self.text():
            super().setText(text)
            self.updateGeometry()

    def set_icon(self, icon: str) -> None:
        if icon != self._icon:
            self._icon = icon
            self.updateGeometry()
            self.update()

    def sizeHint(self) -> QSize:  # noqa: N802
        metrics = QFontMetricsF(self.font())
        width = metrics.horizontalAdvance(self.text()) + (24 if self._icon else 0)
        padding = 20 if self._kind == "flat" else 28
        return QSize(math.ceil(width) + padding, max(CONTROL_HEIGHT, math.ceil(metrics.height()) + 10))

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return self.sizeHint()

    def _colours(self) -> Tuple[str, str]:
        """(fill or "", text)"""
        hover, down = self.underMouse() and self.isEnabled(), self.isDown()
        if not self.isEnabled():
            return ("" if self._kind == "flat" else theme.SURFACE), theme.TEXT_3
        if self._kind == "primary":
            fill = theme.ACCENT_PRESSED if down else theme.ACCENT_HOVER if hover else theme.ACCENT
            return fill, theme.ON_ACCENT
        fill = theme.STROKE if down else theme.SURFACE_HOVER if hover else theme.SURFACE
        if self._kind == "danger":
            return fill, theme.DANGER
        if self._kind == "flat":
            return (fill if hover or down else ""), theme.TEXT
        return fill, theme.TEXT

    def paintEvent(self, event) -> None:  # noqa: N802
        p = painter(self)
        rect = QRectF(self.rect())
        fill, text = self._colours()
        if fill:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(fill))
            p.drawRoundedRect(rect, RADIUS, RADIUS)
        if keyboard_focus(self):
            draw_focus(p, rect, RADIUS - 1)
        icon_space = 24 if self._icon else 0
        label = elided(self.text(), self.font(), rect.width() - icon_space - (2 if self._kind == "flat" else 12))
        width = QFontMetricsF(self.font()).horizontalAdvance(label) + icon_space
        x = rect.center().x() - width / 2
        p.setPen(QColor(text))
        if self._icon:
            p.setFont(theme.icon_font(14))
            p.drawText(QRectF(x, 0, 16, rect.height()), int(Qt.AlignCenter), self._icon)
        p.setFont(self.font())
        p.drawText(QRectF(x + icon_space, 0, width - icon_space + 2, rect.height()),
                   int(Qt.AlignVCenter | Qt.AlignLeft), label)


class IconButton(_Pressable):
    def __init__(self, glyph: str, name: str, parent=None, on_click: Optional[Callable[[], None]] = None,
                 size: int = CONTROL_HEIGHT) -> None:
        super().__init__(parent)
        self._glyph = glyph
        self.setAccessibleName(name)
        self.setToolTip(plain_tip(name))
        self.setFixedSize(size, size)
        if on_click is not None:
            self.clicked.connect(lambda _checked=False: on_click())

    def paintEvent(self, event) -> None:  # noqa: N802
        p = painter(self)
        rect = QRectF(self.rect())
        if self.isEnabled() and (self.underMouse() or self.isDown()):
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(theme.STROKE if self.isDown() else theme.SURFACE_HOVER))
            p.drawRoundedRect(rect, RADIUS, RADIUS)
        if keyboard_focus(self):
            draw_focus(p, rect, RADIUS - 1)
        p.setFont(theme.icon_font(14))
        p.setPen(QColor(theme.TEXT_2 if self.isEnabled() else theme.TEXT_3))
        p.drawText(rect, int(Qt.AlignCenter), self._glyph)


# --------------------------------------------------------------------------- Segmented
class Segmented(QWidget):
    """options: [(text, value), ...]; `changed` only fires for a choice of the person.

    All segments are equally wide, unless a text needs more: then it gets that and the others share the rest.
    """

    changed = Signal(object)
    MARGIN = 8                               # left and right of a text together, at least

    def __init__(self, options: Sequence[Tuple[str, object]], name: str = "", parent=None,
                 height: int = CONTROL_HEIGHT) -> None:
        super().__init__(parent)
        self._options = list(options)
        self._index = 0
        self._pos = 0.0
        self._hover = -1
        self._name = name
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(150)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)
        self._anim.valueChanged.connect(self._animate)
        self._font = theme.font(theme.BODY)
        self._font_selected = theme.font(theme.BODY)
        self.setFixedHeight(max(height, QFontMetrics(self._font).height() + 10))
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setCursor(Qt.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._describe()

    def sizeHint(self) -> QSize:  # noqa: N802
        metrics = QFontMetricsF(self._font_selected)
        widest = max((metrics.horizontalAdvance(label) for label, _ in self._options), default=0)
        return QSize(int((widest + 28) * len(self._options)) + 4, self.height())

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(max(60 * len(self._options), int(sum(self._needs())) + 4), self.height())

    def set_options(self, options: Sequence[Tuple[str, object]]) -> None:
        if list(options) != self._options:
            self._options = list(options)
            self._select(min(self._index, len(self._options) - 1), False)
            self.updateGeometry()

    def value(self):
        """The chosen value, None while nothing is chosen."""
        return self._options[self._index][1] if 0 <= self._index < len(self._options) else None

    def set_value(self, value, animate: bool = False) -> None:
        """Choose without `changed`; a value that is not among the options clears the choice."""
        index = next((i for i, (_, option) in enumerate(self._options) if option == value), -1)
        if index != self._index:
            self._select(index, animate)

    def _select(self, index: int, animate: bool) -> None:
        come_from = self._index
        self._index = index
        self._anim.stop()
        if animate and self.isVisible() and come_from >= 0 and index >= 0:
            self._anim.setStartValue(float(self._pos))
            self._anim.setEndValue(float(index))
            self._anim.start()
        else:
            self._pos = float(index)
        self._describe()
        self.update()

    def _describe(self) -> None:
        chosen = self._options[self._index][0] if 0 <= self._index < len(self._options) else ""
        self.setAccessibleName(f"{self._name}: {chosen}" if self._name and chosen else self._name or chosen)
        if self.hasFocus():
            QAccessible.updateAccessibility(QAccessibleEvent(self, QAccessible.NameChanged))

    def _animate(self, value) -> None:
        self._pos = float(value)
        self.update()

    def _choose(self, index: int) -> None:
        if index != self._index and 0 <= index < len(self._options):
            self._select(index, True)
            self.changed.emit(self.value())

    def _needs(self) -> List[float]:
        """The room for each text, in the font it is really shown in (often a wider one than the app's own)."""
        metrics = [QFontMetricsF(font, self) for font in (self._font, self._font_selected)]
        return [math.ceil(max(m.horizontalAdvance(label) for m in metrics)) + self.MARGIN for label, _ in self._options]

    def _widths(self) -> List[float]:
        needs, room = self._needs(), self.width() - 4.0
        if sum(needs) >= room:               # nothing to share out: all lose the same part
            return [need * room / sum(needs) for need in needs]
        share, wide = room / max(1, len(needs)), set()
        while True:
            more = {i for i, need in enumerate(needs) if need > share} - wide
            if not more:
                return [need if i in wide else share for i, need in enumerate(needs)]
            wide |= more
            share = (room - sum(needs[i] for i in wide)) / (len(needs) - len(wide))

    def _segments(self) -> List[QRectF]:
        left, found = 2.0, []
        for width in self._widths():
            found.append(QRectF(left, 0, width, self.height()))
            left += width
        return found

    def _index_at(self, x: float) -> int:
        return next((i for i, segment in enumerate(self._segments()) if x < segment.right()), len(self._options) - 1)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._choose(self._index_at(event.position().x()))

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        hover = self._index_at(event.position().x())
        if hover != self._hover:
            self._hover = hover
            self.setToolTip(plain_tip(self._options[hover][0] if self._is_cut(hover) else ""))
            self.update()

    def _is_cut(self, index: int) -> bool:
        return elided(self._options[index][0], self._font_selected, self._widths()[index] - 6) != self._options[index][0]

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hover = -1
        self.update()

    def focusInEvent(self, event) -> None:  # noqa: N802
        _note_focus(self, event)

    def focusOutEvent(self, event) -> None:  # noqa: N802
        self.update()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        last = len(self._options) - 1
        target = {Qt.Key_Left: self._index - 1, Qt.Key_Up: self._index - 1, Qt.Key_Right: self._index + 1,
                  Qt.Key_Down: self._index + 1, Qt.Key_Home: 0, Qt.Key_End: last}.get(Qt.Key(event.key()))
        if target is None:
            super().keyPressEvent(event)
        else:
            self._choose(max(0, min(last, target)))

    def paintEvent(self, event) -> None:  # noqa: N802
        p = painter(self)
        enabled = self.isEnabled()
        rect = QRectF(self.rect())
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(theme.TRACK))
        p.drawRoundedRect(rect, RADIUS, RADIUS)

        segments = self._segments()
        if self._index >= 0:
            before = segments[max(0, min(len(segments) - 1, int(self._pos)))]
            after = segments[min(len(segments) - 1, int(self._pos) + 1)]
            part = self._pos - int(self._pos)            # on its way from one to the next
            thumb = QRectF(before.left() + part * (after.left() - before.left()), 2,
                           before.width() + part * (after.width() - before.width()), self.height() - 4)
            p.setBrush(QColor(0, 0, 0, 30))                       # the thumb lies on the track
            p.drawRoundedRect(thumb.adjusted(0, 0.5, 0, 1), RADIUS - 1, RADIUS - 1)
            p.setBrush(QColor(theme.SURFACE_ACTIVE if enabled else theme.SURFACE_HOVER))
            p.drawRoundedRect(thumb, RADIUS - 1, RADIUS - 1)
        for index, (label, _) in enumerate(self._options):
            segment = segments[index]
            selected = index == self._index
            font = self._font_selected if selected else self._font
            colour = (theme.TEXT_3 if not enabled else
                      theme.TEXT if selected or index == self._hover else theme.TEXT_2)
            p.setFont(font)
            p.setPen(QColor(colour))
            p.drawText(segment, int(Qt.AlignCenter), elided(label, font, segment.width() - 6))
        if keyboard_focus(self):
            draw_focus(p, rect, RADIUS - 1)


# --------------------------------------------------------------------------- switches
def _draw_switch(p: QPainter, x: float, middle: float, position: float, enabled: bool) -> None:
    track = QRectF(x, middle - 11, 38, 22)
    off, on = QColor(theme.SWITCH_OFF), QColor(theme.SWITCH_ON if enabled else theme.TEXT_3)
    mixed = QColor.fromRgbF(*(a + (b - a) * position for a, b in zip(off.getRgbF()[:3], on.getRgbF()[:3])))
    p.setPen(Qt.NoPen)
    p.setBrush(mixed)
    p.drawRoundedRect(track, 11, 11)
    p.setBrush(QColor("#ffffff" if enabled else theme.SURFACE))
    p.drawEllipse(QPointF(track.left() + 11 + 16 * position, middle), 9, 9)


class _SwitchBase(_Pressable):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setCheckable(True)
        self._pos = 0.0
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(130)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)
        self._anim.valueChanged.connect(self._animate)
        self.toggled.connect(self._moved)

    def _animate(self, value) -> None:
        self._pos = float(value)
        self.update()

    def _moved(self, on: bool) -> None:
        self._anim.stop()
        if self.isVisible():
            self._anim.setStartValue(self._pos)
            self._anim.setEndValue(float(on))
            self._anim.start()
        else:
            self._pos = float(on)

    def set_on(self, on: bool) -> None:
        """Show a state without telling anybody (use `clicked` to hear about choices)."""
        if on != self.isChecked():
            self.setChecked(on)

    def _background(self, p: QPainter) -> None:
        if keyboard_focus(self):
            draw_focus(p, QRectF(self.rect()), RADIUS - 1)


class Switch(_SwitchBase):
    """`clicked(bool)` fires for the person's choice, `toggled(bool)` for every change."""

    def __init__(self, text: str, on: bool = False, parent=None) -> None:
        super().__init__(parent)
        self.setText(text)
        self.setFont(theme.font(theme.BODY))
        self.setChecked(on)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)

    def sizeHint(self) -> QSize:  # noqa: N802
        metrics = QFontMetricsF(self.font())
        return QSize(math.ceil(metrics.horizontalAdvance(self.text())) + 12 + 34 + 9 + 14,
                     max(CONTROL_HEIGHT, math.ceil(metrics.height()) + 10))

    def paintEvent(self, event) -> None:  # noqa: N802
        p = painter(self)
        self._background(p)
        _draw_switch(p, 12, self.height() / 2, self._pos, self.isEnabled())
        p.setFont(self.font())
        p.setPen(QColor(theme.TEXT if self.isEnabled() else theme.TEXT_3))
        p.drawText(QRectF(55, 0, self.width() - 60, self.height()), int(Qt.AlignVCenter | Qt.AlignLeft),
                   elided(self.text(), self.font(), self.width() - 60))


class SwitchRow(_SwitchBase):
    """A setting across the whole width."""

    def __init__(self, title: str, subtitle: str = "", on: bool = False, parent=None) -> None:
        super().__init__(parent)
        self._title_font, self._sub_font = theme.font(theme.BODY), theme.font(theme.SMALL)
        self.set_texts(title, subtitle)
        self.setChecked(on)
        policy = QSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)

    def set_texts(self, title: str, subtitle: str = "") -> None:
        self.setText(title)
        self._subtitle = subtitle
        self.setAccessibleName(title)
        self.setAccessibleDescription(subtitle)
        self.updateGeometry()
        self.update()

    def _sub_height(self, width: int) -> int:
        if not self._subtitle:
            return 0
        area = QRect(0, 0, max(60, width - 38 - 32), 1000)
        return QFontMetrics(self._sub_font).boundingRect(area, int(Qt.TextWordWrap), self._subtitle).height()

    def hasHeightForWidth(self) -> bool:  # noqa: N802
        return True

    def heightForWidth(self, width: int) -> int:  # noqa: N802
        below = self._sub_height(width) + 1 if self._subtitle else 0
        return 20 + QFontMetrics(self._title_font).height() + below

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(320, self.heightForWidth(max(self.width(), 320)))

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(200, self.heightForWidth(max(self.width(), 200)))

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if event.size().width() != event.oldSize().width():
            self.updateGeometry()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = painter(self)
        self._background(p)
        enabled = self.isEnabled()
        width = self.width() - 38 - 32
        title_height = QFontMetrics(self._title_font).height()
        sub_height = self._sub_height(self.width())
        top = (self.height() - title_height - sub_height) / 2
        p.setFont(self._title_font)
        p.setPen(QColor(theme.TEXT if enabled else theme.TEXT_3))
        p.drawText(QRectF(0, top, width, title_height), int(Qt.AlignVCenter | Qt.AlignLeft),
                   elided(self.text(), self._title_font, width))
        if self._subtitle:
            p.setFont(self._sub_font)
            p.setPen(QColor(theme.TEXT_2 if enabled else theme.TEXT_3))
            p.drawText(QRectF(0, top + title_height + 1, width, sub_height), int(Qt.TextWordWrap),
                       self._subtitle)
        _draw_switch(p, self.width() - 38, self.height() / 2, self._pos, enabled)


class Disclosure(_Pressable):
    """`toggled(bool)`; the summary shows the values while it is closed."""

    def __init__(self, text: str, parent=None) -> None:
        super().__init__(parent)
        self.setText(text)
        self.setCheckable(True)
        self._summary = ""
        self.setFont(theme.font(theme.BODY))
        self.setFixedHeight(max(CONTROL_HEIGHT, QFontMetrics(self.font()).height() + 16))
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def set_summary(self, summary: str) -> None:
        if summary != self._summary:
            self._summary = summary
            self.setAccessibleDescription(summary)
            self.update()

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(200, self.height())

    def paintEvent(self, event) -> None:  # noqa: N802
        p = painter(self)
        rect = QRectF(self.rect())
        if keyboard_focus(self):
            draw_focus(p, rect, RADIUS - 1)
        p.setFont(theme.icon_font(11))
        p.setPen(QColor(theme.TEXT if self.underMouse() else theme.TEXT_2))
        p.drawText(QRectF(-2, 0, 16, rect.height()), int(Qt.AlignCenter),
                   theme.G_CHEVRON_DOWN if self.isChecked() else theme.G_CHEVRON_RIGHT)
        p.setFont(self.font())
        p.setPen(QColor(theme.TEXT))
        width = QFontMetricsF(self.font()).horizontalAdvance(self.text())
        p.drawText(QRectF(20, 0, width + 2, rect.height()), int(Qt.AlignVCenter | Qt.AlignLeft), self.text())
        if not self.isChecked():
            font = theme.font(theme.SMALL)
            room = rect.width() - 20 - width - 24
            p.setFont(font)
            p.setPen(QColor(theme.TEXT_2))
            p.drawText(QRectF(rect.right() - room, 0, room, rect.height()),
                       int(Qt.AlignVCenter | Qt.AlignRight), elided(self._summary, font, room))


# --------------------------------------------------------------------------- pictures
def draw_device(p: QPainter, kind: str, rect: QRectF, colour: str = "") -> None:
    """An iPad, a TV or a browser, drawn in a 30 x 30 grid."""
    p.save()
    p.translate(rect.topLeft())
    p.scale(rect.width() / 30, rect.height() / 30)
    p.setBrush(Qt.NoBrush)
    p.setPen(QPen(QColor(colour or theme.TEXT_2), 1.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    if kind == "tv":
        p.drawRoundedRect(QRectF(2, 5, 26, 17), 2, 2)
        p.drawLine(QPointF(10, 26), QPointF(20, 26))
    elif kind == "browser":
        p.drawEllipse(QPointF(15, 15), 12, 12)
        needle = QPainterPath(QPointF(20, 10))
        for point in (QPointF(13, 13), QPointF(10, 20), QPointF(17, 17)):
            needle.lineTo(point)
        needle.closeSubpath()
        p.drawPath(needle)
    else:
        p.drawRoundedRect(QRectF(2, 6, 26, 19), 3, 3)
        p.drawLine(QPointF(24, 14), QPointF(24, 17))
    p.restore()


class DeviceIcon(QWidget):
    def __init__(self, kind: str = "ipad", pixels: int = 30, parent=None) -> None:
        super().__init__(parent)
        self._kind = kind
        self.setFixedSize(pixels, pixels)

    def set_kind(self, kind: str) -> None:
        self._kind = kind
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        draw_device(painter(self), self._kind, QRectF(self.rect()))


class AppMark(QLabel):
    """The AirBridge icon."""

    def __init__(self, pixels: int = 56, parent=None) -> None:
        super().__init__(parent)
        self.setFixedSize(pixels, pixels)
        ratio = self.devicePixelRatioF()
        pixmap = theme.draw_icon(round(pixels * ratio))
        pixmap.setDevicePixelRatio(ratio)
        self.setPixmap(pixmap)


class Spinner(QWidget):
    """Turns while it is visible."""

    def __init__(self, pixels: int = 18, parent=None) -> None:
        super().__init__(parent)
        self._angle = 0
        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._turn)
        self.setFixedSize(pixels, pixels)

    def _turn(self) -> None:
        self._angle = (self._angle - 11) % 360
        self.update()

    def showEvent(self, event) -> None:  # noqa: N802
        self._timer.start()

    def hideEvent(self, event) -> None:  # noqa: N802
        self._timer.stop()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = painter(self)
        area = QRectF(self.rect()).adjusted(2, 2, -2, -2)
        p.setPen(QPen(QColor(theme.STROKE), 2.2))
        p.drawEllipse(area)
        p.setPen(QPen(QColor(theme.TEXT_2), 2.2, Qt.SolidLine, Qt.RoundCap))
        p.drawArc(area, self._angle * 16, 100 * 16)


class QrCode(QWidget):
    def __init__(self, text: str = "", pixels: int = 148, parent=None) -> None:
        super().__init__(parent)
        self._text, self._rows = "", []
        self.setFixedSize(pixels, pixels)
        self.set_text(text)

    def set_text(self, text: str) -> None:
        if text != self._text:
            self._text = text
            try:
                self._rows = qr.encode(text) if text else []
            except ValueError:                           # too long: the address beside it still works
                self._rows = []
            self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        """Dark on white with whole-pixel modules, so that cameras read it easily."""
        p = painter(self)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#ffffff"))
        p.drawRoundedRect(QRectF(self.rect()), 4, 4)
        if not self._rows:
            return
        ratio = self.devicePixelRatioF()
        side = int(self.width() * ratio)
        module = max(1, side // (len(self._rows) + 6))
        margin = (side - module * len(self._rows)) // 2
        pixmap = QPixmap(side, side)
        pixmap.fill(Qt.transparent)
        q = QPainter(pixmap)
        for r, row in enumerate(self._rows):
            for c, on in enumerate(row):
                if on:
                    q.fillRect(margin + c * module, margin + r * module, module, module, QColor("#000000"))
        q.end()
        pixmap.setDevicePixelRatio(ratio)
        p.drawPixmap(0, 0, pixmap)


# --------------------------------------------------------------------------- rows and surfaces
class ListRow(_Pressable):
    """A name and one word below it."""

    def __init__(self, title: str = "", subtitle: str = "", parent=None) -> None:
        super().__init__(parent)
        self._subtitle, self._role = subtitle, ""
        self._title_font, self._sub_font = theme.font(theme.BODY), theme.font(theme.SMALL)
        self.setText(title)
        self.setCheckable(True)
        height = QFontMetrics(self._title_font).height() + QFontMetrics(self._sub_font).height() + 14
        self.setFixedHeight(max(48, height))
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def nextCheckState(self) -> None:  # noqa: N802
        self.setChecked(True)                            # pressing the chosen row keeps it chosen

    def set_texts(self, title: str, subtitle: str, role: str = "") -> None:
        """role: "" | live | danger | warn for the word below."""
        if (title, subtitle, role) != (self.text(), self._subtitle, self._role):
            self.setText(title)
            self._subtitle, self._role = subtitle, role
            self.setAccessibleName(f"{title}, {subtitle}")
            self.update()

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(200, self.height())

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(120, self.height())

    def paintEvent(self, event) -> None:  # noqa: N802
        p = painter(self)
        rect = QRectF(self.rect())
        hover = self.underMouse() and self.isEnabled()
        if self.isChecked() or hover:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(theme.ROW_SELECTED if self.isChecked() else theme.ROW_HOVER))
            p.drawRoundedRect(rect, RADIUS, RADIUS)
        if keyboard_focus(self):
            draw_focus(p, rect, RADIUS - 1)
        left, width = 10.0, rect.width() - 20
        title_height = QFontMetrics(self._title_font).height()
        sub_height = QFontMetrics(self._sub_font).height() if self._subtitle else 0
        top = (rect.height() - title_height - sub_height) / 2
        p.setFont(self._title_font)
        p.setPen(QColor(theme.ON_ACCENT if self.isChecked() else theme.TEXT if self.isEnabled() else theme.TEXT_3))
        title = elided(self.text(), self._title_font, width)
        p.drawText(QRectF(left, top, width, title_height), int(Qt.AlignVCenter | Qt.AlignLeft), title)
        p.setFont(self._sub_font)
        p.setPen(QColor({"danger": theme.DANGER, "warn": theme.TEXT, "live": theme.LIVE}.get(
            self._role, theme.TEXT_2) if not self.isChecked() else theme.ON_ACCENT))
        subtitle = elided(self._subtitle, self._sub_font, width)
        p.drawText(QRectF(left, top + title_height, width, sub_height), int(Qt.AlignVCenter | Qt.AlignLeft),
                   subtitle)
        tip = "" if (title, subtitle) == (self.text(), self._subtitle) else f"{self.text()}\n{self._subtitle}"
        if plain_tip(tip) != self.toolTip():
            self.setToolTip(plain_tip(tip))


class Card(QFrame):
    """A group without a box around it; add widgets to `body`."""

    def __init__(self, parent=None, margin: int = 0, spacing: int = 10) -> None:
        super().__init__(parent)
        self.setObjectName("card")
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(margin, margin, margin, margin)
        self.body.setSpacing(spacing)


class Group(QFrame):
    """Rows that belong together on one surface; `add` puts a thin line between them."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("group")
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(14, 3, 14, 3)
        self.body.setSpacing(0)

    def add(self, widget: QWidget) -> None:
        if self.body.count():
            self.body.addWidget(Divider())
        self.body.addWidget(widget)


class Divider(QFrame):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("divider")
        self.setFixedHeight(1)


class Notice(QFrame):
    """Inline message; hidden until show_message."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("notice")
        self._callback: Optional[Callable[[], None]] = None
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 6, 0, 6)
        layout.setSpacing(10)
        self._icon = Icon(theme.G_WARNING, 14)
        self._title = Label("", points=theme.BODY, weight=QFont.DemiBold, wrap=True)
        self._text = Label("", points=theme.BODY, wrap=True)
        texts = QVBoxLayout()
        texts.setSpacing(1)
        texts.addWidget(self._title)
        texts.addWidget(self._text)
        self._button = Button("", on_click=self._clicked)
        layout.addWidget(self._icon)
        layout.addLayout(texts, 1)
        layout.addWidget(self._button)
        self.hide()

    def _clicked(self) -> None:
        if self._callback:
            self._callback()

    def show_message(self, kind: str, text: str, action: str = "",
                     callback: Optional[Callable[[], None]] = None, title: str = "") -> None:
        """kind: info | warn | error"""
        self._callback = callback
        self._icon.set_glyph(theme.G_WARNING, "danger" if kind == "error" else "secondary")
        self._icon.setVisible(kind != "info")
        self._title.setText(title)
        self._title.setVisible(bool(title))
        self._text.setText(text)
        self._text.setVisible(bool(text))
        self._button.setText(action)
        self._button.setVisible(bool(action))
        self.setAccessibleName(f"{title} {text}".strip())
        set_property(self, "kind", kind)
        self.show()

    def set_action_enabled(self, enabled: bool) -> None:
        self._button.setEnabled(enabled)

    def clear(self) -> None:
        self.hide()


InfoBar = Notice                                         # its name in 1.x


# --------------------------------------------------------------------------- layout
class FlowLayout(QLayout):
    def __init__(self, parent=None, spacing: int = 8) -> None:
        super().__init__(parent)
        self._items = []
        self.setContentsMargins(0, 0, 0, 0)
        self.setSpacing(spacing)

    def addItem(self, item) -> None:  # noqa: N802
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int):  # noqa: N802
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index: int):  # noqa: N802
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def expandingDirections(self):  # noqa: N802
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:  # noqa: N802
        return True

    def heightForWidth(self, width: int) -> int:  # noqa: N802
        return self._arrange(QRect(0, 0, width, 0), False)

    def setGeometry(self, rect: QRect) -> None:  # noqa: N802
        super().setGeometry(rect)
        self._arrange(rect, True)

    def sizeHint(self) -> QSize:  # noqa: N802
        return self.minimumSize()

    def minimumSize(self) -> QSize:  # noqa: N802
        size = QSize()
        for item in self._items:
            if not item.isEmpty():
                size = size.expandedTo(item.sizeHint())
        return size

    def _arrange(self, rect: QRect, move: bool) -> int:
        x, y, line = rect.x(), rect.y(), 0
        for item in self._items:
            if item.isEmpty():                           # hidden
                continue
            size = item.sizeHint()
            if line and x + size.width() > rect.right() + 1:
                x, y, line = rect.x(), y + line + self.spacing(), 0
            if move:
                item.setGeometry(QRect(QPoint(x, y), size))
            x += size.width() + self.spacing()
            line = max(line, size.height())
        return y + line - rect.y()


class FlowBox(QWidget):
    """Asks for exactly the height its rows need at the width it has."""

    def __init__(self, parent=None, spacing: int = 8) -> None:
        super().__init__(parent)
        self._flow = FlowLayout(self, spacing)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def add(self, widget: QWidget) -> None:
        self._flow.addWidget(widget)

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(self._flow.minimumSize().width(), self._flow.heightForWidth(max(self.width(), 100)))

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return self.sizeHint()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if event.size().width() != event.oldSize().width():
            self.updateGeometry()


class ScrollPage(QScrollArea):
    """Add widgets to `body`; `width` limits how wide lines get in a large window (0 = no limit)."""

    def __init__(self, parent=None, margin: int = 16, spacing: int = 10, width: int = 0) -> None:
        super().__init__(parent)
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setFocusPolicy(Qt.NoFocus)
        holder = QWidget()
        holder.setObjectName("scrollbody")
        self._margins = row = QHBoxLayout(holder)
        self.set_margins(margin, margin, margin, margin)
        self.verticalScrollBar().rangeChanged.connect(lambda _low, _high: self._make_room())
        column = QWidget()
        if width:
            column.setMaximumWidth(width)
        row.addWidget(column, 1, Qt.AlignTop if not width else Qt.Alignment())
        if width:
            row.addStretch(0)
        self.body = QVBoxLayout(column)
        self.body.setContentsMargins(0, 0, 0, 0)
        self.body.setSpacing(spacing)
        self.setWidget(holder)

    def set_margins(self, left: int, top: int, right: int, bottom: int) -> None:
        self._right = right
        self._margins.setContentsMargins(left, top, right, bottom)
        self._make_room()

    def _make_room(self) -> None:
        """The scroll bar uses the right margin, so the content keeps its place when it appears."""
        bar = self.verticalScrollBar()
        margins = self._margins.contentsMargins()
        right = max(0, self._right - bar.sizeHint().width()) if bar.maximum() > bar.minimum() else self._right
        if margins.right() != right:
            margins.setRight(right)
            self._margins.setContentsMargins(margins)


# --------------------------------------------------------------------------- questions
def ask(parent, title: str, text: str, yes: str, no: str = "Cancel", danger: bool = False) -> bool:
    dialog = QDialog(parent)
    dialog.setWindowTitle("AirBridge")
    dialog.setMinimumWidth(380)
    layout = QVBoxLayout(dialog)
    layout.setContentsMargins(22, 20, 22, 18)
    layout.setSpacing(10)
    layout.addWidget(Heading(title))
    layout.addWidget(Label(text, "secondary", wrap=True))
    layout.addSpacing(8)
    row = QHBoxLayout()
    row.addStretch(1)
    cancel = Button(no, on_click=dialog.reject)
    confirm = Button(yes, "danger" if danger else "primary", on_click=dialog.accept)
    row.addWidget(cancel)
    row.addWidget(confirm)
    layout.addLayout(row)
    (cancel if danger else confirm).setFocus()
    theme.apply_chrome(dialog, theme.BG)
    return dialog.exec() == QDialog.Accepted
