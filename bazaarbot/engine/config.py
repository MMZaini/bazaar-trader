"""Bot settings (persisted as JSON so the GUI and CLI share them)."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

# A one-file build unpacks its code into a temporary folder on each launch.
ROOT = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[2]
CONFIG_DIR = ROOT / "config"
DATA_DIR = ROOT / "data"


AUTO_SAVED = ("enabled", "keep")   # the auto settings kept in bot.json (see AutoConfig)
LIMITS = ("stop_after_min", "stop_profit", "stop_loss", "stop_cycles")
STRATEGY = "top_order_flip"        # what every chosen item is traded with
# versions up to 0.4.0 had these eight items only, and saved their keys instead of their names
OLD_KEYS = {"mithril_flip": "Enchanted Mithril", "onyx_flip": "Flawless Onyx Gemstone",
            "ink_sac_flip": "Enchanted Ink Sac", "sludge_juice_flip": "Sludge Juice",
            "copper_block_flip": "Enchanted Copper Block", "summoning_eye_flip": "Summoning Eye",
            "tungsten_flip": "Refined Tungsten", "griffin_feather_flip": "Griffin Feather"}


def item_names(items) -> list[str]:
    """The names in ``items``, each once, with the keys of older versions turned into names."""
    if not isinstance(items, (list, tuple)):
        return []
    names = (OLD_KEYS.get(i, i).strip() for i in items if isinstance(i, str))
    return list({n.lower(): n for n in names if n}.values())


def write_json(path: Path, data: dict) -> None:
    write_text(path, json.dumps(data, indent=2))


def write_text(path: Path, text: str) -> None:
    """Replace the file in one step, so a crash while saving leaves the old file rather than half of one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    try:
        os.replace(tmp, path)
    except PermissionError:             # (Windows: another program has the file open)
        path.write_text(text, encoding="utf-8")
        tmp.unlink(missing_ok=True)


@dataclass
class AutoConfig:
    """Auto mode picks the items to trade among the chosen ones (``BotConfig.items``; see engine/auto.py). Only
    ``enabled`` and ``keep`` are kept in bot.json (the app sets ``enabled`` and always keeps the best 1; the command
    line can keep more); the rest are tuned defaults, not read from or written to bot.json (the command line can still
    change them for a run)."""
    enabled: bool = False
    keep: int = 1                     # after a benchmark, keep the best N items trading (at once)
    bench_minutes: float = 15.0       # the benchmark: every candidate traded at once, each from flat, this long
    max_items: int = 4                # at most this many items benchmarked at once (the best of the scan)
    drain_minutes: float = 20.0       # an item still selling out after this long starts its benchmark anyway
    window_minutes: float = 30.0      # rolling window watched after the pick (at least twice the benchmark)
    rebench_ratio: float = 0.6        # benchmark again when the rolling rate < ratio x the benchmark rate ...
    rebench_grace_minutes: float = 15.0  # ... for at least this long


@dataclass
class BotConfig:
    port: int = 47821
    items: list[str] = field(default_factory=list)   # names of the items chosen in the app: traded at once (manual),
                                                     # or auto mode's candidates. Empty: ``item`` with ``strategy``
    check_interval_s: float = 15.0    # how often each order is checked against the market
    item: str = "Enchanted Mithril"
    open_method: str = "command"      # "command" (/bz) | "npc" (right-click the Bazaar NPC)
    npc_name: str = "Bazaar"          # the name above the NPC (not in the app)
    command: str = "bz"
    strategy: str = STRATEGY
    strategy_params: dict = field(default_factory=dict)          # overrides for the selected strategy (CLI)
    strategy_params_by_key: dict = field(default_factory=dict)   # saved settings per strategy (GUI)
    default_tax_pct: float = 1.25     # used only if the server doesn't show "Current tax"
    cooldown_retry_s: float = 15.0
    order_options_button: int = 1
    stop_enabled: bool = False        # whether the limits below apply (they are kept while it is off)
    stop_after_min: float = 0.0       # 0 = no limit
    stop_profit: float = 0.0          # stop once session profit >= this (0 = off)
    stop_loss: float = 0.0            # stop once session loss >= this (0 = off)
    stop_cycles: int = 0              # 0 = no limit
    limit_action: str = "finish"      # at a stop condition: "finish" (sell everything, then stop) | "stop"
    auto: AutoConfig = field(default_factory=AutoConfig)

    def params_for(self, key: str) -> dict:
        p = dict(self.strategy_params_by_key.get(key, {}))
        if key == self.strategy:
            p.update(self.strategy_params)
        return p

    @classmethod
    def load(cls, path: Path | None = None) -> "BotConfig":
        path = path or CONFIG_DIR / "bot.json"
        if not path.exists():
            return cls()
        data = json.loads(path.read_text(encoding="utf-8"))
        auto = AutoConfig(**{k: v for k, v in (data.pop("auto", None) or {}).items() if k in AUTO_SAVED})
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        known["items"] = item_names(known["items"] if "items" in known else [known.get("item")])
        known.setdefault("stop_enabled", any(known.get(k) for k in LIMITS))     # (saved before the switch existed)
        return cls(**known, auto=auto)

    def save(self, path: Path | None = None) -> None:
        data = asdict(self)
        data["auto"] = {k: v for k, v in data["auto"].items() if k in AUTO_SAVED}
        write_json(path or CONFIG_DIR / "bot.json", data)
