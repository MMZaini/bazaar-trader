"""Auto mode: find which of the ticked items make the most coins per hour, and trade the best of them.

A round:
 1. Scan. Each candidate's bazaar page is read once, one after another in the gaps between trading steps (an
    item the bot trades already uses its own read of the last minute). An item is viable when it has buy orders
    and sell offers and the spread leaves a profit after tax at top order +0.1 / best offer -0.1. When more are
    viable than ``max_items``, the most promising are taken: items seen making money first (their benchmark of
    the last day, else their completed cycles of the last week), then untried items, then items seen making
    nothing or losing; within those the busier book (orders near the top of both sides), then the wider margin.
    Each must be affordable with an equal share of the coins (purse + orders + stock at cost).
 2. Benchmark. Every candidate trades at once, each with an equal share of the coins, for ``bench_minutes``.
    An item with stock or orders from before is sold out first (as usual: best offer -0.1, never below
    break-even; the others trade meanwhile) and its clock starts when it is flat, so no item is credited with
    stock bought before its benchmark; after ``drain_minutes`` its clock starts anyway, counting only what
    changes from then. Score = realized profit + the unsold stock at the instant-sell price after tax minus its
    cost (what is still held is marked down to what dumping it would bring), per hour of its own clock (pauses
    not counted; a pause restarts every clock, as the player may have traded meanwhile). If no item sold
    anything, the benchmark runs once more. Every item's result is recorded (History).
 3. The best ``keep`` items trade on (the best always, the others only if they made money), with an equal
    share each; the others are sold out in the background and dropped. The kept items' realized profit per hour
    is watched over a rolling window (``window_minutes``, at least twice the benchmark); below ``rebench_ratio`` x
    their benchmark rate for ``rebench_grace_minutes``, a new round begins (the kept items are candidates again).
 4. Only when the scan finds nothing viable is nothing traded: everything is sold out, and the scan runs again
    after HOLD_S.

A pick less than RESUME_S old is carried on with after a restart (its items trade on, no new round), when the
same items are ticked and the same number is kept.

Everything runs on the engine thread: the engine calls ``manage`` at the top of every tick (lanes added,
re-shared, wound down: no game steps) and ``work`` for a scan read, which takes its turn among the lanes' steps
(they don't hold the scan up, nor it them), so the bridge is used by one thread only and Pause, Stop and Finish
up work as usual. Finish up ends auto mode: the engine sells everything out, then stops.
"""

from __future__ import annotations

import logging
import time
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Callable

from ..bazaar.client import NavigationError
from ..bazaar.parse import Product
from .config import AutoConfig
from .presets import PRESETS

if TYPE_CHECKING:
    from .core import Engine, Lane

log = logging.getLogger("bazaarbot")

HOLD_S = 600.0             # nothing worth trading: scan again after this long
WATCH_EVERY_S = 30.0       # the kept items' realized profit is sampled this often
RESUME_S = 2 * 3600.0      # a pick this recent is carried on with after a restart
BENCH_HISTORY_S = 86400.0  # benchmarks this recent rank an item in the scan
CYCLE_HISTORY_S = 7 * 86400.0   # ... else its completed cycles this recent (at least 2)
SCAN_REUSE_S = 60.0        # an item traded already: its own product read this recent serves the scan
TOP_LEVELS = 5             # book activity: orders on the first levels of each side
TICK = 0.1


@dataclass
class Theory:
    """What the scan makes of one preset item."""
    key: str
    item: str
    viable: bool = False
    why: str = ""                # not viable: why
    bid: float | None = None
    ask: float | None = None
    margin: float = 0.0          # coins per item after tax, buying at top +0.1 and selling at best -0.1
    margin_pct: float = 0.0
    activity: int = 0            # orders on the first TOP_LEVELS levels of the quieter side of the book
    hist: float | None = None    # coins per hour from its recent benchmark or cycles
    hist_src: str = ""

    @property
    def tier(self) -> int:
        """2: seen making money; 1: not seen yet (worth a try); 0: seen making nothing or losing."""
        if self.hist is None:
            return 1
        return 2 if self.hist > 0 else 0


@dataclass
class BenchResult:
    key: str
    item: str
    minutes: float               # its clock: from flat (or the sell-out limit) to the end, pauses not counted
    profit: float                # the score: realized + unsold stock at the instant-sell price - its cost
    rate: float                  # ... per hour
    realized: float = 0.0
    held_value: float = 0.0      # the unsold stock's part of the score (<= 0: marked down to the dump price)
    share: float = 0.0
    capital: float = 0.0         # the coins the share was of, at the start
    kept: bool = False
    late_start: bool = False     # still selling out older stock when its clock started
    t: float = field(default_factory=time.time)


def book_activity(prod: Product) -> int:
    """Orders on the first levels of the quieter side of the book (both sides must trade for a flip)."""
    bids = sum(int(lv.orders or 0) for lv in prod.bids[:TOP_LEVELS])
    asks = sum(int(lv.orders or 0) for lv in prod.asks[:TOP_LEVELS])
    return min(bids, asks)


class AutoController:
    """Auto mode's state machine (start | scan | bench | run | hold), driven by the engine's ticks."""

    def __init__(self, engine: Engine, cfg: AutoConfig, candidates: list[str] | None = None,
                 now: Callable[[], float] = time.time):
        self.e = engine
        self.cfg = cfg
        self.candidates = [k for k in (candidates or []) if k in PRESETS] or list(PRESETS)
        self.now = now
        self.state = "start"
        self.label = "auto"          # shown in the engine's status line
        self.due: float | None = None    # wall time the controller next has something to do (the engine idles to it)
        self.theory: list[Theory] = []
        self.results: list[BenchResult] = []    # every benchmark result this session
        self.best: list[BenchResult] = []       # the items kept (the last round's winners)
        self.kept: list[str] = []               # their preset keys
        self.run_rate: float | None = None
        self.extended = False
        self._scan: dict | None = None
        self._slots: dict[str, dict] = {}       # the benchmark in progress: preset key -> its clock
        self._run: dict | None = None
        self._hold_until: float | None = None
        self.hold_why = ""
        self._capital = 0.0
        self._fresh = True
        self.acted_at = 0.0          # its last step of its own, and the engine's step count then (its turn among
        self.turn = 0                # the lanes': Engine._tick)

    # ------------------------------------------------------------------ helpers
    def clock(self) -> float:
        """Time traded: pauses not counted."""
        return self.now() - self.e.paused_total

    def _note(self, msg: str, level: str = "info") -> None:
        self.e.note("auto: " + msg, level)
        self.e._emit("auto", self.snapshot())

    @staticmethod
    def _item(key: str) -> str:
        return PRESETS[key].item

    def _lane(self, key: str) -> Lane | None:
        return self.e.lane_of(self._item(key))

    def _wall(self, at_clock: float) -> float:
        return time.time() + max(0.0, at_clock - self.clock())

    def _mtm(self, lane: Lane) -> float:
        """The unsold stock at the instant-sell price (the best competing buy order) after tax, minus its cost."""
        if lane.pos_qty <= 0:
            return 0.0
        m = lane.last_market
        bid = m.bid if m is not None else None
        tax = m.tax if m is not None else self.e._tax(None)
        value = lane.pos_qty * bid * (1 - tax) if bid else lane.pos_cost * (1 - tax)
        return value - lane.pos_cost

    def _capital_now(self, purse: float | None) -> float:
        return (purse or 0.0) + sum(ln.exposure for ln in self.e.lanes)

    # ------------------------------------------------------------------ the engine's hooks
    def manage(self) -> None:
        """Lane bookkeeping for the current state (no game steps)."""
        getattr(self, "_m_" + self.state)()

    def has_work(self) -> bool:
        """Whether it has a game step of its own to do (a scan read)."""
        return self.state == "scan" and self._scan is not None

    def work(self) -> bool:
        """A game step of auto mode's own (a scan read), in its turn among the lanes'. True if it did one."""
        if not self.has_work():
            return False
        return self._scan_step()

    # ------------------------------------------------------------------ start
    def _m_start(self) -> None:
        resume = self._resumable()
        if resume is None:
            self._begin_round("starting: scanning the market")
            return
        keys, best = resume
        for key in keys:
            lane = self._lane(key) or self.e.add_lane(self._item(key))
            lane.stop_winding()             # (left from the last run: it trades on)
            lane.share = 1.0 / len(keys)
        self._keep(keys, best)
        t = min(r.t for r in best)
        self._note(f"carrying on with {', '.join(self._item(k) for k in keys)}, picked {(time.time() - t) / 60:.0f} "
                   f"min ago (benchmark {sum(r.rate for r in best):+,.0f} coins/h); a new benchmark when it slows")

    def _resumable(self) -> tuple[list[str], list[BenchResult]] | None:
        if not self._fresh:
            return None
        self._fresh = False
        saved = self.e.ledger.get("auto_pick")
        try:
            best = [BenchResult(**r) for r in saved["results"]] if saved else []
        except (TypeError, KeyError):
            return None                     # saved by an older version
        if not saved or saved.get("candidates") != sorted(self.candidates) \
                or saved.get("keep") != max(1, int(self.cfg.keep)):
            return None                     # the choice changed (items ticked, number kept): a new round
        keys = [r.key for r in best]
        if not best or any(k not in self.candidates for k in keys) or time.time() - min(r.t for r in best) > RESUME_S \
                or sum(r.rate for r in best) <= 0:
            return None
        return keys, best

    # ------------------------------------------------------------------ the scan
    def _begin_round(self, why: str) -> None:
        self.state = "scan"
        self.label = "auto: scanning the market"
        self.due = None
        self._run, self.run_rate, self._hold_until = None, None, None
        self._scan = {"todo": list(self.candidates), "reads": {}, "purse": None}
        self._note(why + f" ({len(self.candidates)} items, one read each)")

    def _m_scan(self) -> None:
        if self._scan is not None and not self._scan["todo"]:
            self._rank()

    def _scan_step(self) -> bool:
        s, e = self._scan, self.e
        assert s is not None
        if s["purse"] is None:
            s["purse"] = e.client.purse_or_none()
        while s["todo"]:
            key = s["todo"][0]
            lane = self._lane(key)
            if lane is not None and lane.last_market is not None and lane.last_market_t is not None \
                    and time.time() - lane.last_market_t <= SCAN_REUSE_S:
                s["reads"][key] = lane.last_market.product      # its own fresh read: no trip
                s["todo"].pop(0)
                continue
            try:
                s["reads"][key] = e.client.read_product_of(self._item(key))
            except (NavigationError, TimeoutError) as ex:
                e.note(f"auto: couldn't read the {self._item(key)} page: {ex}", "warning")
                s["reads"][key] = None
            # (a pause, a stop, a cooldown, the NPC... are the engine's to handle: the item is read again after)
            s["todo"].pop(0)
            return True
        self._rank()
        return True

    def _theory(self, key: str, prod: Product | None) -> Theory:
        th = Theory(key, self._item(key))
        if prod is None:
            th.why = "its bazaar page could not be read"
            return th
        th.bid, th.ask = prod.best_bid, prod.best_ask
        if th.bid is None or th.ask is None:
            th.why = "no buy orders" if th.bid is None else "no sell offers"
            return th
        tax = self.e._tax(prod.tax)
        th.margin = (th.ask - TICK) * (1 - tax) - (th.bid + TICK)
        th.margin_pct = th.margin / (th.bid + TICK)
        if th.margin <= 0:
            th.why = f"the spread leaves no profit after tax ({th.margin:+,.1f} per item)"
            return th
        th.viable = True
        th.activity = book_activity(prod)
        now = time.time()
        bench = self.e.ledger.bench_since(key, now - BENCH_HISTORY_S)
        if bench:
            th.hist, th.hist_src = float(bench[0][2]), "its last benchmark"
        else:
            n, profit, secs = self.e.ledger.item_history(th.item, now - CYCLE_HISTORY_S)
            if n >= 2 and secs > 0:
                th.hist, th.hist_src = profit / secs * 3600, f"its last {n} cycles"
        return th

    def _rank(self) -> None:
        s = self._scan
        assert s is not None
        self._scan = None
        self.theory = [self._theory(k, s["reads"].get(k)) for k in self.candidates]
        for th in self.theory:
            if not th.viable:
                self._note(f"{th.item}: skipped, {th.why}")
                continue
            src = f"{th.hist:+,.0f}/h from {th.hist_src}" if th.hist is not None else "not tried yet"
            self._note(f"{th.item}: bid {th.bid:,.1f} · ask {th.ask:,.1f} · margin {th.margin:,.1f} "
                       f"({th.margin_pct:.1%}) · {th.activity} orders near the top · {src}")
        ok = sorted((th for th in self.theory if th.viable),
                    key=lambda th: (th.tier, th.hist if th.tier == 2 else 0.0, th.activity, th.margin_pct),
                    reverse=True)
        cap = max(1, int(self.cfg.max_items))
        self._capital = capital = self._capital_now(s["purse"])
        pick: list[Theory] = []
        for n in range(min(cap, len(ok)), 0, -1):      # as many as an equal share can buy one of
            pick = [th for th in ok if capital / n >= (th.bid or 0.0) + TICK][:n]
            if len(pick) == n:
                break
        if not ok:
            self._hold("no ticked item can be flipped at a profit right now")
            return
        if not pick:
            self._hold("the coins can't buy one of any viable item")
            return
        left = [th.item for th in ok if th not in pick]
        self._note("benchmarking " + ", ".join(th.item for th in pick) + " at once, each with "
                   + (f"1/{len(pick)} of the coins" if len(pick) > 1 else "all the coins")
                   + f", for {self.cfg.bench_minutes:g} min" + (f" (not tried this round: {', '.join(left)})" if left else ""))
        self._start_bench([th.key for th in pick])

    # ------------------------------------------------------------------ the benchmark
    def _start_bench(self, keys: list[str]) -> None:
        e = self.e
        share = 1.0 / len(keys)
        now = self.clock()
        slots = {}
        for key in keys:
            lane = self._lane(key)
            if lane is None:
                lane = e.add_lane(self._item(key), share=share)
            else:
                lane.share = share
                lane.remove_when_flat = False   # (a dropped or left-over item is a candidate again)
            slots[key] = {"t0": None, "since": now, "end": None, "realized0": 0.0, "mtm0": 0.0,
                          "pauses": e.pauses, "late": False}
        self._slots = slots
        for lane in list(e.lanes):
            if not any(lane is self._lane(k) for k in keys) and not lane.remove_when_flat:
                e.drop_lane(lane)               # not a candidate: sold out in the background, then dropped
        self.kept, self.best = [], []
        self.extended = False
        self.state = "bench"
        self.label = f"auto: benchmarking {len(keys)} item" + ("s" if len(keys) > 1 else "")
        self.due = None

    def _start_clock(self, key: str, lane: Lane, late: bool) -> None:
        now = self.clock()
        sl = self._slots[key]
        sl.update(t0=now, end=now + self.cfg.bench_minutes * 60, realized0=lane.realized,
                  mtm0=self._mtm(lane), pauses=self.e.pauses, late=late)
        if late:
            self._note(f"{lane.item}: still selling out older stock after {self.cfg.drain_minutes:g} min; its "
                       "benchmark starts now (counting only what changes from here)")

    def _m_bench(self) -> None:
        e = self.e
        now = self.clock()
        drain_s = max(self.cfg.drain_minutes, 0.0) * 60
        dues = []
        for key, sl in self._slots.items():
            lane = self._lane(key)
            if lane is None:                    # (removed meanwhile: e.g. it was being dropped and went flat)
                lane = e.add_lane(self._item(key), share=1.0 / len(self._slots))
            if not lane.reconciled:
                continue
            if sl["t0"] is None:
                if lane.flat and not lane.winding:
                    self._start_clock(key, lane, late=False)
                elif not lane.winding:
                    lane.wind_down()            # stock or orders from before: sold out first
                    self._note(f"{lane.item}: selling out what it holds first; its benchmark starts when it is flat")
                elif now - sl["since"] >= drain_s:
                    lane.stop_winding()
                    lane.share = 1.0 / len(self._slots)
                    self._start_clock(key, lane, late=True)
                else:
                    dues.append(sl["since"] + drain_s)
            elif e.pauses != sl["pauses"]:
                self._note(f"{lane.item}: the benchmark was paused (the player may have traded): its clock restarts")
                self._start_clock(key, lane, late=sl["late"])
            if sl["t0"] is not None:
                dues.append(sl["end"])
        started = [sl for sl in self._slots.values() if sl["t0"] is not None]
        self.due = self._wall(min(dues)) if dues else None
        if len(started) == len(self._slots) and all(now >= sl["end"] for sl in started):
            self._bench_done()

    def _score(self, key: str) -> tuple[float, float, float, float]:
        """(realized, held value change, profit, minutes) of a slot so far."""
        sl, lane = self._slots[key], self._lane(key)
        if lane is None or sl["t0"] is None:
            return 0.0, 0.0, 0.0, 0.0
        realized = lane.realized - sl["realized0"]
        held = self._mtm(lane) - sl["mtm0"]
        return realized, held, realized + held, max(0.0, self.clock() - sl["t0"]) / 60

    def _bench_done(self) -> None:
        e = self.e
        scores = {k: self._score(k) for k in self._slots}
        if not self.extended and all(abs(s[0]) < 0.5 for s in scores.values()):
            self.extended = True
            for sl in self._slots.values():
                sl["end"] += self.cfg.bench_minutes * 60
            self._note(f"nothing sold yet: the benchmark runs {self.cfg.bench_minutes:g} min more")
            return
        share = 1.0 / len(self._slots)
        results = []
        for key, (realized, held, profit, minutes) in scores.items():
            rate = profit / max(minutes, 1 / 60) * 60
            results.append(BenchResult(key, self._item(key), minutes, profit, rate, realized, held, share,
                                       self._capital, late_start=self._slots[key]["late"]))
        results.sort(key=lambda r: r.rate, reverse=True)
        keep = max(1, int(self.cfg.keep))
        for i, r in enumerate(results[:keep]):
            r.kept = i == 0 or r.rate > 0       # the best always; the others only if they made money
        for r in results:
            lane = self._lane(r.key)
            e.ledger.bench(r.key, r.minutes, r.rate, item=r.item, profit=r.profit, realized=r.realized,
                           held_value=r.held_value, share=r.share, capital=r.capital, kept=r.kept,
                           late_start=r.late_start, extended=self.extended,
                           late_avg=(lane.late_sum / lane.late_n) if lane is not None and lane.late_n else None)
        self.results += results
        self._note("benchmark done: " + "; ".join(
            f"{r.item} {r.profit:+,.0f} in {r.minutes:.0f} min = {r.rate:+,.0f}/h"
            + (f" (realized {r.realized:+,.0f}, stock held {r.held_value:+,.0f})" if abs(r.held_value) >= 1 else "")
            for r in results))
        kept = [r for r in results if r.kept]
        for r in results:
            lane = self._lane(r.key)
            if lane is None:
                continue
            if r.kept:
                lane.share = 1.0 / len(kept)
            else:
                e.drop_lane(lane)
        self._slots = {}
        self._keep([r.key for r in kept], kept)
        e.ledger.put("auto_pick", {"results": [asdict(r) for r in kept], "candidates": sorted(self.candidates),
                                   "keep": keep})
        dropped = [r.item for r in results if not r.kept]
        self._note(f"trading {', '.join(r.item for r in kept)}"
                   + (f" ({sum(r.rate for r in kept):+,.0f}/h in the benchmark)" if kept else "")
                   + (f"; selling out {', '.join(dropped)} in the background" if dropped else ""))

    # ------------------------------------------------------------------ trading the pick
    def _keep(self, keys: list[str], best: list[BenchResult]) -> None:
        self.kept, self.best = keys, best
        self.state = "run"
        self.label = "auto: " + ", ".join(PRESETS[k].short for k in keys)
        self._run, self.run_rate, self.due = None, None, None

    def _m_run(self) -> None:
        e = self.e
        lanes = [self._lane(k) for k in self.kept]
        if not lanes or any(ln is None for ln in lanes):
            self._begin_round("an item picked is no longer traded: benchmarking again")
            return
        now = self.clock()
        total = sum(ln.realized for ln in lanes)
        r = self._run
        if r is None or e.pauses != r["pauses"]:
            # judged on the time traded since it began (or since the last pause: the player may have traded)
            self._run = r = {"t0": now, "pauses": e.pauses, "pts": [(now, total)], "below": None}
        if now - r["pts"][-1][0] >= WATCH_EVERY_S:
            r["pts"].append((now, total))
        window = max(self.cfg.window_minutes, 2 * self.cfg.bench_minutes) * 60
        if now - r["t0"] < window:
            return
        base = max((p for p in r["pts"] if p[0] <= now - window), key=lambda p: p[0])
        r["pts"] = [p for p in r["pts"] if p[0] >= base[0]]
        self.run_rate = (total - base[1]) / max(1.0, now - base[0]) * 3600
        bench = sum(b.rate for b in self.best)
        threshold = self.cfg.rebench_ratio * bench if bench > 0 else 0.0
        if self.run_rate >= threshold and (bench > 0 or self.run_rate > 0):
            r["below"] = None
            return
        r["below"] = r["below"] or now
        if now - r["below"] < self.cfg.rebench_grace_minutes * 60:
            return
        names = ", ".join(ln.item for ln in lanes)
        self._begin_round(f"{names} made {self.run_rate:+,.0f}/h over the last {window / 60:.0f} min, below "
                          f"{threshold:+,.0f}/h for {self.cfg.rebench_grace_minutes:g} min: benchmarking again")

    # ------------------------------------------------------------------ nothing worth trading
    def _hold(self, why: str) -> None:
        for lane in list(self.e.lanes):
            if not lane.remove_when_flat:
                self.e.drop_lane(lane)
        self.kept, self.best = [], []
        self.state = "hold"
        self.label = "auto: waiting"
        self.hold_why = why
        self._hold_until = self.clock() + HOLD_S
        self.due = self._wall(self._hold_until)
        self._note(f"{why}; nothing is bought; scanning again in {HOLD_S / 60:.0f} min")

    def _m_hold(self) -> None:
        if self._hold_until is not None and self.clock() < self._hold_until:
            return
        self._begin_round("scanning again")

    # ------------------------------------------------------------------ for the GUI
    def snapshot(self) -> dict:
        bench = []
        for key, sl in list(self._slots.items()):
            realized, held, profit, minutes = self._score(key)
            bench.append({"item": self._item(key), "started": sl["t0"] is not None, "minutes": minutes,
                          "ends": self._wall(sl["end"]) if sl["end"] is not None else None, "profit": profit,
                          "rate": profit / (minutes / 60) if minutes >= 1 else None, "late": sl["late"]})
        return {
            "state": "finishing" if self.e.finishing else self.state, "label": self.label,
            "candidates": [self._item(k) for k in self.candidates], "bench": bench, "extended": self.extended,
            "kept": [self._item(k) for k in self.kept], "best": [asdict(r) for r in self.best],
            "bench_rate": sum(r.rate for r in self.best) if self.best else None, "run_rate": self.run_rate,
            "wait_until": self.due if self.state == "hold" else None, "hold_why": self.hold_why,
            "window_min": max(self.cfg.window_minutes, 2 * self.cfg.bench_minutes), "max_items": self.cfg.max_items,
            "bench_minutes": self.cfg.bench_minutes,
            "results": [asdict(r) for r in self.results[-20:]], "theory": [asdict(t) for t in self.theory],
        }


class AutoPilot:
    """Runs the engine with auto mode on (what the GUI and CLI start)."""

    def __init__(self, engine: Engine, cfg: AutoConfig, candidates: list[str] | None = None):
        self.engine = engine
        self.ctl = AutoController(engine, cfg, candidates)
        engine.auto = self.ctl

    def run(self) -> None:
        self.engine.run()

    def stop(self) -> None:
        self.engine.stop()

    def snapshot(self) -> dict:
        return self.ctl.snapshot()
