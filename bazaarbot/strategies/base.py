"""Strategy interface.

A strategy is a *pricing and timing policy*. It never touches the GUI and owns no orders: the engine
owns positions/orders and asks the strategy what to do. That is what lets auto mode switch strategies
in the middle of a position without liquidating anything.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from ..bazaar.client import PriceChoice
from ..bazaar.parse import Product

TICK = 0.1  # bazaar price increment


@dataclass
class Param:
    key: str
    label: str
    default: Any
    kind: str = "float"          # float | int | bool | choice
    min: float | None = None
    max: float | None = None
    choices: list[str] | None = None
    help: str = ""


@dataclass
class Market:
    """A product snapshot. ``bid``/``ask`` are the best *competitor* prices: our own live orders are taken
    out of the book first, so the bot never outbids or undercuts itself. ``top_bid``/``top_ask`` are raw."""
    product: Product
    tax: float                   # fraction
    purse: float
    own_bids: dict[float, int] = field(default_factory=dict)   # our live buy orders: price -> qty
    own_asks: dict[float, int] = field(default_factory=dict)   # our live sell offers: price -> qty
    own_bid_orders: dict[float, int] = field(default_factory=dict)   # price -> number of our buy orders there
    own_ask_orders: dict[float, int] = field(default_factory=dict)   # price -> number of our sell offers there
    budget: float | None = None  # coins this item's buy orders may use (several items share the purse); None = all

    @staticmethod
    def _competitor(levels: list, own: dict[float, int], own_n: dict[float, int]) -> float | None:
        """The first level holding someone else's order. When we know how many of our orders sit at a level, its
        order count decides (exact); otherwise its quantity does (our remaining quantity can be approximate)."""
        def at(d: dict[float, int], price: float) -> int:
            return sum(v for p, v in d.items() if abs(p - price) < 0.05)
        for lv in levels:
            n = at(own_n, lv.price)
            if n and lv.orders:
                if lv.orders > n:
                    return lv.price
            elif lv.qty - at(own, lv.price) > 0:
                return lv.price
        return None

    @property
    def bid(self) -> float | None:
        if not self.product.bids:
            return self.product.best_bid
        return self._competitor(self.product.bids, self.own_bids, self.own_bid_orders)

    @property
    def ask(self) -> float | None:
        if not self.product.asks:
            return self.product.best_ask
        return self._competitor(self.product.asks, self.own_asks, self.own_ask_orders)

    @property
    def top_bid(self) -> float | None:
        return self.product.best_bid

    @property
    def top_ask(self) -> float | None:
        return self.product.best_ask

    @property
    def top_bid_is_competitor(self) -> bool:
        return self.bid is not None and self.top_bid is not None and abs(self.bid - self.top_bid) < 0.05

    @property
    def top_ask_is_competitor(self) -> bool:
        return self.ask is not None and self.top_ask is not None and abs(self.ask - self.top_ask) < 0.05


@dataclass
class ActiveBuy:
    price: float
    qty: int                     # quantity of the live order
    target: int                  # total quantity this buy run wants (across reprices)
    first_price: float
    placed_at: float
    claimed: int = 0             # claimed from the live order
    checked_at: float = 0.0      # last reprice check (0 = placed_at)
    slow: bool = False           # the last check found nothing it could do: check at the slow interval
    holdable: int = 0            # how many of the item the inventory could hold when the run began (0 = unknown)

    @property
    def last_check(self) -> float:
        return max(self.placed_at, self.checked_at)


@dataclass
class ActiveSell:
    price: float
    qty: int                     # still unsold
    placed_at: float
    amount: int = 0              # listed quantity
    sold: int = 0                # sold and accounted (claimed)
    net_each: float | None = None  # coins per item after tax, from the confirm screen
    checked_at: float = 0.0
    slow: bool = False           # the last check found nothing it could do: check at the slow interval

    @property
    def last_check(self) -> float:
        return max(self.placed_at, self.checked_at)


@dataclass
class Ctx:
    """What the engine knows, passed to every decision."""
    held_qty: int                # items in inventory (not in offers)
    held_avg_cost: float | None  # average cost per item of everything we hold or offer
    offered_qty: int             # items sitting in our sell offers
    now: float
    sells: list[ActiveSell] = field(default_factory=list)
    finishing: bool = False      # Finish up: no new buys; sells are priced as usual (break-even floor kept)


@dataclass
class Decision:
    action: str                  # "keep" | "reprice" | "abandon"
    choice: PriceChoice | None = None
    reason: str = ""
    slow: bool = False           # keep, and nothing can change that soon (at the floor, guard, chase cap)


KEEP = Decision("keep")


def fmt(x: float | None) -> str:
    return "-" if x is None else f"{x:,.1f}"


class Strategy:
    key = "base"
    name = "Base"
    description = ""
    #: may place a new buy order while sell offers are still open
    pipelined = False
    params: list[Param] = []

    def __init__(self, **overrides: Any):
        self.p: dict[str, Any] = {p.key: p.default for p in self.params}
        for k, v in overrides.items():
            if k in self.p:
                self.p[k] = v

    # ---------------------------------------------------------------- timing
    @property
    def reprice_interval(self) -> float:
        return float(self.p.get("reprice_after_s", 60))

    @property
    def entry_retry_interval(self) -> float:
        return float(self.p.get("entry_retry_s", 20))

    @property
    def slow_interval(self) -> float:
        """Check interval for an order that can't be moved anyway (see Decision.slow)."""
        return max(self.reprice_interval, float(self.p.get("slow_check_s", 60)))

    @property
    def sell_claim_interval(self) -> float:
        """How often coins of partly sold offers are claimed (a fully sold offer is claimed at once)."""
        return float(self.p.get("sell_claim_s", 60))

    @property
    def buy_claim_interval(self) -> float:
        """How often items of a partly filled buy order are claimed (a complete fill or a reprice claims at once)."""
        return float(self.p.get("buy_claim_s", 15))

    @property
    def sell_while_buying(self) -> str:
        """"big orders" (list claimed items during a buy run bigger than the inventory) | "always" | "never"."""
        return str(self.p.get("sell_while_buying", "never"))

    @property
    def max_stock_inv(self) -> float:
        """A buy run buys at most this many inventories' worth of the item, stock included (0 = no cap)."""
        return float(self.p.get("max_stock_inv", 0) or 0)

    # ---------------------------------------------------------------- helpers
    def expected_margin(self, m: Market, buy_price: float | None = None, sell_price: float | None = None) -> float | None:
        """Coins per item: what selling just under the best offer nets after tax, minus our buy price."""
        if buy_price is None:
            buy_price = None if m.bid is None else m.bid + TICK
        if sell_price is None:
            sell_price = None if m.ask is None else m.ask - TICK
        if buy_price is None or sell_price is None:
            return None
        return sell_price * (1 - m.tax) - buy_price

    def breakeven(self, cost: float | None, tax: float) -> float | None:
        if cost is None:
            return None
        return math.ceil((cost / (1 - tax)) * 10 - 1e-9) / 10

    def buy_qty(self, m: Market, price: float) -> int:
        budget = m.purse * float(self.p.get("budget_fraction", 1.0))
        cap = float(self.p.get("max_budget", 0) or 0)
        if cap > 0:                                   # 0 = no cap
            budget = min(budget, cap)
        # the sidebar purse is rounded: keep 1 coin of slack so qty x price never exceeds the real purse
        budget = min(budget, m.purse - float(self.p.get("reserve_coins", 0)) - 1)
        if m.budget is not None:                      # this item's share when several are traded at once
            budget = min(budget, m.budget)
        if price <= 0 or budget <= 0:
            return 0
        qty = int(budget // price)
        return max(0, min(qty, int(self.p.get("max_qty", 71680)), 71680))

    # ---------------------------------------------------------------- policy hooks
    def should_enter(self, m: Market, ctx: Ctx) -> tuple[bool, str]:
        return True, ""

    def buy_choice(self, m: Market, ctx: Ctx) -> PriceChoice:
        raise NotImplementedError

    def buy_reprice(self, m: Market, order: ActiveBuy, ctx: Ctx) -> Decision:
        return KEEP

    def sell_choice(self, m: Market, ctx: Ctx) -> PriceChoice:
        raise NotImplementedError

    def sell_reprice(self, m: Market, offer: ActiveSell, ctx: Ctx) -> Decision:
        return KEEP
