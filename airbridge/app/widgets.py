"""Custom-painted controls for the AirBridge window.

    StageView         the hero: a live picture of what is (or would be) on the TV
    Segmented         a sliding segmented picker (replaces drop-downs for 2-3 choices)
    DeviceButton      "send to" target with icon, name, state and a chevron
    DisclosureButton  one-line summary row that expands a settings panel
    InfoBar           inline notice with an optional action button
"""
from __future__ import annotations

import math
import time
from typing import Callable, Optional, Sequence, Tuple

from PySide6.QtCore import QEasingCurve, QPointF, QRectF, QSize, Qt, QTimer, QVariantAnimation, Signal
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QImage, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QAbstractButton, QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QWidget

from airbridge.app import theme
from airbridge.displays import grab_thumbnail, list_monitors


def _aligned(rect: QRectF) -> QRectF:
    """Snap to half pixels so 1 px strokes stay crisp."""
    return QRectF(math.floor(rect.left()) + 0.5, math.floor(rect.top()) + 0.5,
                  math.floor(rect.width()) - 1, math.floor(rect.height()) - 1)


# --------------------------------------------------------------------------- Segmented
class Segmented(QWidget):
    changed = Signal(object)

    def __init__(self, options: Sequence[Tuple[str, object]], parent=None, height: int = 34) -> None:
        super().__init__(parent)
        self._options = list(options)
        self._index = 0
        self._pos = 0.0
        self._hover = -1
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(170)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)
        self._anim.valueChanged.connect(self._animate)
        self._font = theme.font(9.5)
        self._font_selected = theme.font(9.5, QFont.DemiBold)
        self.setFixedHeight(height)
        self.setMouseTracking(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def sizeHint(self) -> QSize:  # noqa: N802
        metrics = QFontMetricsF(self._font_selected)
        width = sum(metrics.horizontalAdvance(label) + 30 for label, _ in self._options) + 6
        return QSize(int(width), self.height())

    def value(self):
        return self._options[self._index][1]

    def set_value(self, value, animate: bool = False) -> None:
        for index, (_, option) in enumerate(self._options):
            if option == value:
                self._select(index, animate)
                return

    def _select(self, index: int, animate: bool) -> None:
        self._index = index
        self._anim.stop()
        if animate and self.isVisible():
            self._anim.setStartValue(float(self._pos))
            self._anim.setEndValue(float(index))
            self._anim.start()
        else:
            self._pos = float(index)
        self.update()

    def _animate(self, value) -> None:
        self._pos = float(value)
        self.update()

    def _segment_width(self) -> float:
        return (self.width() - 6) / max(1, len(self._options))

    def _index_at(self, x: float) -> int:
        return max(0, min(len(self._options) - 1, int((x - 3) // self._segment_width())))

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() != Qt.LeftButton or not self.isEnabled():
            return
        index = self._index_at(event.position().x())
        if index != self._index:
            self._select(index, True)
            self.changed.emit(self.value())

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        hover = self._index_at(event.position().x())
        if hover != self._hover:
            self._hover = hover
            self.update()

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hover = -1
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        enabled = self.isEnabled()
        track = _aligned(QRectF(self.rect()))
        p.setPen(QPen(QColor(theme.STROKE), 1))
        p.setBrush(QColor(theme.SURFACE))
        p.drawRoundedRect(track, 9, 9)

        width = self._segment_width()
        thumb = QRectF(3 + self._pos * width, 3, width, self.height() - 6)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(theme.SURFACE_ACTIVE if enabled else theme.SURFACE_HOVER))
        p.drawRoundedRect(thumb, 6.5, 6.5)

        for index, (label, _) in enumerate(self._options):
            rect = QRectF(3 + index * width, 0, width, self.height())
            selected = index == self._index
            if not enabled:
                colour = theme.TEXT_3 if not selected else theme.TEXT_2
            elif selected or index == self._hover:
                colour = theme.TEXT
            else:
                colour = theme.TEXT_2
            p.setFont(self._font_selected if selected else self._font)
            p.setPen(QColor(colour))
            p.drawText(rect, Qt.AlignCenter, label)
        p.end()


# --------------------------------------------------------------------------- StageView
class StageView(QWidget):
    """Shows the picture the TV gets: one screen when mirroring, two when extending."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._mode = "mirror"
        self._state = "idle"                 # idle | busy | live | error
        self._main_screen = ""               # device name of the PC display
        self._extra_screen = ""              # device name of the virtual display (extend, live)
        self._main_pix: Optional[QPixmap] = None
        self._extra_pix: Optional[QPixmap] = None
        self._pc_label = "This PC"
        self._tv_label = "TV"
        self._waiting = False                # live, but nobody is watching yet (Moonlight)
        self._grab_timer = QTimer(self)
        self._grab_timer.timeout.connect(self._grab)
        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(33)
        self._anim_timer.timeout.connect(self.update)
        self.setMinimumWidth(364)
        self.setFixedHeight(self.MIRROR_HEIGHT)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    MIRROR_HEIGHT = 206          # one 16:9 screen across the full width
    EXTEND_HEIGHT = 132          # two half-width screens plus their captions

    # ---- configuration
    def set_mode(self, mode: str) -> None:
        if mode != self._mode:
            self._mode = mode
            self.setFixedHeight(self.EXTEND_HEIGHT if mode == "extend" else self.MIRROR_HEIGHT)
            self.update()

    def set_state(self, state: str) -> None:
        if state == self._state:
            return
        self._state = state
        if state != "live":
            self._extra_pix = None
        self._retime()
        self._grab()

    def set_waiting(self, waiting: bool) -> None:
        """While live: the extra screen exists, but no device shows it yet."""
        if waiting != self._waiting:
            self._waiting = waiting
            self.update()

    def set_screens(self, main: str, extra: str = "") -> None:
        """Device names (\\\\.\\DISPLAYn) of the PC display and, when extending, the extra one."""
        if (main, extra) != (self._main_screen, self._extra_screen):
            self._main_screen, self._extra_screen = main, extra
            self._grab()

    def set_labels(self, pc: str, tv: str) -> None:
        self._pc_label, self._tv_label = pc, tv
        self.update()

    # ---- preview capture (a few low-resolution grabs per second at most)
    def _retime(self) -> None:
        if not self.isVisible():
            self._grab_timer.stop()
            self._anim_timer.stop()
            return
        self._grab_timer.start(1000 if self._state == "live" else 1500)
        if self._state in ("busy", "live"):
            self._anim_timer.start()
        else:
            self._anim_timer.stop()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._retime()
        self._grab()

    def hideEvent(self, event) -> None:  # noqa: N802
        super().hideEvent(event)
        self._grab_timer.stop()
        self._anim_timer.stop()

    @staticmethod
    def _shot(monitor) -> Optional[QPixmap]:
        try:
            shot = grab_thumbnail(monitor.x, monitor.y, monitor.width, monitor.height, 760)
        except Exception:  # noqa: BLE001
            return None
        if shot is None:
            return None
        data, width, height = shot
        image = QImage(data, width, height, width * 4, QImage.Format_RGB32)
        return QPixmap.fromImage(image.copy())

    def _grab(self) -> None:
        if not self.isVisible():
            return
        try:
            monitors = list_monitors()
        except Exception:  # noqa: BLE001
            return
        by_name = {monitor.device.lower(): monitor for monitor in monitors}
        main = by_name.get(self._main_screen.lower()) or next((m for m in monitors if m.primary), None)
        if main is not None:
            self._main_pix = self._shot(main) or self._main_pix
        if self._state == "live" and self._extra_screen:
            extra = by_name.get(self._extra_screen.lower())
            if extra is not None:
                self._extra_pix = self._shot(extra) or self._extra_pix
        self.update()

    # ---- painting
    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        area = QRectF(self.rect())
        if self._mode == "extend":
            self._paint_extend(p, area)
        else:
            self._paint_mirror(p, area)
        p.end()

    def _paint_mirror(self, p: QPainter, area: QRectF) -> None:
        height = min(area.height(), area.width() * 9 / 16)
        width = height * 16 / 9
        screen = _aligned(QRectF(area.center().x() - width / 2, area.top(), width, height))
        live = self._state == "live"
        self._draw_screen(p, screen, self._main_pix, 0.0 if live else 0.5)
        if live:
            self._chip(p, screen, "LIVE", theme.LIVE, pulse=True)
        elif self._state == "busy":
            self._chip(p, screen, "CONNECTING", theme.ACCENT)
            self._busy_bar(p, screen)
        else:
            self._chip(p, screen, "PREVIEW", None)

    def _paint_extend(self, p: QPainter, area: QRectF) -> None:
        gap, caption = 12.0, 24.0
        width = (area.width() - gap) / 2
        height = width * 9 / 16
        top = area.top() + max(0.0, (area.height() - height - caption) / 2)
        left = _aligned(QRectF(area.left(), top, width, height))
        right = _aligned(QRectF(area.left() + width + gap, top, width, height))
        live = self._state == "live"

        self._draw_screen(p, left, self._main_pix, 0.35)
        if live and self._extra_pix is not None:
            self._draw_screen(p, right, self._extra_pix, 0.35 if self._waiting else 0.0)
            if self._waiting:
                self._chip(p, right, "READY", theme.ACCENT)
            else:
                self._chip(p, right, "LIVE", theme.LIVE, pulse=True)
        else:
            path = QPainterPath()
            path.addRoundedRect(right, 10, 10)
            p.setBrush(QColor(theme.SURFACE))
            p.setPen(QPen(QColor(theme.TEXT_3), 1.2, Qt.DashLine))
            p.drawPath(path)
            if live and self._waiting:
                self._chip(p, right, "READY", theme.ACCENT)
            elif live:
                self._chip(p, right, "LIVE", theme.LIVE, pulse=True)
            elif self._state == "busy":
                self._chip(p, right, "CONNECTING", theme.ACCENT)
                self._busy_bar(p, right)
            else:
                p.setFont(theme.icon_font(18))
                p.setPen(QColor(theme.TEXT_3))
                p.drawText(right, Qt.AlignCenter, theme.G_ADD)

        p.setFont(theme.font(8.5))
        p.setPen(QColor(theme.TEXT_2))
        p.drawText(QRectF(left.left(), left.bottom() + 7, left.width(), 16), Qt.AlignHCenter, self._pc_label)
        p.setPen(QColor(theme.TEXT if live else theme.TEXT_2))
        p.drawText(QRectF(right.left(), right.bottom() + 7, right.width(), 16), Qt.AlignHCenter,
                   self._tv_label)

    def _draw_screen(self, p: QPainter, rect: QRectF, pixmap: Optional[QPixmap], dim: float) -> None:
        path = QPainterPath()
        path.addRoundedRect(rect, 10, 10)
        p.save()
        p.setClipPath(path)
        p.fillRect(rect, QColor("#09090a"))
        if pixmap is not None and not pixmap.isNull():
            scale = min(rect.width() / pixmap.width(), rect.height() / pixmap.height())
            w, h = pixmap.width() * scale, pixmap.height() * scale
            target = QRectF(rect.center().x() - w / 2, rect.center().y() - h / 2, w, h)
            p.drawPixmap(target, pixmap, QRectF(pixmap.rect()))
        if dim > 0:
            p.fillRect(rect, QColor(14, 14, 16, int(255 * dim)))
        p.restore()
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(255, 255, 255, 30), 1))
        p.drawPath(path)

    def _chip(self, p: QPainter, rect: QRectF, text: str, colour: Optional[str], pulse: bool = False) -> None:
        font = theme.font(7.5, QFont.Bold)
        font.setLetterSpacing(QFont.AbsoluteSpacing, 0.9)
        metrics = QFontMetricsF(font)
        text_width = metrics.horizontalAdvance(text)
        has_dot = colour is not None
        chip = QRectF(rect.left() + 10, rect.top() + 10, text_width + (28 if has_dot else 18), 21)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(8, 8, 10, 175))
        p.drawRoundedRect(chip, 10.5, 10.5)
        x = chip.left() + 9
        if has_dot:
            dot = QColor(colour)
            if pulse:
                wave = 0.5 + 0.5 * math.sin(time.monotonic() * 2 * math.pi / 1.6)
                dot.setAlphaF(0.45 + 0.55 * wave)
            p.setBrush(dot)
            p.drawEllipse(QPointF(x + 3, chip.center().y()), 3.3, 3.3)
            x += 11
        p.setFont(font)
        p.setPen(QColor(theme.TEXT if has_dot else theme.TEXT_2))
        p.drawText(QRectF(x, chip.top(), text_width + 4, chip.height()), Qt.AlignVCenter | Qt.AlignLeft, text)

    def _busy_bar(self, p: QPainter, rect: QRectF) -> None:
        track = QRectF(rect.left() + 12, rect.bottom() - 12, rect.width() - 24, 3)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(255, 255, 255, 26))
        p.drawRoundedRect(track, 1.5, 1.5)
        phase = (time.monotonic() % 1.3) / 1.3
        span = track.width() * 0.32
        x = track.left() - span + (track.width() + span) * phase
        segment = QRectF(max(track.left(), x), track.top(),
                         min(track.right(), x + span) - max(track.left(), x), track.height())
        if segment.width() > 0:
            p.setBrush(QColor(theme.ACCENT))
            p.drawRoundedRect(segment, 1.5, 1.5)


# --------------------------------------------------------------------------- row buttons
class _RowButton(QAbstractButton):
    def __init__(self, height: int, parent=None) -> None:
        super().__init__(parent)
        self._hover = False
        self.setFixedHeight(height)
        self.setCursor(Qt.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hover = True
        self.update()

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hover = False
        self.update()

    def _paint_background(self, p: QPainter) -> QRectF:
        rect = _aligned(QRectF(self.rect()))
        if not self.isEnabled():
            fill = theme.SURFACE
        elif self.isDown():
            fill = theme.BG
        else:
            fill = theme.SURFACE_HOVER if self._hover else theme.SURFACE
        p.setPen(QPen(QColor(theme.STROKE), 1))
        p.setBrush(QColor(fill))
        p.drawRoundedRect(rect, 9, 9)
        return rect


class DeviceButton(_RowButton):
    """The "send to" target: icon tile, name, one line of state, chevron."""

    def __init__(self, parent=None) -> None:
        super().__init__(58, parent)
        self._title = ""
        self._subtitle = ""
        self._attention = False

    def set_texts(self, title: str, subtitle: str, attention: bool = False) -> None:
        self._title, self._subtitle, self._attention = title, subtitle, attention
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        rect = self._paint_background(p)
        enabled = self.isEnabled()

        tile = QRectF(rect.left() + 11, rect.center().y() - 18, 36, 36)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(theme.SURFACE_ACTIVE))
        p.drawRoundedRect(tile, 8, 8)
        p.setFont(theme.icon_font(18))
        p.setPen(QColor(theme.TEXT if enabled else theme.TEXT_3))
        p.drawText(tile, Qt.AlignCenter, theme.G_TV)

        text_left = tile.right() + 12
        text_width = rect.right() - 34 - text_left
        title_font = theme.font(10.5, QFont.DemiBold)
        p.setFont(title_font)
        p.setPen(QColor(theme.TEXT if enabled else theme.TEXT_2))
        title = QFontMetricsF(title_font).elidedText(self._title, Qt.ElideRight, text_width)
        p.drawText(QRectF(text_left, rect.top() + 10, text_width, 20), Qt.AlignVCenter | Qt.AlignLeft, title)
        sub_font = theme.font(9)
        p.setFont(sub_font)
        p.setPen(QColor(theme.WARN if self._attention else theme.TEXT_2))
        subtitle = QFontMetricsF(sub_font).elidedText(self._subtitle, Qt.ElideRight, text_width)
        p.drawText(QRectF(text_left, rect.top() + 29, text_width, 18), Qt.AlignVCenter | Qt.AlignLeft, subtitle)

        p.setFont(theme.icon_font(11))
        p.setPen(QColor(theme.TEXT_3))
        p.drawText(QRectF(rect.right() - 30, rect.top(), 20, rect.height()), Qt.AlignCenter, theme.G_CHEVRON_DOWN)
        p.end()


class DisclosureButton(_RowButton):
    """One-line row: label on the left, current summary and a chevron on the right."""

    def __init__(self, label: str, parent=None) -> None:
        super().__init__(40, parent)
        self._label = label
        self._summary = ""
        self._open = False

    def set_summary(self, summary: str) -> None:
        self._summary = summary
        self.update()

    def set_open(self, is_open: bool) -> None:
        self._open = is_open
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        rect = self._paint_background(p)
        enabled = self.isEnabled()
        p.setFont(theme.font(10))
        p.setPen(QColor(theme.TEXT if enabled else theme.TEXT_3))
        p.drawText(QRectF(rect.left() + 14, rect.top(), 120, rect.height()), Qt.AlignVCenter | Qt.AlignLeft,
                   self._label)
        p.setFont(theme.font(9.5))
        p.setPen(QColor(theme.TEXT_2 if enabled else theme.TEXT_3))
        p.drawText(QRectF(rect.left() + 90, rect.top(), rect.width() - 90 - 34, rect.height()),
                   Qt.AlignVCenter | Qt.AlignRight, "" if self._open else self._summary)
        p.setFont(theme.icon_font(11))
        p.setPen(QColor(theme.TEXT_3))
        p.drawText(QRectF(rect.right() - 30, rect.top(), 20, rect.height()), Qt.AlignCenter,
                   theme.G_CHEVRON_DOWN if self._open else theme.G_CHEVRON_RIGHT)
        p.end()


# --------------------------------------------------------------------------- InfoBar
class InfoBar(QFrame):
    """Inline notice (info / warn / error) with an optional action button."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("infobar")
        self._callback: Optional[Callable[[], None]] = None
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 9, 10, 9)
        layout.setSpacing(10)
        self._icon = QLabel()
        self._icon.setFont(theme.icon_font(15))
        self._icon.setFixedWidth(18)
        self._icon.setAlignment(Qt.AlignTop | Qt.AlignHCenter)
        self._text = QLabel()
        self._text.setWordWrap(True)
        self._button = QPushButton()
        self._button.setObjectName("accent")
        self._button.setCursor(Qt.PointingHandCursor)
        self._button.clicked.connect(self._clicked)
        layout.addWidget(self._icon, 0, Qt.AlignTop)
        layout.addWidget(self._text, 1)
        layout.addWidget(self._button, 0, Qt.AlignVCenter)
        self.hide()

    def _clicked(self) -> None:
        if self._callback:
            self._callback()

    def show_message(self, kind: str, text: str, action: str = "",
                     callback: Optional[Callable[[], None]] = None) -> None:
        colour = {"warn": theme.WARN, "error": theme.LIVE}.get(kind, theme.TEXT_2)
        self._icon.setText(theme.G_INFO if kind == "info" else theme.G_WARNING)
        self._icon.setStyleSheet(f"color: {colour}; background: transparent;")
        self._text.setText(text)
        self._callback = callback
        self._button.setVisible(bool(action))
        self._button.setText(action)
        self.setProperty("kind", kind)
        self.style().unpolish(self)
        self.style().polish(self)
        self.show()

    def set_action_enabled(self, enabled: bool) -> None:
        self._button.setEnabled(enabled)

    def clear(self) -> None:
        self.hide()
