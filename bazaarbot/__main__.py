"""Entry point.

    python -m bazaarbot gui                      # the desktop app
    python -m bazaarbot run [options]            # headless engine, Ctrl+C to stop
    python -m bazaarbot <bridge command> ...     # low-level bridge tools (ping, state, press, ...)
"""

from __future__ import annotations

import argparse
import logging
import logging.handlers
import signal
import sys
import threading


def setup_logging(console: bool = True) -> None:
    from .engine.config import DATA_DIR
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger("bazaarbot")
    root.setLevel(logging.INFO)
    if root.handlers:
        return
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S")
    fh = logging.handlers.RotatingFileHandler(DATA_DIR / "bot.log", maxBytes=5_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s"))
    root.addHandler(fh)
    if console:
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
        ch = logging.StreamHandler(sys.stdout)
        ch.setFormatter(fmt)
        root.addHandler(ch)


def run(argv: list[str]) -> int:
    from . import catalog
    from .engine.config import LIMITS, STRATEGY, BotConfig, item_names
    from .engine.core import Engine
    from .strategies import STRATEGIES

    ap = argparse.ArgumentParser(prog="bazaarbot run", description="Run the trading engine until stopped.")
    ap.add_argument("--items", "--preset", metavar="NAME,NAME", help="the items to trade at once, each with an equal "
                    "share of the coins; with --auto, the ones it chooses from (default: those chosen in the app)")
    ap.add_argument("--item", metavar="NAME", help="trade one item, with --strategy if given; also one that isn't in "
                    "the item list")
    ap.add_argument("--strategy", choices=list(STRATEGIES), help="the strategy for --item (default: Top-Order Flip)")
    ap.add_argument("--param", action="append", default=[], metavar="KEY=VALUE", help="strategy parameter override")
    ap.add_argument("--max-qty", type=int, help="cap items per buy order (shortcut for --param max_qty=N)")
    ap.add_argument("--minutes", type=float, help="stop after this many minutes")
    ap.add_argument("--cycles", type=int, help="stop after this many completed cycles")
    ap.add_argument("--at-limit", choices=["finish", "stop"],
                    help="at a stop condition: finish (sell everything, then stop) or stop (leave orders open)")
    ap.add_argument("--finish", action="store_true",
                    help="finish up now: cancel the buy order, sell everything held, claim the coins, then exit")
    ap.add_argument("--auto", action="store_true",
                    help="auto mode: read the items' pages, benchmark the best at once, keep the best trading, "
                         "benchmark again when they slow")
    ap.add_argument("--keep", type=int, help="auto mode: how many of the benchmarked items keep trading (default 1)")
    ap.add_argument("--bench-minutes", type=float, help="auto mode: minutes the benchmark runs")
    a = ap.parse_args(argv)

    setup_logging()
    cfg = BotConfig.load()
    cfg.strategy = a.strategy or STRATEGY
    params = dict(cfg.strategy_params)
    for kv in a.param:
        k, _, v = kv.partition("=")
        params[k.strip()] = _coerce(v.strip())
    if a.max_qty:
        params["max_qty"] = a.max_qty
    cfg.strategy_params = params
    if (a.minutes or a.cycles) and not cfg.stop_enabled:
        for k in LIMITS:                # the app's limits are switched off: only the ones given here apply
            setattr(cfg, k, 0)
        cfg.stop_enabled = True
    if a.minutes:
        cfg.stop_after_min = a.minutes
    if a.cycles:
        cfg.stop_cycles = a.cycles
    if a.at_limit:
        cfg.limit_action = a.at_limit
    if a.item and (a.items or a.auto):
        ap.error("--item trades one item on its own: not with --items or --auto")
    if a.strategy and not a.item:
        ap.error("--strategy applies to --item only")
    known = catalog.load()
    names = item_names([a.item] if a.item else a.items.split(",") if a.items else cfg.items)
    if not names and not a.finish:
        ap.error("no items to trade: name them with --items, or choose them in the app")
    for i, name in enumerate(names):
        it = known.find(name)
        if it is not None and it.blocked:
            ap.error(f"{it.name} can't be traded. {it.why[1]}")
        if it is None and a.items:
            close = [x.name for x in known.search(name) if not x.blocked][:3]
            ap.error(f"no bazaar item is called {name!r}" + (f" (did you mean {', '.join(close)}?)" if close else "")
                     + "; --item NAME trades one that isn't in the list")
        names[i] = it.name if it is not None else name
    cfg.items, cfg.item = ([] if a.item else names), (names[0] if names else "")
    cfg.auto.enabled = bool(a.auto)     # (not the app's saved choice: without --auto the items are traded)
    if a.keep:
        cfg.auto.keep = max(1, a.keep)
    if a.bench_minutes:
        cfg.auto.bench_minutes = a.bench_minutes

    eng = Engine(cfg, items=known)
    log = logging.getLogger("bazaarbot")
    if cfg.auto.enabled and not a.finish:
        log.info(f"auto mode, choosing among {', '.join(cfg.items)}; keeping the best {cfg.auto.keep}")
    else:
        for ln in eng.lanes:
            log.info(f"{ln.item}: {ln.strategy.name} {ln.strategy.p}")
    if a.finish:
        eng.finishing = True

    hits = {"n": 0}

    def on_sigint(sig, frame):  # first Ctrl+C: graceful stop; second: hard exit
        hits["n"] += 1
        if hits["n"] == 1:
            log.info("stopping after the current step (Ctrl+C again to force)")
            eng.stop()
        else:
            raise KeyboardInterrupt

    signal.signal(signal.SIGINT, on_sigint)
    if a.auto and not a.finish:
        from .engine.auto import AutoPilot
        pilot = AutoPilot(eng, cfg.auto, cfg.items)
        t = threading.Thread(target=pilot.run, daemon=True)
    else:
        t = threading.Thread(target=eng.run, daemon=True)
    t.start()
    while t.is_alive():
        t.join(0.5)
    return 0


def _coerce(v: str):
    if v.lower() in ("true", "false"):
        return v.lower() == "true"
    try:
        return int(v)
    except ValueError:
        pass
    try:
        return float(v)
    except ValueError:
        return v


def main() -> int:
    argv = sys.argv[1:]
    if argv and argv[0] == "run":
        return run(argv[1:])
    if argv and argv[0] == "gui":
        from .gui.app import main as gui_main
        return gui_main()
    from .cli import main as cli_main
    return cli_main(argv)


if __name__ == "__main__":
    sys.exit(main())
