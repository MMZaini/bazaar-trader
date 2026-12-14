"""Look of the app: one palette for light, one for dark, the stylesheet, the icon.

Widgets never store a colour. They carry a *tone* ("good", "bad", "warn", "info", "muted"; see ``set_tone``) or read
``theme.c`` when they paint, so switching between light and dark is just ``apply()``.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QByteArray, QLocale, QObject, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QImage, QPainter, QPalette, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QApplication, QWidget

ASSETS = Path(__file__).parent / "assets"
MODES = ("system", "light", "dark")


@dataclass(frozen=True)
class Palette:
    name: str
    bg: str             # the window
    surface: str        # header, cards, buttons
    sunken: str         # table headers
    raised: str         # tracks, hovered things, tooltips
    border: str
    border_strong: str  # buttons, inputs
    text: str
    muted: str
    disabled: str
    accent: str         # filled: the primary button, ticks (with ``on_accent`` text)
    accent_hover: str
    on_accent: str
    active: str         # behind the page shown, the row the keyboard is on
    line: str           # the chart line, the focused input
    good: str
    bad: str
    warn: str
    info: str


# From the avatar: the charcoal of the helmet for the neutrals, its gold as the one accent.
LIGHT = Palette(
    name="light", bg="#f3f3f1", surface="#ffffff", sunken="#f8f8f6", raised="#ebebe8", border="#e2e2de",
    border_strong="#c9c9c3", text="#1d1e22", muted="#5d5f67", disabled="#a2a3a8",
    accent="#f0b429", accent_hover="#e3a51b", on_accent="#211800", active="#f1f1ee", line="#a66f00",
    good="#1f7549", bad="#b8362e", warn="#8a5700", info="#1c5cb8")

DARK = Palette(
    name="dark", bg="#121315", surface="#1a1b1e", sunken="#1e1f23", raised="#2a2c31", border="#2c2e33",
    border_strong="#44474f", text="#ededef", muted="#a4a6ae", disabled="#6a6c74",
    accent="#f0b429", accent_hover="#ffc64a", on_accent="#211800", active="#26282d", line="#f0b429",
    good="#5cc492", bad="#f2867b", warn="#e6b566", info="#82b1ff")

c: Palette = DARK           # the palette in use
mode = "system"             # what was chosen: "system" | "light" | "dark"


class _Signals(QObject):
    changed = Signal()      # the palette changed: repaint what was painted with the old one


signals = _Signals()


# --------------------------------------------------------------------------- tones

def tone_color(tone: str | None) -> str:
    return {"good": c.good, "bad": c.bad, "warn": c.warn, "info": c.info, "muted": c.muted}.get(tone or "", c.text)


def set_tone(w: QWidget, tone: str | None) -> None:
    """Colour a widget by meaning (see the ``[tone=...]`` rules below)."""
    if (w.property("tone") or None) != (tone or None):
        w.setProperty("tone", tone or "")
        restyle(w)


def restyle(w: QWidget) -> None:
    """Match the stylesheet again after a name or property in its rules changed."""
    w.style().unpolish(w)
    w.style().polish(w)


def sign_tone(x: float | None) -> str | None:
    """Green above zero, red below, plain at zero or unknown."""
    if x is None or abs(x) < 1e-9:
        return None
    return "good" if x > 0 else "bad"


def mix(a: str, b: str, t: float) -> str:
    """``a`` with ``t`` (0..1) of ``b`` in it."""
    p, q = QColor(a), QColor(b)
    return QColor(*(round(x + (y - x) * t) for x, y in zip(p.getRgb()[:3], q.getRgb()[:3]))).name()


# --------------------------------------------------------------------------- applying

def setup(app: QApplication) -> None:
    """Everything the app needs once, before its window is created (the colours come from ``apply``)."""
    app.setApplicationName("Bazaar Trader")
    if sys.platform == "win32":     # its own taskbar button and icon instead of Python's
        import ctypes
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("BazaarBot.App")
        except (AttributeError, OSError):
            pass
    QLocale.setDefault(QLocale(QLocale.Language.English, QLocale.Country.UnitedStates))  # 1,234.5 everywhere
    app.setStyle("Fusion")
    font = QFont()
    font.setFamilies(["Segoe UI Variable Text", "Segoe UI"])
    font.setPointSizeF(10)
    app.setFont(font)
    app.setWindowIcon(icon())
    app.styleHints().colorSchemeChanged.connect(lambda _s: mode == "system" and apply(app, "system"))


def apply(app: QApplication, new_mode: str) -> None:
    """Switch to light, dark, or whatever Windows uses ("system")."""
    global c, mode
    mode = new_mode if new_mode in MODES else "system"
    scheme = {"light": Qt.ColorScheme.Light, "dark": Qt.ColorScheme.Dark}.get(mode, Qt.ColorScheme.Unknown)
    hints = app.styleHints()
    hints.setColorScheme(scheme)        # (also the title bar and the system dialogs)
    new = LIGHT if hints.colorScheme() == Qt.ColorScheme.Light else DARK
    if new is c and app.styleSheet():
        return
    c = new
    app.setPalette(_qpalette(c))
    app.setStyleSheet(stylesheet(c))
    signals.changed.emit()


def _qpalette(p: Palette) -> QPalette:
    """For what the stylesheet doesn't cover: dialogs, tooltips, placeholder texts, selections."""
    q = QPalette()
    R = QPalette.ColorRole
    for role, col in ((R.Window, p.bg), (R.WindowText, p.text), (R.Base, p.surface), (R.AlternateBase, p.raised),
                      (R.Text, p.text), (R.Button, p.raised), (R.ButtonText, p.text), (R.ToolTipBase, p.raised),
                      (R.ToolTipText, p.text), (R.PlaceholderText, p.muted), (R.Highlight, p.accent),
                      (R.HighlightedText, p.on_accent), (R.Link, p.info), (R.Accent, p.accent)):
        q.setColor(role, QColor(col))
    for role in (R.WindowText, R.Text, R.ButtonText):
        q.setColor(QPalette.ColorGroup.Disabled, role, QColor(p.disabled))
    return q


def icon() -> QIcon:
    """The avatar. It is pixel art, so every size is drawn with hard edges rather than blurred down."""
    ic = QIcon()
    for s in (16, 20, 24, 30, 32, 36, 40, 48, 60, 64, 72, 96, 128, 256):
        ic.addPixmap(logo(s))
    return ic


def logo(size: int, dpr: float = 1.0) -> QPixmap:
    img = QImage(str(ASSETS / "icon.png"))
    n = max(1, round(size * dpr))
    pm = QPixmap.fromImage(img.scaled(n, n, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.FastTransformation))
    pm.setDevicePixelRatio(dpr)
    return pm


ICON_GAP = 4            # space to the right of a line icon (Qt leaves too little before the text)
# line icons, 24 x 24 (from Lucide, see tools/licenses/Lucide.txt)
ICONS = {
    "dashboard": "M4 3h5a1 1 0 0 1 1 1v7a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1zM15 3h5a1 1 0 0 1 1 1v3a1 1 0 0 1-1 "
                 "1h-5a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1zM15 12h5a1 1 0 0 1 1 1v7a1 1 0 0 1-1 1h-5a1 1 0 0 1-1-1v-7a1 1 0 0 1 "
                 "1-1zM4 16h5a1 1 0 0 1 1 1v3a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1v-3a1 1 0 0 1 1-1z",
    "settings": "M21 4h-7M10 4H3M21 12h-9M8 12H3M21 20h-5M12 20H3M14 2v4M8 10v4M16 18v4",
    "history": "M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8M3 3v5h5M12 7v5l4 2",
    "play": "M6 3l14 9-14 9z", "pause": "M7 4v16M17 4v16", "stop": "M6 5h12a1 1 0 0 1 1 1v12a1 1 0 0 1-1 1H6a1 1 0 0 "
    "1-1-1V6a1 1 0 0 1 1-1z",
    "search": "M11 3a8 8 0 1 0 0 16 8 8 0 0 0 0-16zM21 21l-4.3-4.3", "x": "M18 6L6 18M6 6l12 12",
}


def line_icon(name: str, color: str, color_on: str | None = None, size: int = 16) -> QIcon:
    """A line icon in ``color`` (and in ``color_on`` when its button is checked)."""
    dpr = max(1.0, QApplication.instance().devicePixelRatio())
    ic = QIcon()
    for col, state in ((color, QIcon.State.Off), (color_on or color, QIcon.State.On)):
        svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><path d="{ICONS[name]}" fill="none" '
               f'stroke="{col}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>')
        n = round(size * dpr)
        pm = QPixmap(round((size + ICON_GAP) * dpr), n)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        QSvgRenderer(QByteArray(svg.encode())).render(p, QRectF(0, 0, n, n))
        p.end()
        pm.setDevicePixelRatio(dpr)
        ic.addPixmap(pm, QIcon.Mode.Normal, state)
    return ic


# --------------------------------------------------------------------------- stylesheet

def stylesheet(p: Palette) -> str:
    chevron, chevron_off = ((ASSETS / f"chevron-{p.name}{end}.svg").as_posix() for end in ("", "-off"))
    tones = "\n".join(f'QLabel[tone="{t}"] {{ color: {col}; }}\n'
                      f'QLabel#dot[tone="{t}"] {{ background: {col}; }}\n'
                      f'QLabel#pill[tone="{t}"] {{ background: {mix(p.surface, col, 0.12)}; }}\n'
                      f'QWidget#status[tone="{t}"] {{ background: {mix(p.surface, col, 0.10)}; }}'
                      for t, col in (("good", p.good), ("bad", p.bad), ("warn", p.warn), ("info", p.info),
                                     ("muted", p.muted)))
    return f"""
QToolTip {{ background: {p.raised}; color: {p.text}; border: 1px solid {p.border_strong}; padding: 5px 7px; }}

/* header */
QWidget#header {{ background: {p.surface}; border-bottom: 1px solid {p.border}; }}
QWidget#status {{ background: {p.surface}; border-bottom: 1px solid {p.border}; }}
QLabel#brand {{ font-size: 11pt; font-weight: 600; }}
QPushButton#tab {{ background: transparent; border: none; border-radius: 3px; padding: 7px 12px; color: {p.muted}; }}
QPushButton#tab:hover, QPushButton#tab:focus {{ background: {p.raised}; color: {p.text}; }}
QPushButton#tab:checked {{ background: {p.active}; color: {p.text}; }}
QLabel#pill {{ border-radius: 3px; padding: 2px 8px; font-weight: 600; font-size: 9pt; }}

/* surfaces and text */
QScrollArea, QWidget#page {{ background: {p.bg}; border: none; }}
QFrame#card {{ background: {p.surface}; border: 1px solid {p.border}; border-radius: 4px; }}
QLabel#h1 {{ font-family: "Segoe UI Variable Display", "Segoe UI"; font-size: 17pt; font-weight: 600; }}
QLabel#title {{ font-size: 11pt; font-weight: 600; }}
QLabel#value {{ font-family: "Segoe UI Variable Display", "Segoe UI"; font-size: 16pt; font-weight: 600; }}
QLabel#small {{ font-size: 9pt; }}
QLabel#strong {{ font-weight: 600; }}
QLabel#dot {{ border-radius: 4px; }}
{tones}
QLabel:disabled {{ color: {p.disabled}; }}

/* buttons */
QPushButton {{ background: {p.surface}; border: 1px solid {p.border_strong}; border-radius: 3px; padding: 6px 12px; }}
QPushButton:hover {{ background: {p.raised}; }}
QPushButton:focus {{ border-color: {p.line}; }}
QPushButton:disabled {{ color: {p.disabled}; border-color: {p.border}; }}
QPushButton#primary {{ background: {p.accent}; border-color: {p.accent}; color: {p.on_accent}; font-weight: 600; }}
QPushButton#primary:hover, QPushButton#primary:focus {{ background: {p.accent_hover}; border-color: {p.accent_hover}; }}
QPushButton#primary:disabled {{ background: {p.raised}; border-color: {p.raised}; color: {p.disabled}; }}
QPushButton#danger {{ color: {p.bad}; border-color: {mix(p.border_strong, p.bad, 0.5)}; }}
QPushButton#danger:hover, QPushButton#danger:focus {{ background: {mix(p.surface, p.bad, 0.10)}; border-color: {p.bad}; }}
QPushButton#danger:disabled {{ color: {p.disabled}; border-color: {p.border}; }}
QPushButton#link {{ background: transparent; border: none; padding: 2px 0; color: {p.info}; font-size: 9pt; }}
QPushButton#link:hover, QPushButton#link:focus {{ text-decoration: underline; }}

/* a choice between two or three things */
QWidget#segments {{ background: {p.raised}; border-radius: 3px; }}
QPushButton#segment {{ background: transparent; border: 1px solid transparent; padding: 4px 12px; color: {p.muted}; }}
QPushButton#segment:hover, QPushButton#segment:focus {{ color: {p.text}; }}
QPushButton#segment:checked {{ background: {p.surface}; border-color: {p.border_strong}; color: {p.text};
    font-weight: 600; }}
QPushButton#segment:disabled {{ color: {p.disabled}; }}

/* inputs */
QSpinBox, QComboBox {{ background: {p.surface}; border: 1px solid {p.border_strong}; border-radius: 3px;
    padding: 5px 10px; min-height: 18px; selection-background-color: {p.accent}; selection-color: {p.on_accent}; }}
QSpinBox:hover, QComboBox:hover {{ border-color: {p.muted}; }}
QSpinBox:focus, QComboBox:focus {{ border-color: {p.line}; }}
QSpinBox:disabled, QComboBox:disabled {{ color: {p.disabled}; border-color: {p.border}; }}
QLineEdit#search {{ background: {p.surface}; border: 1px solid {p.border_strong}; border-radius: 3px;
    padding: 0 4px; selection-background-color: {p.accent}; selection-color: {p.on_accent}; }}
QLineEdit#search:hover {{ border-color: {p.muted}; }}
QLineEdit#search:focus {{ border-color: {p.line}; }}
QComboBox {{ min-height: 20px; combobox-popup: 0; }}
QComboBox::drop-down {{ border: none; width: 28px; }}
QComboBox::down-arrow {{ image: url("{chevron}"); width: 12px; height: 12px; }}
QComboBox::down-arrow:disabled {{ image: url("{chevron_off}"); }}
QComboBoxPrivateContainer {{ background: {p.surface}; border: none; }}
QComboBox QAbstractItemView {{ background: {p.surface}; border: 1px solid {p.border_strong}; outline: 0; }}
QComboBox QAbstractItemView::item {{ min-height: 30px; padding: 0 8px; color: {p.text}; }}
QComboBox QAbstractItemView::item:selected {{ background: {p.raised}; color: {p.text}; }}

/* tables, lists, log */
QTableWidget, QListWidget {{ background: transparent; border: none; outline: 0; }}
QHeaderView {{ background: {p.sunken}; border: none; }}
QHeaderView::section {{ background: {p.sunken}; color: {p.muted}; border: none; border-bottom: 1px solid {p.border};
    padding: 0 10px; font-size: 8pt; font-weight: 500; letter-spacing: 0.4px; }}
QHeaderView::section:first {{ padding-left: 16px; }}
QHeaderView::section:last {{ padding-right: 16px; }}
QListView#items {{ background: {p.surface}; border: 1px solid {p.border}; border-radius: 3px; outline: 0; }}
QListWidget {{ margin-left: -3px; }}
QListWidget::item {{ padding: 3px 0; }}
QPlainTextEdit {{ background: transparent; border: none; padding: 8px 4px 8px 12px;
    font-family: "Cascadia Mono", "Consolas"; font-size: 9.5pt; selection-background-color: {p.accent};
    selection-color: {p.on_accent}; }}

/* scroll bars */
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 2px; }}
QScrollBar::handle {{ background: {p.border_strong}; border-radius: 3px; min-height: 30px; min-width: 30px; }}
QScrollBar::handle:hover {{ background: {p.muted}; }}
QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; width: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
"""
