"""Look and feel: a dark and a light colour set, system fonts, icon glyphs and matching window chrome.

Colours are module attributes (theme.TEXT, theme.SURFACE, ...) that `apply` replaces, so read them
when painting and never keep a copy.  `theme.changed` fires after a change; stylesheets update by themselves.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import winreg

from PySide6.QtCore import QObject, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QGuiApplication,
    QIcon,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPixmap,
)

from airbridge import text

SYSTEM, LIGHT, DARK = "system", "light", "dark"

# Greys as in System Settings on a Mac, blue for the main action, green for what is on or connected.
_DARK = dict(
    BG="#242426",               # window, title bar, tabs
    SIDEBAR="#2b2b2e",          # device list
    GROUP="#303033",            # rows that belong together
    SURFACE="#434347",          # buttons, drop-downs
    SURFACE_HOVER="#4d4d52",
    TRACK="#3d3d41",            # behind a segmented control
    SURFACE_ACTIVE="#6a6a70",   # its chosen part
    ROW_HOVER="#37373b",
    ROW_SELECTED="#0068d6",
    MENU="#38383c",
    STROKE="#424246",           # separators
    STROKE_STRONG="#7c7c83",    # outlines of text fields
    TEXT="#f5f5f7",
    TEXT_2="#bcbcc2",
    TEXT_3="#9b9ba2",
    ACCENT="#0071e3",
    ACCENT_HOVER="#1a80ea",
    ACCENT_PRESSED="#0062c4",
    ON_ACCENT="#ffffff",
    RING="#4da3ff",             # keyboard focus
    SWITCH_ON="#30c553",
    SWITCH_OFF="#5f5f65",
    LIVE="#3fd163",             # the word "Connected"
    DANGER="#ff7f78",           # text of errors
    DESK="#1d1d1f",
    SCREEN="#4a4a4f",           # a screen that shows something
    SCREEN_PC="#38383c",        # a real monitor
)
_LIGHT = dict(
    BG="#f2f2f5",
    SIDEBAR="#e9e9ed",
    GROUP="#ffffff",
    SURFACE="#dcdce2",
    SURFACE_HOVER="#d1d1d8",
    TRACK="#e9e9ed",
    SURFACE_ACTIVE="#ffffff",
    ROW_HOVER="#dfdfe4",
    ROW_SELECTED="#0071e3",
    MENU="#ffffff",
    STROKE="#e3e3e8",
    STROKE_STRONG="#8a8a91",
    TEXT="#1d1d1f",
    TEXT_2="#5f5f65",
    TEXT_3="#6a6a70",
    ACCENT="#0071e3",
    ACCENT_HOVER="#0066cc",
    ACCENT_PRESSED="#0058b0",
    ON_ACCENT="#ffffff",
    RING="#0071e3",
    SWITCH_ON="#34c759",
    SWITCH_OFF="#b4b4bb",
    LIVE="#187532",
    DANGER="#c4271d",
    DESK="#e4e4e9",
    SCREEN="#ffffff",
    SCREEN_PC="#dadae0",
)
globals().update(_DARK)
mode = SYSTEM                   # what was asked for
dark = True                     # what is shown

UI_FAMILIES = ["Segoe UI Variable Text", "Segoe UI"]
DISPLAY_FAMILIES = ["Segoe UI Variable Display", "Segoe UI"]
# Segoe has none of these letters.  Named here because many characters look different in Japanese and in Chinese,
# and a Windows in another language would pick either.
_FAMILIES_OF = {"ja": ["Yu Gothic UI", "Meiryo UI"], "ko": ["Malgun Gothic"], "zh-Hans": ["Microsoft YaHei UI"]}
ICON_FAMILIES = ["Segoe Fluent Icons", "Segoe MDL2 Assets"]

# ---- text sizes in points (96 dpi: 9 = 12 px, 10.5 = 14 px, 12 = 16 px, 15 = 20 px)
SMALL, BODY, TITLE, LARGE = 9.0, 10.5, 12.0, 15.0

# ---- icon glyphs (Segoe Fluent Icons)
G_TV = "\ue7f4"
G_CHEVRON_DOWN = "\ue70d"
G_CHEVRON_UP = "\ue70e"
G_CHEVRON_RIGHT = "\ue76c"
G_CHECK = "\ue73e"
G_CLOSE = "\ue711"
G_REFRESH = "\ue72c"
G_ADD = "\ue710"
G_INFO = "\ue946"
G_WARNING = "\ue7ba"
G_STOP = "\ue71a"
G_PAUSE = "\ue769"
G_PLAY = "\ue768"
G_MORE = "\ue712"
G_SETTINGS = "\ue713"
G_EDIT = "\ue70f"
G_DELETE = "\ue74d"
G_COPY = "\ue8c8"
G_LINK = "\ue71b"
G_DOWNLOAD = "\ue896"


class _Notifier(QObject):
    changed = Signal()


_notifier = _Notifier()
changed = _notifier.changed


def windows_is_dark() -> bool:
    """What the person chose for apps in Windows Settings > Personalisation > Colours."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
            return not winreg.QueryValueEx(key, "AppsUseLightTheme")[0]
    except OSError:
        return False


def font(points: float = BODY, weight: QFont.Weight = QFont.Normal, display: bool = False) -> QFont:
    f = QFont()
    f.setFamilies([*(DISPLAY_FAMILIES if display else UI_FAMILIES), *_FAMILIES_OF.get(text.language(), [])])
    f.setPointSizeF(points)
    f.setWeight(weight)
    return f


def icon_font(pixels: int) -> QFont:
    f = QFont()
    f.setFamilies(ICON_FAMILIES)
    f.setPixelSize(pixels)
    return f


# --------------------------------------------------------------------------- app mark
_BADGES = {"streaming": "#34c759", "busy": "#ff9f0a", "error": "#ff3b30"}
_TILE_FROM = 48                 # below this the two screens fill the picture, without the white tile


def draw_icon(size: int, state: str = "idle", square: bool = False) -> QPixmap:
    """Two screens, one over the other.  ``state`` adds a coloured dot; ``square``: corners not rounded (iPad)."""
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.transparent)
    p = QPainter(pixmap)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setPen(Qt.NoPen)
    p.save()
    if size >= _TILE_FROM or square:
        p.scale(size / 1024, size / 1024)
        p.setBrush(QColor("#ffffff"))
        corner = 0 if square else 230
        p.drawRoundedRect(QRectF(0, 0, 1024, 1024), corner, corner)
    else:
        p.scale(size / 772, size / 772)                  # the screens alone are 772 x 588
        p.translate(-126, -226 + (772 - 588) / 2)
    back, front = QPainterPath(), QPainterPath()
    back.addRoundedRect(QRectF(126, 226, 640, 432), 58, 58)
    front.addRoundedRect(QRectF(560, 388, 338, 426), 58, 58)
    p.fillPath(back, QColor("#0a74f0"))
    p.fillPath(front, QColor("#66b6ff"))
    p.fillPath(back.intersected(front), QColor("#0a3f92"))
    p.restore()
    if state in _BADGES:
        dot = size * 0.46
        area = QRectF(0, size - dot, dot, dot)
        p.setCompositionMode(QPainter.CompositionMode_Clear)
        p.setBrush(QColor("#000000"))                   # cuts a gap around the dot
        p.drawEllipse(area.adjusted(-size * 0.07, -size * 0.07, size * 0.07, size * 0.07))
        p.setCompositionMode(QPainter.CompositionMode_SourceOver)
        p.setBrush(QColor(_BADGES[state]))
        p.drawEllipse(area)
    p.end()
    return pixmap


def make_icon(state: str = "idle") -> QIcon:
    icon = QIcon()
    for size in (16, 20, 24, 32, 40, 48, 64, 128, 256):
        icon.addPixmap(draw_icon(size, state))
    return icon


# --------------------------------------------------------------------------- window chrome
def _colorref(color: str) -> int:
    c = QColor(color)
    return (c.blue() << 16) | (c.green() << 8) | c.red()


def apply_chrome(widget, color: str = "") -> None:
    """Title bar in the colour of what is below it (default: the window), so both read as one."""
    if QGuiApplication.platformName() != "windows":
        return
    try:
        hwnd = wt.HWND(int(widget.winId()))
        dwm = ctypes.windll.dwmapi

        def set_attribute(attribute: int, value: int) -> None:
            data = ctypes.c_int(value)
            dwm.DwmSetWindowAttribute(hwnd, attribute, ctypes.byref(data), ctypes.sizeof(data))

        set_attribute(20, int(dark))                    # DWMWA_USE_IMMERSIVE_DARK_MODE
        set_attribute(35, _colorref(color or BG))      # DWMWA_CAPTION_COLOR
        set_attribute(34, _colorref(STROKE))            # DWMWA_BORDER_COLOR
        set_attribute(36, _colorref(TEXT))              # DWMWA_TEXT_COLOR
    except Exception:  # noqa: BLE001  (older Windows: keep the default frame)
        pass


def palette() -> QPalette:
    """So that natively drawn bits (menus, scroll bars, message boxes) match."""
    pal = QPalette()
    for role, colour in (
        (QPalette.Window, BG), (QPalette.WindowText, TEXT), (QPalette.Base, SURFACE),
        (QPalette.AlternateBase, SURFACE_HOVER), (QPalette.Text, TEXT), (QPalette.Button, SURFACE),
        (QPalette.ButtonText, TEXT), (QPalette.Highlight, ACCENT), (QPalette.HighlightedText, ON_ACCENT),
        (QPalette.PlaceholderText, TEXT_3), (QPalette.ToolTipBase, SURFACE), (QPalette.ToolTipText, TEXT),
        (QPalette.Light, SURFACE_ACTIVE), (QPalette.Mid, STROKE), (QPalette.Dark, STROKE_STRONG),
        (QPalette.Link, RING), (QPalette.LinkVisited, RING),
    ):
        pal.setColor(role, QColor(colour))
    for role in (QPalette.Text, QPalette.WindowText, QPalette.ButtonText):
        pal.setColor(QPalette.Disabled, role, QColor(TEXT_3))
    return pal


def apply(new_mode: str = SYSTEM) -> None:
    """Show the dark or light colours ("system": as Windows does).  Call on the UI thread."""
    global mode, dark
    mode = new_mode if new_mode in (LIGHT, DARK) else SYSTEM
    dark = windows_is_dark() if mode == SYSTEM else mode == DARK
    globals().update(_DARK if dark else _LIGHT)
    app = QGuiApplication.instance()
    if app is not None:
        app.setPalette(palette())
        app.setStyleSheet(stylesheet())
    changed.emit()


def _windows_changed(*_args) -> None:
    if mode == SYSTEM and windows_is_dark() != dark:
        apply(SYSTEM)


def configure(app, new_mode: str = SYSTEM) -> None:
    """Style, colours, fonts and icon of the QApplication; follows Windows while the mode is "system"."""
    app.setStyle("Fusion")
    app.setFont(font())
    app.setWindowIcon(make_icon())
    app.styleHints().colorSchemeChanged.connect(_windows_changed)
    apply(new_mode)


def _glyph_file(kind: str, colour: str) -> str:
    """Small drawings for stylesheets, which need an image file: "check" or "down"."""
    from airbridge.paths import APP_DIR

    cache = APP_DIR / "cache"
    path = cache / f"{kind}-{colour.lstrip('#')}.png"
    try:
        cache.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            pixmap = QPixmap(32, 32)
            pixmap.fill(Qt.transparent)
            p = QPainter(pixmap)
            p.setRenderHint(QPainter.Antialiasing, True)
            p.setPen(QPen(QColor(colour), 4.0, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            p.drawPolyline([QPointF(7, 17), QPointF(13, 23), QPointF(25, 10)] if kind == "check"
                           else [QPointF(6, 12), QPointF(16, 21), QPointF(26, 12)])
            p.end()
            pixmap.save(str(path), "PNG")
    except OSError:
        return ""
    return path.as_posix()


# --------------------------------------------------------------------------- stylesheet
def stylesheet() -> str:
    """Only what is not painted by widgets.py.  No fonts here: they would override setFont."""
    return f"""
    QToolTip {{ background: {MENU}; color: {TEXT}; border: 1px solid {STROKE}; padding: 5px 8px; }}
    QLabel {{ background: transparent; }}
    QLabel[role="secondary"] {{ color: {TEXT_2}; }}
    QLabel[role="tertiary"] {{ color: {TEXT_3}; }}
    QLabel[role="danger"] {{ color: {DANGER}; }}
    QLabel[role="warn"] {{ color: {TEXT}; }}
    QLabel[role="live"] {{ color: {LIVE}; }}
    QLabel[role="accent"] {{ color: {ACCENT}; }}

    QFrame#tabbar {{ background: {BG}; border-bottom: 1px solid {STROKE}; }}
    QFrame#sidebar {{ background: {SIDEBAR}; border-right: 1px solid {STROKE}; }}
    QFrame#divider {{ background: {STROKE}; border: none; }}
    QFrame#notice {{ background: transparent; border: none; }}
    QFrame#group {{ background: {GROUP}; border-radius: 10px; }}

    QScrollArea, QScrollArea > QWidget > QWidget#scrollbody {{ background: transparent; border: none; }}
    QScrollBar:vertical {{ background: transparent; width: 12px; margin: 0; }}
    QScrollBar::handle:vertical {{ background: {STROKE_STRONG}; min-height: 36px; border-radius: 3px;
                                   margin: 3px 3px 3px 6px; }}
    QScrollBar::handle:vertical:hover {{ background: {TEXT_3}; }}
    QScrollBar:horizontal {{ background: transparent; height: 12px; margin: 0; }}
    QScrollBar::handle:horizontal {{ background: {STROKE_STRONG}; min-width: 36px; border-radius: 3px;
                                     margin: 6px 3px 3px 3px; }}
    QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
    QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}

    QPushButton {{ background: {SURFACE}; color: {TEXT}; border: 1px solid transparent; border-radius: 5px;
                   padding: 6px 14px; }}
    QPushButton:hover {{ background: {SURFACE_HOVER}; }}
    QPushButton:focus {{ border-color: {RING}; }}
    QPushButton:default {{ background: {ACCENT}; color: {ON_ACCENT}; font-weight: 600; }}
    QPushButton:default:hover {{ background: {ACCENT_HOVER}; }}
    QPushButton:disabled {{ color: {TEXT_3}; background: {SURFACE}; }}

    QSlider {{ background: transparent; min-height: 26px; }}
    QSlider::groove:horizontal {{ height: 4px; background: {SWITCH_OFF}; border-radius: 2px; }}
    QSlider::sub-page:horizontal {{ background: {ACCENT}; border-radius: 2px; }}
    QSlider::handle:horizontal {{ width: 18px; height: 18px; margin: -8px 0; border-radius: 10px;
                                  background: #ffffff; border: 1px solid {STROKE_STRONG}; }}
    QSlider::handle:horizontal:hover {{ background: #f2f2f5; }}
    QSlider::handle:horizontal:focus {{ border-color: {RING}; }}
    QSlider::sub-page:horizontal:disabled, QSlider::handle:horizontal:disabled {{ background: {TEXT_3}; }}

    QLineEdit, QPlainTextEdit, QTextEdit {{ background: {GROUP}; color: {TEXT};
                 border: 1px solid {STROKE_STRONG}; border-radius: 5px; padding: 5px 8px;
                 selection-background-color: {ACCENT}; selection-color: {ON_ACCENT}; }}
    QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus {{ border: 2px solid {RING}; padding: 4px 7px; }}
    QLineEdit:disabled {{ color: {TEXT_3}; border-color: {STROKE}; }}
    QComboBox {{ background: {SURFACE}; color: {TEXT}; border: 2px solid {SURFACE}; border-radius: 5px;
                 padding: 3px 8px; min-height: 22px; }}
    QComboBox:hover {{ background: {SURFACE_HOVER}; border-color: {SURFACE_HOVER}; }}
    QComboBox:focus {{ border-color: {RING}; }}
    QComboBox:disabled {{ color: {TEXT_3}; }}
    QComboBox::drop-down {{ border: none; width: 30px; }}
    QComboBox::down-arrow {{ image: url("{_glyph_file("down", TEXT_2)}"); width: 11px; height: 11px; }}
    QComboBox QAbstractItemView {{ background: {MENU}; color: {TEXT}; border: 1px solid {STROKE};
                                   padding: 4px; outline: none; selection-background-color: {ROW_SELECTED};
                                   selection-color: {ON_ACCENT}; }}
    QComboBox QAbstractItemView::item {{ min-height: 28px; padding: 0 8px; border-radius: 4px; }}
    QComboBox QAbstractItemView::item:hover, QComboBox QAbstractItemView::item:selected {{
                                   background: {ROW_SELECTED}; color: {ON_ACCENT}; }}
    QCheckBox, QRadioButton {{ spacing: 9px; background: transparent; color: {TEXT}; }}
    QCheckBox::indicator {{ width: 16px; height: 16px; border: 1px solid {STROKE_STRONG}; border-radius: 4px;
                            background: {BG}; }}
    QCheckBox::indicator:hover, QCheckBox::indicator:focus {{ border-color: {RING}; }}
    QCheckBox::indicator:checked {{ background: {ACCENT}; border-color: {ACCENT};
                                    image: url("{_glyph_file("check", ON_ACCENT)}"); }}
    QProgressBar {{ background: {SURFACE}; border: none; border-radius: 3px;
                    max-height: 6px; min-height: 6px; }}
    QProgressBar::chunk {{ background: {ACCENT}; border-radius: 3px; }}

    QMenu {{ background: {MENU}; color: {TEXT}; border: 1px solid {STROKE}; border-radius: 6px;
             padding: 4px; }}
    QMenu::item {{ padding: 6px 28px 6px 12px; border-radius: 4px; background: transparent; }}
    QMenu::item:selected {{ background: {ROW_SELECTED}; color: {ON_ACCENT}; }}
    QMenu::item:disabled {{ color: {TEXT_3}; }}
    QMenu::separator {{ height: 1px; background: {STROKE}; margin: 5px 8px; }}
    QMenu::indicator {{ width: 14px; height: 14px; margin-left: 6px; }}
    """
