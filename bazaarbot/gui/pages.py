"""The three pages: Dashboard (set up while stopped, watch while running), Settings, History (with the log)."""

from __future__ import annotations

import json
import os
import re
import time
from datetime import date
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QSyntaxHighlighter, QTextCharFormat
from PySide6.QtWidgets import (QAbstractItemView, QGridLayout, QHBoxLayout, QLabel, QListView, QListWidget,
                               QListWidgetItem, QPlainTextEdit, QScrollArea, QSizePolicy, QStackedWidget, QVBoxLayout,
                               QWidget)

from ..engine.config import DATA_DIR, AutoConfig, BotConfig
from ..engine.ledger import Ledger
from ..engine.presets import PRESETS, preset_for
from ..strategies import STRATEGIES
from . import theme
from .theme import set_tone, sign_tone, tone_color
from .widgets import (Card, Cell, Choice, Col, ElidedLabel, EquityChart, ItemTile, Line, Number, Segmented, Stat, Steps,
                      Switch, Table, button, clock, clock_full, coins, compact, duration, hbox, price, text)

TICK = 0.1


def scroll_page(owner: QWidget) -> QVBoxLayout:
    """A page that scrolls up and down when the window is too low. Returns the layout to fill."""
    outer = QVBoxLayout(owner)
    outer.setContentsMargins(0, 0, 0, 0)
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    outer.addWidget(area)
    page = QWidget()
    page.setObjectName("page")
    area.setWidget(page)
    lay = QVBoxLayout(page)
    lay.setContentsMargins(20, 16, 20, 16)
    lay.setSpacing(12)
    return lay


def _fixed_height(w: QWidget) -> QWidget:
    w.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    return w


# =========================================================================== dashboard

class TradeSetup(Card):
    """What to trade: tick the items, pick the mode."""
    changed = Signal()

    def __init__(self, cfg: BotConfig):
        super().__init__("What to trade")
        d = AutoConfig()
        self.mode = Segmented([
            ("auto", "Auto: find the best",
             f"Reads each ticked item's bazaar page once (a few seconds each) and skips the ones that can't be flipped "
             f"at a profit right now. Then the most promising (up to {d.max_items}) all trade at once for "
             f"{d.bench_minutes:g} min, each with an equal share of the coins, and every result is recorded (History).\n"
             "The best one keeps trading; the others are sold out (never below break-even) and dropped. When it slows "
             "down, they are benchmarked again."),
            ("all", "Trade all ticked",
             "Trades every ticked item at once, each with an equal share of the coins. Each item is checked as often "
             "as Settings says; the bot works on one screen at a time, starting with the earliest check."),
        ], "auto" if cfg.auto.enabled else "all")
        self.head.addWidget(self.mode)
        self.explain = text("", tone="muted", wrap=True)
        self.body.addWidget(self.explain)

        self.count = text("", "small", "muted")
        self.all_btn = button("Tick all", "link")
        self.none_btn = button("Untick all", "link")
        self.body.addLayout(hbox(self.count, None, self.all_btn, self.none_btn, spacing=16))
        chosen = {k for k in cfg.items if k in PRESETS}
        if not chosen:
            p = preset_for(cfg.item)
            chosen = {p.key if p else next(iter(PRESETS))}
        self.tiles: dict[str, ItemTile] = {}
        grid = QGridLayout()
        grid.setSpacing(8)
        for i, (k, p) in enumerate(PRESETS.items()):
            t = self.tiles[k] = ItemTile(p.short.removesuffix(" Flip"))
            t.setChecked(k in chosen)
            t.toggled.connect(self._update)
            grid.addWidget(t, i // 4, i % 4)
        self.body.addLayout(grid)
        self.all_btn.clicked.connect(lambda: self._tick_all(True))
        self.none_btn.clicked.connect(lambda: self._tick_all(False))
        self.mode.changed.connect(self._update)
        _fixed_height(self)
        self._update()

    def ticked(self) -> list[str]:
        return [k for k, t in self.tiles.items() if t.isChecked()]

    def auto(self) -> bool:
        return self.mode.value() == "auto"

    def apply(self, cfg: BotConfig) -> BotConfig:
        """Copy the selection into the config."""
        keys = self.ticked()
        cfg.items = keys
        cfg.auto.enabled = self.auto()
        cfg.auto.keep = 1               # the app keeps the best one (more: --keep on the command line)
        if keys:
            p = PRESETS[keys[0]]
            cfg.item, cfg.strategy = p.item, p.strategy
        return cfg

    def show_results(self, ledger: Ledger) -> None:
        """How each item did so far, on its tile."""
        for k, t in self.tiles.items():
            item = PRESETS[k].item
            n, profit, secs = ledger.item_history(item, 0.0)
            if n and secs > 0:
                rate = profit / secs * 3600
                t.set_note(f"{n} cycle{'s' if n != 1 else ''} · {compact(rate, sign=True)}/h")
                t.setToolTip(f"{item}\n{n} completed, {coins(profit, sign=True)} coins in {duration(secs)} "
                             f"({coins(rate, sign=True)} per hour)")
            else:
                t.set_note("Not traded yet")
                t.setToolTip(item)

    def _tick_all(self, on: bool) -> None:
        for t in self.tiles.values():
            t.blockSignals(True)
            t.setChecked(on)
            t.blockSignals(False)
        self._update()

    def _update(self) -> None:
        keys = self.ticked()
        n, d = len(keys), AutoConfig()
        one = PRESETS[keys[0]].item if keys else ""
        self.count.setText(f"{n} of {len(self.tiles)} items ticked")
        if n == 0:
            txt = "Tick at least one item."
        elif self.auto():
            if n == 1:
                what = f"Benchmarks {one} for {d.bench_minutes:g} min, then keeps trading it."
            else:
                which = f"the best {d.max_items} of the {n} items" if n > d.max_items else f"the {n} items"
                what = (f"Benchmarks {which} at once for {d.bench_minutes:g} min, then keeps trading the one that earns the "
                        "most per hour.")
            txt = what + " Benchmarks again when it slows down."
        elif n == 1:
            txt = f"Trades {one} with all the coins."
        else:
            txt = f"Trades the {n} items at once, each with 1/{n} of the coins."
        self.explain.setText(txt)
        self.changed.emit()


CYCLE_COLS = [Col("Finished", num=False), Col("Item", num=False, grow=True), Col("Bought"), Col("Cost"), Col("Sold"),
              Col("Proceeds"), Col("Profit"), Col("Duration")]


def cycle_cells(row: tuple) -> list[Cell]:
    started, ended, item, strategy, bought, cost, sold, proceeds, profit = row
    return [Cell(clock_full(ended), "muted"), Cell(item or strategy), Cell(f"{bought:,}"), Cell(coins(cost)),
            Cell(f"{sold:,}"), Cell(coins(proceeds)), Cell(coins(profit, sign=True), sign_tone(profit)),
            Cell(duration((ended or 0) - (started or 0)))]


class Dashboard(QWidget):
    open_history = Signal(str)      # (the view: see HistoryPage)

    def __init__(self, cfg: BotConfig, ledger: Ledger):
        super().__init__()
        self.ledger = ledger
        root = scroll_page(self)

        # ---- stopped: what to trade, and what was traded last
        self.trade = TradeSetup(cfg)
        root.addWidget(self.trade)

        # ---- started, but Minecraft isn't there yet
        self.waiting = _fixed_height(Card("Waiting for Minecraft"))
        self.steps = Steps(["Open Minecraft with the Bazaar Bridge mod", "Join the server",
                            "The bot starts by itself"])
        self.plan = text("", "small", "muted", wrap=True)
        self.plan.setContentsMargins(32, 0, 0, 0)       # (under the last step's title)
        self.waiting.body.setSpacing(1)
        self.waiting.body.addSpacing(9)
        self.waiting.body.addWidget(self.steps)
        self.waiting.body.addWidget(self.plan)
        root.addWidget(self.waiting)
        self.recent = _fixed_height(Card("Recent cycles", flush=True))
        self.all_cycles = button("All cycles", "link")
        self.all_cycles.clicked.connect(lambda: self.open_history.emit("cycles"))
        self.recent.head.addWidget(self.all_cycles)
        self.recent_table = Table(CYCLE_COLS, "Nothing yet: completed cycles appear here", fit=True)
        self.recent.body.addWidget(self.recent_table)
        root.addWidget(self.recent)

        # ---- a session's numbers
        self.stats = Card()
        self.stats.body.setContentsMargins(0, 12, 0, 12)
        self.s_profit = Stat("Session profit", "Realized profit of this session, every item: coins from sales minus "
                             "their average purchase cost (tax included).\nPer hour: each item's average profit per "
                             "completed cycle ÷ its average cycle time (first buy order to last sale, pauses not "
                             "counted), added up over the items, as they trade at the same time.")
        self.s_equity = Stat("Equity", "Purse + coins in the buy orders + items owned, valued at the mid price after "
                             "tax.")
        self.s_purse = Stat("Purse", "Coins in the purse (from the scoreboard), and the coins in the buy orders.")
        self.s_stock = Stat("Stock at cost", "What the items owned cost, every item: in the inventory or listed for "
                            "sale.")
        self.s_cycles = Stat("Cycles", "Completed cycles this session, every item. A cycle is one buy run bought and "
                             "then all sold. Its profit is booked sale by sale, so the session profit rises during a "
                             "cycle.")
        self.all_stats = (self.s_profit, self.s_equity, self.s_purse, self.s_stock, self.s_cycles)
        row = hbox(spacing=0)
        for i, s in enumerate(self.all_stats):
            if i:
                row.addWidget(Line(vertical=True))
            row.addWidget(s, 1)
        self.stats.body.addLayout(row)
        root.addWidget(_fixed_height(self.stats))

        # ---- running: every item, every order
        self.items_card = _fixed_height(Card("Items", flush=True))
        self.items = Table([
            Col("Item", num=False, grow=True),
            Col("Bid / ask", tip="The best buy order and sell offer of other players (yours excluded), from the item's "
                                 "last read."),
            Col("Margin", tip="Coins per item after tax: (best offer - 0.1) x (1 - tax) - (top order + 0.1)."),
            Col("Holding", tip="Items owned (in the inventory or listed for sale) and their average cost."),
            Col("Profit", tip="Realized this session."),
            Col("Per hour", tip="Profit per hour of the item's completed cycles this session."),
            Col("Check delay", extra=True, tip="How late the item's checks ran on average (and at worst) after they were due: the "
                                   "bot works on one screen at a time, so with several items a check may wait for "
                                   "another's. A few seconds is normal; if it keeps growing, trade fewer items at once "
                                   "or check less often (Settings)."),
        ], "No item yet", row_height=46, fit=True)
        self.items_card.body.addWidget(self.items)
        root.addWidget(self.items_card)
        self.orders_card = _fixed_height(Card("Orders", flush=True))
        self.orders = Table([
            Col("Item", num=False, grow=True), Col("Order", num=False), Col("Amount"), Col("Done"), Col("Price"),
            Col("Total", tip="Buy order: amount x price, paid (-).\nSell offer: amount x price after tax, received "
                             "(+).\nNet (last row): the sum of all."),
            Col("Age"), Col("Next check"),
        ], "No open orders", fit=True, hold=30)
        self.orders_card.body.addWidget(self.orders)
        root.addWidget(self.orders_card)

        # ---- the session so far
        self.bottom = QWidget()
        self.bottom.setMinimumHeight(170)
        row = QHBoxLayout(self.bottom)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(12)
        card = Card("Equity")
        self.chart = EquityChart()
        card.body.addWidget(self.chart, 1)
        row.addWidget(card, 3)
        card = Card("Activity")
        self.full_log = button("Full log", "link")
        self.full_log.clicked.connect(lambda: self.open_history.emit("log"))
        card.head.addWidget(self.full_log)
        self.activity = QListWidget()
        self.activity.setWordWrap(True)
        self.activity.setResizeMode(QListView.ResizeMode.Adjust)
        self.activity.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.activity.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.activity.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.activity.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        card.body.addWidget(self.activity, 1)
        row.addWidget(card, 2)
        root.addWidget(self.bottom, 1)
        root.addStretch(0)
        theme.signals.changed.connect(self._recolor)

        self.refresh_results()
        self.show_state("idle")

    def show_state(self, state: str) -> None:
        """``idle``: the setup and the recent cycles. ``waiting``: started without Minecraft, so nothing is live yet.
        ``live``: the session's numbers, items and orders. ``ended``: the setup and the last session's numbers."""
        self.trade.setVisible(state in ("idle", "ended"))
        self.waiting.setVisible(state == "waiting")
        self.recent.setVisible(state in ("idle", "waiting"))
        self.stats.setVisible(state in ("live", "ended"))
        self.items_card.setVisible(state == "live")
        self.orders_card.setVisible(state == "live")
        self.bottom.setVisible(state in ("live", "ended"))

    def show_waiting(self, s: dict) -> None:
        """Which step is next, and what the bot does after the last one."""
        self.steps.set_current(1 if s.get("connected") else 0)
        self.plan.setText("Sells everything it holds, then stops." if s.get("finishing")
                          else self.trade.explain.text())

    def new_session(self) -> None:
        for s in self.all_stats:
            s.set("–")
        for t in (self.items, self.orders):
            t.fill([])
            t.reset_size()
        self.chart.set_points([])

    def refresh_results(self) -> None:
        """What the ledger knows about the items (shown while stopped)."""
        self.trade.show_results(self.ledger)
        self.recent_table.fill([cycle_cells(r) for r in self.ledger.recent_cycles(10)])

    def add_activity(self, t: float, msg: str, level: str) -> None:
        it = QListWidgetItem(f"{clock(t)}   {(msg.splitlines() or [''])[0]}")
        it.setData(Qt.ItemDataRole.UserRole, {"warning": "warn", "error": "bad"}.get(level))
        it.setForeground(QColor(tone_color(it.data(Qt.ItemDataRole.UserRole))))
        self.activity.insertItem(0, it)
        while self.activity.count() > 80:
            self.activity.takeItem(self.activity.count() - 1)

    def _recolor(self) -> None:
        for i in range(self.activity.count()):
            it = self.activity.item(i)
            it.setForeground(QColor(tone_color(it.data(Qt.ItemDataRole.UserRole))))

    def update_snapshot(self, s: dict, running: bool) -> None:
        now = time.time()
        realized, rate = s.get("realized") or 0.0, s.get("rate")
        self.s_profit.set(coins(realized, sign=True), f"{coins(rate, sign=True)} per hour" if rate is not None
                          else "Per hour: after a full cycle", sign_tone(realized))
        eq, eq0 = s.get("equity"), s.get("start_equity")
        self.s_equity.set(coins(eq), f"{coins(eq - eq0, sign=True)} since start" if None not in (eq, eq0) else "")
        held, cost, escrow = s.get("pos_total") or 0, s.get("cost_total") or 0.0, s.get("escrow_total") or 0.0
        self.s_purse.set(coins(s.get("purse")), f"{coins(escrow)} in buy orders" if escrow else "")
        self.s_stock.set(coins(cost), f"{held:,} item{'s' if held != 1 else ''}" if held else "")
        lanes = s.get("lanes") or []
        n, k = s.get("cycles") or 0, s.get("cycle_n") or 0
        secs, total = s.get("cycle_secs") or 0.0, s.get("cycle_profit_sum") or 0.0
        busy = sum(1 for ln in lanes if ln.get("cycle_elapsed") is not None) if running else 0
        last = s.get("last_cycle_profit")
        self.s_cycles.set(f"{n:,}", f"{compact(total / k, sign=True)} in {duration(secs / k)} each" if k else
                          f"{busy} in progress" if busy else "",
                          sub_tip="\n".join(x for x in (
                              f"Average: {coins(total / k, sign=True)} in {duration(secs / k)}" if k else "",
                              f"Last cycle: {coins(last, sign=True)}" if last is not None else "",
                              f"{busy} in progress" if busy else "") if x))
        if running:
            bench = {r["item"]: r for r in (s.get("auto") or {}).get("bench") or []}
            why = _held_up(s)
            self.items.fill([_item_cells(ln, bench.get(ln["item"]), now, why) for ln in lanes])
            self.orders.fill(_order_rows(lanes, now))


def _held_up(s: dict) -> str:
    """Why the bot can't work on any item now, in a few words (the status line has the details); "" when it can."""
    if s.get("paused"):
        return "paused"
    return {"waiting": "waiting for you to join the server" if s.get("connected") else "waiting for Minecraft",
            "attention": "on hold"}.get(s.get("status") or "", "")


def _item_cells(ln: dict, bench: dict | None, now: float, why: str = "") -> list[Cell]:
    bid, ask, tax = ln.get("bid"), ln.get("ask"), ln.get("tax")
    margin = (ask - TICK) * (1 - tax) - (bid + TICK) if None not in (bid, ask, tax) else None
    avg, late = ln.get("avg_cost"), ln.get("late_avg")
    doing = _doing(ln, bench, now, why)
    left = (f"\nBenchmark: {duration(max(0.0, bench['ends'] - now))} left" if bench and bench.get("started")
            and bench.get("ends") else "")
    share = f"{ln['share']:.0%} of the coins" if ln.get("share") else "No new buys"
    return [
        Cell(ln["item"], bold=True, sub=doing, tip=f"{doing}{left}\n{share}"),
        Cell("–" if bid is None and ask is None else f"{price(bid)} / {price(ask)}"),
        Cell("–" if margin is None else f"{margin:+,.1f}", sign_tone(margin)),
        Cell(f"{ln.get('pos_qty', 0):,}" + (f" @ {price(avg)}" if avg else "")),
        Cell(coins(ln.get("realized"), sign=True), sign_tone(ln.get("realized"))),
        Cell(coins(ln.get("rate"), sign=True), sign_tone(ln.get("rate"))),
        Cell("–" if late is None else f"{late:.1f}s, max {ln.get('late_max') or 0:.0f}s", "muted"),
    ]


def _order_rows(lanes: list[dict], now: float) -> list[list[Cell]]:
    rows: list[list[Cell]] = []
    net = 0.0

    def add(item: str, side: str, amount: int, done: str, o: dict, total: float, every: float) -> None:
        nonlocal net
        net += total
        due = o.get("next_check") or max(o.get("placed_at", 0), o.get("checked_at", 0)) + every
        rows.append([Cell(item), Cell(side, "good" if side == "Buy" else "info", bold=True), Cell(f"{amount:,}"),
                     Cell(done), Cell(price(o["price"])), Cell(coins(total, sign=True)),
                     Cell(duration(now - o["placed_at"]), "muted"),
                     Cell("due" if due <= now else duration(due - now), "muted")])

    for ln in lanes:
        every, b = ln.get("reprice_interval") or 60, ln.get("buy")
        if b:
            add(ln["item"], "Buy", b["qty"], f"{b.get('claimed', 0):,} claimed", b, -b["qty"] * b["price"], every)
        for o in ln.get("sells") or []:
            amount = o.get("amount") or o["qty"]
            each = o.get("net_each") or o["price"] * (1 - (ln.get("tax") or 0.0))
            add(ln["item"], "Sell", amount, f"{o.get('sold', 0):,} sold", o, amount * each, every)
    if rows:
        rows.append([Cell("Net", bold=True), *[Cell("")] * 4, Cell(coins(net, sign=True), sign_tone(net), bold=True),
                     Cell(""), Cell("")])
    return rows


def _doing(ln: dict, bench: dict | None, now: float, why: str = "") -> str:
    """What an item is doing, in a few words. ``why``: the bot can't act now (its open orders still fill)."""
    if not ln.get("reconciled"):
        txt = why or "starting: reading its orders"
    elif ln.get("retry_at") and not why:
        txt = f"a step failed: trying again in {duration(ln['retry_at'] - now)}"
    else:
        b, sells = ln.get("buy"), ln.get("sells") or []
        selling = sum(max(0, (o.get("amount") or o["qty"]) - o.get("sold", 0)) for o in sells)
        parts = []
        if b:
            parts.append(f"buying {b.get('claimed', 0):,} / {b['qty']:,}")
        elif ln.get("rebuy") and not why:
            parts.append("re-posting the buy order")
        if selling:
            parts.append(f"selling {selling:,}")
        held = ln.get("pos_qty", 0) - selling
        if held > 0 and not b:
            parts.append(f"{'holding' if why else 'listing'} {held:,}")
        if ln.get("winding"):
            txt = ("selling out, then dropped" if ln.get("leaving") else "selling out") + \
                (": " + ", ".join(parts) if parts else "")
        else:
            txt = ", ".join(parts) or why or "waiting for a margin"
    if bench is not None:
        if not bench.get("started"):
            txt += " · benchmark starts when sold out"
        else:
            r = bench.get("rate")
            txt += f" · benchmark {coins(r, sign=True)}/h" if r is not None else " · benchmark just started"
    return txt[:1].upper() + txt[1:]


# =========================================================================== settings

class SettingsPage(QWidget):
    changed = Signal()              # a bot setting
    theme_changed = Signal(str)

    def __init__(self, cfg: BotConfig, theme_mode: str):
        super().__init__()
        self.cfg = cfg
        page = scroll_page(self)
        column = QWidget()
        column.setMaximumWidth(760)
        row = hbox(None, column, None)
        row.setStretch(1, 100)          # (as wide as allowed, then centred)
        page.addLayout(row)
        page.addStretch(1)
        root = QVBoxLayout(column)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(12)
        self.saved = text("Changes are saved as you make them.", tone="muted")
        names = QVBoxLayout()
        names.setSpacing(2)
        names.addWidget(text("Settings", "h1"))
        names.addWidget(self.saved)
        root.addLayout(names)

        # --- Minecraft
        g = self._group(root, "Minecraft")
        self.open_method = Choice([("command", "/bz command"), ("npc", "Right-click the Bazaar NPC")], cfg.open_method)
        self.open_help = self._row(g.body, "Open the bazaar with", " ", self.open_method)
        self.test_btn = button("Test (places no orders)", tip="Opens the first ticked item's bazaar page, reads its "
                               "order book and your purse, then closes it.")
        self.conn_label = self._row(g.body, "Connection", "Checking…", self.test_btn)
        self.test_result = text("", "small", "muted", wrap=True)
        self.test_result.hide()
        self.test_result.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.test_result.setContentsMargins(16, 0, 16, 12)
        g.body.addWidget(self.test_result)

        # --- trading
        g = self._group(root, "Trading")
        self.check = Number(5, 120, cfg.check_interval_s, " s")
        self.check.setToolTip("Sooner keeps the orders on top more of the time; with several items the checks queue for "
                              "the one bazaar screen (see Check delay on the Dashboard).")
        self._row(g.body, "Check orders every", "Compares each order with the market and reprices it when overtaken.",
                  self.check)

        # --- stop conditions: greyed while the switch is off, but kept
        g = self._group(root, "Stop automatically")
        self.stop_on = Switch("Stop automatically", cfg.stop_enabled)
        self.stop_help = text("", "small", "muted")
        g.head.insertWidget(1, self.stop_on)
        g.head.addWidget(self.stop_help)
        self.limits = QWidget()
        limits = QVBoxLayout(self.limits)
        limits.setContentsMargins(0, 0, 0, 0)
        limits.setSpacing(0)
        g.body.addWidget(self.limits)
        self.stop_min = Number(0, 100_000, cfg.stop_after_min, " min", off=True)
        self.stop_profit = Number(0, 2_000_000_000, cfg.stop_profit, " coins", off=True)
        self.stop_loss = Number(0, 2_000_000_000, cfg.stop_loss, " coins", off=True)
        self.stop_cycles = Number(0, 100_000, cfg.stop_cycles, " cycles", off=True)
        self._row(limits, "After running for", "", self.stop_min)
        self._row(limits, "When the profit reaches", "", self.stop_profit)
        self._row(limits, "When the loss reaches", "", self.stop_loss)
        self._row(limits, "After completing", "", self.stop_cycles)
        self.limit_action = Choice([("finish", "Sell everything, then stop"), ("stop", "Stop, leave orders open")],
                                   cfg.limit_action)
        self.limit_help = self._row(limits, "Then", " ", self.limit_action)

        # --- appearance (never locked)
        g = self._group(root, "Appearance")
        self.theme = Segmented([("system", "System", "Same as Windows"), ("light", "Light", ""), ("dark", "Dark", "")],
                               theme_mode)
        self._row(g.body, "Theme", "", self.theme)

        self.inputs = (self.open_method, self.check, self.stop_on, self.stop_min, self.stop_profit, self.stop_loss,
                       self.stop_cycles, self.limit_action)
        for w in self.inputs:
            (w.currentIndexChanged if isinstance(w, Choice) else w.toggled if isinstance(w, Switch) else
             w.valueChanged).connect(self._edited)
        self.theme.changed.connect(lambda: self.theme_changed.emit(self.theme.value()))
        self._explain()

    @staticmethod
    def _group(root: QVBoxLayout, title: str) -> Card:
        g = Card(title, flush=True)
        g.body.setSpacing(0)
        g.head.setContentsMargins(16, 0, 16, 10)
        root.addWidget(g)
        return g

    @staticmethod
    def _row(rows: QVBoxLayout, title: str, note: str, control: QWidget) -> QLabel:
        """A setting: its name and what it does on the left, the control on the right. Returns the note."""
        rows.addWidget(Line())
        names = QVBoxLayout()
        names.setSpacing(1)
        names.addWidget(text(title))
        label = text(note, "small", "muted", wrap=True)
        if note:
            names.addWidget(label)
        control.setFixedSize(230, 32)
        lay = hbox(spacing=24, margins=(16, 7, 16, 7))
        lay.addLayout(names, 1)
        lay.addWidget(control, 0, Qt.AlignmentFlag.AlignVCenter)
        rows.addLayout(lay)
        return label

    def _explain(self) -> None:
        self.open_help.setText({"command": "Works anywhere you can use the command.",
                                "npc": "Stand within 4 blocks of the Bazaar NPC."}[self.open_method.currentData()])
        self.limit_help.setText({"finish": "Sells as usual, never below break-even.",
                                 "stop": "The next start picks the orders up."}[self.limit_action.currentData()])
        on = self.stop_on.isChecked()
        any_set = any(n.value() for n in (self.stop_min, self.stop_profit, self.stop_loss, self.stop_cycles))
        self.limits.setEnabled(on)
        self.stop_help.setText("Runs until you press Stop" if not on else "Stops at whichever comes first" if any_set
                               else "Set at least one limit")
        set_tone(self.stop_help, "warn" if on and not any_set else "muted")

    def _edited(self) -> None:
        self._explain()
        self.changed.emit()

    def apply(self) -> BotConfig:
        """Copy the form into the config (and return it)."""
        c = self.cfg
        c.open_method = self.open_method.currentData()
        c.check_interval_s = float(self.check.value())
        c.stop_enabled = self.stop_on.isChecked()
        c.stop_after_min = float(self.stop_min.value())
        c.stop_profit = float(self.stop_profit.value())
        c.stop_loss = float(self.stop_loss.value())
        c.stop_cycles = int(self.stop_cycles.value())
        c.limit_action = self.limit_action.currentData()
        c.strategy_params = {}          # (command-line overrides: the app trades the presets' settings)
        return c

    def show_saved(self, msg: str = "Changes are saved as you make them.", tone: str = "muted") -> None:
        set_tone(self.saved, tone)
        self.saved.setText(msg)

    def set_locked(self, locked: bool) -> None:
        for w in (*self.inputs, self.test_btn):
            w.setEnabled(not locked)
        if locked:
            self.show_saved("The bot is running: stop it to change these.", "warn")
        else:
            self.show_saved()

    def set_connection(self, state: str, msg: str) -> None:
        set_tone(self.conn_label, {"ok": "good", "warn": "warn"}.get(state, "bad"))
        self.conn_label.setText(msg)

    def set_test_result(self, msg: str, tone: str = "muted") -> None:
        set_tone(self.test_result, tone)
        self.test_result.setText(msg)
        self.test_result.show()


# =========================================================================== history

LOG_LINE = re.compile(r"(\d{4}-\d\d-\d\d) (\d\d:\d\d:\d\d),\d{3} (\w+) +(.*)")      # (see setup_logging)


def log_tail(path: Path, lines: int = 2000, size: int = 400_000) -> list[str]:
    """The newest lines of the log file, with the previous file's if it has just been rotated."""
    data = b""
    for p in (path, path.with_name(path.name + ".1")):
        try:
            with p.open("rb") as f:
                f.seek(max(0, f.seek(0, os.SEEK_END) - (size - len(data))))
                data = f.read() + data
        except OSError:
            break
        if len(data) >= size:
            break
    return data.decode("utf-8", "replace").splitlines()[-lines:]


class _LogColors(QSyntaxHighlighter):
    """The days bold, the times muted, warnings and errors in their colour."""

    def highlightBlock(self, s: str) -> None:  # noqa: N802
        if s[:1].isdigit() and s[2:3] == ":":
            what = s[LogView.INDENT:]
            parts = ((0, 8, "muted"), (LogView.INDENT, len(what),
                                       "bad" if what.startswith("Error: ") else
                                       "warn" if what.startswith("Warning: ") else None))
        else:
            parts = ((0, len(s), "muted" if s[:1].isspace() else None),)
        for start, length, tone in parts:
            f = QTextCharFormat()
            f.setForeground(QColor(tone_color(tone)))
            if s[:1].isalpha():
                f.setFontWeight(QFont.Weight.Bold)
            self.setFormat(start, length, f)


class LogView(QPlainTextEdit):
    """What the bot did, day by day, the newest at the bottom: the log file's last lines, then each new one."""
    INDENT = 10                 # (where the messages start, after the time)

    def __init__(self, path: Path):
        super().__init__()
        self.setReadOnly(True)
        self.setMaximumBlockCount(5000)
        self.setPlaceholderText("Nothing yet: what the bot does appears here")
        self.colors = _LogColors(self.document())
        theme.signals.changed.connect(self.colors.rehighlight)
        self._day = ""
        out: list[str] = []
        for s in log_tail(path):
            m = LOG_LINE.match(s)
            if m:
                out += self._lines(m[1], m[2], m[3], m[4])
            elif out:                       # (the rest of a message, such as an error's traceback)
                out.append(" " * self.INDENT + s)
        self.setPlainText("\n".join(out))

    def add(self, t: float, msg: str, level: str) -> None:
        day, at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)).split()
        self.appendPlainText("\n".join(self._lines(day, at, level.upper(), msg)))

    def _lines(self, day: str, at: str, level: str, msg: str) -> list[str]:
        """The message as lines of text, under the name of its day if that is a new one."""
        out = []
        if day != self._day:
            try:
                d = date.fromisoformat(day)
                out = [""] * bool(self._day) + [f"{d:%A} {d.day} {d:%B %Y}"]
            except ValueError:
                pass
            self._day = day
        tag = {"WARNING": "Warning: ", "ERROR": "Error: "}.get(level, "")
        first, *rest = msg.splitlines() or [""]
        return [*out, f"{at}  {tag}{first}", *(" " * self.INDENT + s for s in rest)]

    def showEvent(self, ev) -> None:  # noqa: N802
        super().showEvent(ev)
        if not ev.spontaneous():            # (opened, not just uncovered)
            QTimer.singleShot(0, lambda: self.verticalScrollBar().setValue(self.verticalScrollBar().maximum()))


class HistoryPage(QWidget):
    """Every completed cycle, every benchmark, and the log."""

    def __init__(self, ledger: Ledger):
        super().__init__()
        self.ledger = ledger
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 20)
        root.setSpacing(12)
        self.which = Segmented([("cycles", "Cycles", ""), ("bench", "Benchmarks", ""), ("log", "Log", "")], "cycles")
        self.summary = ElidedLabel("", tone="muted")
        folder = button("Open data folder", "link", tip=str(DATA_DIR))
        folder.clicked.connect(lambda: os.startfile(str(DATA_DIR)) if hasattr(os, "startfile") else None)
        names = QVBoxLayout()
        names.setSpacing(2)
        names.addWidget(text("History", "h1"))
        names.addWidget(self.summary)
        head = hbox(spacing=16)
        head.addLayout(names, 1)
        right = QWidget()
        right.setLayout(hbox(folder, self.which, spacing=16))
        head.addWidget(right, 0, Qt.AlignmentFlag.AlignBottom)
        root.addLayout(head)

        card = Card(flush=True)
        self.views = QStackedWidget()
        self.cycles = Table(CYCLE_COLS, "No completed cycles yet")
        self.bench = Table([
            Col("Time", num=False), Col("Item", num=False, grow=True), Col("Result", num=False), Col("Minutes"),
            Col("Profit", tip="Realized profit, plus the stock still held at the end valued at the instant-sell price "
                              "after tax minus its cost (so unsold stock counts at what dumping it would bring)."),
            Col("Per hour"),
            Col("Coins used", tip="The item's share of the coins (purse + orders + stock at cost) at the start of the "
                                  "benchmark.", extra=True),
            Col("Notes", num=False, grow=True),
        ], "No benchmarks yet: auto mode records them here")
        self.log = LogView(DATA_DIR / "bot.log")
        for view in (self.cycles, self.bench, self.log):
            self.views.addWidget(view)
        card.body.addWidget(self.views)
        root.addWidget(card, 1)
        self.which.changed.connect(self._switch)

    def _switch(self) -> None:
        which = self.which.value()
        self.views.setCurrentWidget({"cycles": self.cycles, "bench": self.bench, "log": self.log}[which])
        n, profit, bought, sold = self.ledger.totals()
        self.summary.setText({
            "cycles": f"{n:,} cycles · {coins(profit, sign=True)} coins profit · {int(bought):,} items bought, "
                      f"{int(sold):,} sold",
            "bench": "What each item earned when auto mode tried it",
            "log": "What the bot did, newest at the bottom. Older lines are in bot.log in the data folder."}[which])

    def refresh(self) -> None:
        self._switch()
        self.cycles.fill([cycle_cells(r) for r in self.ledger.recent_cycles(500)])
        self.bench.fill([self._bench_cells(*r) for r in self.ledger.recent_bench(200)])

    @staticmethod
    def _bench_cells(t: float, key: str, minutes: float, rate: float, data: str) -> list[Cell]:
        try:
            d = json.loads(data or "{}")
        except ValueError:
            d = {}
        # rows from older versions hold a strategy instead of a preset, and other fields
        name = d.get("item") or (PRESETS[key].item if key in PRESETS else
                                 STRATEGIES[key].name if key in STRATEGIES else key)
        profit, share, capital = d.get("profit"), d.get("share"), d.get("capital")
        res, notes = "", []
        if "kept" in d:
            res = "Kept" if d.get("kept") else "Dropped"
            if d.get("late_start"):
                notes.append("started while still selling older stock")
            if d.get("extended"):
                notes.append("ran twice as long (nothing had sold)")
            held = d.get("held_value")
            if held is not None and abs(held) >= 1:
                notes.append(f"unsold stock {coins(held, sign=True)}")
            if d.get("late_avg") is not None:
                notes.append(f"checks {d['late_avg']:.1f}s late")
        elif d.get("parked"):
            notes.append("didn't sell out in time")
        note = ", ".join(notes)
        note = note[:1].upper() + note[1:]
        return [Cell(clock_full(t), "muted"), Cell(name), Cell(res or "–", bold=res == "Kept"), Cell(f"{minutes:.1f}"),
                Cell(coins(profit, sign=True), sign_tone(profit)), Cell(coins(rate, sign=True), sign_tone(rate)),
                Cell(f"{coins(share * capital)} ({share:.0%})" if share and capital else "–"),
                Cell(note, "muted", tip=note)]
