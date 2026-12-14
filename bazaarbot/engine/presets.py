"""Presets: complete, named settings that can be applied with one click (GUI) or ``--preset`` (CLI).

Every preset is the same algorithm (Top-Order Flip, top order +0.1 / best offer -0.1, reprice when overtaken) on a
different item. Auto mode picks between them (see engine/auto.py)."""

from __future__ import annotations

from dataclasses import dataclass, field

from ..strategies import STRATEGIES
from .config import BotConfig


@dataclass(frozen=True)
class Preset:
    key: str
    name: str
    summary: str
    item: str
    strategy: str
    cooldown_retry_s: float
    overrides: dict = field(default_factory=dict)

    def params(self) -> dict:
        """Every parameter of the strategy: its defaults plus this preset's overrides."""
        p = {prm.key: prm.default for prm in STRATEGIES[self.strategy].params}
        p.update(self.overrides)
        return p

    @property
    def short(self) -> str:
        """The name without its note, e.g. "Mithril Flip"."""
        return self.name.split(" (")[0]


# Shared settings for all eight products
FLIP_OVERRIDES = {
    "budget_fraction": 1.0, "reserve_coins": 0, "max_budget": 0, "max_qty": 71680,
    "reprice_after_s": 15, "slow_check_s": 60, "sell_claim_s": 60, "buy_claim_s": 15,
    "sell_while_buying": "big orders", "max_stock_inv": 2.0,
}


def _summary(item: str) -> str:
    return (
        f"{item} · Top-Order Flip · manual mode\n"
        "• Buy order at top order +0.1 for as many as the purse can pay, up to 2 inventories' worth per run (a "
        "cheap item with a big purse would otherwise get one order far bigger than the market turns over). "
        "Every 15 s it is checked against the market; if outbid it is cancelled and the rest re-posted at the new "
        "top +0.1. Bought items are claimed every 15 s.\n"
        "• Sell offer at best offer −0.1, checked for undercuts every 15 s and repriced the same way. A buy run "
        "bigger than the inventory is sold while it fills (in batches); a smaller one is sold after it. Every "
        "live order is judged on every market read; one that can't move (break-even, profit guard, chase cap) "
        "is checked at least every 60 s. Cooldowns are retried every 15 s.\n"
        "Safety: buys only while the spread leaves a profit after tax, chases the buy price at most 5%, never "
        "lists below break-even, and re-posts closer when its order is far ahead of the next one."
    )


def _flip(key: str, name: str, item: str) -> Preset:
    return Preset(key=key, name=name, summary=_summary(item), item=item, strategy="top_order_flip",
                  cooldown_retry_s=15.0, overrides=dict(FLIP_OVERRIDES))


MITHRIL_FLIP = _flip("mithril_flip", "Mithril Flip", "Enchanted Mithril")

PRESETS: dict[str, Preset] = {p.key: p for p in (
    MITHRIL_FLIP,
    _flip("onyx_flip", "Onyx Flip", "Flawless Onyx Gemstone"),
    _flip("ink_sac_flip", "Ink Sac Flip", "Enchanted Ink Sac"),
    _flip("sludge_juice_flip", "Sludge Juice Flip", "Sludge Juice"),
    _flip("copper_block_flip", "Copper Block Flip", "Enchanted Copper Block"),
    _flip("summoning_eye_flip", "Summoning Eye Flip", "Summoning Eye"),
    _flip("tungsten_flip", "Tungsten Flip", "Refined Tungsten"),
    _flip("griffin_feather_flip", "Griffin Feather Flip", "Griffin Feather"),
)}

#: the items the GUI offers (any other bazaar product name can still be typed)
KNOWN_ITEMS: list[str] = [p.item for p in PRESETS.values()]


def preset_for(item: str) -> Preset | None:
    """The preset trading ``item``, if any."""
    from ..text import norm
    return next((p for p in PRESETS.values() if norm(p.item) == norm(item)), None)


def lane_params(p: Preset, cfg: BotConfig) -> dict:
    """The strategy settings an item is traded with: its preset's, plus the one setting the app still shows (how
    often orders are checked) and the command line's ``--param`` overrides. Strategy settings saved by older
    versions of the app are not applied on top."""
    cli = cfg.strategy_params if cfg.strategy == p.strategy else {}
    return {**p.params(), "reprice_after_s": float(cfg.check_interval_s), **cli}


def ticked(cfg: BotConfig) -> list[str]:
    """The preset keys ticked in the settings (all of them when none is)."""
    return [k for k in cfg.items if k in PRESETS] or list(PRESETS)


def apply_preset(cfg: BotConfig, key: str) -> BotConfig:
    """Set the trading settings of a preset (leaves connection, NPC and stop conditions alone)."""
    p = PRESETS[key]
    cfg.items = [key]
    cfg.item = p.item
    cfg.strategy = p.strategy
    cfg.strategy_params = {}
    cfg.strategy_params_by_key = {**cfg.strategy_params_by_key, p.strategy: p.params()}
    cfg.cooldown_retry_s = p.cooldown_retry_s
    cfg.auto.enabled = False
    return cfg


def matching_preset(cfg: BotConfig) -> str | None:
    """The preset the current settings are identical to, if any."""
    for p in PRESETS.values():
        if (cfg.item == p.item and cfg.strategy == p.strategy and not cfg.auto.enabled and cfg.items in ([], [p.key])
                and abs(cfg.cooldown_retry_s - p.cooldown_retry_s) < 1e-9
                and {**p.params(), **cfg.params_for(p.strategy)} == p.params()):
            return p.key
    return None
