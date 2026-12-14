"""The trading engine: owns orders, inventory and accounting; asks the strategy what to do.

Loop (one unit of work per tick, re-planned every time from fresh facts):
  1. service the live buy order when a check is due (every ``reprice_after_s``, or ``slow_check_s`` while it
     can't be moved anyway) or a "was filled!" message arrived: read the market, claim everything claimable,
     then keep / reprice (cancel + re-post the unfilled remainder) / abandon as the strategy decides
  2. service live sell offers the same way; coins of partly sold offers are claimed at most every
     ``sell_claim_s`` (at once when an offer is fully sold or repriced). Checks due within ALIGN_S of each
     other run back to back and share one product-page read (MARKET_REUSE_S), so their timers stay aligned
  3. list held items (sequential strategies: once the buy run is over or the inventory filled up)
  4. finish the cycle when everything is sold
  5. start a new buy run (profit guard permitting)
  6. otherwise sleep until the next due check, waking instantly on a "was filled!" message

Accounting: items bought = inventory delta when claiming x the order's price. Coins earned and items sold =
the server's claim message (exact), else the purse change and coins / net per item (the first chat lines
after joining are never read, so chat can be unavailable). The tile's "Filled" count is not used for it: it
is rounded on large orders, and offers keep filling around the click.

Failures: cooldown / order not created -> retry every ``cooldown_retry_s``; navigation/timeouts -> close the
GUI and retry with backoff (re-reading the orders screen every 3rd error); NPC out of reach / disconnect ->
wait. An order is never submitted twice blindly: every placement is proven (chat, purse, inventory or tile).

Items: the engine trades one or more items at once, each in its own lane (``Lane``: its orders, stock, cycle and
timers, saved under its own ledger key). The game shows one screen at a time, so the lanes take turns: each tick
does one unit of work for the lane whose work is due first; work to do at once (a fill message, items to re-list,
a wind-down) counts as due from the lane's last step, so a lane that always has something to do can't hold the
others up (``_lane_key``). Auto mode's scan reads take their turn the same way. The idle sleep wakes for the
earliest check of any lane. The trading code below works on the active
lane (``self.buy`` is ``self.lane.buy``, ...); ``_use`` switches it, and the client's item with it.
Several lanes split the coins: a lane's buy orders may use its ``share`` of the capital (purse + every lane's buy
orders and stock at cost), less what it already has in orders and stock. They share the inventory too, so with
several lanes bought items are listed while the buy order still fills. A step that fails for one item (a price
the server refused, the order limit, a navigation error) holds back only that lane for a while (``retry_at``);
the others carry on. A lane can be wound down: no new buys, everything sold as usual, then it is flat (and left,
for a lane that is being dropped). Items with orders or stock left from an earlier run are wound down this way
from Start; Finish up winds every lane down and stops when the last one is flat.
"""

from __future__ import annotations

import contextlib
import logging
import sys
import threading
import time
import traceback
from dataclasses import asdict, dataclass, field
from typing import Callable

from .. import catalog
from ..bazaar.client import (BazaarClient, BazaarError, CannotCancelError, ClaimResult, ClientConfig,
                             CooldownError, DailyLimitError, Interrupted, ItemNotFoundError, NotNearNpcError,
                             OrderLimitError, PriceRejectedError, ScreenOpenError, UnknownOutcomeError)
from ..bazaar.parse import OrderTile, Screen, View
from ..bazaar.strings import Strings
from ..bridge import Bridge, BridgeDisconnected, BridgeError
from ..strategies import ActiveBuy, ActiveSell, Ctx, Decision, Market, Strategy, create
from ..text import clean, norm, parse_number
from .config import CONFIG_DIR, DATA_DIR, STRATEGY, BotConfig
from .ledger import Ledger

log = logging.getLogger("bazaarbot")


class AlreadyRunningError(RuntimeError):
    pass


class InstanceLock:
    """Only one engine may drive the game at a time (two would fight over the same menus)."""

    def __init__(self, path):
        self.path = path
        self.fh = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+")
        try:
            if sys.platform == "win32":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            raise AlreadyRunningError("another Bazaar Trader instance is already running") from None
        self.fh = fh

    def release(self) -> None:
        if self.fh is None:
            return
        try:
            if sys.platform == "win32":
                import msvcrt
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        self.fh.close()
        self.fh = None


ZERO_CYCLE = {"bought": 0, "cost": 0.0, "sold": 0, "proceeds": 0.0, "profit": 0.0}
STATE_PREFIX = "engine:"   # ledger key of an item's saved state: engine:<item, normalized>


def state_key(item: str) -> str:
    return STATE_PREFIX + norm(item)


def state_flat(st: dict) -> bool:
    """A saved state with no buy order, re-post, offer or stock."""
    return not (st.get("buy") or st.get("rebuy") or st.get("sells") or (st.get("pos_qty") or 0) > 0)


def saved_states(ledger: Ledger) -> dict[str, dict]:
    """The saved state of every item traded (item -> state)."""
    out: dict[str, dict] = {}
    legacy = ledger.get("engine")             # an older version's single key
    if legacy and legacy.get("item"):
        out[legacy["item"]] = legacy
    for _, st in ledger.prefixed(STATE_PREFIX):
        if isinstance(st, dict) and st.get("item"):
            out[st["item"]] = st
    return out


def leftover_items(ledger: Ledger, items) -> list[str]:
    """Items not in ``items`` with orders or stock the bot still tracks (an item traded earlier and stopped with
    its orders open, or no longer chosen)."""
    skip = {norm(i) for i in ([items] if isinstance(items, str) else items)}
    return [i for i, st in saved_states(ledger).items() if norm(i) not in skip and not state_flat(st)]


QUICK_RESTART_S = 120.0   # a cycle that continues across a restart this short stays in the per-hour sample
ALIGN_S = 5.0             # right after a check, other orders due within this many seconds are checked too
MARKET_REUSE_S = 6.0      # a product-page read this recent is reused by the next check (if no order changed)
LOCK_TTL = 15.0           # input lock lease (s); renewed every LOCK_RENEW s while the bot trades
LOCK_RENEW = 4.0
MISSING_RETRY_S = 600.0   # an item the bazaar doesn't list, but the bot still holds or has orders of: look again
LOCK_MESSAGE = "Pause or stop the bot in the Bazaar Trader window to use Minecraft."


@dataclass(eq=False)
class Lane:
    """One item the engine trades: its orders, stock, cycle and timers (the engine's trading code works on the
    active lane through properties of the same names: ``Engine.buy`` is ``Engine.lane.buy``, ...)."""
    item: str
    strategy: Strategy
    item_sbid: str | None = None    # its product id and how many fit in a slot (see catalog.py)
    stack: int = 64
    share: float = 1.0              # of the capital this item's buy orders may use (several items split it)
    winding: bool = False           # no new buys: cancel the buy order, sell everything, claim the coins
    remove_when_flat: bool = False  # ... then leave the engine (a dropped item, or one left from an earlier run)
    # live trading state (persisted under the item's own key)
    phase: str = "BUY"
    buy: ActiveBuy | None = None
    sells: list = field(default_factory=list)       # list[ActiveSell]
    pos_qty: int = 0                # items we own: in the inventory + unsold in our offers
    pos_cost: float = 0.0           # total cost basis of pos_qty
    cost_estimated: bool = False
    run_bought: int = 0             # items bought in the current buy run
    rebuy: dict | None = None       # a buy run interrupted between cancel and re-post: {"qty","target","first"}
    buy_needs_claim: bool = False   # inventory filled up while claiming: list, then claim the rest
    cycle_started: float = field(default_factory=time.time)
    cycle_stats: dict = field(default_factory=lambda: dict(ZERO_CYCLE))
    cycle_paused: float = 0.0       # time paused during the current cycle
    cycle_sampled: bool = True      # the current cycle was watched from its start (a restart of at most
                                    # QUICK_RESTART_S keeps it); otherwise it stays out of the per-hour sample
    # this session
    realized: float = 0.0
    cycles: int = 0
    cycle_n: int = 0                # completed cycles in the per-hour sample
    cycle_secs: float = 0.0         # ... their total active time (pauses not counted)
    cycle_profit_sum: float = 0.0   # ... and their total profit -> profit per hour = sum / secs
    last_cycle_profit: float | None = None
    # timers and flags
    fill_buy: bool = False          # a "was filled!" line for the buy order: act now
    fill_sell: bool = False
    next_entry_check: float = 0.0
    claim_retry_at: float = 0.0
    mcache: tuple | None = None     # (time, client.book_version, Product) of the last product-page read
    last_market: Market | None = None
    last_market_t: float | None = None
    swept_at: float = 0.0           # last time the orders screen was swept (claims)
    align_until: float = 0.0        # until then, checks due within ALIGN_S count as due (see _check_due)
    relist: bool = False            # a sell offer was just cancelled: list its items before touching another
    finish_checked: bool = False    # winding down: the orders screen was checked for untracked orders
    flat_at: float | None = None    # when the last wind-down left the item flat (nothing held or listed)
    reconciled: bool = False        # state rebuilt from the server (only then is it traded, and saved on exit)
    switched: bool = False          # added mid-session: a cycle in its saved state went on unwatched
    retry_at: float = 0.0           # a step of this item failed: the lane waits until then (the others don't)
    fails: int = 0                  # failed steps in a row (the backoff)
    missing: int = 0                # times the bazaar's search didn't list it
    acted_at: float = 0.0           # when it last did a step (lanes take turns: see Engine._lane_order)
    turn: int = 0                   # ... and the engine's step count then (ties)
    late_n: int = 0                 # checks done, and how late after they were due (several items share the screen)
    late_sum: float = 0.0
    late_max: float = 0.0
    added_at: float = field(default_factory=time.time)

    def interval(self, o: ActiveBuy | ActiveSell) -> float:
        return self.strategy.slow_interval if o.slow else self.strategy.reprice_interval

    def next_check(self, o: ActiveBuy | ActiveSell) -> float:
        return o.last_check + self.interval(o)

    @property
    def flat(self) -> bool:
        """Nothing of the item bought, held or listed (as far as the state knows)."""
        return not (self.buy or self.rebuy or self.sells or self.pos_qty > 0)

    @property
    def escrow(self) -> float:
        """Coins in the buy order (its unclaimed part, filled or not)."""
        b = self.buy
        return b.price * max(0, b.qty - b.claimed) if b else 0.0

    @property
    def exposure(self) -> float:
        """Coins this item holds: in its buy order, and in its stock at cost."""
        return self.escrow + self.pos_cost

    @property
    def held_est(self) -> int:
        """Items of it in the inventory, as far as the state knows (owned but not listed)."""
        return max(0, self.pos_qty - sum(s.qty for s in self.sells))

    @property
    def rate(self) -> float | None:
        """Profit per hour of its completed cycles this session (None before the first)."""
        return self.cycle_profit_sum / self.cycle_secs * 3600 if self.cycle_n and self.cycle_secs > 0 else None

    def wind_down(self) -> None:
        """No new buys: cancel the buy order, sell everything of the item, claim the coins (then ``flat_at``)."""
        self.winding = True
        self.flat_at = None
        self.finish_checked = False
        self.fill_buy = self.buy is not None    # act now rather than at the next scheduled check
        self.fill_sell = bool(self.sells)

    def stop_winding(self) -> None:
        self.winding = False
        self.remove_when_flat = False

    def note_late(self, seconds: float) -> None:
        self.late_n += 1
        self.late_sum += max(0.0, seconds)
        self.late_max = max(self.late_max, seconds)


def _lane_attr(name: str) -> property:
    """An engine attribute that is the active lane's (see Lane)."""
    return property(lambda self: getattr(self.lane, name), lambda self, v: setattr(self.lane, name, v))


class Engine:
    # the active lane's state, under the names the trading code has always used
    item = _lane_attr("item")
    strategy = _lane_attr("strategy")
    winding = _lane_attr("winding")
    flat_at = _lane_attr("flat_at")
    phase = _lane_attr("phase")
    buy = _lane_attr("buy")
    sells = _lane_attr("sells")
    pos_qty = _lane_attr("pos_qty")
    pos_cost = _lane_attr("pos_cost")
    cost_estimated = _lane_attr("cost_estimated")
    run_bought = _lane_attr("run_bought")
    rebuy = _lane_attr("rebuy")
    buy_needs_claim = _lane_attr("buy_needs_claim")
    cycle_started = _lane_attr("cycle_started")
    cycle_stats = _lane_attr("cycle_stats")
    _cycle_paused = _lane_attr("cycle_paused")
    _cycle_sampled = _lane_attr("cycle_sampled")
    _fill_buy = _lane_attr("fill_buy")
    _fill_sell = _lane_attr("fill_sell")
    _next_entry_check = _lane_attr("next_entry_check")
    _claim_retry_at = _lane_attr("claim_retry_at")
    _mcache = _lane_attr("mcache")
    last_market = _lane_attr("last_market")
    _swept_at = _lane_attr("swept_at")
    _align_until = _lane_attr("align_until")
    _relist = _lane_attr("relist")
    _finish_checked = _lane_attr("finish_checked")
    _reconciled = _lane_attr("reconciled")
    _switched = _lane_attr("switched")

    def __init__(self, cfg: BotConfig, ledger: Ledger | None = None,
                 on_event: Callable[[str, dict], None] | None = None,
                 bridge_factory: Callable[[], Bridge] | None = None,
                 items: catalog.Catalog | None = None):
        self.cfg = cfg                  # read only: shared with the GUI
        self.catalog = items or catalog.load()
        self.auto = None                # auto mode's controller (engine/auto.py), stepped every tick
        self.ledger = ledger or Ledger(DATA_DIR / "bazaarbot.db")
        self.on_event = on_event or (lambda kind, data: None)
        self.bridge_factory = bridge_factory or (lambda: Bridge(port=cfg.port))
        self.strings = Strings.load(CONFIG_DIR / "strings.json")
        self.br: Bridge | None = None
        self.client: BazaarClient | None = None
        # the items traded: those chosen (manual), or none at first (auto mode adds them). self.lane is the active
        # one; with no lanes it is a stand-in that is never traded.
        chosen = [] if cfg.auto.enabled else cfg.items or [cfg.item] * bool(cfg.item)
        self.lanes: list[Lane] = [self._new_lane(i, share=1.0 / len(chosen)) for i in chosen]
        self.lane: Lane = self.lanes[0] if self.lanes else self._new_lane(cfg.item)
        self._acting: Lane | None = None    # the lane whose step is running (a failure holds back only that lane)
        self._turns = 0                     # steps taken (Lane.turn)
        self._session_live = False          # the first reconcile of the session is done (lanes added later are
                                            # mid-session: see Lane.switched)

        self._stop = threading.Event()
        self._pause = threading.Event()
        self.status = "stopped"
        self.detail = ""
        self.finishing = False          # wind down: cancel the buy orders, sell everything, then stop
        self._stop_why = ""             # why it stopped by itself, when there was nothing to trade
        self.pauses = 0                 # pauses this session (auto mode voids a benchmark that was paused)
        self.paused_total = 0.0         # seconds paused this session
        self._finish_noted = False
        self._resync = False            # the state may be stale (paused, out of the game, unknown outcome): reconcile
        self._resync_from: dict | None = None   # facts from before the pause, for the "while paused" report
        self._pause_chat: tuple | None = None    # (bridge, chat seq, time) at the pause: claims made by hand after it
        self._chat_gap = False                   # a server join since then: the first chat lines were dropped
        self._interruptible = True      # pause/stop may abandon the current step (off while shutting down)
        self._need_player = False       # waiting for the player (e.g. to walk back to the NPC): input unlocked
        # input lock: the mod ignores the player's mouse/keyboard while the bot trades
        self._lock_mutex = threading.Lock()
        self._lock_want = False
        self.lock_state = "off"         # on | off | unsupported
        self.tax_exact: float | None = None

        # session stats (all items)
        self.session_start = time.time()
        self.realized = 0.0
        self.cycles = 0
        self.cycle_n = 0                # completed cycles in the per-hour sample (see Lane.cycle_sampled)
        self.cycle_secs = 0.0           # ... their total active time (pauses not counted)
        self.cycle_profit_sum = 0.0     # ... and their total profit
        self._paused_at: float | None = None    # when the pause in progress began
        self.cooldowns = 0
        self.errors = 0
        self._consecutive_errors = 0
        self.last_market_t: float | None = None
        self.last_equity: float | None = None
        self.start_equity: float | None = None
        self.last_cycle_profit: float | None = None
        self._sample_requested = threading.Event()
        self._last_note: dict[str, float] = {}
        self._rec: dict | None = None   # the check being recorded (ledger "check" event)

    def _new_lane(self, item: str, strategy: Strategy | None = None, **kw) -> Lane:
        known = self.catalog.find(item)     # (an item the list doesn't have is matched by its name alone)
        return Lane(item, strategy or self._strategy_for(item), known.id if known else None,
                    known.stack if known else 64, **kw)

    def _strategy_for(self, item: str) -> Strategy:
        """Every item is traded the same way: Top-Order Flip with its defaults, the one setting the app shows (how
        often orders are checked) and the command line's ``--param``. Strategy settings saved by older versions are
        not used. Only ``--item`` can have another strategy."""
        cfg = self.cfg
        if not cfg.items and cfg.strategy != STRATEGY and norm(item) == norm(cfg.item):
            return create(cfg.strategy, **cfg.params_for(cfg.strategy))
        cli = cfg.strategy_params if cfg.strategy == STRATEGY else {}
        return create(STRATEGY, **{"reprice_after_s": float(cfg.check_interval_s), **cli})

    # ================================================================== lanes

    def _use(self, lane: Lane) -> None:
        """Make ``lane`` the active one: the trading code and the client work on its item from here."""
        self.lane = lane
        if self.client is not None:
            self.client.set_item(lane.item, lane.item_sbid, lane.stack)

    @contextlib.contextmanager
    def _on(self, lane: Lane):
        """Work on ``lane`` for a moment, then go back to the active lane."""
        prev = self.lane
        self._use(lane)
        try:
            yield
        finally:
            self._use(prev)

    def lane_of(self, item: str) -> Lane | None:
        return next((ln for ln in self.lanes if norm(ln.item) == norm(item)), None)

    def add_lane(self, item: str, strategy: Strategy | None = None, share: float = 1.0, winding: bool = False,
                 remove_when_flat: bool = False) -> Lane:
        """Trade ``item`` too (engine thread). Its state is rebuilt by a reconcile before its first step."""
        lane = self.lane_of(item)
        if lane is not None:
            return lane
        lane = self._new_lane(item, strategy, share=share, winding=winding, remove_when_flat=remove_when_flat,
                              switched=self._session_live)
        self.lanes.append(lane)
        self.ledger.event("lane", item=item, action="added", share=share, winding=winding)
        self._emit("lanes", {"item": item, "action": "added"})
        return lane

    def remove_lane(self, lane: Lane) -> None:
        """Stop trading ``lane``'s item (engine thread): only when it is flat. Its state stays saved."""
        if lane not in self.lanes:
            return
        if not lane.flat:
            raise RuntimeError(f"can't drop {lane.item}: it still has orders or stock")
        if lane.reconciled:
            with self._on(lane):
                self._save()
        self.lanes.remove(lane)
        if self.lane is lane and self.lanes:
            self._use(self.lanes[0])
        self.ledger.event("lane", item=lane.item, action="removed")
        self._emit("lanes", {"item": lane.item, "action": "removed"})

    def drop_lane(self, lane: Lane) -> None:
        """Wind ``lane`` down (no new buys, everything sold), then remove it when it is flat."""
        lane.share = 0.0
        lane.remove_when_flat = True
        lane.wind_down()

    def _adopt_leftovers(self) -> list[Lane]:
        """Items with orders or stock left from an earlier run (not traded now): sold out, then dropped."""
        added = []
        for item in self.leftover_items():
            st = saved_states(self.ledger).get(item) or {}
            added.append(self.add_lane(item, share=0.0, winding=True, remove_when_flat=True))
            if st.get("buy") or st.get("rebuy"):
                self.note(f"{item}: a buy order is left from an earlier run; it is cancelled and what it bought is "
                          "sold", "warning")
        return added

    # ================================================================== public API

    def stop(self) -> None:
        """Stop at the next safe point (within a second or two); open orders stay listed."""
        self._stop.set()
        self._unlock_soon()

    def pause(self, paused: bool = True) -> None:
        """Pause at the next safe point and give Minecraft back to the player at once; on resume the bot re-reads
        purse, orders and inventory before it carries on."""
        if paused:
            self._pause.set()
            self._unlock_soon()
        else:
            self._pause.clear()
        self._emit("status", {})

    def finish(self) -> None:
        """Wind down: claim, cancel the buy order(s), sell everything held, claim the coins, then stop (every
        item traded, and the items with orders or stock left from earlier runs)."""
        self.finishing = True
        for lane in list(self.lanes):
            lane.fill_buy = lane.buy is not None    # act now rather than at the next scheduled check
            lane.fill_sell = bool(lane.sells)
        self._pause.clear()
        self._emit("status", {})

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    @property
    def paused(self) -> bool:
        return self._pause.is_set()

    def request_sample(self) -> float:
        """Ask the engine thread for a fresh market read (equity sample); returns the request time."""
        t = time.time()
        self._sample_requested.set()
        return t

    def set_strategy(self, strategy: Strategy) -> None:
        """Hot-swap the active item's pricing policy. Positions and orders carry over untouched."""
        self.strategy = strategy
        self.note(f"strategy -> {strategy.name}")
        self._emit("strategy", {"key": strategy.key})

    def wind_down(self) -> None:
        """The active item: stop buying, cancel the buy order, sell everything, claim the coins; then carry on
        (``flat_at`` is set). Finish up takes over from it."""
        self.lane.wind_down()

    def stop_winding(self) -> None:
        self.lane.stop_winding()

    @property
    def flat(self) -> bool:
        """Nothing of the active item bought, held or listed (as far as the state knows)."""
        return self.lane.flat

    def rate(self) -> float | None:
        """Profit per hour now: each item's completed cycles this session (profit / their active time), summed
        over the items traded (they trade at the same time). None before a cycle completes."""
        rates = [ln.rate for ln in list(self.lanes) if ln.rate is not None]
        return sum(rates) if rates else None

    def snapshot(self) -> dict:
        m = self.last_market
        lanes = list(self.lanes)
        return {
            "item": self.item, "winding": self.winding, "items": [ln.item for ln in lanes],
            "lanes": [self._lane_snapshot(ln) for ln in lanes], "rate": self.rate(),
            "pos_total": sum(ln.pos_qty for ln in lanes), "cost_total": sum(ln.pos_cost for ln in lanes),
            "escrow_total": sum(ln.escrow for ln in lanes),
            "auto": self.auto.snapshot() if self.auto is not None else None,
            "status": self.status, "detail": self.detail, "phase": self.phase, "strategy": self.strategy.name,
            "strategy_key": self.strategy.key,
            "buy": {**asdict(self.buy), "next_check": self._next_check(self.buy)} if self.buy else None,
            "sells": [{**asdict(s), "next_check": self._next_check(s)} for s in self.sells],
            "pos_qty": self.pos_qty, "avg_cost": self.avg_cost, "cost_estimated": self.cost_estimated,
            "realized": self.realized, "cycles": self.cycles, "cooldowns": self.cooldowns, "errors": self.errors,
            "uptime": time.time() - self.session_start, "equity": self.last_equity,
            "purse": m.purse if m else None, "bid": m.bid if m else None, "ask": m.ask if m else None,
            "tax": self._tax(None), "paused": self._pause.is_set(), "cycle": dict(self.cycle_stats),
            "timings": dict(self.client.timings) if self.client else {},
            "start_equity": self.start_equity, "last_market_t": self.last_market_t,
            "last_cycle_profit": self.last_cycle_profit, "reprice_interval": self.strategy.reprice_interval,
            "session_start": self.session_start, "rebuy": self.rebuy,
            "finishing": self.finishing, "input_lock": self.lock_state, "need_player": self._need_player,
            "connected": bool(self.br is not None and self.br.connected), "live": self._session_live,
            "cycle_n": self.cycle_n, "cycle_secs": self.cycle_secs, "cycle_profit_sum": self.cycle_profit_sum,
            "cycle_elapsed": self._cycle_elapsed(), "cycle_sampled": self._cycle_sampled,
            "buy_target": self.buy.target if self.buy else (int(self.rebuy["target"]) if self.rebuy else None),
        }

    def _lane_snapshot(self, ln: Lane) -> dict:
        m, b = ln.last_market, ln.buy
        return {
            "item": ln.item, "share": ln.share, "winding": ln.winding or self.finishing,
            "leaving": ln.remove_when_flat, "phase": ln.phase, "strategy": ln.strategy.name,
            "buy": {**asdict(b), "next_check": ln.next_check(b)} if b else None,
            "sells": [{**asdict(s), "next_check": ln.next_check(s)} for s in list(ln.sells)],
            "rebuy": ln.rebuy, "pos_qty": ln.pos_qty, "pos_cost": ln.pos_cost,
            "avg_cost": ln.pos_cost / ln.pos_qty if ln.pos_qty > 0 else None, "cost_estimated": ln.cost_estimated,
            "realized": ln.realized, "cycles": ln.cycles, "cycle_n": ln.cycle_n, "cycle_secs": ln.cycle_secs,
            "cycle_profit_sum": ln.cycle_profit_sum, "rate": ln.rate, "cycle": dict(ln.cycle_stats),
            "cycle_elapsed": self._cycle_elapsed(ln), "cycle_sampled": ln.cycle_sampled,
            "bid": m.bid if m else None, "ask": m.ask if m else None, "tax": m.tax if m else None,
            "last_market_t": ln.last_market_t, "reprice_interval": ln.strategy.reprice_interval,
            "late_avg": ln.late_sum / ln.late_n if ln.late_n else None, "late_max": ln.late_max if ln.late_n else None,
            "retry_at": ln.retry_at if ln.retry_at > time.time() else None, "reconciled": ln.reconciled,
            "flat_at": ln.flat_at, "escrow": ln.escrow,
        }

    def _cycle_elapsed(self, lane: Lane | None = None) -> float | None:
        """Active time of the cycle in progress, pauses not counted; None until it has a buy order or stock (so a
        wait for margin between cycles is not timed)."""
        ln = lane or self.lane
        if not (ln.buy or ln.rebuy or ln.sells or ln.pos_qty > 0 or ln.cycle_stats.get("bought")):
            return None
        now = time.time()
        paused = ln.cycle_paused + (now - self._paused_at if self._paused_at else 0.0)
        return max(0.0, now - ln.cycle_started - paused)

    @property
    def avg_cost(self) -> float | None:
        return self.pos_cost / self.pos_qty if self.pos_qty > 0 else None

    # ================================================================== logging/events

    def note(self, msg: str, level: str = "info", key: str | None = None, every: float = 0.0) -> None:
        """Log a message; with ``key``/``every`` the same note is not repeated more often than every N s."""
        if key:
            now = time.time()
            if now - self._last_note.get(key, 0) < every:
                return
            self._last_note[key] = now
        getattr(log, level if level in ("info", "warning", "error") else "info")(msg)
        self._emit("log", {"msg": msg, "level": level, "t": time.time()})

    def _emit(self, kind: str, data: dict) -> None:
        try:
            self.on_event(kind, data)
        except Exception:
            pass

    def _set_status(self, status: str, detail: str = "") -> None:
        if (status, detail) != (self.status, self.detail):
            self.status, self.detail = status, detail
            self._emit("status", {"status": status, "detail": detail})

    # ================================================================== persistence

    def _save(self) -> None:
        legacy = self.ledger.get("engine")
        if legacy is not None and norm(legacy.get("item") or "") == norm(self.item):
            self.ledger.delete("engine")    # replaced by the per-item key below
        self.ledger.put(state_key(self.item), {
            "item": self.item, "phase": self.phase,
            "buy": asdict(self.buy) if self.buy else None, "sells": [asdict(s) for s in self.sells],
            "pos_qty": self.pos_qty, "pos_cost": self.pos_cost, "cost_estimated": self.cost_estimated,
            "run_bought": self.run_bought, "rebuy": self.rebuy, "buy_needs_claim": self.buy_needs_claim,
            "tax_exact": self.tax_exact, "cycle_started": self.cycle_started, "cycle_stats": self.cycle_stats,
            "cycle_paused": self._cycle_paused, "cycle_sampled": self._cycle_sampled, "saved_at": time.time(),
        })

    def _load(self) -> dict:
        st = self.ledger.get(state_key(self.item))
        if st is None:                      # saved by an older version: one key for the one item traded
            st = self.ledger.get("engine") or {}
        return st if norm(st.get("item") or "") == norm(self.item) else {}

    def saved_states(self) -> dict[str, dict]:
        """The saved state of every item traded (item -> state)."""
        return saved_states(self.ledger)

    def leftover_items(self) -> list[str]:
        """Items not traded now with orders or stock the bot still tracks (traded earlier and stopped with orders
        open, or no longer chosen)."""
        return leftover_items(self.ledger, [ln.item for ln in self.lanes])

    # ================================================================== main loop

    def run(self) -> None:
        lock = InstanceLock(DATA_DIR / "engine.lock")
        try:
            lock.acquire()
        except AlreadyRunningError as e:
            self.note(str(e), "error")
            self._set_status("stopped", str(e))
            return
        try:
            self._run()
        finally:
            lock.release()

    def _run(self) -> None:
        self._stop.clear()
        self.session_start = time.time()
        self._session_live = False
        self._set_status("starting")
        self.ledger.event("session_start", strategy=self.strategy.key, item=self.item,
                          items=[ln.item for ln in self.lanes], auto=self.auto is not None)
        left = self._adopt_leftovers()
        if left:
            self.note(f"also selling out {', '.join(ln.item for ln in left)}: orders or stock left from an earlier "
                      "run (no new buys for " + ("it" if len(left) == 1 else "them") + ")")
        try:
            while not self.stopping:
                self._acting = None
                try:
                    self._ensure_connected()
                    if self._pause.is_set():
                        self._loop()            # handles the pause (and re-reads everything on resume)
                        continue
                    self._input_lock(not self._need_player)     # the bot is about to use the bazaar screens
                    self._reconcile()
                    self._loop()
                except Interrupted:
                    continue                    # pause/stop requested: the next pass handles it
                except BridgeDisconnected:
                    if self.stopping:
                        break
                    self._set_status("waiting", "Open Minecraft with the Bazaar Bridge mod")
                    if self._session_live:
                        self.note("bridge disconnected; waiting for Minecraft", "warning")
                    self.br = None
                    self.lock_state = "off"
                    self._stop.wait(5)
                except (BazaarError, BridgeError, TimeoutError) as e:
                    # reconcile itself failed (e.g. not at the NPC yet): wait and retry
                    try:
                        self._handle_error(e)
                    except Interrupted:
                        pass
                    except BridgeDisconnected:
                        self.br = None
        finally:
            self._shutdown()

    def _loop(self) -> None:
        while not self.stopping:
            self._acting = None
            try:
                if self._pause.is_set():
                    self._pause_and_resume()
                    continue
                if self._check_stop_conditions():
                    return
                if self.br is None or not self.br.connected:
                    raise BridgeDisconnected("bridge closed")
                if not self._in_game():
                    self._resync = True         # anything may have happened meanwhile: re-read it once back
                    self._input_lock(False)
                    self._set_status("waiting", "Join the server in Minecraft (it is unlocked)")
                    self.note("not in game; waiting", "warning", key="notingame", every=60)
                    self._sleep(5)
                    continue
                if self.finishing and not self._finish_noted:
                    self._finish_noted = True
                    self.note("finishing up: no new buys; cancelling the buy order, selling everything, then stopping")
                self._input_lock(not self._need_player)
                if self._resync:
                    self._reconcile()           # cleared only when it succeeds; a failure is retried from here
                    continue
                pending = [ln for ln in self.lanes if not ln.reconciled]
                if pending:
                    self._reconcile(pending)    # items just added (auto mode): read before they trade
                    continue
                self._set_status("finishing" if self.finishing else "running", self._describe())
                acted = self._tick()
                self._consecutive_errors = 0
                self._need_player = False
                if not acted:
                    self._idle()
            except Interrupted:
                continue                    # pause/stop: handled at the top of the loop
            except BridgeDisconnected:
                raise
            except Exception as e:
                try:
                    self._handle_error(e)
                except (BridgeDisconnected, Interrupted):
                    raise
                except Exception as e2:  # the error handler itself must never kill the bot
                    log.exception(f"error handler failed: {e2}")
                    self._sleep(10)

    # ------------------------------------------------------------------ pause

    def _facts(self) -> dict:
        """What the player could change while the bot is paused: purse, and for each item the inventory and our
        orders."""
        c = self.client
        f: dict = {"purse": None, "items": {}}
        if c is not None:
            try:
                f["purse"] = c.purse_or_none()
            except (BridgeError, TimeoutError, BazaarError):
                pass
        for lane in list(self.lanes):
            held = None
            if c is not None:
                with self._on(lane):
                    try:
                        held = c.inventory_count()
                    except (BridgeError, TimeoutError, BazaarError):
                        pass
            b = lane.buy
            f["items"][lane.item] = {"held": held, "buy": (b.qty, b.claimed, b.price) if b else None,
                                     "sells": sorted((s.amount, s.sold, s.price) for s in lane.sells),
                                     "escrow": lane.escrow}
        return f

    def _pause_and_resume(self) -> None:
        """Paused: give Minecraft back to the player and wait. Resumed: re-read purse, orders and inventory, say
        what changed, and carry on from there."""
        t0 = self._paused_at = time.time()
        self.pauses += 1
        self._input_lock(False)
        self._safe_close()
        if self._resync_from is None:       # a second pause before the first resume re-synced keeps the older facts
            self._resync_from = self._facts()
            self._pause_chat = (self.br, self.br.chat_seq(), time.time()) if self.br is not None else None
            self._chat_gap = False
        self._resync = True                 # the player may change anything while paused
        self.note("paused: Minecraft is unlocked; press Resume to continue")
        self._set_status("paused", "Minecraft is unlocked · press Resume to continue")
        while self._pause.is_set() and not self.stopping:
            self._stop.wait(0.25)
        for lane in self.lanes:
            lane.cycle_paused += time.time() - t0   # not part of the cycles' time
        self.paused_total += time.time() - t0
        self._paused_at = None
        if self.stopping:
            return
        self.note(f"resumed after {_dur(time.time() - t0)}: checking purse, orders and inventory")
        if self.br is None or not self.br.connected or not self._in_game():
            return                              # the loop waits for Minecraft, then re-syncs
        self._input_lock(True)
        self._reconcile()                       # if it fails (e.g. not at the NPC) the loop retries it before trading

    def _report_changes(self, a: dict, b: dict) -> None:
        parts = []
        if a["purse"] is not None and b["purse"] is not None and abs(b["purse"] - a["purse"]) >= 1:
            parts.append(f"purse {a['purse']:,.0f} -> {b['purse']:,.0f} ({b['purse'] - a['purse']:+,.0f})")
        ia = a["items"] if "items" in a else {self.item: a}
        ib = b["items"] if "items" in b else {self.item: b}
        several = len(set(ia) | set(ib)) > 1
        fmt_b = (lambda x: "none" if not x else f"{x[0]:,}x @ {x[2]:,.1f} ({x[1]:,} claimed)")
        for item in ia:
            x, y = ia[item], ib.get(item)
            if y is None:
                continue
            pre = f"{item}: " if several else ""
            if x["held"] is not None and y["held"] is not None and x["held"] != y["held"]:
                parts.append(f"{item} in the inventory {x['held']:,} -> {y['held']:,}")
            if x["buy"] != y["buy"]:
                parts.append(f"{pre}buy order {fmt_b(x['buy'])} -> {fmt_b(y['buy'])}")
            if abs(x["escrow"] - y["escrow"]) >= 1:
                parts.append(f"{pre}coins in the buy order {x['escrow']:,.0f} -> {y['escrow']:,.0f}")
            if x["sells"] != y["sells"]:
                parts.append(f"{pre}sell offers {len(x['sells'])} -> {len(y['sells'])} "
                             f"({sum(s[0] - s[1] for s in y['sells']):,} items listed)")
        self.note("while paused: " + ("; ".join(parts) if parts else "nothing changed"))

    # ------------------------------------------------------------------ input lock

    def _input_lock(self, on: bool) -> None:
        """Lock (or unlock) the player's mouse and keyboard in Minecraft. Needs Bazaar Bridge 0.3.0+."""
        br = self.br
        with self._lock_mutex:
            self._lock_want = on
            if br is None or not br.connected:
                return
            if "lock" not in br.features:
                if on and self.lock_state != "unsupported":
                    self.lock_state = "unsupported"
                    self.note("input lock unavailable: restart Minecraft to load Bazaar Bridge 0.3.0", "warning")
                return
            want = "on" if on else "off"
            if want == self.lock_state:
                return
            try:
                br.lock_input(on, ttl=LOCK_TTL, message=LOCK_MESSAGE)
                self.lock_state = want
            except (BridgeError, TimeoutError) as e:
                log.warning(f"input lock {want} failed: {e}")

    def _unlock_soon(self) -> None:
        """Called from the GUI thread on pause/stop: unlock now (on a helper thread, never blocking the UI)."""
        threading.Thread(target=self._input_lock, args=(False,), name="unlock", daemon=True).start()

    def _lock_heartbeat(self, br: Bridge) -> None:
        """Renew the lock lease while wanted; it lapses by itself if this process freezes or dies."""
        while br.connected and not self._stop.is_set():
            self._stop.wait(LOCK_RENEW)
            with self._lock_mutex:
                if self._lock_want and self.lock_state == "on" and br is self.br and br.connected:
                    try:
                        br.lock_input(True, ttl=LOCK_TTL, message=LOCK_MESSAGE)
                    except (BridgeError, TimeoutError, OSError):
                        pass

    def _handle_error(self, e: Exception) -> None:
        if isinstance(e, CooldownError):
            self.cooldowns += 1
            self.ledger.event("cooldown", text=str(e))
            self._set_status("cooldown", f"server cooldown; retrying in {self.cfg.cooldown_retry_s:.0f}s")
            self.note(f"cooldown: {e} -> retry in {self.cfg.cooldown_retry_s:.0f}s", "warning")
            self._safe_close()
            self._sleep(self.cfg.cooldown_retry_s)
        elif isinstance(e, NotNearNpcError):
            # the player has to walk back: unlock until a step succeeds again
            self._need_player = True
            self._input_lock(False)
            self._set_status("attention", "Move the player next to the Bazaar NPC (Minecraft is unlocked)")
            self.note(f"{e} - Minecraft is unlocked until the bot reaches the NPC again", "warning",
                      key="npc", every=60)
            self._sleep(10)
        elif isinstance(e, ScreenOpenError):
            # chat or a menu is open (perhaps opened just before the lock): only the player can close it
            self._need_player = True
            self._input_lock(False)
            self._set_status("attention", "Close the open screen in Minecraft (chat or a menu) - Minecraft is unlocked")
            self.note(f"{e} - Minecraft is unlocked until it is closed", "warning", key="screen", every=60)
            self._sleep(3)
        elif isinstance(e, DailyLimitError):
            self._set_status("attention", "Daily bazaar limit reached")
            self.note(str(e), "warning", key="daily", every=300)
            self._sleep(60)
        elif isinstance(e, PriceRejectedError):
            # e.g. a sell offer at the break-even floor far above a market that dropped: wait for it to come back
            self.note(f"{self._what()}the server refused the price ({e}); retrying in {self.cfg.cooldown_retry_s:.0f}s "
                      "with fresh prices", "warning", key="pricerejected" + self.item, every=60)
            self._mcache = None
            self._safe_close()
            self._lane_wait(self.cfg.cooldown_retry_s)
        elif isinstance(e, OrderLimitError):
            self.note(f"{self._what()}order limit reached: {e}; waiting for fills", "warning",
                      key="orderlimit" + self.item, every=60)
            self._safe_close()
            self._lane_wait(30)
        elif isinstance(e, ItemNotFoundError) and self._acting is not None and self._drop_missing(self._acting, e):
            pass
        elif isinstance(e, UnknownOutcomeError):
            self.note(f"{e}; reconciling with the orders screen", "warning")
            self._resync = True                 # if this reconcile fails, the loop retries it before trading
            self._safe_close()
            self._sleep(2)
            self._reconcile()
        elif isinstance(e, (BazaarError, BridgeError, TimeoutError, ValueError)):
            self.errors += 1
            self._consecutive_errors += 1
            lane = self._acting_lane()
            if lane is not None:
                lane.fails += 1
            n = lane.fails if lane is not None else self._consecutive_errors
            wait = min(60.0, 2.0 ** min(n, 6))
            self.ledger.event("error", text=str(e), error=type(e).__name__, item=self.item)
            self.note(f"{self._what()}{type(e).__name__}: {e} -> retry in {wait:.0f}s", "warning")
            if self._consecutive_errors >= 6:
                self._set_status("attention", f"repeated errors: {e}")
            self._safe_close()
            self._lane_wait(wait)
            if self._consecutive_errors % 3 == 0 and not self.stopping:
                try:
                    self._reconcile()
                except Exception as e2:
                    self.note(f"reconcile failed: {e2}", "warning")
        else:  # programming error: log loudly, keep the bot alive but slow down
            self.errors += 1
            self._consecutive_errors += 1
            self.ledger.event("crash", text=str(e), tb=traceback.format_exc())
            self.note(f"unexpected {type(e).__name__}: {e}\n{traceback.format_exc()}", "error")
            self._safe_close()
            self._sleep(min(120.0, 10.0 * self._consecutive_errors))

    def _drop_missing(self, lane: Lane, e: ItemNotFoundError) -> bool:
        """The bazaar doesn't sell ``lane``'s item: stop trading it (the others share its coins). False when that
        isn't certain yet, or it was found before: then it is tried again like after any other failed step."""
        lane.missing += 1
        if lane.missing < 2 or lane.last_market is not None or self.auto is not None:
            return False
        self._safe_close()
        self.ledger.event("missing", item=lane.item, text=str(e))
        if not lane.flat:
            self.note(f"{lane.item} can't be sold: {e}. The bot still holds some or has orders of it; looking again "
                      f"in {MISSING_RETRY_S / 60:.0f} min", "error")
            self._set_status("attention", f"{lane.item} isn't in this server's bazaar")
            self._lane_wait(MISSING_RETRY_S)
            return True
        self.note(f"{lane.item} isn't traded: {e}. This server's bazaar doesn't seem to sell it", "error")
        self.remove_lane(lane)
        rest = [ln for ln in self.lanes if not ln.remove_when_flat]
        for ln in rest:
            ln.share = 1.0 / len(rest)
        if not rest:
            self.note("nothing left to trade: " + ("selling out the rest, then stopping" if self.lanes else "stopping"),
                      "warning")
            self.finishing = True       # (the loop stops once nothing is left to sell)
            self._stop_why = f"{lane.item} isn't in this server's bazaar"
        return True

    def _acting_lane(self) -> Lane | None:
        """The lane whose step just failed, when other lanes can carry on meanwhile (else None: the whole engine
        waits, as with one item)."""
        lane = self._acting
        return lane if lane is not None and lane in self.lanes and len(self.lanes) > 1 else None

    def _lane_wait(self, seconds: float) -> None:
        """Back off after a failed step: only its item waits when several are traded, else the engine sleeps."""
        lane = self._acting_lane()
        if lane is not None:
            lane.retry_at = time.time() + seconds
        else:
            self._sleep(seconds)

    def _what(self) -> str:
        """The item a message is about, when several are traded."""
        return f"{self.item}: " if len(self.lanes) > 1 else ""

    def _describe(self) -> str:
        lanes = list(self.lanes)
        if len(lanes) > 1:
            parts = ["FINISHING"] if self.finishing else []
            parts += [self._brief(ln) for ln in lanes]
        else:
            ln = lanes[0] if lanes else None
            parts = ["FINISHING" if self.finishing else "WINDING DOWN" if ln and ln.winding else
                     ln.phase if ln else "no item yet"]
            if ln is not None:
                if ln.buy:
                    parts.append(f"buy {ln.buy.qty - ln.buy.claimed}x@{ln.buy.price:,.1f}")
                if ln.sells:
                    parts.append(f"{len(ln.sells)} offer(s) {sum(s.qty for s in ln.sells)}x")
                if ln.pos_qty:
                    parts.append(f"holding {ln.pos_qty}")
        if self.auto is not None and self.auto.label and not self.finishing:
            parts.insert(0, self.auto.label)
        return " | ".join(parts)

    def _brief(self, ln: Lane) -> str:
        what = "selling out" if (ln.winding or self.finishing) else ln.phase.lower()
        bits = [f"{ln.item}: {what}"]
        if ln.buy:
            bits.append(f"buy {ln.buy.qty - ln.buy.claimed}x@{ln.buy.price:,.1f}")
        if ln.sells:
            bits.append(f"{sum(s.qty for s in ln.sells)}x listed")
        return " ".join(bits)

    def _sleep(self, seconds: float) -> None:
        """Sleep, waking early on stop or pause."""
        end = time.time() + max(0.0, seconds)
        while not self.stopping and not self._pause.is_set():
            left = end - time.time()
            if left <= 0:
                return
            self._stop.wait(min(0.25, left))

    def _safe_close(self) -> None:
        try:
            if self.client:
                self.client.close()
        except Exception:
            pass

    def _in_game(self) -> bool:
        try:
            return bool(self.br and self.br.ping().get("inGame"))
        except BridgeError:
            return False

    # ================================================================== connection & reconcile

    def _ensure_connected(self) -> None:
        if self.br is not None and self.br.connected and self.client is not None:
            return
        told = self._session_live           # (a lost connection was already noted)
        while not self.stopping:
            try:
                self.br = self.bridge_factory().connect()
                break
            except OSError:
                self._set_status("waiting", "Open Minecraft with the Bazaar Bridge mod")
                if not told:
                    self.note("waiting for Minecraft with the Bazaar Bridge mod")
                    told = True
                self._stop.wait(5)
        if self.stopping or self.br is None:
            raise BridgeDisconnected("stopping")
        told = False
        while not self.stopping and not self._in_game():
            if not self.br.connected:       # closed again before joining: wait for the next launch
                raise BridgeDisconnected("bridge closed")
            self._set_status("waiting", "Join the server in Minecraft")
            if not told:
                self.note("Minecraft is open; waiting for you to join the server")
                told = True
            self._stop.wait(3)
        if self.stopping:
            raise BridgeDisconnected("stopping")
        if not self._session_live:          # the session (its time limit, its chart) starts now, not while waiting
            self.session_start = time.time()
        cc = ClientConfig(item=self.item, item_sbid=self.lane.item_sbid, item_stack=self.lane.stack,
                          open_method=self.cfg.open_method, npc_name=self.cfg.npc_name, command=self.cfg.command,
                          order_options_button=self.cfg.order_options_button)
        self.client = BazaarClient(self.br, self.strings, cc, log=lambda m: self.note(m, "info"))
        self.client.interrupt = lambda: self._interruptible and (self._pause.is_set() or self._stop.is_set())
        self.br.add_listener(self._on_bridge_event)
        self.lock_state = "off"
        threading.Thread(target=self._lock_heartbeat, args=(self.br,), name="lock-heartbeat", daemon=True).start()
        mod = self.br.hello.get("version") or "0.2"
        self.note(f"connected to Minecraft (Bazaar Bridge {mod}"
                  + ("" if "lock" in self.br.features else "; input lock needs 0.3.0: restart Minecraft") + ")")

    def _on_bridge_event(self, ev: dict) -> None:
        if ev.get("event") == "connection":
            self._chat_gap = True       # joining a server drops its first chat lines: they can't all be seen
            return
        if ev.get("event") != "chat" or not self.client:
            return
        t = clean(ev.get("data", {}).get("text", ""))
        if not t.startswith("[Bazaar]"):
            return
        self.ledger.event("chat", text=t)   # keeps every bazaar line for later calibration
        for key in ("buy_filled", "sell_filled"):
            m = self.strings.rx("chat", key).search(t)
            lane = self.lane_of(m["item"]) if m else None      # orders of items not traded are not ours to act on
            if lane is not None:
                if key == "buy_filled":
                    lane.fill_buy = True
                else:
                    lane.fill_sell = True

    def _reconcile(self, lanes: list[Lane] | None = None) -> None:
        """Rebuild the trading state from the server (orders screen + inventory) and the saved ledger: of every
        lane, or of ``lanes`` (just added). Also notices what changed outside the bot (e.g. while paused): coins or
        items claimed by hand, items moved away."""
        c = self.client
        assert c is not None
        full = lanes is None
        todo = list(self.lanes) if full else [ln for ln in lanes if ln in self.lanes]
        if not todo:
            if full:
                self._resync = False
                self._pause_chat = None
                self._resync_from = None
                self._session_live = True
            return
        self._set_status("reconciling", "reading orders and inventory")
        v = c.open_orders()
        tiles_all = c.read_orders(v)
        read = []
        with self._on(self.lane):           # (back to the active lane afterwards)
            for lane in todo:
                self._use(lane)
                saved = self._load()
                if saved.get("tax_exact"):
                    self.tax_exact = saved["tax_exact"]
                lane.mcache = None          # the player may have changed orders (e.g. while paused): read afresh
                hand = self._hand_claims() if full and self._resync_from is not None else None
                read.append((lane, saved, c.our_orders(tiles_all), c.inventory_count(v), hand))
            tax = self._tax(None)
            with c.critical():          # from here the state is rebuilt: never leave it half-done
                for lane, saved, tiles, held, hand in read:
                    self._use(lane)
                    self._rebuild(saved, tiles, held, tax, hand)
                    # saved at once: if closing the screen fails, a retried reconcile must not book the same claims
                    lane.reconciled = True
                    lane.switched = False
                    self._save()
                if full:
                    self._pause_chat = None
                c.close()
            for lane, _, _, held, _ in read:
                self._use(lane)
                self._save()
                self.note(f"reconciled {self.item}: phase {self.phase}, "
                          f"buy={self.buy and f'{self.buy.qty}x@{self.buy.price}'}, offers={len(self.sells)}, "
                          f"inventory={held}, position={self.pos_qty}" + (f" @ {self.avg_cost:,.1f}" if self.avg_cost else ""))
        if full:
            self._resync = False
            self._session_live = True
        self._need_player = False           # the bazaar opened: the player is at the NPC again
        if self.lane not in self.lanes and self.lanes:
            self._use(self.lanes[0])
        if full and self._resync_from is not None:  # back from a pause: say what changed meanwhile
            before, self._resync_from = self._resync_from, None
            self._report_changes(before, self._facts())
            for lane in self.lanes:
                lane.fill_buy = lane.buy is not None    # claim anything that filled meanwhile, right away
                lane.fill_sell = bool(lane.sells)

    def _hand_claims(self) -> dict | None:
        """The claims the player made by hand while paused, from the server's claim lines (exact counts and
        prices). None when the chat can't be trusted to hold all of them: another connection, a server join in
        between (its first lines are dropped), lines lost from the buffer, or lines without a time."""
        pc = self._pause_chat
        if pc is None or self._chat_gap or self.br is None or pc[0] is not self.br:
            return None
        _, seq, t0 = pc
        msgs = self.br.chat_after(seq)
        if msgs and msgs[0].get("seq", 0) != seq + 1:
            return None
        item = norm(self.item)
        out: dict[str, list] = {"sold": [], "bought": []}
        for m in msgs:
            if "t" not in m:
                return None
            if m["t"] / 1000.0 < t0 + 1.5:
                continue                    # the tail of the bot's own last step, not the player's
            text = clean(m.get("text"))
            mm = self.strings.rx("chat", "claim_coins").search(text)
            if mm and norm(mm["item"]) == item:
                out["sold"].append((int(parse_number(mm["qty"]) or 0), float(parse_number(mm["coins"]) or 0.0),
                                    float(parse_number(mm["each"]) or 0.0)))
                continue
            mm = self.strings.rx("chat", "claim_items").search(text)
            if mm and norm(mm["item"]) == item:
                out["bought"].append((int(parse_number(mm["qty"]) or 0), float(parse_number(mm["each"]) or 0.0)))
        return out

    def _rebuild(self, saved: dict, tiles: list[OrderTile], held: int, tax: float,
                 hand: dict | None = None) -> None:
        """Rebuild our orders and position from the orders screen, the inventory and the saved state.

        Claims made outside the bot (by hand while paused, or while it was stopped) are found from ``hand``, the
        server's claim lines seen while paused (exact counts; None when the chat may be incomplete). Without it:
        from exact Filled counts (orders under 1,000), from offers gone with their items, and from extra items
        held while our buy order took them (priced at the order's price)."""
        c = self.client
        assert c is not None
        buys = sorted([t for t in tiles if t.side == "BUY" and not t.expired], key=lambda t: -(t.price or 0))
        sell_tiles = [t for t in tiles if t.side == "SELL"]
        sb = saved.get("buy")
        self.buy = None
        ours = False                                    # self.buy is the order we saved (not an adopted one)
        outside_items, outside_cost = 0, 0.0            # bought items claimed outside the bot, and their cost
        hand_bought = list(hand.get("bought", [])) if hand else []
        hand_sold = list(hand.get("sold", [])) if hand else []

        def from_hand(price: float, room: int) -> int:
            """Items the player claimed from our buy order at ``price`` (never more than it had left)."""
            n = 0
            for line in list(hand_bought):
                if abs(line[1] - price) < 0.051 and n < room:
                    n += min(line[0], room - n)
                    hand_bought.remove(line)
            return n

        if buys:
            t = buys[0]
            claimed = max(0, int(t.filled or 0) - t.claim_items)
            if sb and t.price is not None and abs(sb["price"] - t.price) < 0.051 and sb.get("qty") == t.amount:
                self.buy = ActiveBuy(**{k: v for k, v in sb.items() if k in ActiveBuy.__dataclass_fields__})
                ours = True
                # claimed by hand: the server's claim lines (while paused) or the exact Filled count, whichever
                # shows more (they describe the same claims, so never both)
                n_hand = from_hand(self.buy.price, self.buy.qty - self.buy.claimed) if hand is not None else 0
                n_tile = claimed - self.buy.claimed if t.filled_exact and claimed > self.buy.claimed else 0
                n = max(n_hand, n_tile)
                if n > 0:
                    outside_items += n
                    outside_cost += n * self.buy.price
                    self.buy.claimed += n
            else:
                self.buy = ActiveBuy(price=t.price or 0.0, qty=t.amount or 0, target=t.amount or 0,
                                     first_price=t.price or 0.0, placed_at=time.time(), claimed=claimed)
                self.note(f"adopted existing buy order {t.amount}x @ {t.price} (filled {int(t.filled or 0)})")
            if len(buys) > 1:
                self.note(f"{len(buys) - 1} other buy order(s) for {self.item} exist; they are claimed, and "
                          "cancelled by Finish up", "warning")
        lost_buy = sb if (sb and not ours) else None    # our saved buy order is gone (filled and claimed?)
        if lost_buy is not None and hand is not None:
            lp = float(lost_buy.get("price", 0.0))
            n = from_hand(lp, int(lost_buy.get("qty", 0)) - int(lost_buy.get("claimed", 0)))
            outside_items += n
            outside_cost += n * lp

        saved_sells = [ActiveSell(**{k: v for k, v in s.items() if k in ActiveSell.__dataclass_fields__})
                       for s in saved.get("sells", [])]
        outside_sold: list[tuple[int, float, float]] = []     # (qty, net each, price) claimed by hand
        self.sells = [self._sell_from_tile(t, saved_sells, tax, outside_sold) for t in sell_tiles]
        # saved_sells now holds only our offers whose tile is gone
        by_tile: dict[float, int] = {}                  # sold by hand as the exact Filled counts already showed
        for q, _, p in outside_sold:
            by_tile[round(p, 1)] = by_tile.get(round(p, 1), 0) + q
        for q, coins, each in hand_sold:                # coins the player claimed while paused (the server's count)
            if q <= 0:
                continue
            s = next((s for s in self.sells if abs(s.price - each) < 0.051), None)
            if s is not None:
                seen = min(q, by_tile.get(round(s.price, 1), 0))   # the same claim, already booked from Filled
                by_tile[round(s.price, 1)] = by_tile.get(round(s.price, 1), 0) - seen
                n = min(q - seen, s.amount - s.sold)
                if n <= 0:
                    continue
                s.sold += n
                s.qty = max(0, s.qty - n)
            else:
                g = next((g for g in saved_sells if abs(g.price - each) < 0.051 and g.amount > g.sold), None)
                if g is None:
                    continue                            # not one of our offers
                n = min(q, g.amount - g.sold)
                g.sold += n
                if g.sold >= g.amount:
                    saved_sells.remove(g)
            outside_sold.append((n, coins / q, each))

        unsold = sum(s.amount - s.sold for s in self.sells)
        qty = held + unsold
        saved_qty = int(saved.get("pos_qty", 0) or 0)
        saved_cost = float(saved.get("pos_cost", 0) or 0.0)
        if saved_cost <= 0:
            saved_qty = 0                               # no known cost: treat what is held as unknown below
        avg = saved_cost / saved_qty if saved_qty > 0 else 0.0
        sold_n = sum(q for q, _, _ in outside_sold)
        exp_qty = max(0, saved_qty - sold_n) + outside_items
        exp_cost = avg * max(0, saved_qty - sold_n) + outside_cost
        if hand is None and exp_qty > qty:
            # an offer that is gone while its items are not back either: filled, and its coins claimed outside
            for g in sorted(saved_sells, key=lambda s: s.price):
                r = g.amount - g.sold
                if 0 < r <= exp_qty - qty:
                    per = exp_cost / exp_qty
                    outside_sold.append((r, g.net_each or g.price * (1 - tax), g.price))
                    exp_qty -= r
                    exp_cost -= per * r
                    self.note(f"the {g.amount:,}x offer @ {g.price:,.1f} is gone and its items are not in the "
                              "inventory: assumed sold, with the coins claimed outside the bot", "warning")
        estimated = bool(saved.get("cost_estimated", False)) and exp_qty > 0
        if qty >= exp_qty:
            extra = qty - exp_qty
            cost = exp_cost
            if extra > 0:
                src = self.buy.price if ours and self.buy else (float(lost_buy["price"]) if lost_buy else None)
                if src is not None:
                    # more than we knew of while our buy order was taking items: claimed from it outside the bot
                    cost += extra * src
                    outside_items += extra
                    outside_cost += extra * src
                    if ours and self.buy:       # (escrow and equity would count them twice otherwise)
                        self.buy.claimed = min(self.buy.qty, self.buy.claimed + extra)
                elif avg > 0:
                    cost += extra * (self.buy.price if self.buy else avg)   # added by the player
                else:
                    est = self.buy.price if self.buy else None
                    if est is None:
                        try:
                            est = c.read_product().best_bid
                        except BazaarError:
                            est = None
                    cost += extra * (est or 0.0)
                    estimated = True
                    self.note(f"holding {extra}x {self.item} with unknown cost; estimating {est}/item", "warning")
            self.pos_qty, self.pos_cost = qty, cost
        else:
            self.pos_qty = qty
            self.pos_cost = exp_cost / exp_qty * qty if exp_qty > 0 else 0.0
            self.note(f"{exp_qty - qty}x {self.item} fewer than expected (moved out of the inventory?)", "warning")
        self.cost_estimated = estimated and self.pos_qty > 0

        self.run_bought = saved.get("run_bought", 0) if (self.buy or saved.get("rebuy")) else 0
        self.rebuy = saved.get("rebuy") if not self.buy else None
        self.buy_needs_claim = bool(saved.get("buy_needs_claim")) and self.buy is not None
        self.cycle_started = saved.get("cycle_started", time.time())
        self.cycle_stats = dict(saved.get("cycle_stats") or ZERO_CYCLE)
        if not self._reconciled:
            # Start (not Resume, which keeps the pause it just added): a cycle carried over a quick restart keeps its
            # pause time and stays in the per-hour sample; one left for longer filled partly unwatched, so it doesn't
            self._cycle_paused = float(saved.get("cycle_paused") or 0.0)
            off = self.session_start - max(float(saved.get("saved_at") or 0.0),
                                           self.ledger.last_sample_t(before=self.session_start) or 0.0)
            self._cycle_sampled = not saved or (bool(saved.get("cycle_sampled", True)) and off <= QUICK_RESTART_S)
            if self._switched and not state_flat(saved):
                self._cycle_sampled = False     # its cycle went on while the bot traded another item
        if outside_items:
            self.run_bought += outside_items
            self.cycle_stats["bought"] += outside_items
            self.cycle_stats["cost"] += outside_cost
            self.note(f"{outside_items}x were claimed from our buy order outside the bot: counted as bought "
                      f"@ {outside_cost / outside_items:,.1f}")
        avg_now = avg or self.avg_cost
        for n, net, price in outside_sold:
            coins = n * net
            profit = coins - avg_now * n
            self._book(profit)
            self.cycle_stats["sold"] += n
            self.cycle_stats["proceeds"] += coins
            self.cycle_stats["profit"] += profit
            self.ledger.event("sold", qty=n, coins=coins, profit=profit, price=price, outside=True, item=self.item)
            self.note(f"{n}x sold @ {price:,.1f} were claimed outside the bot: booked {coins:,.0f} coins "
                      f"(profit {profit:+,.0f})")
        if self.buy or self.rebuy:
            self.phase = "SELL" if (self.buy_needs_claim or saved.get("phase") == "SELL") else "BUY"
        elif held > 0 or self.sells:
            self.phase = "SELL"
        else:
            self.phase = "BUY"
        self._fill_buy = any(t.claim_items > 0 for t in buys)
        self._fill_sell = any(t.claim_coins > 0 for t in sell_tiles)

    def _sell_from_tile(self, t: OrderTile, known: list[ActiveSell], tax: float,
                        outside: list | None = None) -> ActiveSell:
        amount = t.amount or 0
        filled = int(t.filled or 0)
        same = [s for s in known if abs(s.price - (t.price or 0)) < 0.051 and s.amount == amount]
        old = None
        if same:
            net0 = same[0].net_each or (t.price or 0.0) * (1 - tax)
            unclaimed0 = int(round(t.claim_coins / net0)) if net0 > 0 and t.claim_coins > 0 else 0
            old = _best_fit(same, filled, unclaimed0)     # identical offers: the one whose sold count fits
        if old is not None:
            known.remove(old)
            net = old.net_each or (t.price or 0.0) * (1 - tax)
            unclaimed = int(round(t.claim_coins / net)) if net > 0 and t.claim_coins > 0 else 0
            sold = old.sold
            if t.filled_exact and filled - unclaimed > sold and outside is not None:
                # coins claimed by hand (e.g. while paused): the exact Filled count shows more sold than we booked
                outside.append((filled - unclaimed - sold, net, t.price or 0.0))
                sold = filled - unclaimed
            done = sold + unclaimed       # exact; the tile's Filled count may be rounded on large offers
            placed, checked, slow = old.placed_at, old.checked_at, old.slow
        else:
            net = (t.price or 0.0) * (1 - tax)
            unclaimed = int(round(t.claim_coins / net)) if net > 0 and t.claim_coins > 0 else 0
            sold = max(0, filled - unclaimed)
            done = filled
            placed, checked, slow = time.time(), 0.0, False
        return ActiveSell(price=t.price or 0.0, qty=max(0, amount - done), placed_at=placed, amount=amount,
                          sold=min(sold, amount), net_each=net, checked_at=checked, slow=slow)

    # ================================================================== market & accounting

    def _tax(self, product_tax: float | None) -> float:
        if self.client and self.client.last_tax is not None:
            self.tax_exact = self.client.last_tax
        if self.tax_exact is not None:
            return self.tax_exact
        if product_tax is not None:
            return product_tax
        return self.cfg.default_tax_pct / 100

    def _market(self, reuse: bool = False) -> Market:
        """Market facts from the product page. ``reuse``: a read from the last MARKET_REUSE_S seconds serves again
        (a check right after another one), unless we placed or cancelled an order since (then our own orders in
        the book would be out of date). The purse is always read fresh (the sidebar, no clicks)."""
        c = self.client
        assert c is not None
        ver = getattr(c, "book_version", None)
        mc = self._mcache
        reused = (reuse and mc is not None and ver is not None and mc[1] == ver
                  and time.time() - mc[0] <= self._reuse_window())
        if reused:
            prod = mc[2]
        else:
            prod = c.read_product()
            self._mcache = (time.time(), ver, prod)
        if self._rec is not None:
            self._rec["market"] = "reused" if reused else "read"
        purse = c.purse()
        own_bids = {self.buy.price: max(0, self.buy.qty - self.buy.claimed)} if self.buy else {}
        own_asks: dict[float, int] = {}
        own_ask_n: dict[float, int] = {}
        for s in self.sells:
            own_asks[s.price] = own_asks.get(s.price, 0) + s.qty
            own_ask_n[s.price] = own_ask_n.get(s.price, 0) + 1
        m = Market(product=prod, tax=self._tax(prod.tax), purse=purse, own_bids=own_bids, own_asks=own_asks,
                   own_bid_orders={self.buy.price: 1} if self.buy else {}, own_ask_orders=own_ask_n,
                   budget=self._budget(purse))
        self.last_market = m
        self.lane.last_market_t = time.time()
        if not reused:
            self._sample(m)
        return m

    def _budget(self, purse: float) -> float | None:
        """Coins the active item's buy orders may use when several items share the purse: its share of the capital
        (purse + every item's buy orders and stock at cost) less what it already has in its buy order and stock;
        never more than the purse. None (the whole purse) for one item, or one with the whole share."""
        lane = self.lane
        if lane.share >= 1.0 or len(self.lanes) <= 1:
            return None
        capital = purse + sum(ln.exposure for ln in self.lanes)
        return max(0.0, min(purse, lane.share * capital - lane.exposure))

    def _mark(self, ln: Lane) -> float:
        """What one item of ``ln`` held is worth in equity: the mid price after tax (bid-only would book the spread
        as a loss mid-cycle); before its market was read, its average cost."""
        m = ln.last_market
        if m is None:
            return ln.pos_cost / ln.pos_qty if ln.pos_qty > 0 else 0.0
        ref = [x for x in (m.bid, m.ask) if x is not None]
        return (sum(ref) / len(ref) if ref else 0.0) * (1 - m.tax)

    def _sample(self, m: Market) -> None:
        lanes = list(self.lanes) or [self.lane]
        mark = self._mark(self.lane)
        equity = m.purse + sum(ln.escrow + ln.pos_qty * (mark if ln is self.lane else self._mark(ln)) for ln in lanes)
        self.last_equity = equity
        self.last_market_t = time.time()
        if self.start_equity is None:
            self.start_equity = equity
        self.ledger.sample(equity, m.purse, self.realized, sum(ln.pos_qty for ln in lanes), mark, self.strategy.key)
        self._emit("market", {"bid": m.bid, "ask": m.ask, "purse": m.purse, "equity": equity, "tax": m.tax,
                              "top_bid": m.top_bid, "top_ask": m.top_ask, "item": self.item})

    def _book(self, profit: float) -> None:
        """Realized profit of the active item (and the session)."""
        self.realized += profit
        self.lane.realized += profit

    def _ctx(self, held: int | None = None) -> Ctx:
        offered = sum(s.qty for s in self.sells)
        if held is None:
            held = max(0, self.pos_qty - offered)
        return Ctx(held_qty=held, held_avg_cost=self.avg_cost, offered_qty=offered, now=time.time(), sells=self.sells,
                   finishing=self.finishing)

    def _on_claim(self, r: ClaimResult) -> None:
        t = r.before
        if t is None:
            return
        if t.side == "BUY" and r.items > 0:
            each = t.price or (self.buy.price if self.buy else 0.0)
            self.pos_qty += r.items
            self.pos_cost += r.items * each
            self.cycle_stats["bought"] += r.items
            self.cycle_stats["cost"] += r.items * each
            if self.buy and abs(self.buy.price - each) < 0.051 and self.buy.qty == t.amount:
                self.buy.claimed += r.items
                self.run_bought += r.items

            self.ledger.event("bought", qty=r.items, each=each, item=self.item)
            self.note(f"{self._what()}claimed {r.items}x @ {each:,.1f}"
                      + (" (inventory full, rest later)" if r.no_space else ""))
            self._emit("trade", {"side": "BUY", "qty": r.items, "price": each, "item": self.item})
        elif t.side == "SELL" and r.coins > 0:
            same = [s for s in self.sells if abs(s.price - (t.price or 0)) < 0.051 and s.amount == t.amount]
            net = (same[0].net_each if same and same[0].net_each else None) or (t.price or 0.0) * (1 - self._tax(None))
            # items sold: the server's claim message, else coins claimed / net per item (both exact); the
            # tile's "Filled" count is shown rounded on large orders (a 1,120 fill read as 1,100 once)
            qty = r.sold if r.sold else (int(round(r.coins / net)) if net > 0 else 0)
            filled = int(t.filled or 0)
            if not qty and same and filled:
                qty = max(0, filled - _best_fit(same, filled, 0).sold)
            # several offers can share price and amount (inventory-sized chunks listed at our own price): book the
            # claim on the one whose sold count fits the tile, the rest (if any) on the others. Never drop sold
            # items: that booked their coins as pure profit (seen live as "sold 0x ... profit +53,709").
            left = qty
            while left > 0 and same:
                o = _best_fit(same, filled, left)
                take = min(left, o.amount - o.sold)
                if take <= 0:
                    break
                o.sold += take
                left -= take
                same = [x for x in same if x is not o]
            if left > 0 and t.amount:
                log.debug("sell claim: %d of %d sold not matched to a tracked offer at %s", left, qty, t.price)
            qty = min(qty, self.pos_qty) if self.pos_qty > 0 else qty
            basis = (self.avg_cost or 0.0) * qty
            profit = r.coins - basis
            self._book(profit)
            self.pos_qty = max(0, self.pos_qty - qty)
            self.pos_cost = max(0.0, self.pos_cost - basis)
            self.cycle_stats["sold"] += qty
            self.cycle_stats["proceeds"] += r.coins
            self.cycle_stats["profit"] += profit
            self.ledger.event("sold", qty=qty, coins=r.coins, profit=profit, price=t.price, item=self.item)
            self.note(f"{self._what()}sold {qty}x @ {t.price:,.1f} for {r.coins:,.1f} coins (profit {profit:+,.0f}; "
                      f"session {self.realized:+,.0f})")
            self._emit("trade", {"side": "SELL", "qty": qty, "coins": r.coins, "profit": profit, "item": self.item})
        self._save()

    def _sweep(self, v: View | None = None) -> View:
        """Claim everything claimable on our item's order tiles (accounting each), return the orders view."""
        c = self.client
        assert c is not None
        v = v if v is not None and v.screen == Screen.ORDERS else c.open_orders()
        skip: set[tuple] = set()
        for _ in range(30):
            tiles = [t for t in c.our_orders(c.read_orders(v)) if t.claimable and (t.side, t.price, t.amount) not in skip]
            if not tiles:
                break
            t = tiles[0]
            if t.side == "BUY" and c.inventory_capacity(v) <= 0:
                skip.add((t.side, t.price, t.amount))
                self.buy_needs_claim = True
                continue
            r = c.claim_tile(v, t)
            self._on_claim(r)
            if t.side == "BUY":
                if r.no_space:
                    skip.add((t.side, t.price, t.amount))
                    self.buy_needs_claim = True
                    self.note("inventory full while claiming: selling what we hold first", "warning")
                elif r.items == 0:
                    skip.add((t.side, t.price, t.amount))  # nothing arrived; don't loop on it
            elif r.coins == 0:
                skip.add((t.side, t.price, t.amount))
            v = c.view()
            if v.screen != Screen.ORDERS:
                v = c.open_orders()
        if not any(k[0] == "BUY" for k in skip):
            self.buy_needs_claim = False
        self._swept_at = time.time()
        if self._rec is not None:
            self._rec["swept"] = True
        return v

    # ================================================================== the tick

    def _interval(self, o: ActiveBuy | ActiveSell) -> float:
        return self.lane.interval(o)

    def _next_check(self, o: ActiveBuy | ActiveSell) -> float:
        return self.lane.next_check(o)

    def _check_due(self, o: ActiveBuy | ActiveSell, now: float | None = None) -> bool:
        """The order's check is due. Right after another check (until _align_until) a check due within ALIGN_S
        joins it: it reuses that market read, and from then on both run together. And a product-page read newer
        than the order's last check that can still be reused makes it due too: judging it costs no menu trip,
        so every live order is judged on every market read (an order on the slow interval included)."""
        now = time.time() if now is None else now
        slack = min(ALIGN_S, self.strategy.reprice_interval / 3) if now < self._align_until else 0.0
        return now >= self._next_check(o) - slack or self._unseen_read(o, now)

    def _unseen_read(self, o: ActiveBuy | ActiveSell, now: float) -> bool:
        mc = self._mcache
        return (mc is not None and mc[0] > o.last_check and now - mc[0] <= self._reuse_window()
                and mc[1] == getattr(self.client, "book_version", None))

    def _reuse_window(self) -> float:
        """How long a product-page read serves other checks: the orders checked right after it, never the next
        scheduled check (with 5 s checks, reusing a 5 s old read would halve how fresh the data is)."""
        return min(MARKET_REUSE_S, max(1.0, self.strategy.reprice_interval / 2))

    def _checked(self) -> None:
        """A check just ran: open the short window in which nearly-due checks join it."""
        self._align_until = time.time() + 1.0

    @contextlib.contextmanager
    def _record(self, kind: str):
        """Record one check (or placement) as a ledger "check" event: what was decided, how old the orders were,
        whether the market was read or reused, and how long each bazaar step took. Data for tuning the timings."""
        c = self.client
        if self._rec is not None or c is None:        # nested (e.g. a placement inside a check): one record
            yield
            return
        rec: dict = {"what": kind}         # ("kind" is the ledger event's own field)
        if len(self.lanes) > 1:
            rec["item"] = self.item
        self._rec = rec
        steps: dict = {}
        c.steps = steps
        t0 = time.perf_counter()
        ok = False
        try:
            yield
            ok = True
        finally:
            c.steps = None
            self._rec = None
            rec["dur"] = round(time.perf_counter() - t0, 2)
            rec["ok"] = ok
            rec["steps"] = {k: [n, round(sec, 2)] for k, (n, sec) in steps.items()}
            quiet = (ok and rec.get("market") == "reused" and not rec.get("swept") and not steps
                     and all(o.get("act") == "keep" for o in rec.get("orders", [])))
            try:
                if not quiet:           # a keep on a reused read: no menu trip, nothing to learn from
                    self.ledger.event("check", **rec)
            except Exception as e:      # the record must never break trading, but shouldn't vanish silently
                log.debug(f"check record not saved: {e!r}")

    def _rec_order(self, o: ActiveBuy | ActiveSell, d: Decision | None, act: str | None = None) -> None:
        """Note one order's outcome in the check being recorded (call before its checked_at is updated), and how
        late after its due time the check ran (several items share one screen)."""
        now = time.time()
        if d is not None:
            self.lane.note_late(now - self._next_check(o))
        if self._rec is None:
            return
        self._rec.setdefault("orders", []).append({
            "side": "BUY" if isinstance(o, ActiveBuy) else "SELL", "price": o.price,
            "age": round(now - o.placed_at, 1), "since": round(now - o.last_check, 1),
            "act": act or (d.action if d else "-"), "why": (d.reason if d else "")[:80]})

    def _tick(self) -> bool:
        """Do at most one unit of work: for the lane whose work is due first (then auto mode's scan, if no lane had
        anything to do). Returns False when there is nothing to do right now."""
        c = self.client
        assert c is not None

        # a fresh equity sample was requested
        if self._sample_requested.is_set():
            self._sample_requested.clear()
            if self.lane in self.lanes and self.lane.reconciled:
                self._market()
                return True
        auto = self.auto if not self.finishing else None
        if auto is not None:
            auto.manage()                       # benchmarks, picks: lanes added, dropped, re-shared (no game steps)
        if self.finishing and not self.lanes:
            self.note(f"finished up: no orders left and nothing held; session profit {self.realized:+,.0f}")
            self._stop.set()
            return True
        now = time.time()
        # auto mode's own step (a scan read) takes its turn among the lanes', as if it were due since its last one
        own = (auto.acted_at, auto.turn) if auto is not None and auto.has_work() else None
        for lane in self._lane_order(now):
            if own is not None and own < self._lane_key(lane, now):
                own = None
                if self._auto_step(auto):
                    return True
            self._use(lane)
            self._acting = lane
            acted = self._tick_lane()
            self._acting = None
            if acted:
                lane.fails = 0
                lane.turn, lane.acted_at = self._next_turn(), time.time()
                return True
        if own is not None and self._auto_step(auto):
            return True
        return False

    def _next_turn(self) -> int:
        self._turns += 1
        return self._turns

    def _auto_step(self, auto) -> bool:
        if not auto.work():
            return False
        auto.turn, auto.acted_at = self._next_turn(), time.time()
        return True

    def _lane_order(self, now: float) -> list[Lane]:
        """The lanes that may act now (reconciled, not backing off), the one whose work is due first first."""
        ready = [ln for ln in self.lanes if ln.reconciled and ln.retry_at <= now]
        if len(ready) > 1:
            ready.sort(key=lambda ln: self._lane_key(ln, now))
        return ready

    def _lane_key(self, ln: Lane, now: float) -> tuple[float, int]:
        """A lane's place in the queue: when its work is due, where work to do at once (a fill, a wind-down) counts
        as due from its last step; ties go to the lane that acted longest ago. So an item that always has something
        to do (fills streaming in) can't hold the others up."""
        return max(self._lane_due(ln, now), ln.acted_at), ln.turn

    def _lane_due(self, ln: Lane, now: float) -> float:
        """When the lane next has something to do (for the order the lanes take their turns in)."""
        if ln.relist or ln.winding or self.finishing or (ln.fill_buy and ln.buy) or (ln.fill_sell and ln.sells):
            return 0.0
        dues = [ln.next_check(s) for s in ln.sells]
        if ln.buy:
            dues.append(ln.next_check(ln.buy))
            if ln.buy_needs_claim:
                dues.append(ln.claim_retry_at)
        else:
            dues.append(ln.next_entry_check)
        return min(dues) if dues else now

    def _tick_lane(self) -> bool:
        """One unit of work for the active lane; False when it has nothing to do right now."""
        c = self.client
        assert c is not None
        if self.finishing or self.winding:
            return self._tick_finish()

        # 0b. items just taken back from a cancelled offer: list them first, so the next cancel has room
        if self._relist:
            held = c.inventory_count()
            if held > 0:
                self._list_inventory(held)
            self._relist = False
            if held > 0:
                return True

        # 1. live buy order
        if self.buy and (self._fill_buy or self._check_due(self.buy)):
            self._service_buy()
            self._checked()
            return True
        # 2. live sell offers
        if self.sells and (self._fill_sell or any(self._check_due(s) for s in self.sells)):
            self._service_sells()
            self._checked()
            return True
        # 3. list held items (and come back for goods that didn't fit)
        if self.phase == "SELL" or self.strategy.pipelined or self.buy_needs_claim:
            held = c.inventory_count()
            if held > 0:
                self._list_inventory(held)
                return True
            if self.buy and self.buy_needs_claim and time.time() >= self._claim_retry_at:
                self._service_buy(claim_only=True)
                return True
        elif self._sell_while_buying():
            # a buy run bigger than the inventory: list what it bought while it keeps filling, in batches
            held = c.inventory_count()
            if held > 0 and self._list_due(held):
                self._list_inventory(held)
                return True
        # 4. cycle complete
        if self.phase == "SELL" and not self.buy and not self.rebuy and not self.sells and c.inventory_count() == 0:
            self._finish_cycle()
            return True
        # 5. new buy run (or the re-post of an interrupted one)
        if not self.buy and (self.phase == "BUY" or self.strategy.pipelined or self.rebuy) \
                and time.time() >= self._next_entry_check:
            self._start_buy()
            return True
        return False

    def _tick_finish(self) -> bool:
        """Finish up (or the lane's wind-down): no new buys. Claim and cancel every buy order of ours for the item,
        list everything held, keep repricing the offers until they sell, claim the coins. Then a wound-down lane
        carries on (``flat_at``; or leaves, when it was dropped); Finish up stops when every lane is done (items
        with offers or stock left from earlier included)."""
        c = self.client
        assert c is not None
        self.rebuy = None
        word = "finishing" if self.finishing else "winding down"
        held = c.inventory_count()
        if self.buy:
            if held > 0 and self.buy_needs_claim:
                self._list_inventory(held)      # make room, then claim the rest so the order can be cancelled
            elif self.buy_needs_claim and time.time() < self._claim_retry_at:
                return False                    # couldn't claim (inventory full of other items?): wait
            else:
                self._service_buy(finishing=True)
            return True
        if held > 0:
            self._list_inventory(held)
            return True
        if not self._finish_checked or not self.sells:
            # a fresh orders screen: other buy orders of ours (cancel them first), untracked offers, coins to claim
            v = self._sweep()
            if c.inventory_count(v) > 0:
                return True                     # the sweep claimed items: list them first
            tiles = c.our_orders(c.read_orders(v))
            buys = [t for t in tiles if t.side == "BUY" and not t.expired]
            if buys:
                t = buys[0]
                try:
                    res = c.cancel_tile(v, t)
                    self.note(f"{word}: cancelled the buy order {t.amount}x @ {t.price}"
                              + (f" ({res.qty}x unfilled)" if res.qty is not None else ""))
                except CannotCancelError as e:
                    # e.g. it still holds items that don't fit: retry later rather than clicking it again and again
                    wait = self.cfg.cooldown_retry_s
                    self.note(f"{self._what()}{word}: cancel refused ({e}); retrying in {wait:.0f}s"
                              + (" - free some inventory space so its items can be claimed" if t.claimable else ""),
                              "warning", key="fincancel" + self.item, every=60)
                    self._sweep()
                    self._lane_wait(wait)
                    return True
                self._sweep()
                return True
            self._finish_checked = True
            sells = [t for t in tiles if t.side == "SELL"]
            if sells and not self.sells:
                self.sells = [self._sell_from_tile(t, [], self._tax(None)) for t in sells]   # untracked offers
                self._save()
                return True
            if not sells and not self.sells:
                if self.cycle_stats.get("bought") or self.cycle_stats.get("sold") or self.pos_qty:
                    self._finish_cycle()
                self.phase = "BUY"
                self._save()
                lane = self.lane
                if not self.finishing:          # a wind-down: the item is flat
                    lane.winding = False
                    lane.flat_at = time.time()
                    lane.next_entry_check = 0.0     # its buy order was cancelled to wind down, not for the market
                    self.note(f"wound down {self.item}: no orders left and nothing held")
                    if lane.remove_when_flat:
                        self.remove_lane(lane)
                    return True
                return self._finished_lane(lane)
        if self.sells:
            if self._fill_sell or any(self._check_due(s) for s in self.sells):
                self._service_sells()
                self._checked()
                return True
            return False                        # wait for the offers to sell
        return True

    def _finished_lane(self, lane: Lane) -> bool:
        """Finish up: ``lane`` is flat. On to the other lanes (and the items left from earlier runs); stop once the
        last one is done."""
        rest = [ln for ln in self.lanes if ln is not lane]
        if not rest:
            rest = self._adopt_leftovers()      # items left from earlier runs (normally adopted at Start)
        if rest:
            self.note(f"finishing: {lane.item} is done; still selling out " + ", ".join(ln.item for ln in rest))
            self.remove_lane(lane)
            return True
        self.note(f"finished up: no orders left and nothing held; session profit {self.realized:+,.0f}")
        self._stop.set()
        return True

    def _idle(self) -> None:
        """Sleep until the next due check of any lane, waking immediately on a fill message or stop."""
        if any(not ln.reconciled for ln in list(self.lanes)):
            return                              # an item just added (auto mode): the loop reads it at once
        self._safe_close()
        now = time.time()
        due = [now + 30.0]
        for ln in list(self.lanes):
            if not ln.reconciled:
                continue
            d = [ln.next_check(s) for s in ln.sells]
            if ln.buy:
                d.append(ln.next_check(ln.buy))
            if not ln.buy and ln.next_entry_check > now:
                d.append(ln.next_entry_check)
            if ln.buy and ln.buy_needs_claim and ln.claim_retry_at > now:
                d.append(ln.claim_retry_at)
            if ln.retry_at > now:               # backing off after a failed step: nothing before then
                d = [max(x, ln.retry_at) for x in d] + [ln.retry_at]
            due += d
        if self.auto is not None and not self.finishing and self.auto.due is not None:
            due.append(self.auto.due)           # e.g. a benchmark's trading time ends
        wake = max(now + 0.5, min(due))
        self._set_status("finishing" if self.finishing else "running",
                         f"{self._describe()} | next check in {wake - now:.0f}s")
        while not self.stopping and time.time() < wake and not self._pause.is_set():
            if self._wake_flag() or self._sample_requested.is_set():
                return
            self._sleep(min(0.5, wake - time.time()))

    def _wake_flag(self) -> bool:
        """A fill message is waiting to be acted on. A flag with no order to act on (a late line for an order
        already done) is dropped, so it can never keep the loop from sleeping."""
        now = time.time()
        hit = False
        for ln in list(self.lanes):
            if ln.fill_buy and (ln.buy is None or (ln.buy_needs_claim and now < ln.claim_retry_at)):
                ln.fill_buy = False
            if ln.fill_sell and not ln.sells:
                ln.fill_sell = False
            if (ln.fill_buy or ln.fill_sell) and ln.retry_at <= now:
                hit = True
        return hit

    # ------------------------------------------------------------------ buying

    def _start_buy(self) -> None:
        with self._record("place_buy"):
            self._start_buy_now()

    def _start_buy_now(self) -> None:
        c = self.client
        assert c is not None
        m = self._market()
        rb = self.rebuy
        if rb is None:
            ok, why = self.strategy.should_enter(m, self._ctx())
            if not ok:
                self._next_entry_check = time.time() + self.strategy.entry_retry_interval
                self.note(f"not buying: {why}", key="noentry", every=60)
                return
        else:
            why = f"re-posting the remaining {rb['qty']}x of the run"
        choice = self.strategy.buy_choice(m, self._ctx())
        est = choice.custom if choice.custom is not None else (choice.expected or m.bid or 0.0)
        if rb is not None:
            cap = rb["first"] * (1 + float(self.strategy.p.get("max_chase_pct", 100)) / 100)
            if est > cap + 1e-9:
                self.note(f"top order {est:,.1f} is above the chase cap {cap:,.1f}: ending the buy run", "warning")
                self.rebuy = None
                self._end_buy_run(cancelled=True)
                return
        qty = self.strategy.buy_qty(m, est)  # the price can't end up higher: the client types `est` if the preset moved up
        if rb is not None:
            qty = min(qty, int(rb["qty"]))
        holdable = self._holdable()
        room = self._stock_room(holdable)
        if room is not None and qty > room:
            if room <= 0:
                self._next_entry_check = time.time() + self.strategy.entry_retry_interval
                self.note(f"not buying: stock {self.pos_qty:,} is at the cap ({self.strategy.max_stock_inv:g} "
                          f"inventories = {int(self.strategy.max_stock_inv * holdable):,}); selling first",
                          key="stockcap", every=120)
                return
            self.note(f"buy run capped at {room:,} (max stock {self.strategy.max_stock_inv:g} inventories; the "
                      f"purse could pay for {qty:,})", key="runcap", every=300)
            qty = room
        if qty <= 0:
            self._next_entry_check = time.time() + max(60.0, self.strategy.entry_retry_interval)
            share = f", this item's share {m.budget:,.0f}" if m.budget is not None else ""
            self.note(f"{self._what()}not enough coins to buy (purse {m.purse:,.0f}{share}, price {est:,.1f})",
                      "warning", key="poor" + self.item, every=120)
            if rb is not None:
                self.rebuy = None
                self._end_buy_run(cancelled=True)
            return
        self.note(f"placing buy order: {qty}x {self.item} via {choice.describe()} ({why})"
                  + (f" [its share: {m.budget:,.0f} coins]" if m.budget is not None else ""))
        placed = c.place_buy_order(qty, choice)
        now = time.time()
        if rb is not None:
            self.buy = ActiveBuy(price=placed.unit_price, qty=placed.qty, target=int(rb["target"]),
                                 first_price=float(rb["first"]), placed_at=now,
                                 holdable=int(rb.get("holdable") or holdable))
            self.rebuy = None
        else:
            self.buy = ActiveBuy(price=placed.unit_price, qty=placed.qty, target=placed.qty,
                                 first_price=placed.unit_price, placed_at=now, holdable=holdable)
            self.run_bought = 0
            if not self.sells and c.inventory_count() == 0:
                self.cycle_started = now
                self._cycle_paused = 0.0
                self._cycle_sampled = True
        self._fill_buy = False
        self.ledger.event("buy_placed", qty=placed.qty, price=placed.unit_price, proof=placed.proof, item=self.item)
        self._save()

    def _keep_key(self, side: str, o: ActiveBuy | ActiveSell, reason: str) -> str:
        """Throttle key for "keep" notes: one per order and kind of reason (the prices in it change every check)."""
        kind = "".join(ch for ch in reason if ch.isalpha() or ch == " ").split("  ")[0][:30]
        return f"keep-{side}-{o.price:.1f}-{o.qty if side == 'buy' else o.amount}-{kind}"

    def _service_buy(self, claim_only: bool = False, finishing: bool = False) -> None:
        with self._record("buy"):
            self._service_buy_now(claim_only, finishing)

    def _service_buy_now(self, claim_only: bool, finishing: bool) -> None:
        c = self.client
        assert c is not None and self.buy is not None
        fill, self._fill_buy = self._fill_buy, False
        run_before = self.run_bought
        if finishing:
            m, d = None, Decision("abandon", reason="finishing up" if self.finishing else "winding down")
        else:
            decide = not claim_only and self._check_due(self.buy)
            # product page first (Manage Orders is one click away); a read from a check just before is reused
            m = self._market(reuse=True) if decide else None
            d = self.strategy.buy_reprice(m, self.buy, self._ctx()) if m is not None else None
        # Manage Orders only when there is something to do there: claim (a complete fill, or partial fills every
        # buy_claim_s), or cancel for a reprice. A keep in between costs just the market read.
        claim_due = time.time() - self._swept_at >= self.strategy.buy_claim_interval
        if d is not None and d.action == "keep" and not (fill or claim_due or self.buy_needs_claim):
            self._rec_order(self.buy, d)
            self.buy.checked_at = time.time()
            self.buy.slow = d.slow
            self.note(f"buy @ {self.buy.price:,.1f}: keep ({d.reason})",
                      key=self._keep_key("buy", self.buy, d.reason), every=60)
            self._save()
            return
        v = self._sweep()
        tile = self._buy_tile(v)
        if tile is None:
            self.note(f"buy order @ {self.buy.price:,.1f} is complete (run bought {self.run_bought})")
            self._end_buy_run()
            return
        if claim_only:
            claimed_now = self.run_bought - run_before
            if claimed_now <= 0:
                # nothing moved (inventory full of other items?): don't spin, look again later
                self._claim_retry_at = time.time() + 30
                self.note("could not claim more items (inventory full?); retrying in 30s", "warning",
                          key="claimfull", every=120)
        if d is None:
            self._save()
            return
        if tile.claimable:
            # goods still waiting to be claimed (inventory full): list what we hold first, decide afterwards
            self.buy_needs_claim = True
            if self.run_bought - run_before <= 0 and c.inventory_count() == 0:
                self._claim_retry_at = time.time() + 30     # nothing fits at all: don't spin on it
            self._rec_order(self.buy, d, "postponed")
            self.buy.checked_at = time.time()
            self.buy.slow = False
            self.note(f"buy @ {self.buy.price:,.1f}: {tile.claim_items}x still to claim; reprice check postponed")
            self._save()
            return
        self._rec_order(self.buy, d)
        if d.action == "keep":
            self.buy.checked_at = time.time()
            self.buy.slow = d.slow
            self.note(f"buy @ {self.buy.price:,.1f}: keep ({d.reason})",
                      key=self._keep_key("buy", self.buy, d.reason), every=60)
            self._save()
            return
        # reprice / abandon: cancel first (refund = the unfilled part), then re-post that remainder
        try:
            res = c.cancel_tile(v, tile)
        except CannotCancelError as e:
            self.note(f"cancel refused ({e}); will retry", "warning")
            self.buy.slow = False
            self.buy.checked_at = time.time() - self.strategy.reprice_interval + 5
            return
        missing = res.qty if res.qty is not None else max(0, self.buy.qty - int(tile.filled or 0))
        self.ledger.event("buy_cancelled", price=self.buy.price, missing=missing, refund=res.refund_coins,
                          reason=d.reason, item=self.item)
        self.note(f"{self._what()}cancelled buy @ {self.buy.price:,.1f}: {missing}x unfilled ({d.reason})")
        target, first, old_price, holdable = self.buy.target, self.buy.first_price, self.buy.price, self.buy.holdable
        self.buy = None
        repost = not (d.action == "abandon" or missing <= 0 or d.choice is None)
        # remember the re-post before anything else can interrupt (a pause/stop here resumes with it)
        self.rebuy = {"qty": missing, "target": target, "first": first, "holdable": holdable} if repost else None
        self._save()
        v = self._sweep()   # goods filled between our claim and the cancel are still claimable
        if not repost:
            if finishing:
                self.note(f"{'finishing' if self.finishing else 'winding down'}: cancelled the buy order ({missing}x unfilled)")
            self._end_buy_run(cancelled=True)
            return
        # coins to re-post with: the purse before the cancel + the refund. A buy order escrows price x quantity, so
        # the refund is exactly the unfilled part x its price when the server's figure wasn't read (live: a 33M
        # refund whose lore wrapped onto two lines was missed, and the run ended for "not enough coins")
        refund = res.refund_coins if res.refund_coins is not None else missing * old_price
        purse = (m.purse if m else 0.0) + refund
        fresh = c.purse_or_none()
        if fresh is not None and fresh > purse:
            purse = fresh                   # e.g. sold coins claimed by the sweep meanwhile
        # (the share is worked out again: the cancelled order's coins are back in the purse)
        m2 = Market(product=m.product, tax=m.tax, purse=purse, budget=self._budget(purse)) if m else self._market()
        est = d.choice.custom if d.choice.custom is not None else (d.choice.expected or m2.bid or 0.0)
        qty = min(missing, self.strategy.buy_qty(m2, est))
        if qty <= 0:
            self.rebuy = None
            self._end_buy_run(cancelled=True)
            return
        placed = c.place_buy_order(qty, d.choice)
        self.buy = ActiveBuy(price=placed.unit_price, qty=placed.qty, target=target, first_price=first,
                             placed_at=time.time(), holdable=holdable)
        self.rebuy = None
        self.ledger.event("buy_repriced", qty=placed.qty, price=placed.unit_price, proof=placed.proof, item=self.item)
        self.note(f"{self._what()}re-placed buy: {placed.qty}x @ {placed.unit_price:,.1f}")
        self._save()

    def _holdable(self) -> int:
        """How many of the item the inventory can hold in all: what it holds + the room left."""
        c = self.client
        assert c is not None
        v = c.view(lore=False)
        return c.inventory_count(v) + c.inventory_capacity(v)

    def _stock_room(self, holdable: int) -> int | None:
        """How many more a buy run may buy under max_stock_inv (stock = held + listed); None = no cap."""
        cap = self.strategy.max_stock_inv
        if cap <= 0 or holdable <= 0:
            return None
        return max(0, int(cap * holdable) - self.pos_qty)

    def _sell_while_buying(self) -> bool:
        """List claimed items while the buy order is still filling (strategy setting): always, never, or for a
        buy run bigger than the inventory could hold when it began."""
        mode = self.strategy.sell_while_buying
        if self.buy is None or self.strategy.pipelined:
            return False
        if len(self.lanes) > 1:
            mode = "always"     # the inventory is shared: items held for long would block the other items' claims
        if mode == "never":
            return False
        if mode == "always":
            return True
        if not self.buy.holdable:                       # adopted order: measure the inventory once
            self.buy.holdable = self._holdable()
        return self.buy.target > self.buy.holdable

    def _list_due(self, held: int) -> bool:
        """Selling while buying lists in batches, not every claim: only the best (oldest) offer at a price fills,
        so more offers sell no faster, while each one is repriced on its own (cancel + relist) and takes an order
        slot. A new offer goes up while none of ours is listed, when our offers hold fewer items than are waiting
        (they are about to run out), or when the held items fill half the item's room in the inventory. Otherwise
        the held items join the next relist (an undercut cancels and relists everything as one offer)."""
        if not self.sells:
            return True
        if sum(s.qty for s in self.sells) < held:
            return True
        c = self.client
        assert c is not None
        return held >= c.inventory_capacity()

    def _buy_tile(self, v: View) -> OrderTile | None:
        assert self.client is not None and self.buy is not None
        return next((t for t in self.client.our_orders(self.client.read_orders(v))
                     if t.side == "BUY" and t.price is not None and abs(t.price - self.buy.price) < 0.051
                     and t.amount == self.buy.qty), None)

    def _end_buy_run(self, cancelled: bool = False) -> None:
        self.buy = None
        self.rebuy = None
        self.buy_needs_claim = False
        if self.run_bought > 0 or self.pos_qty > 0 or self.sells or (self.client and self.client.inventory_count() > 0):
            self.phase = "SELL"
        else:
            self.phase = "BUY"
            if cancelled:
                self._next_entry_check = time.time() + self.strategy.entry_retry_interval
        self._save()

    # ------------------------------------------------------------------ selling

    def _list_inventory(self, held: int) -> None:
        with self._record("list"):
            self._list_inventory_now(held)

    def _list_inventory_now(self, held: int) -> None:
        c = self.client
        assert c is not None
        offered = sum(s.amount - s.sold for s in self.sells)
        if self.pos_qty < held + offered:
            time.sleep(0.5)
            held = c.inventory_count()          # confirm with a fresh read before adopting anything
            if held <= 0:
                return
        if self.pos_qty < held + offered:
            extra = held + offered - self.pos_qty
            est = (self.last_market.bid if self.last_market else None) or (self.avg_cost or 0.0)
            self.pos_qty += extra
            self.pos_cost += extra * est
            self.cost_estimated = True
            self.note(f"{extra}x {self.item} in the inventory weren't tracked; cost estimated at {est:,.1f}",
                      "warning")
        m = self._market()
        choice = self.strategy.sell_choice(m, self._ctx(held))
        self.note(f"placing sell offer: {held}x via {choice.describe()} (avg cost {self.avg_cost or 0:,.1f})")
        placed = c.place_sell_offer(held, choice)
        if c.last_tax is not None:
            self.tax_exact = c.last_tax
        self.sells.append(ActiveSell(price=placed.unit_price, qty=placed.qty, placed_at=time.time(),
                                     amount=placed.qty, sold=0, net_each=placed.net_each))
        self._fill_sell = False
        self.ledger.event("sell_placed", qty=placed.qty, price=placed.unit_price, net_each=placed.net_each,
                          proof=placed.proof, item=self.item)
        self._save()

    def _service_sells(self) -> None:
        with self._record("sell"):
            self._service_sells_now()

    def _service_sells_now(self) -> None:
        c = self.client
        assert c is not None
        fill, self._fill_sell = self._fill_sell, False
        due = [s for s in self.sells if self._check_due(s)]
        m = self._market(reuse=True) if due else None
        # Manage Orders is visited only when there is something to do there: an offer fully sold (fill message),
        # a reprice (cancel), or coins of partly sold offers waiting longer than sell_claim_s. Our own offers in
        # the book are told apart by their order count, so a "keep" needs no fresh orders screen.
        reprice = m is not None and any(self.strategy.sell_reprice(m, s, self._ctx()).action == "reprice"
                                        for s in due)
        claim_due = time.time() - self._swept_at >= self.strategy.sell_claim_interval
        tiles: list[OrderTile] = []
        if fill or reprice or claim_due or m is None:
            v = self._sweep()
            tiles = [t for t in c.our_orders(c.read_orders(v)) if t.side == "SELL"]
            known = list(self.sells)
            self.sells = [self._sell_from_tile(t, known, self._tax(None)) for t in tiles]
            self._save()
        if m is None:
            return
        for s in [s for s in self.sells if self._check_due(s)]:
            d = self.strategy.sell_reprice(m, s, self._ctx())
            self._rec_order(s, d)
            if d.action != "reprice":
                s.checked_at = time.time()
                s.slow = d.slow
                self.note(f"sell @ {s.price:,.1f}: keep ({d.reason})", key=self._keep_key("sell", s, d.reason),
                          every=60)
                continue
            tile = next((t for t in tiles if abs((t.price or 0) - s.price) < 0.051 and t.amount == s.amount), None)
            if tile is None:
                continue
            v = c.open_orders()
            tile = c.same_tile(v, tile, self.strings)
            if tile is None:
                continue
            if c.inventory_capacity(v) < s.qty:
                if c.inventory_count(v) > 0:
                    # the offer's items come back to the inventory: list what is held first to make room for them
                    self.note(f"{self._what()}listing the held items first, to make room for the {s.qty:,} of the "
                              f"offer @ {s.price:,.1f}", key="room" + self.item, every=60)
                    self._relist = True
                    self._save()
                    return
                if self._others_hold():
                    # the room is taken by other items the bot holds: they are listed on their turns, then this
                    self.note(f"{self._what()}no room yet for the {s.qty:,} of the offer @ {s.price:,.1f}: the other "
                              "items held are listed first", key="room2" + self.item, every=60)
                    s.slow = False
                    s.checked_at = time.time() - self.strategy.reprice_interval + 5
                    continue
            try:
                res = c.cancel_tile(v, tile)
            except CannotCancelError as e:
                self.note(f"{self._what()}cancel refused ({e}); will retry", "warning")
                s.slow = False
                s.checked_at = time.time() - self.strategy.reprice_interval + 5
                continue
            self.ledger.event("sell_cancelled", price=s.price, returned=res.qty, reason=d.reason, item=self.item)
            self.note(f"{self._what()}cancelled sell @ {s.price:,.1f} ({d.reason}); {res.qty}x back in the inventory "
                      "to re-list")
            self.sells.remove(s)
            self._relist = True
            self._save()                # before the sweep, which can fail (e.g. the NPC out of reach)
            self._sweep()
            self._save()
            # other offers overtaken too are cancelled now as well (while their items fit), so the re-list on the
            # next tick puts everything up as one offer instead of several (each repriced on its own)
        self._save()

    def _finish_cycle(self) -> None:
        cs = self.cycle_stats
        lane = self.lane
        if self.pos_qty != 0:
            # nothing is held or listed (checked by the caller): any remaining position is a counting error
            self.note(f"{self._what()}position corrected from {self.pos_qty} to 0 at the end of the cycle", "warning")
        self.cycles += 1
        lane.cycles += 1
        self.ledger.cycle(self.cycle_started, self.item, self.strategy.key, cs["bought"], cs["cost"], cs["sold"],
                          cs["proceeds"], cs["profit"])
        self.note(f"{self._what()}cycle {self.cycles} done: bought {cs['bought']} for {cs['cost']:,.0f}, sold "
                  f"{cs['sold']} for {cs['proceeds']:,.0f} -> profit {cs['profit']:+,.0f} (session {self.realized:+,.0f})")
        self._emit("cycle", {**cs, "item": self.item})
        self.last_cycle_profit = lane.last_cycle_profit = cs["profit"]
        # per-hour stats: active time from the cycle's first buy order to now, without the time paused. A cycle that
        # was left unwatched for a while (bot stopped longer than QUICK_RESTART_S) is left out: part of its profit
        # was made while the bot was off.
        if self._cycle_sampled:
            secs = max(0.0, time.time() - self.cycle_started - self._cycle_paused)
            self.cycle_secs += secs
            self.cycle_profit_sum += cs["profit"]
            self.cycle_n += 1
            lane.cycle_secs += secs
            lane.cycle_profit_sum += cs["profit"]
            lane.cycle_n += 1
        self.cycle_stats = dict(ZERO_CYCLE)
        self.cycle_started = time.time()
        self._cycle_paused = 0.0
        self._cycle_sampled = True
        self.run_bought = 0
        self.pos_qty, self.pos_cost, self.cost_estimated = 0, 0.0, False
        self.phase = "BUY"
        self._save()

    # ================================================================== stopping

    def _check_stop_conditions(self) -> bool:
        cfg = self.cfg
        if not cfg.stop_enabled:
            return False
        reason = None
        if cfg.stop_after_min and time.time() - self.session_start >= cfg.stop_after_min * 60:
            reason = f"time limit ({cfg.stop_after_min:g} min)"
        elif cfg.stop_profit and self.realized >= cfg.stop_profit:
            reason = f"profit target {cfg.stop_profit:,.0f} reached"
        elif cfg.stop_loss and -self.realized >= cfg.stop_loss:
            reason = f"loss limit {cfg.stop_loss:,.0f} reached"
        elif cfg.stop_cycles and self.cycles >= cfg.stop_cycles:
            reason = f"{cfg.stop_cycles} cycles done"
        if reason and not self.finishing:
            if cfg.limit_action == "finish":
                self.note(f"stop condition: {reason} -> finishing up (selling everything, then stopping)")
                self.finish()
                return False
            self.note(f"stop condition: {reason}")
            self._stop.set()
            return True
        return False

    def _others_hold(self) -> bool:
        """Another lane has items in the inventory (as far as its state knows)."""
        return any(ln.held_est > 0 for ln in self.lanes if ln is not self.lane)

    def _shutdown(self) -> None:
        self._interruptible = False
        self._input_lock(False)
        self._safe_close()
        for lane in list(self.lanes):
            if lane.reconciled:         # never overwrite a saved state with an empty one
                try:
                    with self._on(lane):
                        self._save()
                except Exception:
                    pass
        if self.br:
            self.br.close()
        self._set_status("stopped", self._stop_why or f"session profit {self.realized:+,.0f}")
        open_cycles = []
        for lane in list(self.lanes):
            cs = lane.cycle_stats
            if self._cycle_elapsed(lane) is not None:
                open_cycles.append((f"{lane.item}: " if len(self.lanes) > 1 else "")
                                   + f"bought {cs['bought']:,}, sold {cs['sold']:,}, {cs['profit']:+,.0f} so far")
        open_cycle = (f" (in progress: {'; '.join(open_cycles)})" if open_cycles else "")
        self.note(f"stopped. session realized profit {self.realized:+,.0f}, cycles completed {self.cycles}{open_cycle}")


def _best_fit(offers: list[ActiveSell], filled: int, pending: int) -> ActiveSell:
    """Of offers with the same price and amount, the one a tile showing ``filled`` belongs to, when ``pending`` of
    those fills are not booked yet: booked sold closest to filled - pending, preferring offers with room for
    ``pending`` (the Filled count is rounded on large offers, so it only ranks them)."""
    return min(offers, key=lambda s: (s.amount - s.sold < pending,
                                      abs(s.sold - (filled - pending)) if filled else 0,
                                      -(s.amount - s.sold)))


def _dur(seconds: float) -> str:
    seconds = int(max(0, seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60:02d}s"
    return f"{seconds // 3600}h {seconds % 3600 // 60:02d}m"
