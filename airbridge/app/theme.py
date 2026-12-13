"""Look and feel: neutral Windows 11 dark surfaces, the user's own accent colour,
system fonts and icon glyphs, and matching window chrome.  No asset files."""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import winreg

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QIcon,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPixmap,
)

# ---- surfaces and text (neutral dark, like Windows 11's own flyouts)
BG = "#1c1c1e"
SURFACE = "#262629"
SURFACE_HOVER = "#2d2d31"
SURFACE_ACTIVE = "#3b3b40"
STROKE = "#36363b"
TEXT = "#f4f4f5"
TEXT_2 = "#a9a9b1"
TEXT_3 = "#72727a"
LIVE = "#ff5a5f"
WARN = "#f2b84b"

UI_FAMILIES = ["Segoe UI Variable Text", "Segoe UI"]
DISPLAY_FAMILIES = ["Segoe UI Variable Display", "Segoe UI"]
ICON_FAMILIES = ["Segoe Fluent Icons", "Segoe MDL2 Assets"]

# ---- icon glyphs (Segoe Fluent Icons)
G_TV = ""
G_CHEVRON_DOWN = ""
G_CHEVRON_RIGHT = ""
G_CHECK = ""
G_REFRESH = ""
G_ADD = ""
G_INFO = ""
G_WARNING = ""
G_STOP = ""


def _system_accent():
    """(normal, hover, pressed) accent shades Windows itself uses on dark surfaces."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Explorer\Accent") as key:
            data, _ = winreg.QueryValueEx(key, "AccentPalette")
        shades = [QColor(data[i], data[i + 1], data[i + 2]) for i in range(0, 28, 4)]
        normal, hover, pressed = shades[1], shades[0], shades[2]
    except (OSError, IndexError, TypeError):
        normal, hover, pressed = QColor("#4cc2ff"), QColor("#7ad4ff"), QColor("#38a5e0")
    if normal.lightnessF() < 0.42:                       # keep it readable on dark surfaces
        normal = normal.lighter(165)
        hover, pressed = normal.lighter(115), normal.darker(112)
    return normal, hover, pressed


_ACCENT, _ACCENT_HOVER, _ACCENT_PRESSED = _system_accent()
ACCENT = _ACCENT.name()
ACCENT_HOVER = _ACCENT_HOVER.name()
ACCENT_PRESSED = _ACCENT_PRESSED.name()
_luma = 0.2126 * _ACCENT.redF() + 0.7152 * _ACCENT.greenF() + 0.0722 * _ACCENT.blueF()
ON_ACCENT = "#0b0b0c" if _luma > 0.45 else "#ffffff"


def font(points: float, weight: QFont.Weight = QFont.Normal, display: bool = False) -> QFont:
    f = QFont()
    f.setFamilies(DISPLAY_FAMILIES if display else UI_FAMILIES)
    f.setPointSizeF(points)
    f.setWeight(weight)
    return f


def icon_font(pixels: int) -> QFont:
    f = QFont()
    f.setFamilies(ICON_FAMILIES)
    f.setPixelSize(pixels)
    return f


# --------------------------------------------------------------------------- app mark
def draw_icon(size: int, state: str = "idle") -> QPixmap:
    """The AirBridge mark: a screen resting on a bridge arc.  ``state`` tints it."""
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.transparent)
    p = QPainter(pixmap)
    p.setRenderHint(QPainter.Antialiasing, True)
    s = float(size)
    top, bottom = {
        "streaming": (QColor("#34d399"), QColor("#059669")),
        "busy": (QColor("#fbbf24"), QColor("#d97706")),
        "error": (QColor("#f87171"), QColor("#dc2626")),
    }.get(state, (QColor("#60a5fa"), QColor("#2f5fd0")))
    gradient = QLinearGradient(0, 0, 0, s)
    gradient.setColorAt(0.0, top)
    gradient.setColorAt(1.0, bottom)
    p.setPen(Qt.NoPen)
    p.setBrush(QBrush(gradient))
    p.drawRoundedRect(QRectF(0, 0, s, s), s * 0.23, s * 0.23)
    p.setPen(QPen(QColor(255, 255, 255), max(1.2, s * 0.075), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    p.setBrush(Qt.NoBrush)
    p.drawRoundedRect(QRectF(s * 0.20, s * 0.20, s * 0.60, s * 0.40), s * 0.06, s * 0.06)
    path = QPainterPath()
    path.moveTo(QPointF(s * 0.22, s * 0.82))
    path.quadTo(QPointF(s * 0.50, s * 0.56), QPointF(s * 0.78, s * 0.82))
    p.drawPath(path)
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


def apply_chrome(widget) -> None:
    """Dark title bar in exactly the window colour, so chrome and content read as one."""
    try:
        hwnd = wt.HWND(int(widget.winId()))
        dwm = ctypes.windll.dwmapi

        def set_attribute(attribute: int, value: int) -> None:
            data = ctypes.c_int(value)
            dwm.DwmSetWindowAttribute(hwnd, attribute, ctypes.byref(data), ctypes.sizeof(data))

        set_attribute(20, 1)                    # DWMWA_USE_IMMERSIVE_DARK_MODE
        set_attribute(35, _colorref(BG))        # DWMWA_CAPTION_COLOR
        set_attribute(34, _colorref(STROKE))    # DWMWA_BORDER_COLOR
        set_attribute(36, _colorref(TEXT_2))    # DWMWA_TEXT_COLOR
    except Exception:  # noqa: BLE001  (older Windows: keep the default frame)
        pass


def palette() -> QPalette:
    """Dark palette so natively drawn bits (check boxes, menus, scroll bars) match."""
    pal = QPalette()
    for role, colour in (
        (QPalette.Window, BG), (QPalette.WindowText, TEXT), (QPalette.Base, SURFACE),
        (QPalette.AlternateBase, SURFACE_HOVER), (QPalette.Text, TEXT), (QPalette.Button, SURFACE),
        (QPalette.ButtonText, TEXT), (QPalette.Highlight, ACCENT), (QPalette.HighlightedText, ON_ACCENT),
        (QPalette.PlaceholderText, TEXT_3), (QPalette.ToolTipBase, SURFACE), (QPalette.ToolTipText, TEXT),
        (QPalette.Light, SURFACE_ACTIVE), (QPalette.Mid, STROKE), (QPalette.Dark, BG),
    ):
        pal.setColor(role, QColor(colour))
    for role in (QPalette.Text, QPalette.WindowText, QPalette.ButtonText):
        pal.setColor(QPalette.Disabled, role, QColor(TEXT_3))
    return pal


def configure(app) -> None:
    """Apply style, palette, fonts and stylesheet to the QApplication."""
    app.setStyle("Fusion")
    app.setPalette(palette())
    app.setFont(font(10))
    app.setWindowIcon(make_icon())
    app.setStyleSheet(stylesheet())


def _check_file() -> str:
    """Tick mark for checked check boxes (stylesheets need an image file)."""
    from airbridge.paths import APP_DIR

    cache = APP_DIR / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    path = cache / f"check-{ON_ACCENT.lstrip('#')}.png"
    if not path.exists():
        pixmap = QPixmap(32, 32)
        pixmap.fill(Qt.transparent)
        p = QPainter(pixmap)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(QPen(QColor(ON_ACCENT), 4.4, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawPolyline([QPointF(7, 17), QPointF(13, 23), QPointF(25, 10)])
        p.end()
        pixmap.save(str(path), "PNG")
    return path.as_posix()


# --------------------------------------------------------------------------- stylesheet
def stylesheet() -> str:
    families = ", ".join(f'"{name}"' for name in UI_FAMILIES)
    return f"""
    QWidget {{ background: {BG}; color: {TEXT}; font-family: {families}; font-size: 10pt; }}
    QWidget#plain, QLabel {{ background: transparent; }}
    QToolTip {{ background: {SURFACE}; color: {TEXT}; border: 1px solid {STROKE}; padding: 4px 7px; }}
    QLabel#secondary {{ color: {TEXT_2}; }}
    QLabel#tertiary {{ color: {TEXT_3}; }}
    QLabel#telemetry {{ color: {TEXT_2}; font-size: 9pt; }}
    QLabel#status {{ font-size: 9.5pt; }}
    QLabel#rowlabel {{ color: {TEXT_2}; font-size: 9.5pt; }}

    QFrame#infobar {{ background: {SURFACE}; border: 1px solid {STROKE}; border-radius: 8px; }}
    QFrame#infobar[kind="warn"] {{ background: #2b271d; border-color: #4a4026; }}
    QFrame#infobar[kind="error"] {{ background: #2c1f20; border-color: #53302f; }}
    QFrame#infobar QLabel {{ font-size: 9.5pt; }}

    QPushButton {{ background: {SURFACE}; border: 1px solid {STROKE}; border-radius: 6px;
                   padding: 6px 14px; }}
    QPushButton:hover {{ background: {SURFACE_HOVER}; }}
    QPushButton:pressed {{ background: {BG}; }}
    QPushButton:disabled {{ color: {TEXT_3}; }}
    QPushButton#primary {{ background: {ACCENT}; color: {ON_ACCENT}; border: none; border-radius: 8px;
                           font-size: 10.5pt; font-weight: 600; padding: 11px 16px; }}
    QPushButton#primary:hover {{ background: {ACCENT_HOVER}; }}
    QPushButton#primary:pressed {{ background: {ACCENT_PRESSED}; }}
    QPushButton#primary:disabled {{ background: {SURFACE}; color: {TEXT_3}; }}
    QPushButton#primary[live="true"] {{ background: {SURFACE}; color: {LIVE}; border: 1px solid {STROKE}; }}
    QPushButton#primary[live="true"]:hover {{ background: {SURFACE_HOVER}; }}
    QPushButton#accent {{ background: {ACCENT}; color: {ON_ACCENT}; border: none; font-weight: 600; }}
    QPushButton#accent:hover {{ background: {ACCENT_HOVER}; }}

    QSlider {{ background: transparent; min-height: 22px; }}
    QSlider::groove:horizontal {{ height: 4px; background: {SURFACE_ACTIVE}; border-radius: 2px; }}
    QSlider::sub-page:horizontal {{ background: {ACCENT}; border-radius: 2px; }}
    QSlider::handle:horizontal {{ width: 16px; height: 16px; margin: -7px 0; border-radius: 9px;
                                  background: {TEXT}; border: 1px solid {BG}; }}
    QSlider::handle:horizontal:hover {{ background: #ffffff; }}
    QSlider::sub-page:horizontal:disabled {{ background: {TEXT_3}; }}
    QSlider::handle:horizontal:disabled {{ background: {TEXT_3}; }}

    QLineEdit {{ background: {SURFACE}; border: 1px solid {STROKE}; border-radius: 6px;
                 padding: 8px 10px; font-size: 11pt; selection-background-color: {ACCENT};
                 selection-color: {ON_ACCENT}; }}
    QLineEdit:focus {{ border-color: {ACCENT}; }}
    QComboBox {{ background: {SURFACE}; border: 1px solid {STROKE}; border-radius: 6px; padding: 5px 10px; }}
    QComboBox::drop-down {{ border: none; width: 22px; }}
    QComboBox QAbstractItemView {{ background: {SURFACE}; border: 1px solid {STROKE};
                                   selection-background-color: {SURFACE_ACTIVE}; outline: none; }}
    QCheckBox {{ spacing: 9px; background: transparent; color: {TEXT_2}; }}
    QCheckBox::indicator {{ width: 16px; height: 16px; border: 1px solid #5c5c64; border-radius: 4px;
                            background: {SURFACE}; }}
    QCheckBox::indicator:hover {{ border-color: {TEXT_2}; }}
    QCheckBox::indicator:checked {{ background: {ACCENT}; border-color: {ACCENT};
                                    image: url({_check_file()}); }}

    QMenu {{ background: {SURFACE}; border: 1px solid {STROKE}; border-radius: 8px; padding: 5px; }}
    QMenu::item {{ padding: 7px 26px 7px 12px; border-radius: 5px; background: transparent; }}
    QMenu::item:selected {{ background: {SURFACE_ACTIVE}; }}
    QMenu::item:disabled {{ color: {TEXT_3}; }}
    QMenu::separator {{ height: 1px; background: {STROKE}; margin: 5px 8px; }}
    QMenu::indicator {{ width: 14px; height: 14px; margin-left: 6px; }}
    QMessageBox QLabel {{ color: {TEXT}; }}
    """
