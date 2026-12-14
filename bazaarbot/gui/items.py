"""Choosing the items to trade: the searchable list of every bazaar item, and next to it the chosen ones."""

from __future__ import annotations

from datetime import datetime

from PySide6.QtCore import QAbstractListModel, QEvent, QModelIndex, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (QAction, QColor, QCursor, QFont, QFontMetricsF, QKeySequence, QPainter, QPainterPath, QPen,
                           QShortcut)
from PySide6.QtWidgets import (QAbstractItemView, QHBoxLayout, QLineEdit, QListView, QStyle, QStyledItemDelegate,
                               QToolTip, QVBoxLayout, QWidget)

from ..catalog import Catalog, Item
from ..text import norm
from . import theme
from .theme import set_tone
from .widgets import ElidedLabel, button, coins, compact, duration, hbox, text, two_lines

HEIGHT = 258                    # of both lists: a little over 8 items to find, 5 chosen ones
CROSS = 34                      # width of a chosen item's remove button


def results_text(n: int, profit: float, secs: float) -> tuple[int, str, str]:
    """An item's completed cycles, for ``ItemPicker.set_results``."""
    rate = profit / secs * 3600
    return (n, f"{n:,} cycle{'s' if n != 1 else ''} · {compact(rate, sign=True)}/h",
            f"{n:,} completed, {coins(profit, sign=True)} coins in {duration(secs)} ({coins(rate, sign=True)} per hour)")


class _Rows(QAbstractListModel):
    """Items to show; their texts come from the picker."""

    def __init__(self, picker: ItemPicker):
        super().__init__(picker)
        self.picker = picker
        self.items: list[Item] = []

    def fill(self, items: list[Item]) -> None:
        self.beginResetModel()
        self.items = items
        self.endResetModel()

    def rowCount(self, parent=None) -> int:  # noqa: N802
        return 0 if parent is not None and parent.isValid() else len(self.items)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        item = self.items[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            return item.name
        if role == Qt.ItemDataRole.ToolTipRole:
            return self.picker.tip(item)
        return None


class _List(QListView):
    """A list of one kind of row. Without rows it shows ``empty``."""
    used = Signal(int)          # a row was clicked, or Enter or Space pressed on it
    remove = Signal(int)        # Delete pressed on it

    def __init__(self, model: _Rows, delegate: QStyledItemDelegate, name: str):
        super().__init__()
        self.empty = ""
        self.keys = False       # the keyboard is on a row: show which
        self.setObjectName("items")
        self.setAccessibleName(name)
        self.setModel(model)
        self.setItemDelegate(delegate)
        self.setUniformItemSizes(True)
        self.setFixedHeight(HEIGHT)
        self.setMouseTracking(True)
        self.viewport().setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)

    def mouseReleaseEvent(self, ev) -> None:  # noqa: N802
        super().mouseReleaseEvent(ev)
        i = self.indexAt(ev.position().toPoint())
        if i.isValid() and i == self.currentIndex() and ev.button() == Qt.MouseButton.LeftButton:
            self.clicked_at(i, ev.position())

    def clicked_at(self, index: QModelIndex, _pos: QPointF) -> None:
        self.used.emit(index.row())

    def keyPressEvent(self, ev) -> None:  # noqa: N802
        i = self.currentIndex()
        if i.isValid() and ev.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.used.emit(i.row())
        elif i.isValid() and ev.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            self.remove.emit(i.row())
        else:
            super().keyPressEvent(ev)

    def paintEvent(self, ev) -> None:  # noqa: N802
        super().paintEvent(ev)
        if not self.model().rowCount():
            p = QPainter(self.viewport())
            p.setPen(QColor(theme.c.muted))
            p.drawText(self.viewport().rect().adjusted(24, 0, -24, 0),
                       int(Qt.AlignmentFlag.AlignCenter) | int(Qt.TextFlag.TextWordWrap), self.empty)


class _ChosenList(_List):
    """The chosen items: only the cross at the end of a row (or Delete) removes one."""

    def on_cross(self, pos: QPointF) -> bool:
        return self.indexAt(pos.toPoint()).isValid() and pos.x() >= self.viewport().width() - CROSS

    def clicked_at(self, index: QModelIndex, pos: QPointF) -> None:
        if self.on_cross(pos):
            self.remove.emit(index.row())

    def mouseMoveEvent(self, ev) -> None:  # noqa: N802
        super().mouseMoveEvent(ev)
        self.viewport().setCursor(Qt.CursorShape.PointingHandCursor if self.on_cross(ev.position())
                                  else Qt.CursorShape.ArrowCursor)
        self.viewport().update()


class _FindRow(QStyledItemDelegate):
    """A tick, the name, and on the right how it did so far, or why it can't be traded."""

    def __init__(self, picker: ItemPicker):
        super().__init__(picker)
        self.picker = picker

    def sizeHint(self, _opt, _index) -> QSize:  # noqa: N802
        return QSize(100, 32)

    def paint(self, p: QPainter, opt, index) -> None:
        item, c, view = index.model().items[index.row()], theme.c, opt.widget
        on = self.picker.is_chosen(item)
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if opt.state & QStyle.StateFlag.State_MouseOver:
            p.fillRect(opt.rect, QColor(c.raised))
        elif view.keys and index == view.currentIndex():
            p.fillRect(opt.rect, QColor(c.active))
            p.fillRect(QRectF(opt.rect.left(), opt.rect.top(), 2, opt.rect.height()), QColor(c.line))
        r = QRectF(opt.rect).adjusted(12, 0, -14, 0)
        if not item.blocked:
            _tick(p, QRectF(r.left() + 0.5, r.center().y() - 8, 16, 16), on)
        font, small = QFont(self.picker.font()), QFont(self.picker.font())
        if on:
            font.setWeight(QFont.Weight.DemiBold)
        small.setPointSizeF(font.pointSizeF() - 1)
        r.adjust(28, 0, 0, 0)
        note = f"{item.why[0]}: can't be traded" if item.blocked else self.picker.result(item)
        fm, middle = QFontMetricsF(small), Qt.AlignmentFlag.AlignVCenter
        note = fm.elidedText(note, Qt.TextElideMode.ElideRight, r.width() * 0.6)
        p.setFont(small)
        p.setPen(QColor(c.disabled if item.blocked else c.muted))
        p.drawText(r, Qt.AlignmentFlag.AlignRight | middle, note)
        if note:
            r.adjust(0, 0, -fm.horizontalAdvance(note) - 12, 0)
        p.setFont(font)
        p.setPen(QColor(c.disabled if item.blocked else c.text))
        p.drawText(r, Qt.AlignmentFlag.AlignLeft | middle,
                   QFontMetricsF(font).elidedText(item.name, Qt.TextElideMode.ElideRight, r.width()))
        p.restore()


def _tick(p: QPainter, box: QRectF, on: bool) -> None:
    c = theme.c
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


class _ChosenRow(QStyledItemDelegate):
    """The name over how it did so far, and a cross to remove it."""

    def __init__(self, picker: ItemPicker):
        super().__init__(picker)
        self.picker = picker

    def sizeHint(self, _opt, _index) -> QSize:  # noqa: N802
        return QSize(100, 48)

    def paint(self, p: QPainter, opt, index) -> None:
        item, c, view = index.model().items[index.row()], theme.c, opt.widget
        r = QRectF(opt.rect)
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if index == view.currentIndex() and view.hasFocus():
            p.fillRect(opt.rect, QColor(c.active))
        p.setPen(QPen(QColor(c.border), 0))
        p.drawLine(r.bottomLeft(), r.bottomRight())
        note, tone = self.picker.result(item) or "Not traded yet", "muted"
        if not item.id:
            note, tone = "Not in the item list", "warn"
        two_lines(p, r.adjusted(12, 0, -CROSS, 0), self.picker.font(), item.name, note, None, tone, bold=True)
        mouse = QPointF(view.viewport().mapFromGlobal(QCursor.pos()))
        over = bool(opt.state & QStyle.StateFlag.State_MouseOver) and view.on_cross(mouse)
        x, y = r.right() - CROSS / 2, r.center().y()
        if over:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(c.raised))
            p.drawRoundedRect(QRectF(x - 11, y - 11, 22, 22), 3, 3)
        p.setPen(QPen(QColor(c.text if over else c.muted), 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(QPointF(x - 4, y - 4), QPointF(x + 4, y + 4))
        p.drawLine(QPointF(x - 4, y + 4), QPointF(x + 4, y - 4))
        p.restore()


class ItemPicker(QWidget):
    """Every bazaar item with a search field, and the ones chosen."""
    changed = Signal()          # the choice
    update_asked = Signal()     # "Update list" was pressed

    def __init__(self, cat: Catalog, names: list[str]):
        super().__init__()
        self.catalog = cat
        self._results: dict[str, tuple[int, str, str]] = {}     # normalized name -> (cycles, in short, in full)
        self._chosen: dict[str, Item] = {}                      # normalized name -> item, in the order they were added

        self.search = QLineEdit()
        self.search.setObjectName("search")
        self.search.setAccessibleName("Search items")
        self.search.setMaxLength(60)
        self.search.installEventFilter(self)
        self._look = QAction(self)
        self._clear = QAction(self)
        self._clear.setToolTip("Clear the search (Esc)")
        self._clear.setVisible(False)
        self._clear.triggered.connect(self.search.clear)
        self.search.addAction(self._look, QLineEdit.ActionPosition.LeadingPosition)
        self.search.addAction(self._clear, QLineEdit.ActionPosition.TrailingPosition)
        self.found = _List(_Rows(self), _FindRow(self), "Items")
        self.found.setFocusPolicy(Qt.FocusPolicy.ClickFocus)    # (the arrow keys work from the search field)
        self.info = ElidedLabel("", "small", "muted")
        self.update_btn = button("Update list", "link")
        foot = hbox(self.info, self.update_btn, spacing=12)
        foot.setStretch(0, 1)
        left = QVBoxLayout()
        left.setSpacing(8)
        left.addWidget(self.search)
        left.addWidget(self.found)
        left.addLayout(foot)

        self.count = text("", "strong")
        self.none_btn = button("Remove all", "link")
        self.picked = _ChosenList(_Rows(self), _ChosenRow(self), "Chosen items")
        self.picked.empty = "Nothing chosen yet.\nClick an item in the list to add it."
        head = QWidget()
        head.setLayout(hbox(self.count, None, self.none_btn))
        right = QVBoxLayout()
        right.setSpacing(8)
        right.addWidget(head)
        right.addWidget(self.picked)
        right.addStretch(1)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(16)
        lay.addLayout(left, 3)
        lay.addLayout(right, 2)

        self.search.textChanged.connect(self._find)
        self.found.used.connect(lambda i: self._use(self.found.model().items[i]))
        self.picked.remove.connect(lambda i: self.toggle(self.picked.model().items[i]))
        self.none_btn.clicked.connect(lambda: self.choose([]))
        self.update_btn.clicked.connect(self.update_asked)
        find = QShortcut(QKeySequence(QKeySequence.StandardKey.Find), self)
        find.activated.connect(lambda: (self.search.setFocus(), self.search.selectAll()))
        theme.signals.changed.connect(self._icons)
        self._icons()
        self.search.setFixedHeight(34)
        head.setFixedHeight(34)         # (both lists start at the same height)
        self.search.setPlaceholderText(f"Search {len(cat.tradable):,} items")
        self._find()
        self.show_age()
        self.choose(names, quiet=True)

    # ---------------------------------------------------------------- the choice
    def names(self) -> list[str]:
        """The chosen items, in the order they were added."""
        return [i.name for i in self._chosen.values()]

    def is_chosen(self, item: Item) -> bool:
        return not item.blocked and norm(item.name) in self._chosen

    def choose(self, names: list[str], quiet: bool = False) -> None:
        """Choose exactly these (without those that can't be traded). A name the list doesn't have stays: it can be an
        item only this server sells, or one the list lost."""
        items = [self.catalog.find(n) or Item("", n) for n in names]
        self._chosen = {norm(i.name): i for i in items if not i.blocked}
        self._show_chosen()
        if not quiet:
            self.changed.emit()

    def toggle(self, item: Item) -> None:
        if self._chosen.pop(norm(item.name), None) is None:
            self._chosen[norm(item.name)] = item
        self._show_chosen()
        self.changed.emit()

    def _use(self, item: Item) -> None:
        if not item.blocked:
            self.toggle(item)
            return
        at = self.found.visualRect(self.found.currentIndex()).bottomLeft()
        QToolTip.showText(self.found.viewport().mapToGlobal(at), item.why[1], self.found)

    def _show_chosen(self) -> None:
        bar, before = self.picked.verticalScrollBar(), self.picked.model().rowCount()
        at, n = bar.value(), len(self._chosen)
        self.picked.model().fill(list(self._chosen.values()))
        self.picked.scrollToBottom() if n > before else bar.setValue(at)
        self.count.setText(f"{n:,} chosen")
        self.none_btn.setVisible(n > 0)
        self.found.viewport().update()

    # ---------------------------------------------------------------- the list and the search
    def set_catalog(self, cat: Catalog) -> None:
        """A newer list. What was chosen stays chosen, unless it can't be traded any more."""
        same = cat.items == self.catalog.items
        self.catalog = cat
        self.show_age()
        if same:
            return
        self.search.setPlaceholderText(f"Search {len(cat.tradable):,} items")
        self._find()
        before = self.names()
        self.choose(before, quiet=True)
        if self.names() != before:
            self.changed.emit()

    def set_results(self, results: dict[str, tuple[int, str, str]]) -> None:
        """How the items did so far: name -> (completed cycles, in short, in full)."""
        self._results = {norm(k): v for k, v in results.items()}
        if not self.search.text().strip():
            self._find()                # (the items traded before come first)
        self.picked.viewport().update()

    def result(self, item: Item) -> str:
        return self._results.get(norm(item.name), (0, "", ""))[1]

    def tip(self, item: Item) -> str:
        more = item.why[1] if item.blocked else self._results.get(norm(item.name), (0, "", ""))[2]
        return item.name + (f"\n{more}" if more else "")

    def _find(self) -> None:
        q = self.search.text().strip()
        items = self.catalog.search(q)
        if not q:
            items.sort(key=lambda i: 1 if i.blocked else -self._results.get(norm(i.name), (0,))[0])
        self.found.empty = f"No item matches “{q}”."
        self.found.keys = bool(q)               # (Enter adds the closest match: show which)
        self.found.model().fill(items)
        if items:
            self.found.setCurrentIndex(self.found.model().index(0))
        self.found.scrollToTop()
        self._clear.setVisible(bool(self.search.text()))

    def eventFilter(self, obj, ev) -> bool:  # noqa: N802
        """Keys in the search field: the arrows move through the list, Enter adds or removes, Esc clears."""
        if obj is not self.search or ev.type() != QEvent.Type.KeyPress:
            return super().eventFilter(obj, ev)
        key, view, n = ev.key(), self.found, self.found.model().rowCount()
        step = {Qt.Key.Key_Down: 1, Qt.Key.Key_Up: -1, Qt.Key.Key_PageDown: 7, Qt.Key.Key_PageUp: -7}.get(key)
        if step:
            if n:
                row = max(0, min(n - 1, view.currentIndex().row() + (step if view.keys else 0)))
                view.keys = True
                view.setCurrentIndex(view.model().index(row))
                view.viewport().update()
            return True
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if n and view.keys:
                self._use(view.model().items[view.currentIndex().row()])
                self.search.selectAll()         # (type on to look for the next one)
            return True
        if key == Qt.Key.Key_Escape and self.search.text():
            self.search.clear()
            return True
        return super().eventFilter(obj, ev)

    # ---------------------------------------------------------------- how old the list is
    def show_age(self, state: str = "", why: str = "") -> None:
        """``state``: "" | "busy" (downloading) | "failed" (``why``)."""
        when = datetime.fromtimestamp(self.catalog.updated)
        days = (datetime.now().date() - when.date()).days
        ago = "today's" if days <= 0 else "yesterday's" if days == 1 else f"the one from {when.day} {when:%b %Y}"
        set_tone(self.info, "warn" if state == "failed" else "muted")
        blocked = len(self.catalog.items) - len(self.catalog.tradable)
        self.info.setText(
            {"busy": "Updating the list…", "failed": f"Couldn't update the list: using {ago}"}.get(
                state, "List updated " + {"today's": "today", "yesterday's": "yesterday"}.get(
                    ago, f"on {when.day} {when:%b %Y}")),
            f"{len(self.catalog.items):,} bazaar products from Hypixel's public API, kept for use without a connection."
            f"\n{blocked:,} of them can't be traded by the bot (mostly enchanted books and attribute shards): they are "
            "at the end of the list." + (f"\nThe update failed: {why}." if why else ""))
        self.update_btn.setText("Try again" if state == "failed" else "Update list")
        self.update_btn.setEnabled(state != "busy")

    def _icons(self) -> None:
        self._look.setIcon(theme.line_icon("search", theme.c.muted))
        self._clear.setIcon(theme.line_icon("x", theme.c.muted))
