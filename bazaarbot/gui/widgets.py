"""Small reusable widgets: cards, stats, tables, the item tile, inputs, the equity chart. Colours: see theme.py."""

from __future__ import annotations

import math
import time
from datetime import datetime
from typing import NamedTuple

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QFontMetricsF, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (QAbstractButton, QAbstractItemView, QButtonGroup, QComboBox, QFrame, QHBoxLayout,
                               QHeaderView, QLabel, QPushButton, QSizePolicy, QSpinBox, QStyledItemDelegate,
                               QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from . import theme
from .theme import set_tone, tone_color

LEFT = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
RIGHT = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter


# --------------------------------------------------------------------------- formatting

def coins(x: float | None, sign: bool = False, decimals: int = 0) -> str:
    if x is None:
        return "–"
    return f"{x:+,.{decimals}f}" if sign else f"{x:,.{decimals}f}"


def price(x: float | None) -> str:
    return "–" if x is None else f"{x:,.1f}"


def compact(x: float | None, sign: bool = False) -> str:
    """Three digits are enough next to an exact number or in its place when a tooltip has it: 19.9M, 4.39M, 313k."""
    if x is None:
        return "–"
    for unit, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
        if abs(x) >= unit * 0.9995:
            v = x / unit
            d = 2 if abs(v) < 9.995 else 1 if abs(v) < 99.95 else 0
            return f"{v:{'+' if sign else ''}.{d}f}{suffix}"
    return f"{x:{'+' if sign else ''}.0f}"


def duration(seconds: float | None) -> str:
    if seconds is None:
        return "–"
    s = int(max(0, seconds))
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m:02d}m"
    if m:
        return f"{m}m {s:02d}s"
    return f"{s}s"


def clock(t: float | None) -> str:
    return "–" if not t else datetime.fromtimestamp(t).strftime("%H:%M:%S")


def clock_full(t: float | None) -> str:
    return "–" if not t else datetime.fromtimestamp(t).strftime("%d %b %H:%M")


# --------------------------------------------------------------------------- layout

def hbox(*widgets, spacing: int = 8, margins: tuple[int, int, int, int] = (0, 0, 0, 0)) -> QHBoxLayout:
    """Widgets side by side; ``None`` is a stretch."""
    lay = QHBoxLayout()
    lay.setSpacing(spacing)
    lay.setContentsMargins(*margins)
    for w in widgets:
        if w is None:
            lay.addStretch(1)
        elif isinstance(w, QWidget):
            lay.addWidget(w)
        else:
            lay.addLayout(w)
    return lay


class Line(QWidget):
    """A separator, one screen pixel thick at any scaling."""

    def __init__(self, vertical: bool = False):
        super().__init__()
        self.vertical = vertical            # (2 wide, the line in the middle: on the edge it could be rounded away)
        self.setFixedWidth(2) if vertical else self.setFixedHeight(2)

    def paintEvent(self, _ev) -> None:  # noqa: N802
        p = QPainter(self)
        p.setPen(QPen(QColor(theme.c.border), 0))
        p.drawLine(*((1, 0, 1, self.height()) if self.vertical else (0, 1, self.width(), 1)))


def text(s: str = "", name: str = "", tone: str | None = None, wrap: bool = False) -> QLabel:
    w = QLabel(s)
    w.setObjectName(name)
    w.setTextFormat(Qt.TextFormat.PlainText)
    w.setWordWrap(wrap)
    set_tone(w, tone)
    return w


def button(label: str, name: str = "", tip: str = "", icon: str = "") -> QPushButton:
    b = QPushButton(label)
    b.setObjectName(name)
    b.setToolTip(tip)
    if icon:
        set_icon(b, icon)
        theme.signals.changed.connect(lambda: set_icon(b, b.property("icon_name"), redraw=True))
    if name in ("link", "tab", "segment"):
        b.setCursor(Qt.CursorShape.PointingHandCursor)
    return b


def set_icon(b: QPushButton, icon: str, redraw: bool = False) -> None:
    """A line icon in the button's text colour."""
    if b.property("icon_name") == icon and not redraw:
        return
    b.setProperty("icon_name", icon)
    c = theme.c
    off, on = {"tab": (c.muted, c.text), "primary": (c.on_accent, None), "danger": (c.bad, None)}.get(
        b.objectName(), (c.text, None))
    b.setIconSize(QSize(16 + theme.ICON_GAP, 16))
    b.setIcon(theme.line_icon(icon, off, on))


class Card(QFrame):
    """A titled surface. ``flush``: what is inside goes from edge to edge (tables, rows of settings)."""

    def __init__(self, title: str = "", flush: bool = False):
        super().__init__()
        self.setObjectName("card")
        self.body = QVBoxLayout(self)
        side = 0 if flush else 16
        self.body.setContentsMargins(side, 11 if title else 1, side, 1 if flush else 14)
        self.body.setSpacing(9)
        self.head = hbox(margins=(16 - side, 0, 16 - side, 0))
        if title:
            self.head.addWidget(text(title, "title"))
            self.head.addStretch(1)
            self.body.addLayout(self.head)


class ElidedLabel(QLabel):
    """One line that ends in "…" instead of pushing the layout. The tooltip has the full text, or ``tip``."""

    def __init__(self, s: str = "", name: str = "", tone: str | None = None):
        super().__init__()
        self._full = ""
        self.setObjectName(name)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setMinimumWidth(40)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        set_tone(self, tone)
        self.setText(s)

    def setText(self, s: str, tip: str = "") -> None:  # noqa: N802
        self._full = s or ""
        self.setToolTip(tip or self._full)
        self._elide()

    def full_text(self) -> str:
        return self._full

    def resizeEvent(self, ev) -> None:  # noqa: N802
        super().resizeEvent(ev)
        self._elide()

    def _elide(self) -> None:
        self.ensurePolished()       # (the stylesheet's font size, not the default one)
        super().setText(QFontMetrics(self.font()).elidedText(self._full, Qt.TextElideMode.ElideRight,
                                                             max(10, self.width())))


class Pill(QLabel):
    """The bot's state."""
    TONES = {"running": "good", "paused": "warn", "cooldown": "warn", "waiting": "warn", "stopping": "warn",
             "attention": "bad", "starting": "info", "reconciling": "info", "finishing": "info", "stopped": "muted"}

    def __init__(self):
        super().__init__()
        self.setObjectName("pill")
        self.set_state("stopped", "Stopped")

    def set_state(self, status: str, label: str) -> None:
        set_tone(self, self.TONES.get(status, "muted"))
        self.setText(label)


class Stat(QWidget):
    """A number with its name above and a detail below."""

    def __init__(self, title: str, tip: str = ""):
        super().__init__()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 0, 16, 0)
        lay.setSpacing(1)
        self.value = ElidedLabel("–", "value")
        self.sub = ElidedLabel("", "small", "muted")
        for w in (text(title, "small", "muted"), self.value, self.sub):
            lay.addWidget(w)
        self.setToolTip(tip)

    def set(self, value: str, sub: str = "", tone: str | None = None, sub_tip: str = "") -> None:
        set_tone(self.value, tone)
        self.value.setText(value)
        self.sub.setText(sub, sub_tip)


class _StepMark(QWidget):
    """A step's number in a ring, or a tick once it is done."""

    def __init__(self, n: int):
        super().__init__()
        self.n, self.state = n, "todo"
        self.setFixedSize(22, 22)

    def paintEvent(self, _ev) -> None:  # noqa: N802
        c = theme.c
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        col = {"done": c.good, "now": c.line}.get(self.state)
        p.setPen(QPen(QColor(col or c.border_strong), 1.5))
        p.drawEllipse(QRectF(self.rect()).adjusted(1, 1, -1, -1))
        p.setPen(QPen(QColor(col or c.muted), 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                      Qt.PenJoinStyle.RoundJoin))
        if self.state == "done":
            tick = QPainterPath(QPointF(6.8, 11.4))
            tick.lineTo(9.8, 14.4)
            tick.lineTo(15.4, 8)
            p.drawPath(tick)
        else:
            f = QFont(self.font())
            f.setPointSizeF(f.pointSizeF() - 1)
            f.setWeight(QFont.Weight.DemiBold)
            p.setFont(f)
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, str(self.n))


class Steps(QWidget):
    """What has to happen, in order: the steps before ``current`` are done, it is next, the rest follow."""

    def __init__(self, titles: list[str]):
        super().__init__()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 2, 0, 2)
        lay.setSpacing(10)
        self.rows: list[tuple[_StepMark, QLabel]] = []
        for i, title in enumerate(titles):
            mark, label = _StepMark(i + 1), text(title)
            lay.addLayout(hbox(mark, label, None, spacing=10))
            self.rows.append((mark, label))
        self.set_current(0)

    def set_current(self, current: int) -> None:
        self.current = current
        for i, (mark, label) in enumerate(self.rows):
            mark.state = "done" if i < current else "now" if i == current else "todo"
            mark.update()
            set_tone(label, None if i == current else "muted")


# --------------------------------------------------------------------------- choices

class Segmented(QWidget):
    """One of a few options, all visible."""
    changed = Signal()

    def __init__(self, options: list[tuple[str, str, str]], value: str):     # (value, label, tooltip)
        super().__init__()
        self.setObjectName("segments")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setLayout(hbox(spacing=0, margins=(1, 1, 1, 1)))
        self.buttons: dict[str, QPushButton] = {}
        group = QButtonGroup(self)
        for key, label, tip in options:
            b = button(label, "segment", tip)
            b.setCheckable(True)
            f = QFont(b.font())             # wide enough for the bold of the chosen one
            f.setWeight(QFont.Weight.DemiBold)
            b.setMinimumWidth(QFontMetrics(f).horizontalAdvance(label) + 36)
            group.addButton(b)
            self.layout().addWidget(b)
            self.buttons[key] = b
        self.set_value(value)
        group.buttonToggled.connect(lambda _b, on: on and self.changed.emit())

    def value(self) -> str:
        return next(k for k, b in self.buttons.items() if b.isChecked())

    def set_value(self, value: str) -> None:
        self.buttons.get(value, next(iter(self.buttons.values()))).setChecked(True)


class Switch(QAbstractButton):
    """On or off, at once."""

    def __init__(self, name: str, on: bool):
        super().__init__()
        self.setAccessibleName(name)
        self.setCheckable(True)
        self.setChecked(on)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.setFixedSize(40, 24)

    def paintEvent(self, _ev) -> None:  # noqa: N802
        c, on = theme.c, self.isChecked()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        track = QRectF(self.rect()).adjusted(3, 3, -3, -3)
        if self.hasFocus():
            p.setPen(QPen(QColor(c.line), 1))
            p.drawRoundedRect(track.adjusted(-2.5, -2.5, 2.5, 2.5), 11.5, 11.5)
        if not self.isEnabled():
            edge, fill, knob = c.border_strong, c.raised, c.disabled
        elif on:
            edge = fill = c.accent_hover if self.underMouse() else c.accent
            knob = c.on_accent
        else:
            edge, fill, knob = c.text if self.underMouse() else c.muted, c.surface, c.muted
        p.setPen(QPen(QColor(edge), 1))
        p.setBrush(QColor(fill))
        p.drawRoundedRect(track.adjusted(0.5, 0.5, -0.5, -0.5), track.height() / 2 - 0.5, track.height() / 2 - 0.5)
        r = track.height() / 2
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(knob))
        p.drawEllipse(QPointF(track.right() - r if on else track.left() + r, track.center().y()), r - 4, r - 4)


class Choice(QComboBox):
    """A dropdown of (value, label). The mouse wheel scrolls the page, never the choice."""

    def __init__(self, options: list[tuple[str, str]], value: str):
        super().__init__()
        self.setItemDelegate(QStyledItemDelegate(self))     # (the default one ignores the stylesheet)
        for key, label in options:
            self.addItem(label, key)
        self.setCurrentIndex(max(0, self.findData(value)))

    def wheelEvent(self, ev) -> None:  # noqa: N802
        ev.ignore()


class Number(QSpinBox):
    """A whole number. With ``off``, 0 reads "Off" until it is clicked. The mouse wheel doesn't change it."""

    def __init__(self, lo: int, hi: int, value: float, suffix: str = "", off: bool = False):
        super().__init__()
        self._off = off
        self.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        self.setGroupSeparatorShown(True)
        self.setRange(lo, hi)
        self.setSuffix(suffix)
        self.setValue(int(round(value)))
        self.setSpecialValueText("Off" if off else "")

    def focusInEvent(self, ev) -> None:  # noqa: N802
        self.setSpecialValueText("")        # "Off" can't be typed over, "0" can
        super().focusInEvent(ev)
        QTimer.singleShot(0, self.selectAll)

    def focusOutEvent(self, ev) -> None:  # noqa: N802
        super().focusOutEvent(ev)
        self.setSpecialValueText("Off" if self._off else "")

    def wheelEvent(self, ev) -> None:  # noqa: N802
        ev.ignore()


class ItemTile(QAbstractButton):
    """An item to trade: a tick, its name, how it did so far."""

    def __init__(self, name: str, tip: str = ""):
        super().__init__()
        self.setText(name)
        self.setToolTip(tip)
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.note, self.note_tone = "", "muted"

    def set_note(self, note: str, tone: str | None = "muted") -> None:
        self.note, self.note_tone = note, tone
        self.update()

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(180, 56)

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(150, 56)

    def paintEvent(self, _ev) -> None:  # noqa: N802
        c, on = theme.c, self.isChecked()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setPen(QPen(QColor(c.line if self.hasFocus() else c.muted if self.underMouse() else c.border_strong), 1))
        p.setBrush(QColor(c.active) if on else Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(r, 3, 3)
        box = QRectF(12.5, r.center().y() - 8, 16, 16)
        p.setPen(QPen(QColor(c.accent if on else c.border_strong), 1))
        p.setBrush(QColor(c.accent) if on else Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(box, 2, 2)
        if on:
            tick = QPainterPath(box.topLeft() + QPointF(4, 8.2))
            tick.lineTo(box.topLeft() + QPointF(7, 11.2))
            tick.lineTo(box.topLeft() + QPointF(12.2, 5))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(c.on_accent), 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                          Qt.PenJoinStyle.RoundJoin))
            p.drawPath(tick)
        _two_lines(p, r.adjusted(40, 0, -10, 0), self.font(), self.text(), self.note, None, self.note_tone, bold=on)


def _two_lines(p: QPainter, r: QRectF, font: QFont, top: str, sub: str, tone: str | None, sub_tone: str | None,
               bold: bool = False, align=LEFT) -> None:
    """``top`` over a smaller ``sub``, centred in ``r`` together; both end in "…" when too long."""
    f1, f2 = QFont(font), QFont(font)
    if bold:
        f1.setWeight(QFont.Weight.DemiBold)
    f2.setPointSizeF(font.pointSizeF() - 1)
    m1, m2 = QFontMetricsF(f1), QFontMetricsF(f2)
    h1, h2 = m1.height(), m2.height() if sub else 0.0
    y = r.center().y() - (h1 + h2) / 2
    for f, m, h, s, t in ((f1, m1, h1, top, tone), (f2, m2, h2, sub, sub_tone)):
        if s:
            p.setFont(f)
            p.setPen(QColor(tone_color(t)))
            p.drawText(QRectF(r.left(), y, r.width(), h), align,
                       m.elidedText(s, Qt.TextElideMode.ElideRight, r.width() + 0.5))
        y += h


# --------------------------------------------------------------------------- tables

class Cell(NamedTuple):
    text: str
    tone: str | None = None
    bold: bool = False
    sub: str = ""           # a second, smaller line
    tip: str = ""


class Col(NamedTuple):
    title: str
    num: bool = True        # right-aligned
    tip: str = ""
    grow: bool = False      # takes the spare width first, and gives way when there is too little
    extra: bool = False     # hidden when the table is narrow


HEADER = 30             # height of the column names
TONE, BOLD, SUB = (Qt.ItemDataRole.UserRole + i for i in range(3))


class _CellPainter(QStyledItemDelegate):
    """Paints cells with the colours in use now, so a theme change needs no refill."""

    def paint(self, p: QPainter, opt, index) -> None:
        p.save()
        p.setPen(QPen(QColor(theme.c.border), 0))      # (0: one screen pixel at any scaling)
        if index.row() < index.model().rowCount() - 1:
            y = opt.rect.bottom()
            p.drawLine(opt.rect.left(), y, opt.rect.right() + 1, y)
        table = self.parent()
        left = 16 if index.column() == 0 else 10
        right = 16 if index.column() == table.last else 10
        _two_lines(p, QRectF(opt.rect).adjusted(left, 0, -right, -1), table.font(), index.data() or "",
                   index.data(SUB) or "", index.data(TONE), "muted", bool(index.data(BOLD)),
                   RIGHT if table.cols[index.column()].num else LEFT)
        p.restore()


class Table(QTableWidget):
    """A read-only table. Columns are as wide as their content and only ever grow, so refreshing every second
    doesn't make them jump. ``empty``: what to say when there are no rows. ``fit``: as tall as its rows (the page
    scrolls, not the table); it shrinks only after ``hold`` seconds with fewer, so a row that comes and goes doesn't
    move what is below."""

    def __init__(self, cols: list[Col], empty: str, row_height: int = 30, fit: bool = False, hold: float = 0.0):
        super().__init__(0, len(cols))
        self.cols, self.empty, self.fit, self.row_height, self.hold = cols, empty, fit, row_height, hold
        self.last = len(cols) - 1           # the last column shown
        self.setHorizontalHeaderLabels([c.title.upper() for c in cols])
        for j, col in enumerate(cols):
            self.horizontalHeaderItem(j).setTextAlignment(RIGHT if col.num else LEFT)
            self.horizontalHeaderItem(j).setToolTip(col.tip)
        self.setItemDelegate(_CellPainter(self))
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setShowGrid(False)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.verticalHeader().hide()
        self.verticalHeader().setMinimumSectionSize(20)
        self.verticalHeader().setDefaultSectionSize(row_height)
        h = self.horizontalHeader()
        h.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        h.setMinimumSectionSize(20)
        h.setFixedHeight(HEADER)
        h.setHighlightSections(False)
        if fit:
            self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.reset_size()

    def reset_size(self) -> None:
        """Forget the widest and tallest content so far (a new session)."""
        f = QFont(self.font())              # (as the stylesheet draws them)
        f.setPointSizeF(8)
        f.setWeight(QFont.Weight.Medium)
        m = QFontMetrics(f)
        self._need = [120 if c.grow else m.horizontalAdvance(c.title.upper()) + len(c.title) + self._pad(j)
                      for j, c in enumerate(self.cols)]
        self._heights: list[tuple[float, int]] = []
        self._arrange()

    def _pad(self, j: int) -> int:
        """A cell's side margins, and a little to spare (the painted text can be a touch wider than measured)."""
        edge = j == 0 or j == len(self.cols) - 1 or self.cols[j + 1].extra
        return 28 + (6 if edge else 0)

    def fill(self, rows: list[list[Cell]]) -> None:
        plain = QFont(self.font())
        bold = QFont(plain)
        bold.setWeight(QFont.Weight.DemiBold)
        fm = {False: QFontMetrics(plain), True: QFontMetrics(bold)}
        self.setUpdatesEnabled(False)
        self.setRowCount(len(rows))
        for i, row in enumerate(rows):
            for j, cell in enumerate(row):
                it = self.item(i, j)
                if it is None:
                    it = QTableWidgetItem()
                    self.setItem(i, j, it)
                it.setText(cell.text)
                it.setToolTip(cell.tip)
                it.setData(TONE, cell.tone)
                it.setData(BOLD, cell.bold)
                it.setData(SUB, cell.sub)
                if not self.cols[j].grow:
                    self._need[j] = max(self._need[j], fm[cell.bold].horizontalAdvance(cell.text) + self._pad(j))
        now = time.monotonic()
        self._heights = [(t, n) for t, n in self._heights if now - t < self.hold] + [(now, len(rows))]
        self._arrange()
        self.setUpdatesEnabled(True)

    def resizeEvent(self, ev) -> None:  # noqa: N802
        super().resizeEvent(ev)
        self._arrange()

    def paintEvent(self, ev) -> None:  # noqa: N802
        super().paintEvent(ev)
        if not self.rowCount():
            p = QPainter(self.viewport())
            p.setPen(QColor(theme.c.muted))
            p.drawText(self.viewport().rect().adjusted(16, 0, -16, 0), Qt.AlignmentFlag.AlignCenter, self.empty)

    def _arrange(self) -> None:
        if self.fit:
            rows = max([1, *(n for _, n in self._heights)])     # (1: room for the "empty" text)
            self.setFixedHeight(HEADER + rows * self.row_height)
        full = self.viewport().width()
        narrow = full - sum(self._need) < 130 * sum(c.grow for c in self.cols)
        shown = [j for j, c in enumerate(self.cols) if not (c.extra and narrow)]
        for j in range(len(self.cols)):
            self.setColumnHidden(j, j not in shown)
        self.last = shown[-1]
        need = {j: self._need[j] for j in shown}
        spare = full - sum(need.values())
        grow = [j for j in shown if self.cols[j].grow]
        for j in grow:                      # room for the text columns first (or less of it), then share the rest
            extra = min(spare // len(grow), 160)
            need[j] = max(60, need[j] + extra)
        spare = full - sum(need.values())
        weight = {j: 4 if j in grow else 1 for j in shown}
        total, used = sum(weight.values()), 0
        for j in shown:
            width = need[j] + (int(spare * weight[j] / total) if spare > 0 else 0)
            if j == shown[-1] and spare >= 0:
                width = full - used
            self.setColumnWidth(j, width)
            used += width


# --------------------------------------------------------------------------- chart

def ticks(lo: float, hi: float, n: int = 4) -> tuple[list[float], float]:
    """About ``n`` round values between lo and hi, and their step."""
    raw = (hi - lo) / max(1, n)
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 5, 10) if m * mag >= raw * 0.999)
    first = math.ceil(lo / step)
    return [i * step for i in range(first, int(math.floor(hi / step)) + 1)], step


def tick_label(v: float, step: float, biggest: float) -> str:
    """Short, with just the decimals the step needs: 256.5M."""
    unit, suffix = next(((u, s) for u, s in ((1e9, "B"), (1e6, "M"), (1e3, "k")) if biggest >= u), (1.0, ""))
    return f"{v / unit:,.{max(0, -math.floor(math.log10(step / unit) + 1e-9))}f}{suffix}"


def thin(pts: list[tuple[float, float]], n: int) -> list[tuple[float, float]]:
    """At most about ``n`` points: the lowest and highest of each stretch, so no peak is lost."""
    if len(pts) <= n:
        return pts
    size = math.ceil(len(pts) / (n // 2))
    out = [pts[0]]
    for i in range(0, len(pts), size):
        part = pts[i:i + size]
        out += sorted({min(part, key=lambda q: q[1]), max(part, key=lambda q: q[1])})
    return [*out, pts[-1]]


class EquityChart(QWidget):
    """Equity over the session, with a dashed line where it started. Hover to read a point."""

    def __init__(self):
        super().__init__()
        self.points: list[tuple[float, float]] = []
        self.start: float | None = None
        self._x: float | None = None
        self.setMouseTracking(True)
        self.setMinimumHeight(130)

    def set_points(self, pts: list[tuple[float, float]], start: float | None = None) -> None:
        self.points = thin([(t, v) for t, v in pts if v is not None], 1200)
        self.start = start
        self.update()

    def mouseMoveEvent(self, ev) -> None:  # noqa: N802
        self._x = ev.position().x()
        self.update()

    def leaveEvent(self, _ev) -> None:  # noqa: N802
        self._x = None
        self.update()

    def paintEvent(self, _ev) -> None:  # noqa: N802
        c = theme.c
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        font = QFont(self.font())
        font.setPointSizeF(font.pointSizeF() - 1)
        p.setFont(font)
        fm = QFontMetricsF(font)
        muted = QColor(c.muted)
        if len(self.points) < 2:
            p.setPen(muted)
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Starts after a few market reads")
            return
        vs = [v for _, v in self.points]
        t0, t1 = self.points[0][0], max(self.points[-1][0], self.points[0][0] + 1)
        base = self.start if self.start is not None else vs[0]
        lo, hi = min(*vs, base), max(*vs, base)
        pad = max((hi - lo) * 0.08, abs(hi) * 0.0005, 1.0)
        lo, hi = lo - pad, hi + pad
        marks, step = ticks(lo, hi, max(2, min(5, int(self.height() / 45))))
        labels = [tick_label(v, step, max(abs(lo), abs(hi))) for v in marks]
        r = QRectF(self.rect()).adjusted(max(fm.horizontalAdvance(s) for s in labels) + 10, 8, -6, -fm.height() - 6)

        def xy(t: float, v: float) -> QPointF:
            return QPointF(r.left() + (t - t0) / (t1 - t0) * r.width(),
                           r.bottom() - (v - lo) / (hi - lo) * r.height())

        for v, s in zip(marks, labels):
            y = round(xy(t0, v).y()) + 0.5
            p.setPen(QPen(QColor(c.border), 0))
            p.drawLine(QPointF(r.left(), y), QPointF(r.right(), y))
            p.setPen(muted)
            p.drawText(QRectF(0, y - 10, r.left() - 10, 20), RIGHT, s)
        for t, al in ((t0, LEFT), (t1, RIGHT)):
            p.drawText(QRectF(r.left(), r.bottom() + 5, r.width(), fm.height()), al, clock(t)[:5])
        p.setPen(QPen(muted, 1, Qt.PenStyle.DashLine))
        p.drawLine(xy(t0, base), xy(t1, base))

        path = QPainterPath(xy(*self.points[0]))
        for q in self.points[1:]:
            path.lineTo(xy(*q))
        p.setPen(QPen(QColor(c.line), 2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                      Qt.PenJoinStyle.RoundJoin))
        p.drawPath(path)
        if self._x is not None:
            self._hover(p, fm, r, xy, base)

    def _hover(self, p: QPainter, fm: QFontMetricsF, r: QRectF, xy, base: float) -> None:
        c = theme.c
        t, v = min(self.points, key=lambda q: abs(xy(*q).x() - self._x))
        at = xy(t, v)
        p.setPen(QPen(QColor(c.muted), 1))
        p.drawLine(QPointF(at.x(), r.top()), QPointF(at.x(), r.bottom()))
        p.setPen(QPen(QColor(c.surface), 2))
        p.setBrush(QColor(c.line))
        p.drawEllipse(at, 5, 5)
        lines = [(clock(t), "muted"), (coins(v), None), (f"{coins(v - base, sign=True)} since start", "muted")]
        w, h = max(fm.horizontalAdvance(s) for s, _ in lines) + 20, fm.height() * 3 + 12
        x = at.x() + 12 if at.x() + 12 + w <= r.right() else at.x() - 12 - w
        box = QRectF(max(0.0, x), max(0.0, min(at.y() - h / 2, r.bottom() - h)), w, h)
        p.setPen(QPen(QColor(c.border_strong), 1))
        p.setBrush(QColor(c.raised))
        p.drawRoundedRect(box, 3, 3)
        for i, (s, tone) in enumerate(lines):
            p.setPen(QColor(tone_color(tone)))
            p.drawText(QRectF(box.left() + 10, box.top() + 6 + i * fm.height(), w - 20, fm.height()), LEFT, s)
