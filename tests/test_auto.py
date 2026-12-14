"""Auto mode tests: the controller driven by the engine's ticks against the simulated bazaar (no Minecraft).

Run: python tests/test_auto.py   (or python -m pytest tests)
"""

from __future__ import annotations

import sys
import tempfile
import time
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bazaarbot.bazaar.parse import BookLevel, Product  # noqa: E402
from bazaarbot.engine.auto import HOLD_S, AutoController, BenchResult, Theory, book_activity  # noqa: E402
from bazaarbot.engine.config import AutoConfig, BotConfig  # noqa: E402
from bazaarbot.engine.core import Engine, state_flat, state_key  # noqa: E402
from bazaarbot.engine.ledger import Ledger  # noqa: E402
from test_engine import ITEM, SLUDGE, TAX, FakeBazaar, _filled, _sync  # noqa: E402

ONYX = "Flawless Onyx Gemstone"
INK = "Enchanted Ink Sac"
COPPER = "Enchanted Copper Block"
MI, SL, ON, IN, CO = "mithril_flip", "sludge_juice_flip", "onyx_flip", "ink_sac_flip", "copper_block_flip"


class Clock:
    """The controller's clock, moved by the tests (the engine's own check timers use real time)."""

    def __init__(self):
        self.t = time.time()

    def __call__(self) -> float:
        return self.t


def market(fake: FakeBazaar) -> None:
    """Mithril and Sludge Juice can be flipped (Sludge Juice at the bigger margin), Onyx has no margin after tax,
    Ink Sac has no sell offers."""
    fake.purse_v = 300_000.0
    fake._book[ITEM] = (1500.0, 1700.0)
    fake._book[SLUDGE] = (2000.0, 2440.0)
    fake._book[ONYX] = (3_130_000.0, 3_150_000.0)
    fake.scans[INK] = [Product(name=INK, tax=TAX, bids=[BookLevel(80_000.0, 5, 1)], asks=[])]


def make_auto(fake: FakeBazaar, candidates=(MI, SL), saved: dict | None = None, **acfg):
    cfg = BotConfig(items=list(candidates))
    cfg.auto = AutoConfig(enabled=True, **acfg)
    eng = Engine(cfg, ledger=Ledger(Path(tempfile.mkdtemp()) / "t.db"))
    eng.client = fake                   # type: ignore[assignment]
    fake.on_filled = lambda side, item=ITEM: _filled(eng, side, item)
    for item, st in (saved or {}).items():
        eng.ledger.put(state_key(item), {"item": item, **st})
    clock = Clock()
    ctl = AutoController(eng, cfg.auto, list(candidates), now=clock)
    eng.auto = ctl
    eng._adopt_leftovers()              # (what Start does)
    eng._reconcile()
    eng._session_live = True
    return eng, ctl, clock


def fill_all(fake: FakeBazaar, side: str | None = None, items=None) -> None:
    for o in list(fake.orders):
        if (items is None or o["item"] in items) and (side is None or o["side"] == side) and o["filled"] < o["amount"]:
            fake.fill(o["side"], o["amount"] - o["filled"], item=o["item"])


def drive(eng, fake, ctl, clock, until, n=600, step=30.0, fill=lambda: True, each=None) -> int:
    """The engine loop, compressed: reconcile when needed, let the market fill our orders, tick, move the clock
    (to the controller's next deadline when the engine would idle)."""
    for i in range(n):
        if until():
            return i
        if eng.stopping:
            raise AssertionError("the engine stopped")
        _sync(eng)
        for ln in eng.lanes:                # every check due at once, no backoff (no waiting in tests)
            for s in ln.sells:
                s.checked_at = s.placed_at = 0.0
            ln.retry_at = 0.0
            if not ln.buy:
                ln.next_entry_check = 0.0
        if fill():
            fill_all(fake)
        if each:
            each(i)
        acted = eng._tick()
        if not acted and ctl.due is not None and ctl.due > time.time():
            clock.t += max(step, ctl.due - time.time() + 0.01)
        else:
            clock.t += step
    raise AssertionError(f"never reached the condition (state {ctl.state}, lanes {[ln.item for ln in eng.lanes]})")


def items(eng) -> list[str]:
    return [ln.item for ln in eng.lanes]


# --------------------------------------------------------------------------- the scan

def test_book_activity_counts_orders_near_the_top_of_the_quieter_side():
    p = Product(name="x", bids=[BookLevel(100.0, 50, 4), BookLevel(99.0, 30, 3)],
                asks=[BookLevel(110.0, 40, 2), BookLevel(111.0, 20, 1)])
    assert book_activity(p) == 3
    assert book_activity(Product(name="x", bids=[BookLevel(1.0, 1, 9)], asks=[])) == 0


def test_the_scan_reads_each_item_once_and_benchmarks_the_viable_ones_at_once():
    fake = FakeBazaar()
    market(fake)
    eng, ctl, clock = make_auto(fake, candidates=(MI, SL, ON, IN), bench_minutes=15)
    t0 = clock.t
    drive(eng, fake, ctl, clock, until=lambda: ctl.state == "bench", fill=lambda: False)
    assert sorted(fake.reads_of) == sorted([ITEM, SLUDGE, ONYX, INK])          # one read each, no gaps
    assert clock.t - t0 <= 5 * 30.0
    why = {t.item: t.why for t in ctl.theory if not t.viable}
    assert set(why) == {ONYX, INK} and "no profit" in why[ONYX] and why[INK] == "no sell offers"
    assert sorted(items(eng)) == [ITEM, SLUDGE] and all(ln.share == 0.5 for ln in eng.lanes)
    # both trade at once, each with half the coins
    drive(eng, fake, ctl, clock, until=lambda: all(ln.buy is not None for ln in eng.lanes), fill=lambda: False)
    assert eng.lane_of(ITEM).buy.qty == int(150_000 // 1500.1)
    assert eng.lane_of(SLUDGE).buy.qty == int(150_000 // 2000.1)


def test_the_best_is_kept_and_the_others_are_sold_out_and_dropped():
    fake = FakeBazaar()
    market(fake)
    eng, ctl, clock = make_auto(fake, bench_minutes=15)
    drive(eng, fake, ctl, clock, until=lambda: ctl.state == "run")
    by = {r.item: r for r in ctl.results}
    assert set(by) == {ITEM, SLUDGE} and by[SLUDGE].rate > by[ITEM].rate > 0
    assert all(14.5 <= r.minutes <= 16.5 for r in ctl.results)
    assert by[SLUDGE].kept and not by[ITEM].kept and ctl.kept == [SL]
    rows = eng.ledger.recent_bench()                                        # every result recorded
    assert sorted(r[1] for r in rows) == [MI, SL]
    assert eng.ledger.get("auto_pick")["results"][0]["key"] == SL
    # Sludge Juice trades on with all the coins; Mithril sells out, then leaves
    assert eng.lane_of(SLUDGE).share == 1.0 and eng.lane_of(ITEM).remove_when_flat
    drive(eng, fake, ctl, clock, until=lambda: items(eng) == [SLUDGE], fill=lambda: True)
    assert not any(o["item"] == ITEM for o in fake.orders) and state_flat(eng.ledger.get(state_key(ITEM)))
    drive(eng, fake, ctl, clock, until=lambda: eng.lane_of(SLUDGE).buy is not None, fill=lambda: False)
    assert eng.lane_of(SLUDGE).buy.qty > int(150_000 // 2000.1)             # the whole share now


def test_keep_two_trades_both_on():
    fake = FakeBazaar()
    market(fake)
    eng, ctl, clock = make_auto(fake, bench_minutes=10, keep=2)
    drive(eng, fake, ctl, clock, until=lambda: ctl.state == "run")
    assert sorted(ctl.kept) == [MI, SL] and all(r.kept for r in ctl.results)
    assert sorted(items(eng)) == [ITEM, SLUDGE] and all(ln.share == 0.5 and not ln.winding for ln in eng.lanes)


def test_ranking_and_the_cap_take_proven_items_then_untried_ones_then_losers():
    fake = FakeBazaar()
    market(fake)
    eng, ctl, clock = make_auto(fake, candidates=(MI, SL, CO), max_items=2, bench_minutes=10)
    eng.ledger.bench(SL, 12.0, -5_000.0, item=SLUDGE, profit=-1_000.0)      # Sludge Juice lost recently
    eng.ledger.bench(CO, 12.0, 9_000.0, item=COPPER, profit=1_800.0)        # Copper Block made money
    drive(eng, fake, ctl, clock, until=lambda: ctl.state == "bench", fill=lambda: False)
    assert items(eng) == [COPPER, ITEM]                                     # proven, then untried; the loser waits
    tiers = {t.item: t.tier for t in ctl.theory}
    assert tiers == {COPPER: 2, ITEM: 1, SLUDGE: 0}


def test_the_scan_takes_turns_with_an_item_that_is_busy_every_step():
    fake = FakeBazaar()
    market(fake)
    fake.orders.append({"side": "SELL", "price": 2440.0, "amount": 50, "filled": 0, "claimed": 0, "item": SLUDGE})
    old = {SLUDGE: {"phase": "SELL", "buy": None, "pos_qty": 50, "pos_cost": 100_000.0,
                    "sells": [{"price": 2440.0, "qty": 50, "placed_at": 1.0, "amount": 50, "sold": 0,
                               "net_each": 2440.0 * (1 - TAX)}]}}
    eng, ctl, clock = make_auto(fake, candidates=(MI, ON, IN), saved=old)
    n = drive(eng, fake, ctl, clock, until=lambda: ctl.state not in ("start", "scan"), fill=lambda: False)  # (its
    assert n <= 8 and fake.reads_of == [ITEM, ONYX, INK]    # offer is repriced every step: always something to do)


def test_a_traded_items_fresh_read_serves_the_scan():
    fake = FakeBazaar()
    market(fake)
    eng, ctl, clock = make_auto(fake, keep=2, bench_minutes=10)
    drive(eng, fake, ctl, clock, until=lambda: ctl.state == "run")
    for ln in eng.lanes:
        eng._use(ln)
        eng._market()                                                       # (each item's own check just ran)
    fake.reads_of.clear()
    ctl._begin_round("test")
    drive(eng, fake, ctl, clock, until=lambda: ctl.state != "scan", fill=lambda: False, step=1.0)
    assert fake.reads_of == []


def test_an_item_holding_old_stock_sells_out_before_its_clock_starts():
    fake = FakeBazaar()
    market(fake)
    fake.orders.append({"side": "SELL", "price": 2440.0, "amount": 50, "filled": 0, "claimed": 0, "item": SLUDGE})
    old = {SLUDGE: {"phase": "SELL", "buy": None, "pos_qty": 50, "pos_cost": 100_000.0,
                    "sells": [{"price": 2440.0, "qty": 50, "placed_at": 1.0, "amount": 50, "sold": 0,
                               "net_each": 2440.0 * (1 - TAX)}]}}
    eng, ctl, clock = make_auto(fake, saved=old, bench_minutes=10)
    assert eng.lane_of(SLUDGE).winding                                      # left from an earlier run
    sold_old = []

    def each(i):                                                            # the old offer sells after a while
        if i == 12:
            fill_all(fake, "SELL", items={SLUDGE})
            sold_old.append(clock.t)
    drive(eng, fake, ctl, clock, until=lambda: ctl.state == "bench" and all(
        s["t0"] is not None for s in ctl._slots.values()), fill=lambda: False, each=each)
    sl, mi = ctl._slots[SL], ctl._slots[MI]
    assert mi["t0"] < sl["t0"] and sold_old and sl["t0"] >= sold_old[0]   # Mithril traded meanwhile
    assert not sl["late"] and sl["realized0"] == eng.lane_of(SLUDGE).realized   # the old sale isn't its score
    old_profit = 50 * (2440.0 * (1 - TAX) - 2000.0)
    assert abs(eng.lane_of(SLUDGE).realized - old_profit) < 1.0


def test_a_slow_sell_out_starts_the_clock_anyway():
    fake = FakeBazaar()
    market(fake)
    fake.orders.append({"side": "SELL", "price": 2440.0, "amount": 50, "filled": 0, "claimed": 0, "item": SLUDGE})
    old = {SLUDGE: {"phase": "SELL", "buy": None, "pos_qty": 50, "pos_cost": 100_000.0,
                    "sells": [{"price": 2440.0, "qty": 50, "placed_at": 1.0, "amount": 50, "sold": 0,
                               "net_each": 2440.0 * (1 - TAX)}]}}
    eng, ctl, clock = make_auto(fake, saved=old, bench_minutes=10, drain_minutes=20)
    drive(eng, fake, ctl, clock, until=lambda: ctl.state == "bench" and ctl._slots[SL]["t0"] is not None,
          fill=lambda: False)
    sl = ctl._slots[SL]
    assert sl["late"] and sl["t0"] - sl["since"] >= 20 * 60
    lane = eng.lane_of(SLUDGE)
    assert not lane.winding and not lane.remove_when_flat and lane.share == 0.5
    assert abs(sl["mtm0"] - (50 * 2000.0 * (1 - TAX) - 100_000.0)) < 1.0    # held stock counted from here on


def test_nothing_sold_extends_the_benchmark_once_and_still_keeps_the_best():
    fake = FakeBazaar()
    market(fake)
    eng, ctl, clock = make_auto(fake, bench_minutes=10)
    drive(eng, fake, ctl, clock, until=lambda: ctl.state == "run", fill=lambda: False)
    assert ctl.extended and all(19.5 <= r.minutes <= 21.5 for r in ctl.results)
    assert len(ctl.kept) == 1                                               # no hold: the best (least bad) trades


def test_a_pause_restarts_the_benchmark_clocks():
    fake = FakeBazaar()
    market(fake)
    eng, ctl, clock = make_auto(fake, bench_minutes=10)
    drive(eng, fake, ctl, clock, until=lambda: ctl.state == "bench" and all(
        s["t0"] is not None for s in ctl._slots.values()), fill=lambda: False)
    t0 = {k: s["t0"] for k, s in ctl._slots.items()}
    clock.t += 120
    eng.pauses += 1                                                         # the player paused (and resumed)
    eng._tick()
    assert all(ctl._slots[k]["t0"] > t0[k] for k in t0)
    drive(eng, fake, ctl, clock, until=lambda: ctl.state == "run")
    assert all(r.minutes < 12 for r in ctl.results)


def test_finish_up_during_a_benchmark_sells_everything_and_stops():
    fake = FakeBazaar()
    market(fake)
    eng, ctl, clock = make_auto(fake, bench_minutes=10)
    drive(eng, fake, ctl, clock, until=lambda: ctl.state == "bench" and all(ln.buy for ln in eng.lanes),
          fill=lambda: False)
    fake.fill("BUY", 50, item=ITEM)
    fake.fill("BUY", 20, item=SLUDGE)
    eng.finish()
    for _ in range(60):
        if eng.stopping:
            break
        _sync(eng)
        for ln in eng.lanes:
            for s in ln.sells:
                s.checked_at = s.placed_at = 0.0
        fill_all(fake, "SELL")
        eng._tick()
    assert eng.stopping and not fake.orders
    assert ctl.state == "bench" and not ctl.results                         # auto mode was not stepped again
    assert ctl.snapshot()["state"] == "finishing"


def _running(fake, rate=100_000.0, **acfg):
    eng, ctl, clock = make_auto(fake, candidates=(MI,), window_minutes=30, rebench_grace_minutes=15,
                                bench_minutes=10, **acfg)
    ctl._fresh = False
    ctl._keep([MI], [BenchResult(MI, ITEM, 10.0, rate / 6, rate, kept=True)])
    eng.add_lane(ITEM) if eng.lane_of(ITEM) is None else None
    _sync(eng)
    return eng, ctl, clock


def test_the_pick_is_kept_while_it_earns_and_benchmarked_again_when_it_slows():
    fake = FakeBazaar()
    market(fake)
    eng, ctl, clock = _running(fake)
    lane = eng.lane_of(ITEM)

    def earn(i):                         # 1,000 coins every 30 s: 120,000/h, above 0.6 x 100,000
        lane.realized += 1000.0
    drive(eng, fake, ctl, clock, until=lambda: ctl.run_rate is not None, fill=lambda: False, each=earn)
    assert abs(ctl.run_rate - 120_000) < 5_000
    t_slow = clock.t
    drive(eng, fake, ctl, clock, until=lambda: ctl.state != "run", fill=lambda: False)
    # the window has to drain below 60,000/h, then the grace of 15 min passes; a new round (its own fresh read
    # serves the scan, so it may be benchmarking already)
    assert (clock.t - t_slow) / 60 >= 15 + 14 and ctl.state in ("scan", "bench")
    assert ctl.run_rate is None and ctl.kept == []


def test_a_recent_pick_is_carried_on_after_a_restart():
    fake = FakeBazaar()
    market(fake)
    fake.orders.append({"side": "BUY", "price": 2000.1, "amount": 70, "filled": 0, "claimed": 0, "item": SLUDGE})
    old = {SLUDGE: {"phase": "BUY", "pos_qty": 0, "pos_cost": 0.0, "sells": [], "run_bought": 0,
                    "buy": {"price": 2000.1, "qty": 70, "target": 70, "first_price": 2000.1, "placed_at": 1.0,
                            "claimed": 0}}}
    eng, ctl, clock = make_auto(fake, saved=old)
    eng.ledger.put("auto_pick", _pick(SL, SLUDGE, candidates=[MI, SL], keep=1))
    drive(eng, fake, ctl, clock, until=lambda: ctl.state == "run", fill=lambda: False)
    lane = eng.lane_of(SLUDGE)
    assert ctl.kept == [SL] and not lane.winding and lane.share == 1.0
    assert lane.buy is not None and lane.buy.qty == 70                      # its order trades on, untouched
    assert fake.reads_of == [] and items(eng) == [SLUDGE]


def _pick(key, item, candidates, keep, age=600.0) -> dict:
    return {"results": [asdict(BenchResult(key, item, 15.0, 9_000.0, 36_000.0, kept=True, t=time.time() - age))],
            "candidates": sorted(candidates), "keep": keep}


def test_a_changed_choice_starts_a_new_round_instead_of_the_old_pick():
    for saved in (_pick(SL, SLUDGE, candidates=[SL], keep=1),            # fewer items were ticked then
                  _pick(SL, SLUDGE, candidates=[MI, SL], keep=2),        # another number was kept
                  {"results": _pick(SL, SLUDGE, candidates=[MI, SL], keep=1)["results"]}):   # an older version's
        fake = FakeBazaar()
        market(fake)
        eng, ctl, clock = make_auto(fake)
        eng.ledger.put("auto_pick", saved)
        drive(eng, fake, ctl, clock, until=lambda: ctl.state not in ("start", "scan"), fill=lambda: False)
        assert ctl.state == "bench" and sorted(fake.reads_of) == [ITEM, SLUDGE]


def test_with_keep_two_an_item_that_lost_is_not_kept():
    fake = FakeBazaar()
    market(fake)
    eng, ctl, clock = make_auto(fake, bench_minutes=10, keep=2)
    drive(eng, fake, ctl, clock, until=lambda: ctl.state == "bench" and all(
        s["t0"] is not None for s in ctl._slots.values()), fill=lambda: False)
    eng.lane_of(ITEM).realized -= 5_000.0                                  # Mithril lost, Sludge Juice made money
    eng.lane_of(SLUDGE).realized += 5_000.0
    clock.t += 11 * 60
    eng._tick()
    assert ctl.state == "run" and ctl.kept == [SL]
    mi = eng.lane_of(ITEM)
    assert eng.lane_of(SLUDGE).share == 1.0 and (mi is None or mi.remove_when_flat)    # dropped (or gone already)
    assert eng.ledger.get("auto_pick")["keep"] == 2 and [r["key"] for r in eng.ledger.get("auto_pick")["results"]] == [SL]


def test_a_pause_during_the_scan_doesnt_skip_the_item_being_read():
    from bazaarbot.bazaar.client import Interrupted
    fake = FakeBazaar()
    market(fake)
    eng, ctl, clock = make_auto(fake, candidates=(MI, SL, ON))
    hit = {"n": 0}

    def interrupt():                     # the player presses Pause during the second read
        hit["n"] += 1
        return hit["n"] == 2
    fake.interrupt = interrupt
    for _ in range(12):
        if ctl.state not in ("start", "scan"):
            break
        try:
            eng._tick()
        except Interrupted:
            pass
    assert ctl.state == "bench" and sorted(fake.reads_of) == sorted([ITEM, SLUDGE, ONYX])
    assert all(t.why != "its bazaar page could not be read" for t in ctl.theory)
    assert sorted(items(eng)) == [ITEM, SLUDGE]                              # (Onyx: no margin)


class FakeBridge:
    """Just enough of the bridge for the engine's own loop: connected, in game, no input lock."""
    connected = True
    features: set = set()
    hello: dict = {}

    def ping(self):
        return {"inGame": True}

    def chat_seq(self):
        return 0

    def chat_after(self, seq):
        return []

    def close(self):
        self.connected = False


def run_loop(eng, fake, until, timeout=8.0) -> float:
    """The engine's real loop (Engine._run) on a thread against the fake: the seconds until ``until()``."""
    import threading
    eng.client = fake
    eng.br = FakeBridge()
    fake.interrupt = lambda: eng.stopping or eng.paused
    t0 = time.time()
    th = threading.Thread(target=eng._run, daemon=True)
    th.start()
    try:
        while not until():
            if time.time() - t0 > timeout or not th.is_alive():
                raise AssertionError(f"not reached in {timeout:g} s (status {eng.status}: {eng.detail})")
            time.sleep(0.02)
        return time.time() - t0
    finally:
        eng.stop()
        th.join(10)
        assert not th.is_alive()


def test_the_real_loop_starts_every_benchmarked_item_at_once():
    from bazaarbot.engine.auto import AutoPilot
    fake = FakeBazaar()
    market(fake)
    cfg = BotConfig(items=[MI, SL, ON])
    cfg.auto = AutoConfig(enabled=True)
    eng = Engine(cfg, ledger=Ledger(Path(tempfile.mkdtemp()) / "t.db"))
    fake.on_filled = lambda side, item=ITEM: _filled(eng, side, item)
    AutoPilot(eng, cfg.auto, [MI, SL, ON])                                   # (what the app and the CLI start)
    took = run_loop(eng, fake, until=lambda: len(eng.lanes) == 2 and all(ln.buy for ln in eng.lanes))
    assert took < 4.0, took                                                 # no idle wait for the items just added
    assert sorted(o["item"] for o in fake.orders) == [ITEM, SLUDGE]


def test_hold_when_nothing_is_viable_then_scan_again():
    fake = FakeBazaar()
    market(fake)
    fake._book[ITEM] = (1690.0, 1700.0)                                     # no margin after tax
    fake._book[SLUDGE] = (2430.0, 2440.0)
    eng, ctl, clock = make_auto(fake, bench_minutes=10)
    drive(eng, fake, ctl, clock, until=lambda: ctl.state == "hold", fill=lambda: False)
    assert not fake.orders and items(eng) == [] and len(fake.reads_of) == 2
    until = ctl._hold_until
    assert until - ctl.clock() <= HOLD_S
    drive(eng, fake, ctl, clock, until=lambda: len(fake.reads_of) > 2, fill=lambda: False)
    assert ctl.clock() >= until and ctl.state == "scan"         # read again only once the wait was over


def test_theory_tiers():
    assert Theory("k", "x", hist=10.0).tier == 2 and Theory("k", "x").tier == 1 and Theory("k", "x", hist=0.0).tier == 0


if __name__ == "__main__":
    n = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            n += 1
    print(f"{n} tests passed")
