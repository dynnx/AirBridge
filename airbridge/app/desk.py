"""The desk: the monitors of this PC and the extra screens, to scale, to drag where they really stand.

Geometry is in desktop pixels (main display = 0, 0) and lives in plain functions, so it can be tested
without a window.  Windows only accepts screens that touch each other: `place` finds the nearest such spot.
"""
from __future__ import annotations

import dataclasses
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from PySide6.QtCore import QEasingCurve, QPointF, QRectF, QSize, Qt, QTimer, QVariantAnimation, Signal
from PySide6.QtGui import QColor, QFontMetricsF, QPen
from PySide6.QtWidgets import QSizePolicy, QWidget

from airbridge.app import theme
from airbridge.app.widgets import draw_focus, elided, keyboard_focus, painter
from airbridge.text import tr

Rect = Tuple[int, int, int, int]                         # x, y, width, height

COMMIT_MS = 450                  # arrow keys: send the position once the person stops pressing
TRUST_S = 4.0                    # how long a dropped screen stays put while Windows rearranges


# --------------------------------------------------------------------------- geometry
def overlap(a: Rect, b: Rect) -> bool:
    return a[0] < b[0] + b[2] and b[0] < a[0] + a[2] and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]


def _slide(wanted: float, size: int, start: int, length: int, magnet: float) -> int:
    """Position along an edge: in contact with it, and lined up with it when nearly so."""
    contact = min(size, length) // 4
    value = max(start - size + contact, min(start + length - contact, wanted))
    marks = (start, start + length - size, start + (length - size) // 2)
    nearest = min(marks, key=lambda mark: abs(mark - value))
    return int(nearest if abs(nearest - value) <= magnet else round(value))


def place(wanted: Rect, others: Sequence[Rect], magnet: float = 0.0) -> Tuple[int, int]:
    """The nearest position to `wanted` that touches one of `others` and covers none of them."""
    x, y, width, height = wanted
    if not others:
        return 0, 0
    spots: List[Tuple[int, int]] = []
    for ox, oy, ow, oh in others:
        along_y, along_x = _slide(y, height, oy, oh, magnet), _slide(x, width, ox, ow, magnet)
        # beside each edge, and also at its corners in case another screen is in the way
        for ty in (along_y, oy, oy + oh - height):
            spots += [(ox + ow, ty), (ox - width, ty)]
        for tx in (along_x, ox, ox + ow - width):
            spots += [(tx, oy + oh), (tx, oy - height)]
    free = [spot for spot in spots if not any(overlap((*spot, width, height), other) for other in others)]
    if not free:                                         # cannot happen with real screens; stay safe
        return max(ox + ow for ox, _, ow, _ in others), 0
    return min(free, key=lambda spot: (spot[0] - x) ** 2 + (spot[1] - y) ** 2)


def _touching(rect: Rect, others: Sequence[Rect]) -> Tuple[Optional[Rect], str]:
    """(the screen it stands next to, on which side of it)"""
    x, y, w, h = rect
    for other in others:
        ox, oy, ow, oh = other
        beside, stacked = y < oy + oh and oy < y + h, x < ox + ow and ox < x + w
        if beside and x == ox + ow:
            return other, "right"
        if beside and x + w == ox:
            return other, "left"
        if stacked and y == oy + oh:
            return other, "below"
        if stacked and y + h == oy:
            return other, "above"
    return None, ""


def nudge(rect: Rect, others: Sequence[Rect], direction: str) -> Tuple[int, int]:
    """One arrow key press: slide along the neighbour, go round its corner, or jump across it."""
    if not others:
        return rect[0], rect[1]
    neighbour, side = _touching(rect, others)
    if neighbour is None:
        return place(rect, others)
    x, y, w, h = rect
    ox, oy, ow, oh = neighbour
    beyond = {"left": (ox - w, y), "right": (ox + ow, y),
              "above": (x, oy - h), "below": (x, oy + oh)}[direction]
    sideways = side in ("left", "right")
    if sideways == (direction in ("above", "below")):    # along the edge
        size, start, length, value = (h, oy, oh, y) if sideways else (w, ox, ow, x)
        step = max(20, length // 12) * (1 if direction in ("below", "right") else -1)
        contact = min(size, length) // 4
        target = value + step
        low, high = start - size + contact, start + length - contact
        if low <= target <= high or low < value < high:
            target = max(low, min(high, target))
            spot = (x, target) if sideways else (target, y)
        else:                                            # round the corner
            spot = beyond
            spot = ((ox + ow - w if side == "right" else ox), spot[1]) if sideways else \
                   (spot[0], (oy + oh - h if side == "below" else oy))
    elif direction == side:                              # away from it: there is nothing to stand on
        return x, y
    else:
        spot = beyond
    return place((spot[0], spot[1], w, h), others)


# --------------------------------------------------------------------------- what is shown
@dataclass
class Screen:
    """One rectangle on the desk."""
    id: str                          # device id, or the display name of a real monitor
    title: str
    rect: Rect
    subtitle: str = ""
    movable: bool = False
    connected: bool = True           # False: where the extra screen will be (dashed)


@dataclass
class _Move:
    position: Tuple[int, int]
    before: Tuple[int, int]
    until: float = field(default_factory=lambda: time.monotonic() + TRUST_S)


class _Tile(QWidget):
    """One screen.  Its size and place are set by the desk."""

    def __init__(self, desk: "Desk", screen: Screen) -> None:
        super().__init__(desk)
        self.desk, self.screen = desk, screen
        self.selected = False
        self._grab: Optional[QPointF] = None
        self._moved = False
        self.setAttribute(Qt.WA_Hover, True)

    def set_screen(self, screen: Screen) -> None:
        self.screen = screen
        self.setFocusPolicy(Qt.StrongFocus if screen.movable else Qt.NoFocus)
        self.setCursor(Qt.OpenHandCursor if screen.movable else Qt.ArrowCursor)
        name = ", ".join(part for part in (screen.title, screen.subtitle.replace("\n", ", ")) if part)
        self.setAccessibleName(name)
        self.setAccessibleDescription(tr("Use the arrow keys to move this screen") if screen.movable else "")
        self.update()

    # ---- mouse
    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and self.screen.movable:
            self._grab, self._moved = event.position(), False
            self.setCursor(Qt.ClosedHandCursor)
            self.raise_()
            self.desk.selected.emit(self.screen.id)
        else:
            event.ignore()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._grab is None:
            return
        offset = event.position() - self._grab
        if self._moved or abs(offset.x()) + abs(offset.y()) > 4:
            self._moved = True
            self.desk.drag(self, QPointF(self.pos()) + offset)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if self._grab is not None and event.button() == Qt.LeftButton:
            self._grab = None
            self.setCursor(Qt.OpenHandCursor)
            self.desk.drop(self, self._moved)

    @property
    def held(self) -> bool:
        return self._grab is not None

    # ---- keyboard
    def keyPressEvent(self, event) -> None:  # noqa: N802
        direction = {Qt.Key_Left: "left", Qt.Key_Right: "right", Qt.Key_Up: "above",
                     Qt.Key_Down: "below"}.get(Qt.Key(event.key()))
        if event.key() == Qt.Key_Escape and self.held:
            self._grab = None
            self.setCursor(Qt.OpenHandCursor)
            self.desk.drop(self, False)
        elif direction and not self.held:
            self.desk.nudge(self, direction)
        elif event.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            self.desk.selected.emit(self.screen.id)
        else:
            super().keyPressEvent(event)

    def focusInEvent(self, event) -> None:  # noqa: N802
        self.setProperty("keyboardFocus", event.reason() != Qt.MouseFocusReason)
        self.desk.selected.emit(self.screen.id)
        self.update()

    def focusOutEvent(self, event) -> None:  # noqa: N802
        self.update()

    # ---- painting
    def paintEvent(self, event) -> None:  # noqa: N802
        p = painter(self)
        rect = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        screen = self.screen
        live = screen.connected and screen.movable
        if screen.connected:
            p.setBrush(QColor(theme.SCREEN if screen.movable else theme.SCREEN_PC))
        else:
            p.setBrush(Qt.NoBrush)
        edge = (theme.RING if live else theme.TEXT_2) if self.selected else (
            theme.TEXT_3 if self.underMouse() and screen.movable else theme.STROKE_STRONG)
        p.setPen(QPen(QColor(edge), 2 if self.selected else 1))
        p.drawRoundedRect(rect, 7, 7)
        text = QColor(theme.TEXT if screen.connected else theme.TEXT_2)
        if self.hasFocus() and keyboard_focus(self):
            draw_focus(p, rect.adjusted(3, 3, -3, -3), 3)
        self._paint_text(p, rect.adjusted(6, 4, -6, -4), text)

    def _paint_text(self, p, area: QRectF, colour: QColor) -> None:
        title_font, sub_font = theme.font(theme.BODY), theme.font(theme.SMALL)
        title_height, sub_height = QFontMetricsF(title_font).height(), QFontMetricsF(sub_font).height()
        room = int((area.height() - title_height) // sub_height)
        lines = [line for line in self.screen.subtitle.split("\n") if line][:max(0, room)]
        y = area.center().y() - (title_height + sub_height * len(lines)) / 2
        p.setPen(colour)
        p.setFont(title_font)
        p.drawText(QRectF(area.left(), y, area.width(), title_height), int(Qt.AlignCenter),
                   elided(self.screen.title, title_font, area.width()))
        y += title_height
        p.setPen(QColor(theme.TEXT_2))
        p.setFont(sub_font)
        for line in lines:
            p.drawText(QRectF(area.left(), y, area.width(), sub_height), int(Qt.AlignCenter),
                       elided(line, sub_font, area.width()))
            y += sub_height


class Desk(QWidget):
    moved = Signal(str, int, int)            # device id, new x, y in desktop pixels
    selected = Signal(str)                   # device id

    HINT_SPACE = 0

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._screens: Dict[str, Screen] = {}
        self._tiles: Dict[str, _Tile] = {}
        self._moves: Dict[str, _Move] = {}
        self._reported: Dict[str, Tuple[int, int]] = {}  # as the manager last said
        self._waiting: Optional[List[Screen]] = None     # arrived while a screen was being dragged
        self._selection = ""
        self._target: Optional[QRectF] = None            # where a dragged screen will land
        self._target_position = (0, 0)
        self._scale, self._origin = 0.1, QPointF()
        self._keys: Dict[str, Tuple[int, int]] = {}      # moved with the arrow keys, not sent yet
        self._commit = QTimer(self)
        self._commit.setSingleShot(True)
        self._commit.setInterval(COMMIT_MS)
        self._commit.timeout.connect(self._send_keys)
        self._expire = QTimer(self)
        self._expire.setSingleShot(True)
        self._expire.setInterval(int(TRUST_S * 1000) + 100)
        self._expire.timeout.connect(self._forget_moves)
        self._from: Dict[str, QRectF] = {}
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(170)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)
        self._anim.valueChanged.connect(self._step)
        self.setMinimumHeight(172)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setAccessibleName(tr("Your desk"))

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(520, 220)

    # ---- content
    @property
    def dragging(self) -> bool:
        return any(tile.held for tile in self._tiles.values())

    def set_selection(self, device_id: str) -> None:
        self._selection = device_id
        for key, tile in self._tiles.items():
            if tile.selected != (key == device_id):
                tile.selected = key == device_id
                tile.update()

    def set_screens(self, screens: List[Screen]) -> None:
        if self.dragging:
            self._waiting = screens
            return
        now = time.monotonic()
        self._reported = {screen.id: screen.rect[:2] for screen in screens}
        shown: Dict[str, Screen] = {}
        for screen in screens:
            position = screen.rect[:2]
            move = self._moves.get(screen.id)
            if move is not None:
                if position == move.position or now >= move.until or position != move.before:
                    del self._moves[screen.id]           # Windows has answered (or never will)
                else:
                    position = move.position
            position = self._keys.get(screen.id, position)
            shown[screen.id] = dataclasses.replace(screen, rect=(*position, *screen.rect[2:]))
        for gone in set(self._tiles) - set(shown):
            tile = self._tiles.pop(gone)
            tile.hide()
            tile.deleteLater()
            self._moves.pop(gone, None)
            self._keys.pop(gone, None)
        same_places = {k: s.rect for k, s in shown.items()} == {k: s.rect for k, s in self._screens.items()}
        for key, screen in shown.items():
            tile = self._tiles.get(key)
            if tile is None:
                tile = self._tiles[key] = _Tile(self, screen)
                tile.selected = key == self._selection
                tile.set_screen(screen)
                tile.show()
            elif tile.screen != screen:
                tile.set_screen(screen)
        self._screens = shown
        before: QWidget = self
        for key in shown:                                # Tab reaches the screens before the panel below
            QWidget.setTabOrder(before, self._tiles[key])
            before = self._tiles[key]
        if not same_places:
            self._layout(animate=self.isVisible())
        self.update()

    def screen(self, device_id: str) -> Optional[Screen]:
        return self._screens.get(device_id)

    def _others(self, device_id: str) -> List[Rect]:
        """What a screen may stand next to: everything that exists in Windows."""
        return [screen.rect for key, screen in self._screens.items() if key != device_id and screen.connected]

    def _forget_moves(self) -> None:
        """Windows did not take a position: show where the screens really are."""
        self.set_screens([
            dataclasses.replace(screen, rect=(*self._reported.get(key, screen.rect[:2]), *screen.rect[2:]))
            for key, screen in self._screens.items()])

    # ---- layout
    def _fit(self) -> None:
        rects = [screen.rect for screen in self._screens.values()]
        if not rects:
            return
        left, top = min(r[0] for r in rects), min(r[1] for r in rects)
        right, bottom = max(r[0] + r[2] for r in rects), max(r[1] + r[3] for r in rects)
        width, height = max(1, self.width() - 48), max(1, self.height() - self.HINT_SPACE - 26)
        biggest = max(r[2] for r in rects)
        self._scale = min(width / (right - left), height / (bottom - top), self.width() * 0.42 / biggest)
        self._origin = QPointF((self.width() - (left + right) * self._scale) / 2,
                               13 + (height - (top + bottom) * self._scale) / 2)

    def _to_view(self, rect: Rect) -> QRectF:
        gap = 1.5                                        # so that neighbours do not melt into one
        return QRectF(self._origin.x() + rect[0] * self._scale + gap,
                      self._origin.y() + rect[1] * self._scale + gap,
                      rect[2] * self._scale - 2 * gap, rect[3] * self._scale - 2 * gap)

    def _layout(self, animate: bool = False) -> None:
        self._fit()
        self._anim.stop()
        self._from = {key: QRectF(tile.geometry()) for key, tile in self._tiles.items()
                      if not tile.size().isEmpty()}
        if animate:
            self._anim.start()
        else:
            self._step(1.0)

    def _step(self, progress) -> None:
        for key, tile in self._tiles.items():
            end = self._to_view(self._screens[key].rect)
            start = self._from.get(key, end)
            if start.width() < 1 or tile.property("placed") is None:
                start = end
                tile.setProperty("placed", True)
            t = float(progress)
            tile.setGeometry(QRectF(start.x() + (end.x() - start.x()) * t,
                                    start.y() + (end.y() - start.y()) * t,
                                    start.width() + (end.width() - start.width()) * t,
                                    start.height() + (end.height() - start.height()) * t).toRect())

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if not self.dragging:
            self._layout()

    # ---- moving
    def drag(self, tile: _Tile, position: QPointF) -> None:
        x = max(-tile.width() * 0.4, min(self.width() - tile.width() * 0.6, position.x()))
        y = max(-tile.height() * 0.4, min(self.height() - tile.height() * 0.6, position.y()))
        self._anim.stop()
        tile.move(round(x), round(y))
        width, height = tile.screen.rect[2:]
        wanted = (round((x - self._origin.x()) / self._scale), round((y - self._origin.y()) / self._scale),
                  width, height)
        self._target_position = place(wanted, self._others(tile.screen.id), magnet=10 / self._scale)
        self._target = self._to_view((*self._target_position, width, height))
        self.update()

    def drop(self, tile: _Tile, moved: bool) -> None:
        self._target = None
        if moved and self._target_position != tile.screen.rect[:2]:
            self._keys.pop(tile.screen.id, None)
            self._put(tile.screen.id, self._target_position)
            self._send(tile.screen.id, self._target_position)
        waiting, self._waiting = self._waiting, None
        if waiting is not None:
            self.set_screens(waiting)
        self._layout(animate=True)
        self.update()

    def nudge(self, tile: _Tile, direction: str) -> None:
        position = nudge(tile.screen.rect, self._others(tile.screen.id), direction)
        if position != tile.screen.rect[:2]:
            self._keys[tile.screen.id] = position
            self._put(tile.screen.id, position)
            self._layout(animate=True)
            self._commit.start()

    def _put(self, device_id: str, position: Tuple[int, int]) -> None:
        screen = self._screens[device_id]
        screen = dataclasses.replace(screen, rect=(*position, *screen.rect[2:]))
        self._screens[device_id] = screen
        self._tiles[device_id].set_screen(screen)

    def _send_keys(self) -> None:
        keys, self._keys = self._keys, {}
        for device_id, position in keys.items():
            if device_id in self._screens:
                self._send(device_id, position)

    def _send(self, device_id: str, position: Tuple[int, int]) -> None:
        self._moves[device_id] = _Move(position, self._reported.get(device_id, position))
        self._expire.start()
        self.moved.emit(device_id, *position)

    # ---- painting
    def paintEvent(self, event) -> None:  # noqa: N802
        p = painter(self)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(theme.DESK))
        p.drawRoundedRect(QRectF(self.rect()), 10, 10)
        if self._target is not None:
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor(theme.TEXT_3), 1))
            p.drawRoundedRect(self._target, 7, 7)
