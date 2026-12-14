"""Engine tests against a simulated bazaar (no Minecraft): Finish up, changes made while paused, pause points.

Run: python tests/test_engine.py   (or python -m pytest tests)
"""

from __future__ import annotations

import contextlib
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bazaarbot import catalog  # noqa: E402
from bazaarbot.bazaar.client import (BazaarClient, CancelResult, CannotCancelError, ClaimResult,  # noqa: E402
                                     Interrupted, NotNearNpcError, Placed)
from bazaarbot.bazaar.parse import BookLevel, OrderTile, Product, Screen  # noqa: E402
from bazaarbot.engine.config import BotConfig  # noqa: E402
from bazaarbot.engine.core import Engine, state_flat, state_key  # noqa: E402
from bazaarbot.engine.ledger import Ledger  # noqa: E402
from bazaarbot.strategies import ActiveBuy, ActiveSell, Ctx, create  # noqa: E402

LIST = catalog.loads(catalog.BUNDLED.read_text(encoding="utf-8"))
ITEM = "Enchanted Mithril"
TAX = 0.01125


class FakeView:
    screen = Screen.ORDERS


class FakeBazaar:
    """Just enough of BazaarClient for the engine: our orders, purse and inventory. Several items can be traded:
    ``held``, ``bid`` and ``ask`` are those of the current item (``set_item``); orders carry their item."""

    def __init__(self, purse=1_000_000.0, held=0, bid=1500.0, ask=1700.0):
        self.item, self.stack = ITEM, 64
        self._held: dict[str, int] = {}
        self._book: dict[str, tuple[float, float]] = {}
        self.purse_v, self.held, self.bid, self.ask = purse, held, bid, ask
        self.orders: list[dict] = []          # {side, price, amount, filled, claimed, item}
        self.scans: dict[str, list[Product]] = {}   # read_product_of(item) pops these first (a moving book)
        self.reads_of: list[str] = []
        self.last_tax = TAX
        self.timings: dict = {}
        self.interrupt = lambda: False
        self._critical = 0
        self.actions: list[str] = []
        self.book_version = 0                 # +1 on every place/cancel, like the real client
        self.product_reads = 0
        self.on_filled = None                 # the server's "was filled!" chat line (set by make_engine)
        self.refund_known = True              # False: a cancel's refund wasn't read (lore wrapped, no chat)
        self.stale_purse: float | None = None # set: the sidebar still shows this purse (it lags a moment)

    # -- the current item
    @property
    def held(self):
        return self._held.get(self.item, 0)

    @held.setter
    def held(self, n):
        self._held[self.item] = n

    @property
    def bid(self):
        return self._book.get(self.item, (1500.0, 1700.0))[0]

    @bid.setter
    def bid(self, v):
        self._book[self.item] = (v, self.ask)

    @property
    def ask(self):
        return self._book.get(self.item, (1500.0, 1700.0))[1]

    @ask.setter
    def ask(self, v):
        self._book[self.item] = (self._book.get(self.item, (1500.0, 1700.0))[0], v)

    def set_item(self, item, sbid=None, stack=64):
        self.item, self.stack = item, stack                      # (the real client keeps book_version: the engine caches per item)

    # -- plumbing the engine touches
    def checkpoint(self):
        if self._critical == 0 and self.interrupt():
            raise Interrupted()

    @contextlib.contextmanager
    def critical(self):
        self._critical += 1
        try:
            yield
        finally:
            self._critical -= 1

    def close(self):
        pass

    def view(self, lore=True):
        return FakeView()

    def open_orders(self):
        self.checkpoint()
        return FakeView()

    def purse(self):
        return self.purse_v if self.stale_purse is None else self.stale_purse

    def purse_or_none(self):
        return self.purse()

    def inventory_count(self, v=None):
        return self.held

    def inventory_capacity(self, v=None):
        return 2304 - sum(self._held.values())

    def read_product(self, v=None):
        self.checkpoint()
        self.product_reads += 1
        return Product(name=self.item, tax=TAX, bids=[BookLevel(self.bid, 1000, 3)],
                       asks=[BookLevel(self.ask, 1000, 3)])

    def read_product_of(self, item, sbid=None):
        self.checkpoint()
        self.reads_of.append(item)
        if self.scans.get(item):
            return self.scans[item].pop(0)
        bid, ask = self._book.get(item, (1500.0, 1700.0))
        return Product(name=item, tax=TAX, bids=[BookLevel(bid, 1000, 3)], asks=[BookLevel(ask, 1000, 3)])

    def read_orders(self, v=None):
        out = []
        for i, o in enumerate(self.orders):
            net = o["price"] * (1 - TAX)
            unclaimed = o["filled"] - o["claimed"]
            out.append(OrderTile(10 + i, o["side"], o.get("item", ITEM), o["amount"], o["price"], float(o["filled"]),
                                 unclaimed if o["side"] == "BUY" else 0,
                                 round(unclaimed * net, 1) if o["side"] == "SELL" else 0.0, False, [],
                                 filled_exact=o["amount"] < 1000))      # the server shows "1.6k" from 1,000 up
        return out

    def our_orders(self, tiles):
        return [t for t in tiles if t.item == self.item]

    def same_tile(self, v, tile, strings=None):
        return next((t for t in self.read_orders() if t.side == tile.side and t.amount == tile.amount
                     and t.item == tile.item and abs((t.price or 0) - (tile.price or 0)) < 0.05), None)

    def _order(self, tile):
        return next(o for o in self.orders if o["side"] == tile.side and abs(o["price"] - tile.price) < 0.05
                    and o["amount"] == tile.amount and o.get("item", ITEM) == tile.item)

    # -- actions
    def claim_tile(self, v, tile):
        o = self._order(tile)
        n = o["filled"] - o["claimed"]
        o["claimed"] = o["filled"]
        self.actions.append(f"claim {tile.side} {n}")
        if o["side"] == "BUY":
            self.held += n
            r = ClaimResult("BUY", items=n, before=tile, after=None)
        else:
            coins = round(n * o["price"] * (1 - TAX), 1)
            self.purse_v += coins
            r = ClaimResult("SELL", coins=coins, before=tile, after=None, sold=n)
        if o["claimed"] >= o["amount"]:
            self.orders.remove(o)
        return r

    def cancel_tile(self, v, tile):
        self.checkpoint()
        self.book_version += 1
        o = self._order(tile)
        with self.critical():
            missing = o["amount"] - o["filled"]
            self.orders.remove(o)
            self.actions.append(f"cancel {tile.side} {missing}")
            if o["side"] == "BUY":
                self.purse_v += missing * o["price"]
                return CancelResult("BUY", missing * o["price"] if self.refund_known else None, missing)
            self.held += missing
            return CancelResult("SELL", None, missing)

    def place_buy_order(self, qty, choice):
        self.checkpoint()
        self.book_version += 1
        price = choice.custom if choice.custom is not None else choice.expected
        self.purse_v -= qty * price
        self.orders.append({"side": "BUY", "price": price, "amount": qty, "filled": 0, "claimed": 0,
                            "item": self.item})
        self.actions.append(f"buy {qty}@{price}")
        return Placed("BUY", qty, price, qty * price, "", proof="chat")

    def place_sell_offer(self, qty, choice):
        self.checkpoint()
        self.book_version += 1
        price = choice.custom if choice.custom is not None else choice.expected
        n = self.held
        self.held = 0
        self.orders.append({"side": "SELL", "price": price, "amount": n, "filled": 0, "claimed": 0,
                            "item": self.item})
        self.actions.append(f"sell {n}@{price}")
        earn = round(n * price * (1 - TAX), 1)
        return Placed("SELL", n, price, earn, "", proof="chat", net_each=earn / n)

    # -- the market acting
    def fill(self, side, n, item=None):
        o = next(o for o in self.orders if o["side"] == side and o.get("item", ITEM) == (item or self.item))
        was = o["filled"]
        o["filled"] = min(o["amount"], o["filled"] + n)
        if o["filled"] >= o["amount"] > was and self.on_filled:
            self.on_filled(side, o.get("item", ITEM))   # only a complete fill is announced in chat (seen live: 88/88)


def make_engine(fake: FakeBazaar, saved: dict | None = None) -> Engine:
    tmp = Path(tempfile.mkdtemp())
    cfg = BotConfig()
    eng = Engine(cfg, ledger=Ledger(tmp / "t.db"), items=LIST)
    eng.client = fake                   # type: ignore[assignment]
    fake.on_filled = lambda side, item=ITEM: _filled(eng, side, item)
    if saved is not None:
        eng.ledger.put("engine", {"item": ITEM, **saved})
    return eng


def _filled(eng: Engine, side: str, item: str) -> None:
    """The server's "was filled!" line: the engine routes it to the item's lane (as _on_bridge_event does)."""
    ln = eng.lane_of(item) or eng.lane
    setattr(ln, "fill_buy" if side == "BUY" else "fill_sell", True)


def run_ticks(eng: Engine, fake: FakeBazaar, n=60, each=None) -> None:
    for i in range(n):
        if eng.stopping:
            return
        for s in eng.sells:              # make every check due at once (no waiting in tests)
            s.checked_at = 0.0
            s.placed_at = 0.0
        if each:
            each(i)
        eng._tick()


# --------------------------------------------------------------------------- finish up

def test_finish_cancels_buy_sells_everything_and_stops():
    fake = FakeBazaar()
    eng = make_engine(fake)
    eng._reconcile()
    eng._tick()                                        # places the buy order
    assert eng.buy is not None and fake.orders[0]["side"] == "BUY"
    fake.fill("BUY", 300)                               # partly filled
    eng.finish()
    run_ticks(eng, fake, each=lambda i: fake.orders and fake.orders[0]["side"] == "SELL" and fake.fill("SELL", 200))
    assert eng.stopping, fake.actions
    assert not fake.orders and fake.held == 0
    assert any(a.startswith("cancel BUY") for a in fake.actions)
    assert not any(a.startswith("buy") for a in fake.actions[1:])     # no new buy after finishing began
    assert eng.pos_qty == 0 and eng.buy is None and not eng.sells
    assert abs(eng.cycle_stats["bought"]) == 0                          # the cycle was closed
    assert eng.cycles == 1
    assert eng.cycle_n == 1 and eng.cycle_secs >= 0                     # begun this session: in the per-hour sample


def _carried_cycle(off_s: float | None, sample_off_s: float | None = None, **fields) -> Engine:
    """An engine at Start (first reconcile) with a cycle in progress: begun 600 s ago with 50 s paused, the state
    last saved ``off_s`` s ago (None: an old state without the new fields), the market last read
    ``sample_off_s`` s ago (None: never)."""
    fake = FakeBazaar()
    fake.orders.append({"side": "SELL", "price": 1700.0, "amount": 100, "filled": 0, "claimed": 0})
    now = time.time()
    saved = {"phase": "SELL", "buy": None, "pos_qty": 100, "pos_cost": 150_000.0,
             "sells": [{"price": 1700.0, "qty": 100, "placed_at": 1.0, "amount": 100, "sold": 0,
                        "net_each": 1700.0 * (1 - TAX)}],
             "cycle_stats": {"bought": 100, "cost": 150_000.0, "sold": 0, "proceeds": 0.0, "profit": 0.0},
             "cycle_started": now - 600}
    if off_s is not None:
        saved.update(cycle_paused=50.0, cycle_sampled=True, saved_at=now - off_s)
    saved.update(fields)
    eng = make_engine(fake, saved)
    if sample_off_s is not None:
        eng.ledger.sample(1.0, 1.0, 0.0, 100, 1.0, "x")
        now = time.time() + sample_off_s          # as if Start was pressed sample_off_s after that market read
    eng.session_start = now
    eng._reconcile()
    return eng


def _close_cycle(eng: Engine, profit: float) -> None:
    eng.sells, eng.pos_qty, eng.pos_cost = [], 0, 0.0
    eng.cycle_stats = {**eng.cycle_stats, "sold": eng.cycle_stats["bought"], "profit": profit}
    eng._finish_cycle()


def test_per_hour_stats_carry_a_cycle_over_a_quick_restart_only():
    # bot off for 5 s: the cycle stays in the sample, with the time paused before the restart
    eng = _carried_cycle(off_s=5)
    assert eng._cycle_sampled and eng._cycle_paused == 50.0
    el = eng.snapshot()["cycle_elapsed"]
    assert el is not None and 545 <= el <= 555, el
    eng._cycle_paused += 30.0                     # a pause during this session, then Resume re-reconciles
    eng._reconcile()
    assert eng._cycle_sampled and eng._cycle_paused == 80.0    # Resume keeps both (not reloaded from the save)
    _close_cycle(eng, 1000.0)
    assert eng.cycles == 1 and eng.cycle_n == 1 and eng.cycle_profit_sum == 1000.0
    assert 515 <= eng.cycle_secs <= 525, eng.cycle_secs        # 600 s - 80 s paused
    assert eng._cycle_sampled and eng._cycle_paused == 0.0      # the next cycle is watched from its start

    # bot off for 1000 s: the cycle partly filled unwatched, so it counts as a cycle but not in the average
    eng = _carried_cycle(off_s=1000)
    assert not eng._cycle_sampled
    eng._reconcile()                              # a Resume (the save is recent now) doesn't bring it back
    assert not eng._cycle_sampled
    _close_cycle(eng, 1000.0)
    assert eng.cycles == 1 and eng.cycle_n == 0 and eng.cycle_secs == 0.0 and eng.cycle_profit_sum == 0.0
    snap = eng.snapshot()
    assert snap["cycle_n"] == 0 and snap["cycles"] == 1 and snap["cycle_elapsed"] is None  # nothing under way

    # a state saved by an older version (no saved_at): the last market read tells how long the bot was off
    assert _carried_cycle(off_s=None, sample_off_s=3)._cycle_sampled
    assert not _carried_cycle(off_s=None, sample_off_s=500)._cycle_sampled
    assert not _carried_cycle(off_s=None)._cycle_sampled
    # and a cycle the previous run had already left out stays out
    assert not _carried_cycle(off_s=5, cycle_sampled=False)._cycle_sampled


def test_finish_never_sells_below_cost():
    s = create("top_order_flip")
    from bazaarbot.strategies import Market
    m = Market(product=Product(name=ITEM, tax=TAX, bids=[BookLevel(1400.0, 10, 1)], asks=[BookLevel(1450.0, 10, 1)]),
               tax=TAX, purse=0)
    normal = s.sell_choice(m, Ctx(10, 1500.0, 0, time.time()))
    finishing = s.sell_choice(m, Ctx(10, 1500.0, 0, time.time(), finishing=True))
    assert normal.custom is not None and normal.custom > 1500          # holds at break-even
    assert finishing.custom == normal.custom                            # Finish up prices exactly the same
    m2 = Market(product=Product(name=ITEM, tax=TAX, bids=[BookLevel(1700.0, 10, 1)], asks=[BookLevel(1800.0, 10, 1)]),
                tax=TAX, purse=0)
    above = s.sell_choice(m2, Ctx(10, 1500.0, 0, time.time(), finishing=True))
    assert (above.expected or above.custom) == 1799.9                   # best offer -0.1 when that clears cost


def test_finish_with_nothing_stops_at_once():
    fake = FakeBazaar()
    eng = make_engine(fake)
    eng.finishing = True
    eng._reconcile()
    run_ticks(eng, fake, n=3)
    assert eng.stopping and not fake.actions


def test_finish_cancels_untracked_buy_orders():
    fake = FakeBazaar()
    fake.orders.append({"side": "BUY", "price": 1490.0, "amount": 100, "filled": 30, "claimed": 0})
    fake.orders.append({"side": "BUY", "price": 1480.0, "amount": 50, "filled": 0, "claimed": 0})
    eng = make_engine(fake)
    eng.finishing = True
    eng._reconcile()
    sell_started = []

    def market(i):
        sell = next((o for o in fake.orders if o["side"] == "SELL"), None)
        if sell:
            sell_started.append(i)
            # every buy order must already be gone while we wait for the offer to sell
            assert not any(o["side"] == "BUY" for o in fake.orders) or len(sell_started) < 3, fake.actions
            if len(sell_started) > 3:
                fake.fill("SELL", 30)
    run_ticks(eng, fake, n=20, each=market)
    assert eng.stopping and not fake.orders and fake.held == 0, fake.actions
    assert fake.actions.count("cancel BUY 70") == 1 and fake.actions.count("cancel BUY 50") == 1


def test_finish_backs_off_when_a_cancel_is_refused():
    fake = FakeBazaar()
    fake.orders.append({"side": "BUY", "price": 1480.0, "amount": 50, "filled": 0, "claimed": 0})
    real_cancel = fake.cancel_tile

    def cancel(v, tile):
        if tile.price == 1480.0:
            fake.actions.append("cancel refused")
            raise CannotCancelError("has goods to claim")
        return real_cancel(v, tile)
    fake.cancel_tile = cancel                            # type: ignore[method-assign]
    eng = make_engine(fake, {"phase": "BUY", "buy": None, "pos_qty": 0, "pos_cost": 0.0, "sells": []})
    eng.note = lambda *a, **k: None                      # type: ignore[assignment]
    eng._reconcile()
    eng.buy = None                                       # the 1480 order is untracked
    eng.finishing = True
    slept: list[float] = []
    eng._sleep = slept.append                            # type: ignore[assignment]
    run_ticks(eng, fake, n=3)
    assert fake.actions.count("cancel refused") == 3 and slept == [eng.cfg.cooldown_retry_s] * 3


# --------------------------------------------------------------------------- fill flags (no busy loop)

def _idle_sleeps(eng: Engine) -> bool:
    """True if _idle actually waits (instead of returning at once)."""
    calls: list[float] = []

    def sleep(s):
        calls.append(s)
        eng._stop.set()
    eng._sleep = sleep                                   # type: ignore[assignment]
    eng._idle()
    eng._stop.clear()
    return bool(calls)


# --------------------------------------------------------------------------- check timing

def _live_pair(buy_age: float, sell_age: float, sell_filled: int = 0) -> tuple[Engine, FakeBazaar]:
    """A reconciled engine with a live buy order (top: competitors bid 1500) and a live offer (best: competitors
    ask 1700), placed ``buy_age`` / ``sell_age`` seconds ago."""
    fake = FakeBazaar(held=0)
    eng = make_engine(fake)
    eng._reconcile()
    now = time.time()
    fake.orders += [{"side": "BUY", "price": 1500.1, "amount": 500, "filled": 0, "claimed": 0},
                    {"side": "SELL", "price": 1699.9, "amount": 300, "filled": sell_filled, "claimed": 0}]
    eng.buy = ActiveBuy(price=1500.1, qty=500, target=500, first_price=1500.1, placed_at=now - buy_age)
    eng.sells = [ActiveSell(price=1699.9, qty=300, placed_at=now - sell_age, amount=300, sold=0,
                            net_each=1699.9 * (1 - TAX))]
    eng.pos_qty, eng.pos_cost, eng.phase = 300, 300 * 1500.0, "SELL"
    eng._swept_at = now                         # the orders screen was just read
    return eng, fake


def _checks(eng: Engine) -> list[dict]:
    import json
    return [json.loads(d) for _t, k, d in reversed(eng.ledger.recent_events(100)) if k == "check"]


def _idle_wait(eng: Engine) -> float:
    """How long _idle would sleep before the next check (it stops at its first sleep)."""
    eng._sleep = lambda s: eng._stop.set()      # type: ignore[assignment]
    t0 = time.time()
    eng._idle()
    eng._stop.clear()
    return float(eng.detail.rsplit("next check in ", 1)[1].rstrip("s")) - (time.time() - t0)


def test_checks_due_together_share_one_market_read():
    assert create("top_order_flip").reprice_interval == 15
    eng, fake = _live_pair(buy_age=15.5, sell_age=12.0)     # the offer is due 3 s after the buy order
    assert eng._tick()                                      # buy check: reads the product page
    assert fake.product_reads == 1
    assert eng._tick()                                      # the offer joins it: same read, no new trip
    assert fake.product_reads == 1
    assert not eng._tick()                                  # nothing else is due
    b, o = eng.buy, eng.sells[0]
    assert abs(b.last_check - o.last_check) < 1.0           # from now on they are due together
    recs = _checks(eng)
    assert [r["what"] for r in recs] == ["buy"]             # a keep on a reused read is not recorded (no trip)
    assert recs[0]["market"] == "read" and recs[0]["orders"][0]["act"] == "keep"
    assert not recs[0].get("swept")                         # a keep with no claim due skips Manage Orders
    assert 13 <= _idle_wait(eng) <= 15.5                    # and the loop sleeps until the next check


def test_a_scheduled_check_never_reuses_the_previous_checks_read():
    eng, fake = _live_pair(buy_age=16.0, sell_age=0.0)
    eng.strategy.p["reprice_after_s"] = 5
    eng._tick()
    assert fake.product_reads == 1
    t, ver, prod = eng._mcache
    eng._mcache = (t - 3.0, ver, prod)                      # 3 s old: older than half the check interval
    eng.buy.checked_at = time.time() - 5
    eng._tick()
    assert fake.product_reads == 2


def test_a_check_after_an_order_changed_reads_the_market_again():
    eng, fake = _live_pair(buy_age=15.5, sell_age=12.0)
    eng._tick()
    fake.book_version += 1                                  # we placed or cancelled something meanwhile
    eng._tick()
    assert fake.product_reads == 2
    eng2, fake2 = _live_pair(buy_age=15.5, sell_age=12.0)
    eng2._tick()
    t, ver, prod = eng2._mcache
    eng2._mcache = (t - 10, ver, prod)                      # too old to reuse
    eng2._tick()
    assert fake2.product_reads == 2


def test_every_order_is_judged_on_each_market_read():
    eng, fake = _live_pair(buy_age=15.5, sell_age=5.0)      # the offer isn't due for 10 s
    assert eng._tick()                                      # the buy check reads the product page...
    assert eng._tick() and fake.product_reads == 1          # ...and the offer is judged on that read, for free
    assert not eng._tick()
    assert abs(eng.sells[0].last_check - eng.buy.last_check) < 1.0
    assert 13 <= _idle_wait(eng) <= 15.5


def test_sell_coins_are_claimed_in_batches_or_at_once_when_sold_out():
    eng, fake = _live_pair(buy_age=0.0, sell_age=16.0, sell_filled=100)    # 100 sold, coins waiting
    eng._tick()
    assert "claim SELL 100" not in fake.actions             # a keep check doesn't visit Manage Orders for them
    eng.sells[0].checked_at = 0.0
    eng._swept_at = time.time() - 61                        # sell_claim_s passed
    eng._tick()
    assert "claim SELL 100" in fake.actions and eng.sells[0].sold == 100
    fake.fill("SELL", 200)                                  # sold out: the "was filled!" line wakes it at once
    assert eng._fill_sell and eng._tick()
    assert "claim SELL 200" in fake.actions and not eng.sells


def test_buy_claims_are_batched_but_a_reprice_or_full_fill_claims_at_once():
    eng, fake = _live_pair(buy_age=16.0, sell_age=0.0)
    fake.fill("BUY", 200)                                   # partial: no chat line
    eng._tick()
    assert "claim BUY 200" not in fake.actions              # a keep within buy_claim_s: just the market read
    eng.buy.checked_at = 0.0
    eng._swept_at = time.time() - 16                        # buy_claim_s (15 s) passed
    eng._tick()
    assert "claim BUY 200" in fake.actions and eng.buy.claimed == 200
    fake.fill("BUY", 50)
    eng.buy.checked_at = time.time()
    eng._swept_at = time.time()
    fake.bid = 1500.5                                       # outbid: the reprice claims first, then cancels
    eng.buy.checked_at = 0.0
    eng._mcache = None                                      # (the next check, seconds later: a fresh read)
    eng._tick()
    assert "claim BUY 50" in fake.actions and any(a.startswith("cancel BUY") for a in fake.actions)


def test_an_order_that_cannot_move_is_checked_slowly():
    eng, fake = _live_pair(buy_age=0.0, sell_age=16.0)
    eng.pos_cost = 300 * 1690.0                             # break-even 1709.2, above the market's 1700
    floor = eng.strategy.breakeven(1690.0, TAX)
    fake.orders[1]["price"] = eng.sells[0].price = floor
    eng.buy.placed_at = time.time()
    eng._tick()
    o = eng.sells[0]
    assert o.slow and abs(eng._next_check(o) - (o.checked_at + 60)) < 0.01
    assert eng._tick() and fake.product_reads == 1          # the buy order is judged on the same read, for free
    assert not eng._tick()
    assert 13 <= _idle_wait(eng) <= 15.5                    # the buy order still sets the pace: no spin
    eng.buy = None
    fake.orders = [o2 for o2 in fake.orders if o2["side"] != "BUY"]
    assert 28 <= _idle_wait(eng) <= 30.5                    # the idle cap (30 s); the offer itself waits 60 s
    assert 58 <= eng._next_check(o) - time.time() <= 60.5 and not eng._tick()
    eng.strategy.p["sell_floor"] = "none"                   # now it could move: a normal check reprices it
    o.placed_at = o.checked_at = time.time() - 61
    eng._tick()
    assert any(a.startswith("cancel SELL") for a in fake.actions)


def test_keep_notes_are_throttled():
    eng, fake = _live_pair(buy_age=16.0, sell_age=0.0)
    msgs: list[str] = []
    eng.on_event = lambda kind, data: msgs.append(data["msg"]) if kind == "log" else None
    for _ in range(3):
        eng.buy.checked_at = 0.0
        eng.buy.placed_at = time.time() - 16
        eng._mcache = None                                  # a fresh market read every time
        eng._tick()
    assert sum("keep (still top order" in m for m in msgs) == 1, msgs
    assert len([r for r in _checks(eng) if r["what"] == "buy"]) == 3       # every check that read is recorded


def test_timed_steps_add_up_only_while_recording():
    from bazaarbot.bazaar.client import _timed

    class C:
        steps = None

        @_timed("x")
        def op(self):
            time.sleep(0.01)
            return 7
    c = C()
    assert c.op() == 7 and c.steps is None
    c.steps = {}
    c.op()
    c.op()
    n, secs = c.steps["x"]
    assert n == 2 and secs >= 0.02


def test_claims_on_two_identical_offers_are_all_booked():
    """Seen live (04:40): the inventory-sized chunks were listed as two 2,240x offers at the same price. Claims of
    1,120 + 1,120 (first offer, sold out) and then 32 (second) booked the 32 as "sold 0x" with the coins as pure
    profit, because a claim was matched to the first offer with that price and amount."""
    fake = FakeBazaar(held=0)
    eng = make_engine(fake)
    eng._reconcile()
    p = 1697.5
    fake.orders += [{"side": "SELL", "price": p, "amount": 2240, "filled": 0, "claimed": 0},
                    {"side": "SELL", "price": p, "amount": 2240, "filled": 0, "claimed": 0}]
    now = time.time()
    eng.sells = [ActiveSell(price=p, qty=2240, placed_at=now, amount=2240, sold=0, net_each=p * (1 - TAX)),
                 ActiveSell(price=p, qty=2240, placed_at=now, amount=2240, sold=0, net_each=p * (1 - TAX))]
    eng.pos_qty, eng.pos_cost, eng.phase = 4480, 4480 * 1545.0, "SELL"
    a, b = fake.orders
    a["filled"] = 1120
    eng._sweep()                                            # 1,120 from the first offer
    a["filled"] = 2240
    eng._sweep()                                            # its other 1,120: sold out, tile gone
    b["filled"] = 32
    eng._sweep()                                            # 32 from the second
    assert eng.cycle_stats["sold"] == 2272 and eng.pos_qty == 4480 - 2272
    each = p * (1 - TAX) - 1545.0
    assert abs(eng.realized - 2272 * each) < 1, eng.realized          # no claim booked as pure profit
    assert sorted(s.sold for s in eng.sells) == [32, 2240]
    eng._fill_sell = True                                   # refresh from the tiles: the right offer survives
    eng._service_sells()
    assert [(s.amount, s.sold, s.qty) for s in eng.sells] == [(2240, 32, 2208)]

def test_fill_flags_never_keep_the_loop_awake():
    fake = FakeBazaar(held=100)
    eng = make_engine(fake, {"phase": "SELL", "buy": None, "pos_qty": 100, "pos_cost": 150_000.0, "sells": []})
    eng.note = lambda *a, **k: None                      # type: ignore[assignment]
    eng._reconcile()
    eng._tick()                                          # lists the 100: one offer, no buy order
    assert eng.sells and eng.buy is None
    eng._fill_buy = eng._fill_sell = False
    eng._on_bridge_event({"event": "chat", "data": {"text": "[Bazaar] Your Buy Order for 64x Enchanted Diamond was filled!"}})
    eng._on_bridge_event({"event": "chat", "data": {"text": "[Bazaar] Your Sell Offer for 64x Enchanted Diamond was filled!"}})
    assert not eng._fill_buy and not eng._fill_sell      # other items' lines are ignored
    eng._on_bridge_event({"event": "chat", "data": {"text": f"[Bazaar] Your Buy Order for 64x {ITEM} was filled!"}})
    assert eng._fill_buy                                 # ours (a late line: the buy order is already done)
    assert _idle_sleeps(eng) and not eng._fill_buy       # dropped: nothing to act on, so the loop still sleeps
    eng.finishing = True
    assert _idle_sleeps(eng) and eng.status == "finishing"


def test_finish_with_no_buy_order_does_not_flag_one():
    fake = FakeBazaar()
    eng = make_engine(fake)
    eng.note = lambda *a, **k: None                      # type: ignore[assignment]
    eng._reconcile()
    eng.finish()
    assert not eng._fill_buy and not eng._fill_sell


# --------------------------------------------------------------------------- changes while paused

def test_reconcile_books_coins_claimed_by_hand():
    fake = FakeBazaar(purse=0)
    fake.orders.append({"side": "SELL", "price": 1700.0, "amount": 100, "filled": 40, "claimed": 40})
    saved = {"phase": "SELL", "buy": None, "pos_qty": 100, "pos_cost": 150_000.0,
             "sells": [{"price": 1700.0, "qty": 100, "placed_at": 1.0, "amount": 100, "sold": 0,
                        "net_each": 1700.0 * (1 - TAX)}], "cycle_stats": None}
    eng = make_engine(fake, saved)
    eng._reconcile()
    assert eng.pos_qty == 60                            # 40 were sold and claimed by hand
    assert eng.cycle_stats["sold"] == 40
    assert abs(eng.realized - 40 * (1700 * (1 - TAX) - 1500)) < 1


class StubBridge:
    connected = True
    features: list = []
    hello: dict = {}

    def __init__(self):
        self.chat: list[dict] = []

    def ping(self):
        return {"inGame": True}

    def chat_seq(self):
        return self.chat[-1]["seq"] if self.chat else 0

    def chat_after(self, seq):
        return [m for m in self.chat if m["seq"] > seq]

    def say(self, text, at=None):
        self.chat.append({"seq": self.chat_seq() + 1, "t": (at or time.time()) * 1000, "text": text})


def _paused_engine(fake: FakeBazaar, saved: dict) -> tuple[Engine, StubBridge, list[str]]:
    """An engine reconciled with ``saved``, then paused (as _pause_and_resume records it) 10 s ago."""
    eng = make_engine(fake, saved)
    notes: list[str] = []
    eng.note = lambda msg, *a, **k: notes.append(msg)   # type: ignore[assignment]
    br = StubBridge()
    eng.br = br                                           # type: ignore[assignment]
    eng._reconcile()
    eng._resync_from = eng._facts()
    eng._pause_chat = (br, br.chat_seq(), time.time() - 10)
    return eng, br, notes


def _offers(*specs):
    return [{"price": p, "qty": n - s, "placed_at": 1.0, "amount": n, "sold": s, "net_each": p * (1 - TAX)}
            for p, n, s in specs]


def test_hand_claims_while_paused_are_booked_from_chat():
    """Big offers show a rounded Filled count, so only the server's claim lines give the exact numbers."""
    fake = FakeBazaar(purse=0)
    fake.orders += [{"side": "SELL", "price": 1698.9, "amount": 2240, "filled": 0, "claimed": 0},
                    {"side": "SELL", "price": 1698.8, "amount": 195, "filled": 0, "claimed": 0}]
    eng, br, notes = _paused_engine(fake, {"phase": "SELL", "buy": None, "pos_qty": 2435,
                                           "pos_cost": 2435 * 1544.4, "cycle_stats": None,
                                           "sells": _offers((1698.9, 2240, 0), (1698.8, 195, 0))})
    # while paused: 1,500 of the big offer and all of the small one sell, and the player claims the coins
    fake.fill("SELL", 1500)
    fake.orders[0]["claimed"] = 1500
    fake.orders.pop(1)
    c1, c2 = 1500 * 1698.9 * (1 - TAX), 195 * 1698.8 * (1 - TAX)
    br.say(f"[Bazaar] Claimed {c1:,.1f} coins from selling 1,500x Enchanted Mithril at 1,698.9 each!")
    br.say(f"[Bazaar] Claimed {c2:,.1f} coins from selling 195x Enchanted Mithril at 1,698.8 each!")
    br.say("[Bazaar] Claimed 99.0 coins from selling 1x Enchanted Diamond at 100.0 each!")    # not ours
    eng._reconcile()
    assert eng.cycle_stats["sold"] == 1695 and eng.pos_qty == 740, (eng.cycle_stats, eng.pos_qty)
    assert abs(eng.realized - (c1 + c2 - 1695 * 1544.4)) < 1
    assert len(eng.sells) == 1 and eng.sells[0].sold == 1500 and eng.sells[0].qty == 740
    assert not any("fewer than expected" in n or "assumed" in n for n in notes), notes
    assert any(n.startswith("while paused:") for n in notes)


def test_own_trailing_claim_line_and_rejoins_are_not_trusted():
    fake = FakeBazaar(purse=0)
    fake.orders.append({"side": "SELL", "price": 1700.0, "amount": 100, "filled": 0, "claimed": 0})
    eng, br, _ = _paused_engine(fake, {"phase": "SELL", "buy": None, "pos_qty": 100, "pos_cost": 150_000.0,
                                       "sells": _offers((1700.0, 100, 0))})
    t0 = eng._pause_chat[2]
    br.say("[Bazaar] Claimed 840.6 coins from selling 1x Enchanted Mithril at 1,700.0 each!", at=t0 + 0.2)
    assert eng._hand_claims() == {"sold": [], "bought": []}          # the bot's own last claim, not the player's
    eng._on_bridge_event({"event": "connection", "data": {"joined": True}})
    assert eng._hand_claims() is None                                  # a rejoin drops chat lines: not trusted


def test_offer_gone_with_its_items_is_assumed_sold():
    """Restarted after the player claimed a filled offer by hand: no chat to tell, but the offer and its items
    are gone. Booked as sold (and said so) rather than lost."""
    fake = FakeBazaar(purse=0)
    fake.orders.append({"side": "SELL", "price": 1698.9, "amount": 2240, "filled": 0, "claimed": 0})
    eng = make_engine(fake, {"phase": "SELL", "buy": None, "pos_qty": 2435, "pos_cost": 2435 * 1544.4,
                             "cycle_stats": None, "sells": _offers((1698.9, 2240, 0), (1698.8, 195, 0))})
    notes: list[str] = []
    eng.note = lambda msg, *a, **k: notes.append(msg)   # type: ignore[assignment]
    eng._reconcile()
    assert eng.pos_qty == 2240 and eng.cycle_stats["sold"] == 195
    assert abs(eng.realized - 195 * (1698.8 * (1 - TAX) - 1544.4)) < 1
    assert any("assumed sold" in n for n in notes) and not any("fewer than expected" in n for n in notes)


def test_buy_order_claimed_by_hand_is_priced_at_its_price():
    """Our buy order filled and was claimed by hand (tile gone, items held): cost = the order's price."""
    for with_chat in (False, True):
        fake = FakeBazaar(held=0, bid=1650.0)
        fake.orders.append({"side": "BUY", "price": 1500.1, "amount": 100, "filled": 0, "claimed": 0})
        saved = {"phase": "BUY", "pos_qty": 0, "pos_cost": 0.0, "sells": [], "run_bought": 0, "cycle_stats": None,
                 "buy": {"price": 1500.1, "qty": 100, "target": 100, "first_price": 1500.1, "placed_at": 1.0,
                         "claimed": 0}}
        if with_chat:
            eng, br, notes = _paused_engine(fake, saved)
            br.say("[Bazaar] Claimed 100x Enchanted Mithril worth 150,010 coins bought for 1,500.1 each!")
        else:
            eng = make_engine(fake, saved)
            notes = []
            eng.note = lambda msg, *a, **k: notes.append(msg)   # type: ignore[assignment]
        fake.orders.clear()
        fake.held = 100
        eng._reconcile()
        assert eng.pos_qty == 100 and abs(eng.pos_cost - 150_010) < 1 and not eng.cost_estimated, with_chat
        assert eng.cycle_stats["bought"] == 100 and eng.phase == "SELL", with_chat
        assert not any("unknown cost" in n for n in notes), (with_chat, notes)


def test_failed_resume_reconcile_is_retried_before_trading():
    """Resume while the player is away from the NPC: the reconcile fails, and must be retried (not skipped) once
    the bazaar can be opened, so what the player did while paused is booked and reported."""
    net = 1700.0 * (1 - TAX)
    fake = FakeBazaar(purse=0)
    fake.orders.append({"side": "SELL", "price": 1700.0, "amount": 100, "filled": 0, "claimed": 0})
    eng = make_engine(fake, {"phase": "SELL", "buy": None, "pos_qty": 100, "pos_cost": 150_000.0, "cycle_stats": None,
                             "sells": [{"price": 1700.0, "qty": 100, "placed_at": 1.0, "amount": 100, "sold": 0,
                                        "net_each": net}]})
    notes: list[str] = []
    eng.note = lambda msg, *a, **k: notes.append(msg)   # type: ignore[assignment]
    eng.br = StubBridge()                                 # type: ignore[assignment]
    eng._reconcile()
    real_open, opened = fake.open_orders, []

    def open_orders():
        opened.append(1)
        if len(opened) == 1:
            raise NotNearNpcError("Bazaar NPC not in reach: no matching entity")
        return real_open()
    eng._sleep = lambda s: time.sleep(0.005)              # type: ignore[assignment]
    eng._pause.set()
    th = threading.Thread(target=eng._loop, daemon=True)
    th.start()
    time.sleep(0.3)
    # while paused: 40 sell, the player claims their coins by hand, then presses Resume away from the NPC
    fake.fill("SELL", 40)
    fake.orders[0]["claimed"] = 40
    fake.purse_v += 40 * net
    fake.open_orders = open_orders                        # type: ignore[method-assign]
    eng._pause.clear()
    deadline = time.time() + 5
    while time.time() < deadline and (len(opened) < 2 or getattr(eng, "_resync", False)):
        time.sleep(0.02)
    eng._stop.set()
    th.join(5)
    assert len(opened) >= 2, "the failed reconcile was never retried"
    assert eng.cycle_stats["sold"] == 40 and abs(eng.realized - 40 * (net - 1500)) < 1
    assert eng.pos_qty == 60
    assert any(n.startswith("while paused:") and "purse" in n for n in notes), notes


def test_cancelled_offer_is_relisted_before_the_next_cancel():
    """Seen live: with the inventory full of items from one cancelled offer, the server refuses the next cancel.
    The items taken back must be listed again before another offer is cancelled."""
    fake = FakeBazaar(purse=0, ask=1650.0)             # both offers are undercut
    cap, real_cancel = 2240, fake.cancel_tile

    def cancel(v, tile):
        o = fake._order(tile)
        if fake.held + (o["amount"] - o["filled"]) > cap:
            fake.actions.append("cancel refused")
            raise CannotCancelError("no inventory space")
        return real_cancel(v, tile)
    fake.cancel_tile = cancel                            # type: ignore[method-assign]
    fake.orders += [{"side": "SELL", "price": 1700.0, "amount": 2240, "filled": 0, "claimed": 0},
                    {"side": "SELL", "price": 1700.1, "amount": 195, "filled": 0, "claimed": 0}]
    sells = [{"price": p, "qty": n, "placed_at": 1.0, "amount": n, "sold": 0, "net_each": p * (1 - TAX)}
             for p, n in ((1700.0, 2240), (1700.1, 195))]
    eng = make_engine(fake, {"phase": "SELL", "buy": None, "pos_qty": 2435, "pos_cost": 2435 * 1500.0,
                             "sells": sells, "cycle_stats": None})
    eng._reconcile()
    run_ticks(eng, fake, n=6)
    assert "cancel refused" not in fake.actions, fake.actions
    assert fake.actions[:4] == ["cancel SELL 2240", "sell 2240@1649.9", "cancel SELL 195", "sell 195@1649.9"], \
        fake.actions
    assert fake.held == 0 and eng.pos_qty == 2435


def test_report_changes_lists_what_moved():
    eng = make_engine(FakeBazaar())
    notes = []
    eng.note = lambda msg, *a, **k: notes.append(msg)  # type: ignore[assignment]
    a = {"purse": 1000.0, "held": 0, "buy": (100, 0, 1500.0), "sells": [], "escrow": 150_000.0}
    b = {"purse": 900.0, "held": 64, "buy": None, "sells": [], "escrow": 0.0}
    eng._report_changes(a, b)
    assert "purse 1,000 -> 900" in notes[0] and "buy order" in notes[0] and "inventory 0 -> 64" in notes[0]
    eng._report_changes(a, a)
    assert notes[1].endswith("nothing changed")


# --------------------------------------------------------------------------- pause points

class _Bridge:
    def chat_after(self, since):
        return []

    def chat_seq(self):
        return 0


def test_pause_points_and_critical_sections():
    c = BazaarClient(_Bridge())
    c.checkpoint()                                       # no pause requested: nothing happens
    c.interrupt = lambda: True
    try:
        c.checkpoint()
        raise AssertionError("checkpoint should raise when a pause is requested")
    except Interrupted:
        pass
    with c.critical():
        c.checkpoint()                                   # never between an action and its result
        with c.critical():
            c.checkpoint()
        c.checkpoint()
    try:
        c.checkpoint()
        raise AssertionError("critical section must end")
    except Interrupted:
        pass
    assert not issubclass(Interrupted, Exception)        # no `except Exception` can swallow it


def test_claim_without_a_refreshed_screen_is_booked_only_on_evidence():
    c = BazaarClient(_Bridge())
    sell = OrderTile(10, "SELL", ITEM, 100, 1700.0, 100.0, 0, 168_087.5, False, [])
    c.purse_or_none = lambda: 1000.0                     # type: ignore[method-assign]
    assert c._claim_without_screen(sell, 0, 1000.0, 0, []) is None        # nothing moved: not booked
    c.purse_or_none = lambda: 1000.0 + 168_087.5         # type: ignore[method-assign]
    r = c._claim_without_screen(sell, 0, 1000.0, 0, [])
    assert r is not None and abs(r.coins - 168_087.5) < 0.01 and r.sold is None
    buy = OrderTile(11, "BUY", ITEM, 100, 1500.0, 100.0, 100, 0.0, False, [])
    c.view = lambda lore=True: FakeView()                # type: ignore[method-assign]
    c.inventory_count = lambda v=None: 0                 # type: ignore[method-assign]
    assert c._claim_without_screen(buy, 0, None, 0, []) is None
    c.inventory_count = lambda v=None: 64                # type: ignore[method-assign]
    r = c._claim_without_screen(buy, 0, None, 0, [])
    assert r is not None and r.items == 64 and r.no_space


def test_cancel_confirmed_but_orders_screen_unreachable():
    """A cancel the server confirmed is returned even if the orders screen can't be re-opened; an unconfirmed
    one becomes an unknown outcome (the engine then reconciles) instead of a lost cancel."""
    import bazaarbot.bazaar.client as client_mod
    from bazaarbot.bazaar.client import UnknownOutcomeError
    from bazaarbot.bazaar.parse import OptionsInfo

    class Hit:
        def __init__(self, key):
            self.key, self.text = key, "[Bazaar] Cancelled! Refunded 6 items from cancelling Sell Offer!"

    class NoScreen:
        screen = Screen.NONE
    c = BazaarClient(_Bridge())
    tile = OrderTile(10, "SELL", ITEM, 100, 1700.0, 94.0, 0, 0.0, False, [])
    c.open_order_options = lambda v, t: NoScreen()       # type: ignore[method-assign]
    c.press = lambda v, b: None                          # type: ignore[method-assign]
    c.wait_view = lambda *a, **k: NoScreen()             # type: ignore[method-assign]

    def unreachable():
        raise NotNearNpcError("Bazaar NPC not in reach")
    c.open_orders = unreachable                          # type: ignore[method-assign]
    real = client_mod.parse.parse_options
    client_mod.parse.parse_options = lambda v, s: OptionsInfo(None, None, 6)
    try:
        c.scan_chat = lambda mark, keys: [Hit("cancel_sell")]   # type: ignore[method-assign]
        r = c.cancel_tile(FakeView(), tile)
        assert r.side == "SELL" and r.qty == 6
        c.scan_chat = lambda mark, keys: []              # type: ignore[method-assign]
        try:
            c.cancel_tile(FakeView(), tile)
            raise AssertionError("an unconfirmed cancel must not pass silently")
        except UnknownOutcomeError:
            pass
    finally:
        client_mod.parse.parse_options = real


def test_pause_interrupts_a_tick_and_keeps_state():
    fake = FakeBazaar()
    eng = make_engine(fake)
    eng._reconcile()
    fake.interrupt = lambda: True                         # pause pressed right before the buy
    try:
        eng._tick()
        raise AssertionError("tick should be interrupted")
    except Interrupted:
        pass
    assert eng.buy is None and not fake.orders            # nothing half-done


# --------------------------------------------------------------------------- preset

def test_buy_reprice_survives_an_unread_refund():
    # live, 33M purse: the cancel's refund wasn't read and the purse sidebar lagged, so the re-post was sized from
    # an empty purse and the whole run ended. The refund is the unfilled part x its price: re-post all of it.
    fake = FakeBazaar(purse=1_000_000.0)
    eng = make_engine(fake)
    eng._reconcile()
    eng._tick()
    qty = eng.buy.qty
    assert qty == 666
    fake.fill("BUY", 100)
    fake.bid = 1500.5                                       # a competitor outbids us
    fake.refund_known, fake.stale_purse = False, fake.purse_v
    eng.buy.placed_at = time.time() - 20
    eng._tick()
    assert f"cancel BUY {qty - 100}" in fake.actions
    assert eng.buy is not None and eng.buy.qty == qty - 100 and abs(eng.buy.price - 1500.6) < 1e-9
    assert eng.phase == "BUY" and eng.run_bought == 100     # the same run carries on


# --------------------------------------------------------------------------- big purse, cheap item

def _until_idle(eng: Engine, n: int = 8) -> int:
    """Tick until there is nothing to do; returns how many ticks acted."""
    for i in range(n):
        if not eng._tick():
            return i
    raise AssertionError("never went idle")


def _force_check(eng: Engine) -> None:
    """The next tick checks the buy order with a fresh read and claims (as if buy_claim_s had passed)."""
    eng.buy.checked_at = eng.buy.placed_at = 0.0
    eng._swept_at = 0.0
    eng._mcache = None


def test_big_buy_run_is_capped_and_sold_while_it_fills():
    fake = FakeBazaar(purse=30_000_000.0)                   # could pay for ~20,000 at 1,500.1
    eng = make_engine(fake)
    eng._reconcile()
    eng._tick()
    holdable = 2304
    assert eng.buy.qty == 2 * holdable and eng.buy.holdable == holdable     # capped at 2 inventories
    fake.fill("BUY", 300)
    _force_check(eng)
    eng._tick()                                             # the check claims the 300
    assert fake.held == 300 and eng.phase == "BUY"
    assert eng._tick() and "sell 300@1699.9" in fake.actions   # no offer of ours yet: listed at once
    fake.fill("BUY", 200)
    _force_check(eng)
    eng._tick()
    assert fake.held == 200
    _until_idle(eng)                                        # (the offer is judged on the same read, for free)
    assert len(eng.sells) == 1 and fake.held == 200         # the 300 on offer outnumber them: they wait
    fake.fill("SELL", 250)                                  # the offer runs low (partial: no chat line)
    eng.sells[0].checked_at = eng.sells[0].placed_at = 0.0
    eng._swept_at = 0.0
    eng._mcache = None
    _until_idle(eng)                                        # its coins are claimed, then the 200 are listed
    assert len(eng.sells) == 2 and fake.held == 0 and eng.sells[0].qty == 50
    assert eng.buy is not None and eng.phase == "BUY"       # the buy order kept filling all along
    fake.fill("BUY", eng.buy.qty - 500)                     # complete: "was filled!" wakes the engine
    assert eng._fill_buy
    _until_idle(eng)
    assert eng.buy is None and eng.phase == "SELL" and sum(s.amount for s in eng.sells) == 2 * holdable
    for o in fake.orders:
        if o["side"] == "SELL":
            o["filled"] = o["amount"]                       # every offer sells out
    eng._fill_sell = True                                   # ("was filled!")
    _until_idle(eng)
    assert eng.cycles == 1 and eng.pos_qty == 0 and not eng.sells
    assert eng.ledger.recent_cycles(1)[0][4] == 2 * holdable           # one cycle: the whole run, bought and sold


def test_an_order_that_fits_the_inventory_is_sold_after_the_run_as_before():
    fake = FakeBazaar(purse=1_000_000.0)                    # 666 items: fits in the inventory
    eng = make_engine(fake)
    eng._reconcile()
    eng._tick()
    assert eng.buy.qty == 666 and not eng._sell_while_buying()
    fake.fill("BUY", 300)
    _force_check(eng)
    eng._tick()
    assert fake.held == 300
    eng._held_since = time.time() - 600
    assert not eng._tick() and not eng.sells                # held until the run is over, as before


def test_overtaken_offers_are_relisted_as_one():
    eng, fake = _live_pair(buy_age=0.0, sell_age=16.0)
    fake.orders.append({"side": "SELL", "price": 1699.9, "amount": 200, "filled": 0, "claimed": 0})
    eng.sells.append(ActiveSell(price=1699.9, qty=200, placed_at=time.time() - 16, amount=200, sold=0,
                                net_each=1699.9 * (1 - TAX)))
    eng.pos_qty, eng.pos_cost = 500, 500 * 1500.0
    fake.ask = 1699.5                                       # both undercut
    _until_idle(eng)
    cancels = [a for a in fake.actions if a.startswith("cancel SELL")]
    lists = [a for a in fake.actions if a.startswith("sell ")]
    assert cancels == ["cancel SELL 300", "cancel SELL 200"] and lists == ["sell 500@1699.4"]
    assert len(eng.sells) == 1 and eng.sells[0].amount == 500


def test_stock_cap_counts_what_is_held_and_listed():
    fake = FakeBazaar(purse=30_000_000.0)
    eng = make_engine(fake)
    eng._reconcile()
    eng.pos_qty, eng.pos_cost = 4000, 4000 * 1500.0
    assert eng._stock_room(2304) == 608
    eng.pos_qty = 5000
    assert eng._stock_room(2304) == 0
    eng.strategy.p["max_stock_inv"] = 0
    assert eng._stock_room(2304) is None                    # 0 = no cap: the full purse, as before


def test_an_offer_is_not_cancelled_before_held_items_make_room():
    eng, fake = _live_pair(buy_age=0.0, sell_age=16.0)
    fake.held = 2100                                        # claimed items fill the inventory: 204 left
    fake.ask = 1699.5                                       # undercut: the 300 would come back
    eng._tick()
    assert not any(a.startswith("cancel SELL") for a in fake.actions) and eng._relist
    eng._tick()                                             # lists the held items first...
    assert fake.held == 0
    eng.sells[0].checked_at = 0.0
    eng._mcache = None
    eng._tick()                                             # ...then the cancel has room
    assert any(a.startswith("cancel SELL") for a in fake.actions)


def test_every_item_is_traded_with_the_same_settings():
    cfg = BotConfig(items=[ITEM, "Booster Cookie"], check_interval_s=20,
                    strategy_params_by_key={"top_order_flip": {"reprice_after_s": 90}})     # (saved by an old version)
    lanes = Engine(cfg, ledger=Ledger(Path(tempfile.mkdtemp()) / "t.db"), items=LIST).lanes
    assert [ln.item for ln in lanes] == [ITEM, "Booster Cookie"] and all(ln.share == 0.5 for ln in lanes)
    want = {"budget_fraction": 1.0, "reserve_coins": 0, "max_budget": 0, "max_qty": 71680, "reprice_after_s": 20,
            "slow_check_s": 60, "sell_claim_s": 60, "buy_claim_s": 15, "sell_while_buying": "big orders",
            "max_stock_inv": 2.0}
    for ln in lanes:
        assert ln.strategy.key == "top_order_flip" and {k: ln.strategy.p[k] for k in want} == want
    assert [(ln.item_sbid, ln.stack) for ln in lanes] == [("ENCHANTED_MITHRIL", 64), ("BOOSTER_COOKIE", 1)]
    # one item on its own with another strategy (the command line's --item), known to the list or not
    cfg = BotConfig(item="Some New Thing", strategy="patient_spread", strategy_params={"max_qty": 9})
    ln, = Engine(cfg, ledger=Ledger(Path(tempfile.mkdtemp()) / "t.db"), items=LIST).lanes
    assert ln.strategy.key == "patient_spread" and ln.strategy.p["max_qty"] == 9
    assert (ln.item, ln.item_sbid, ln.stack) == ("Some New Thing", None, 64)


def test_sell_from_tile_ignores_rounded_filled():
    eng = make_engine(FakeBazaar())
    t = OrderTile(1, "SELL", ITEM, 1256, 1699.9, 1100.0, 0, 0.0, False, [], filled_exact=False)
    known = [ActiveSell(1699.9, 1256, 0.0, amount=1256, sold=1120, net_each=1680.78)]
    out: list = []
    s = eng._sell_from_tile(t, known, TAX, out)
    assert s.sold == 1120 and s.qty == 136 and not out


# --------------------------------------------------------------------------- several items (auto mode's base)

SLUDGE = "Sludge Juice"


def _sync(eng: Engine) -> None:
    """What the engine loop does before a tick: reconcile when the state may be stale, or items just added."""
    if eng._resync:
        eng._reconcile()
    pending = [ln for ln in eng.lanes if not ln.reconciled]
    if pending:
        eng._reconcile(pending)


def _with_offer(item=ITEM, qty=100, price=1700.0, cost_each=1400.0) -> tuple[FakeBazaar, Engine]:
    """An engine on ``item`` with one of our offers listed (the saved state knows it and its cost)."""
    fake = FakeBazaar()
    fake.orders.append({"side": "SELL", "price": price, "amount": qty, "filled": 0, "claimed": 0, "item": item})
    eng = make_engine(fake)
    eng.ledger.put(state_key(item), {
        "item": item, "phase": "SELL", "buy": None, "pos_qty": qty, "pos_cost": qty * cost_each,
        "sells": [{"price": price, "qty": qty, "placed_at": 1.0, "amount": qty, "sold": 0,
                   "net_each": price * (1 - TAX)}],
        "cycle_stats": {"bought": qty, "cost": qty * cost_each, "sold": 0, "proceeds": 0.0, "profit": 0.0}})
    return fake, eng


def test_legacy_saved_state_is_read_and_moved_to_the_items_own_key():
    fake = FakeBazaar()
    fake.orders.append({"side": "SELL", "price": 1700.0, "amount": 100, "filled": 0, "claimed": 0})
    eng = make_engine(fake, {"phase": "SELL", "buy": None, "pos_qty": 100, "pos_cost": 140_000.0,
                             "sells": [{"price": 1700.0, "qty": 100, "placed_at": 1.0, "amount": 100, "sold": 0,
                                        "net_each": 1700.0 * (1 - TAX)}]})
    eng._reconcile()
    assert eng.pos_qty == 100 and eng.avg_cost == 1400.0 and len(eng.sells) == 1
    assert eng.ledger.get("engine") is None and eng.ledger.get(state_key(ITEM))["pos_qty"] == 100


def make_multi(fake: FakeBazaar, items=(ITEM, SLUDGE)) -> Engine:
    """An engine trading several items at once, each with an equal share."""
    eng = Engine(BotConfig(items=list(items)), ledger=Ledger(Path(tempfile.mkdtemp()) / "t.db"), items=LIST)
    eng.client = fake                   # type: ignore[assignment]

    fake.on_filled = lambda side, item=ITEM: _filled(eng, side, item)
    return eng


def _sludge_book(fake: FakeBazaar) -> None:
    fake._book[SLUDGE] = (2000.0, 2440.0)


def test_two_items_trade_at_once_each_with_its_own_state():
    fake, _ = _with_offer()                                         # a Mithril offer, saved with its cost
    eng = make_multi(fake)
    eng.ledger.put(state_key(ITEM), _.ledger.get(state_key(ITEM)))
    _sludge_book(fake)
    eng._reconcile()
    mi, sl = eng.lane_of(ITEM), eng.lane_of(SLUDGE)
    assert mi.pos_qty == 100 and len(mi.sells) == 1 and sl.pos_qty == 0 and not sl.sells
    assert mi.share == sl.share == 0.5
    _until_idle(eng)
    assert sl.buy is not None and abs(sl.buy.price - 2000.1) < 1e-6   # Sludge Juice buys...
    assert mi.buy is None and mi.phase == "SELL"                    # ...while Mithril sells its stock first
    # its share of the capital: (purse 1,000,000 + Mithril's stock at cost 140,000) / 2, nothing of its own yet
    assert sl.buy.qty == int(570_000 // 2000.1), sl.buy.qty
    assert [o["item"] for o in fake.orders] == [ITEM, SLUDGE]
    # each item's state is saved under its own key
    assert eng.ledger.get(state_key(ITEM))["pos_qty"] == 100
    assert eng.ledger.get(state_key(SLUDGE))["buy"]["qty"] == sl.buy.qty
    # fill messages go to the item they are about
    eng._on_bridge_event({"event": "chat", "data": {"text": "[Bazaar] Your Buy Order for 64x Sludge Juice was filled!"}})
    assert sl.fill_buy and not mi.fill_buy
    eng._on_bridge_event({"event": "chat", "data": {"text": f"[Bazaar] Your Sell Offer for 100x {ITEM} was filled!"}})
    assert mi.fill_sell and not sl.fill_sell
    # the Mithril offer sells: its coins and profit are booked on Mithril, the session sums both
    fake.fill("SELL", 100, item=ITEM)
    _until_idle(eng)
    assert mi.realized > 0 and sl.realized == 0 and abs(eng.realized - mi.realized) < 1e-6
    assert mi.cycles == 1 and eng.cycles == 1 and mi.phase == "BUY"


def test_the_coins_are_split_between_the_items():
    fake = FakeBazaar(purse=1_000_000.0)
    _sludge_book(fake)
    eng = make_multi(fake)
    eng._reconcile()
    _until_idle(eng)
    mi, sl = eng.lane_of(ITEM), eng.lane_of(SLUDGE)
    assert mi.buy.qty == int(500_000 // 1500.1)                     # half the capital each
    assert sl.buy.qty == int(500_000 // 2000.1), (sl.buy.qty, fake.purse_v)
    # one item alone gets the whole purse, as before
    eng2 = make_engine(FakeBazaar(purse=1_000_000.0))
    eng2._reconcile()
    eng2._tick()
    assert eng2.buy.qty == 666
    # a re-post after an outbid uses the same share: the refund is back in the purse, the order is not
    fake._book[ITEM] = (1500.5, 1700.0)
    mi.buy.placed_at = mi.buy.checked_at = 0.0
    mi.mcache = None
    eng._tick()
    assert f"cancel BUY {int(500_000 // 1500.1)}" in fake.actions
    assert abs(mi.buy.price - 1500.6) < 1e-9
    capital = fake.purse_v + mi.buy.qty * 1500.6 + sl.buy.qty * 2000.1      # (nothing bought yet)
    assert mi.buy.qty == int((capital / 2 - 1e-6) // 1500.6) or mi.buy.qty == int(capital / 2 // 1500.6), mi.buy.qty


def test_a_failed_step_holds_back_only_its_item():
    from bazaarbot.bazaar.client import PriceRejectedError
    fake = FakeBazaar()
    _sludge_book(fake)
    real = fake.place_buy_order

    def place(qty, choice):
        if fake.item == SLUDGE:
            raise PriceRejectedError("price too far from the market")
        return real(qty, choice)
    fake.place_buy_order = place                        # type: ignore[method-assign]
    eng = make_multi(fake)
    slept: list[float] = []
    eng._sleep = slept.append                           # type: ignore[assignment]
    eng._reconcile()
    mi, sl = eng.lane_of(ITEM), eng.lane_of(SLUDGE)
    for _ in range(4):
        try:
            eng._tick()
        except PriceRejectedError as e:
            eng._handle_error(e)                        # (what the loop does)
    assert not slept                                     # the engine itself never waited
    assert sl.retry_at > time.time() + 10 and mi.retry_at == 0.0
    assert mi.buy is not None and sl.buy is None
    assert sl not in eng._lane_order(time.time())       # skipped until its retry time
    assert 10 <= _idle_wait(eng) <= 15.5                # and the loop sleeps until then, not in a spin
    sl.retry_at = 0.0
    fake.place_buy_order = real                          # type: ignore[method-assign]
    eng._tick()
    assert sl.buy is not None


def test_items_take_turns_by_what_is_due_first():
    fake = FakeBazaar()
    _sludge_book(fake)
    eng = make_multi(fake)
    eng._reconcile()
    _until_idle(eng)                                     # both buy orders placed
    mi, sl = eng.lane_of(ITEM), eng.lane_of(SLUDGE)
    now = time.time()
    mi.buy.placed_at, sl.buy.placed_at = now - 16, now - 25      # Sludge Juice's check is the more overdue
    mi.acted_at, sl.acted_at = now - 16, now - 25                 # (their last steps: placing the orders)
    reads = []
    real = fake.read_product
    fake.read_product = lambda v=None: (reads.append(fake.item), real(v))[1]    # type: ignore[method-assign]
    eng._tick()
    eng._tick()
    assert reads == [SLUDGE, ITEM]
    assert sl.late_n == 1 and 9 <= sl.late_max <= 11 and mi.late_n == 1 and 0.5 <= mi.late_max <= 2
    assert 13 <= _idle_wait(eng) <= 15.5                 # the next check of either, 15 s on


def test_the_real_loop_trades_every_chosen_item_from_start():
    from test_auto import run_loop
    fake = FakeBazaar()
    _sludge_book(fake)
    eng = make_multi(fake)
    took = run_loop(eng, fake, until=lambda: all(ln.buy for ln in eng.lanes))
    assert took < 4.0 and sorted(o["item"] for o in fake.orders) == [ITEM, SLUDGE]
    assert all(ln.buy.qty * ln.buy.price <= 0.5 * 1_000_000 + 1 for ln in eng.lanes)     # half the coins each


def test_an_item_with_work_every_step_doesnt_hold_the_others_up():
    fake = FakeBazaar()
    _sludge_book(fake)
    eng = make_multi(fake)
    eng._reconcile()
    _until_idle(eng)
    mi, sl = eng.lane_of(ITEM), eng.lane_of(SLUDGE)
    mi.buy.placed_at = mi.buy.checked_at = time.time() - 20         # Mithril's check is overdue
    reads = []
    real = fake.read_product
    fake.read_product = lambda v=None: (reads.append(fake.item), real(v))[1]    # type: ignore[method-assign]
    for _ in range(3):
        fake.fill("BUY", 5, item=SLUDGE)
        sl.fill_buy = True                                          # Sludge Juice fills (a chat line) every step
        eng._tick()
    assert ITEM in reads[:2]


def test_with_several_items_bought_items_are_listed_while_the_buy_fills():
    fake = FakeBazaar(purse=1_000_000.0)
    _sludge_book(fake)
    eng = make_multi(fake)
    eng._reconcile()
    _until_idle(eng)
    mi = eng.lane_of(ITEM)
    assert mi.buy.qty < mi.buy.holdable or mi.buy.holdable == 0   # a run that fits the inventory...
    fake.fill("BUY", 100, item=ITEM)
    mi.buy.checked_at = mi.buy.placed_at = 0.0
    mi.swept_at, mi.mcache = 0.0, None
    _until_idle(eng)
    assert any(a.startswith("sell 100@") for a in fake.actions), fake.actions   # ...is still listed as it fills
    assert mi.buy is not None and mi.phase == "BUY"


def test_an_offer_is_not_cancelled_while_other_items_fill_the_inventory():
    fake = FakeBazaar(purse=0)
    _sludge_book(fake)
    fake.orders.append({"side": "SELL", "price": 1700.0, "amount": 300, "filled": 0, "claimed": 0, "item": ITEM})
    eng = make_multi(fake)
    eng.ledger.put(state_key(ITEM), {"item": ITEM, "phase": "SELL", "buy": None, "pos_qty": 300,
                                     "pos_cost": 300 * 1500.0, "sells": _offers((1700.0, 300, 0))})
    fake.item = SLUDGE
    fake.held = 2200                                      # Sludge Juice bought and held: 104 slots of room left
    eng.ledger.put(state_key(SLUDGE), {"item": SLUDGE, "phase": "SELL", "buy": None, "pos_qty": 2200,
                                       "pos_cost": 2200 * 2000.0, "sells": []})
    eng._reconcile()
    mi, sl = eng.lane_of(ITEM), eng.lane_of(SLUDGE)
    fake.item = ITEM
    fake.ask = 1650.0                                     # the Mithril offer is undercut
    eng._use(mi)
    mi.sells[0].placed_at = mi.sells[0].checked_at = 0.0
    eng._tick_lane()
    assert not any(a.startswith("cancel SELL") for a in fake.actions)       # no room for its 300 yet
    eng._use(sl)
    eng._tick_lane()                                      # Sludge Juice lists what it holds...
    assert any(a.startswith("sell 2200@") for a in fake.actions)
    eng._use(mi)
    mi.sells[0].checked_at = 0.0
    mi.mcache = None
    eng._tick_lane()                                      # ...then the Mithril offer is repriced
    assert "cancel SELL 300" in fake.actions


def test_items_left_from_an_earlier_run_are_sold_out_then_dropped():
    fake, eng = _with_offer(item=SLUDGE, price=2440.0, cost_each=2000.0)
    _sludge_book(fake)
    left = eng._adopt_leftovers()                        # (at Start)
    assert [ln.item for ln in left] == [SLUDGE] and left[0].winding and left[0].remove_when_flat
    assert [ln.item for ln in eng.lanes] == [ITEM, SLUDGE] and eng.leftover_items() == []
    _sync(eng)
    for _ in range(12):
        for ln in eng.lanes:
            for s in ln.sells:
                s.checked_at = s.placed_at = 0.0
        if any(o["item"] == SLUDGE and o["side"] == "SELL" and o["filled"] < o["amount"] for o in fake.orders):
            fake.fill("SELL", 100, item=SLUDGE)
        eng._tick()
    assert [ln.item for ln in eng.lanes] == [ITEM]       # sold out, then dropped
    assert state_flat(eng.ledger.get(state_key(SLUDGE)))
    assert eng.lane_of(ITEM).buy is not None              # Mithril traded meanwhile
    assert not any(o["item"] == SLUDGE and o["side"] == "BUY" for o in fake.orders)   # Sludge never bought again
    assert abs(eng.realized - 100 * (2440.0 * (1 - TAX) - 2000.0)) < 1.0


def test_an_item_added_mid_session_trades_only_after_its_reconcile():
    fake, eng = _with_offer(item=SLUDGE, price=2440.0, cost_each=2000.0)
    _sludge_book(fake)
    eng._reconcile()
    eng._session_live = True
    sl = eng.add_lane(SLUDGE, share=0.5)
    assert not sl.reconciled and sl.switched
    for _ in range(3):
        eng._tick()
    assert not any(o["item"] == SLUDGE and o["side"] == "BUY" for o in fake.orders)   # not traded yet
    eng._shutdown()                                       # a stop before its reconcile...
    st = eng.ledger.get(state_key(SLUDGE))
    assert st["pos_qty"] == 100 and len(st["sells"]) == 1  # ...keeps its saved state
    _sync(eng)
    assert sl.reconciled and sl.pos_qty == 100 and not sl.cycle_sampled   # its cycle went on unwatched


def test_reconnect_uses_the_active_items_page():
    class StubBridge:
        connected = True
        hello = {"version": "0.3.0"}
        features = ["lock"]

        def connect(self):
            return self

        def ping(self):
            return {"inGame": True}

        def add_listener(self, fn):
            pass

        def close(self):
            self.connected = False

    stub = StubBridge()
    eng = Engine(BotConfig(items=[ITEM, SLUDGE]),
                 ledger=Ledger(Path(tempfile.mkdtemp()) / "t.db"), bridge_factory=lambda: stub, items=LIST)
    eng._use(eng.lane_of(SLUDGE))
    try:
        eng._ensure_connected()
        assert eng.client.cfg.item == SLUDGE and eng.cfg.item == ITEM     # the settings are not touched
        eng._use(eng.lane_of(ITEM))
        assert eng.client.cfg.item == ITEM
    finally:
        eng._stop.set()
        stub.close()


def test_finish_up_stops_when_every_item_is_done():
    fake = FakeBazaar()
    _sludge_book(fake)
    eng = make_multi(fake)
    eng._reconcile()
    _until_idle(eng)
    fake.fill("BUY", 50, item=ITEM)
    fake.fill("BUY", 30, item=SLUDGE)
    eng.finish()
    for _ in range(40):
        if eng.stopping:
            break
        for ln in eng.lanes:
            for s in ln.sells:
                s.checked_at = s.placed_at = 0.0
        for o in fake.orders:
            if o["side"] == "SELL" and o["filled"] < o["amount"]:
                fake.fill("SELL", o["amount"], item=o["item"])
        eng._tick()
    assert eng.stopping and not fake.orders, fake.orders
    assert eng.cycles == 2 and all(state_flat(eng.ledger.get(state_key(i))) for i in (ITEM, SLUDGE))


def test_a_pause_is_left_out_of_every_items_cycle_time():
    fake = FakeBazaar()
    _sludge_book(fake)
    eng = make_multi(fake)
    eng._reconcile()
    eng._pause.set()
    threading.Timer(0.2, eng._pause.clear).start()
    eng._pause_and_resume()
    assert all(ln.cycle_paused >= 0.15 for ln in eng.lanes)


def test_finish_up_also_sells_out_items_left_from_earlier():
    fake, eng = _with_offer(item=SLUDGE, price=2440.0, cost_each=2000.0)
    eng._reconcile()                                                # Mithril: nothing to do
    eng.finish()
    for _ in range(20):
        if eng.stopping:
            break
        _sync(eng)
        for s in eng.sells:
            s.checked_at = s.placed_at = 0.0
        if eng.item == SLUDGE and any(o["side"] == "SELL" and o["filled"] < o["amount"] for o in fake.orders):
            fake.fill("SELL", 100)
        eng._tick()
    assert eng.stopping and eng.item == SLUDGE
    assert not fake.orders and eng.leftover_items() == []
    assert state_flat(eng.ledger.get(state_key(SLUDGE)))
    assert abs(eng.realized - 100 * (2440.0 * (1 - TAX) - 2000.0)) < 1.0


if __name__ == "__main__":
    n = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            n += 1
    print(f"{n} tests passed")
