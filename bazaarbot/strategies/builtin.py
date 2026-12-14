"""Built-in strategies. All share the engine; they differ only in pricing, entry and repricing rules."""

from __future__ import annotations

from ..bazaar.client import PriceChoice
from .base import TICK, ActiveBuy, ActiveSell, Ctx, Decision, Market, Param, Strategy, fmt

COMMON = [
    Param("budget_fraction", "Budget (fraction of purse)", 1.0, "float", 0.05, 1.0,
          help="Share of the purse a buy order may use."),
    Param("reserve_coins", "Keep in purse (coins)", 0, "int", 0, None, help="Never spend below this."),
    Param("max_budget", "Max coins per buy order (0 = no cap)", 0, "int", 0, None),
    Param("max_qty", "Max items per buy order", 71680, "int", 1, 71680),
    Param("reprice_after_s", "Undercut / outbid check every (s)", 15, "int", 3, 3600,
          help="How often a live order is checked against the market. Competitors often overtake within a "
               "minute, so a short interval keeps the order on top. Checks due within a few seconds of each "
               "other share one market read."),
    Param("slow_check_s", "Check every (s) when it can't reprice", 60, "int", 5, 3600,
          help="Used while an order can't be moved anyway: an offer at the break-even floor, or a buy held "
               "back by the profit guard or the chase cap."),
    Param("sell_claim_s", "Claim coins of part-sold offers every (s)", 60, "int", 5, 3600,
          help="Coins of a partly sold offer are claimed on a check at most this often (fewer trips to Manage "
               "Orders). A fully sold offer, or one being repriced, is claimed at once."),
    Param("buy_claim_s", "Claim bought items every (s)", 15, "int", 5, 3600,
          help="Items of a partly filled buy order are claimed at most this often (a complete fill, or a "
               "reprice, claims at once). Checks in between only read the market."),
    Param("sell_while_buying", "Sell while the buy order fills", "big orders", "choice",
          choices=["big orders", "always", "never"],
          help="big orders: when a buy order is bigger than the inventory can hold (a cheap item with a big "
               "purse), claimed items are listed in batches while the buy order keeps being repriced. Orders "
               "that fit in the inventory are sold after the buy run, as before."),
    Param("max_stock_inv", "Max stock per buy run (inventories)", 2.0, "float", 0.0, 100.0,
          help="A buy run buys at most this many inventories' worth of the item (what is held or listed "
               "counts). With a big purse a cheap item would otherwise get one order far bigger than the "
               "market turns over. 0 = no cap: everything the purse can buy."),
    Param("entry_retry_s", "Re-check entry every (s)", 20, "int", 5, 3600,
          help="How long to wait before re-checking when the profit guard says no."),
    Param("profit_guard", "Profit guard", True, "bool",
          help="Only buy when selling just under the best offer nets more than the buy price after tax."),
    Param("min_margin_coins", "Min margin per item (coins)", 0.1, "float", 0.0, None),
    Param("min_margin_pct", "Min margin (% of buy price)", 0.0, "float", 0.0, 100.0),
    Param("only_reprice_when_outbid", "Reprice only when outbid", True, "bool",
          help="If we are still the best order, re-posting at +0.1 would only outbid ourselves."),
    Param("max_overbid_pct", "Pull back when ahead by more than (%)", 0.2, "float", 0.0, 100.0,
          help="If our order is this far better than the next competitor (e.g. the order we beat was filled), "
               "re-post at competitor +/-0.1 instead of overpaying. 0 = never."),
    Param("max_chase_pct", "Max buy-price chase (%)", 5.0, "float", 0.0, 100.0,
          help="Never reprice a buy more than this % above the first price of the run."),
    Param("abandon_unprofitable", "Abandon buy when no longer profitable", False, "bool"),
    Param("sell_floor", "Sell floor", "breakeven", "choice", choices=["breakeven", "none"],
          help="breakeven: never list below cost / (1 - tax)."),
    Param("allow_loss_after_min", "Allow selling below floor after (min, 0 = never)", 0, "int", 0, 10080),
    Param("use_presets", "Use the server's price buttons", True, "bool",
          help="Click 'Top Order +0.1' / 'Best Offer -0.1' instead of typing a price (falls back to typing)."),
]


class TopOrderFlip(Strategy):
    key = "top_order_flip"
    name = "Top-Order Flip"
    description = ("Place a buy order at top order +0.1 with everything affordable, reprice when "
                   "outbid, then sell offer at best offer -0.1, reprice when undercut, repeat.")
    params = COMMON

    # ------------------------------------------------------------ helpers
    def _margin_ok(self, m: Market, buy_price: float | None, sell_price: float | None = None) -> tuple[bool, str]:
        if not self.p["profit_guard"]:
            return True, ""
        mg = self.expected_margin(m, buy_price, sell_price)
        if mg is None:
            return False, "order book incomplete"
        need = max(float(self.p["min_margin_coins"]), (buy_price or 0) * float(self.p["min_margin_pct"]) / 100)
        if mg < need:
            return False, f"margin {mg:,.2f}/item < {need:,.2f} (bid {fmt(m.bid)}, ask {fmt(m.ask)}, tax {m.tax:.2%})"
        return True, f"margin {mg:,.2f}/item"

    def _buy_price(self, m: Market) -> float | None:
        return None if m.bid is None else round(m.bid + TICK, 1)

    def _sell_price(self, m: Market) -> float | None:
        return None if m.ask is None else round(m.ask - TICK, 1)

    def _floor(self, m: Market, ctx: Ctx) -> float | None:
        if self.p["sell_floor"] != "breakeven":
            return None
        return self.breakeven(ctx.held_avg_cost, m.tax)

    def _buy_choice_at(self, price: float, cap: float | None, m: Market | None = None,
                       after_cancel: bool = False) -> PriceChoice:
        # the preset beats the *raw* top order: only use it when that top order is a competitor's
        # (or will be, because our own order is cancelled before the new one is placed)
        top_ok = after_cancel or m is None or m.top_bid_is_competitor
        if self.p["use_presets"] and top_ok and m is not None and m.bid is not None and abs(price - (m.bid + TICK)) < 0.05:
            return PriceChoice(preset="top_order_plus", max_price=cap, expected=price, fallback=price)
        return PriceChoice(custom=price, max_price=cap)

    def _sell_choice_at(self, price: float, floor: float | None, m: Market | None = None,
                        after_cancel: bool = False) -> PriceChoice:
        top_ok = after_cancel or m is None or m.top_ask_is_competitor
        if self.p["use_presets"] and top_ok and m is not None and m.ask is not None and abs(price - (m.ask - TICK)) < 0.05:
            return PriceChoice(preset="best_offer_minus", min_price=floor, expected=price, fallback=price)
        return PriceChoice(custom=price, min_price=floor)

    def _overbid(self, ours: float, theirs_better: float) -> bool:
        """True when our price is more than max_overbid_pct worse for us than needed (theirs_better = the
        price we would need to be best)."""
        pct = float(self.p.get("max_overbid_pct", 0) or 0)
        return pct > 0 and abs(ours - theirs_better) > max(TICK, ours * pct / 100) + 1e-9

    # ------------------------------------------------------------ entry & buy
    def should_enter(self, m: Market, ctx: Ctx) -> tuple[bool, str]:
        return self._margin_ok(m, self._buy_price(m))

    def buy_choice(self, m: Market, ctx: Ctx) -> PriceChoice:
        price = self._buy_price(m)
        if price is None:
            raise ValueError("no buy orders on the book to price against")
        return self._buy_choice_at(price, None, m)

    def buy_reprice(self, m: Market, order: ActiveBuy, ctx: Ctx) -> Decision:
        outbid = m.bid is not None and m.bid > order.price + 1e-9
        new = self._buy_price(m)
        if new is None:
            return Decision("keep", reason="no book")
        if not outbid:
            if new < order.price - 1e-9 and self._overbid(order.price, new):
                return Decision("reprice", self._buy_choice_at(new, None, m, after_cancel=True),
                                f"ahead of the next order ({fmt(m.bid)}) by too much -> {fmt(new)}")
            if self.p["only_reprice_when_outbid"]:
                return Decision("keep", reason=f"still top order at {fmt(order.price)} (next {fmt(m.bid)})")
        cap = order.first_price * (1 + float(self.p["max_chase_pct"]) / 100)
        if new > cap + 1e-9:
            return Decision("keep", reason=f"new price {fmt(new)} above chase cap {fmt(cap)}", slow=True)
        ok, why = self._margin_ok(m, new)
        if not ok:
            if self.p["abandon_unprofitable"]:
                return Decision("abandon", reason=why)
            return Decision("keep", reason=f"not repricing: {why}", slow=True)
        return Decision("reprice", self._buy_choice_at(new, cap, m, after_cancel=True),
                        f"outbid ({fmt(m.bid)} > {fmt(order.price)}) -> {fmt(new)}")

    # ------------------------------------------------------------ sell
    def sell_choice(self, m: Market, ctx: Ctx) -> PriceChoice:
        price = self._sell_price(m)
        floor = self._floor(m, ctx)
        if price is None:
            price = floor if floor is not None else (round((m.bid or 0) * 1.05, 1) or None)
            if not price:
                raise ValueError("no sell offers and no cost basis to price against")
            return PriceChoice(custom=price)
        if floor is not None and price < floor:
            return PriceChoice(custom=floor)  # list at the floor and wait
        return self._sell_choice_at(price, floor, m)

    def sell_reprice(self, m: Market, offer: ActiveSell, ctx: Ctx) -> Decision:
        undercut = m.ask is not None and m.ask < offer.price - 1e-9
        new = self._sell_price(m)
        if new is None:
            return Decision("keep", reason="no book")
        floor = self._floor(m, ctx)
        if not undercut:
            if new > offer.price + 1e-9 and self._overbid(offer.price, new):
                return Decision("reprice", self._sell_choice_at(new, floor, m, after_cancel=True),
                                f"below the next offer ({fmt(m.ask)}) by too much -> {fmt(new)}")
            if self.p["only_reprice_when_outbid"]:
                return Decision("keep", reason=f"still best offer at {fmt(offer.price)} (next {fmt(m.ask)})")
        if floor is not None and new < floor:
            loss_after = float(self.p["allow_loss_after_min"]) * 60
            if loss_after > 0 and ctx.now - offer.placed_at >= loss_after:
                return Decision("reprice", PriceChoice(custom=new), f"undercut; below floor {fmt(floor)} but loss allowed now")
            if abs(offer.price - floor) < 0.05:
                return Decision("keep", reason=f"undercut to {fmt(m.ask)} but already at floor {fmt(floor)}",
                                slow=True)
            return Decision("reprice", PriceChoice(custom=floor), f"undercut; moving to floor {fmt(floor)}")
        return Decision("reprice", self._sell_choice_at(new, floor, m, after_cancel=True),
                        f"undercut ({fmt(m.ask)} < {fmt(offer.price)}) -> {fmt(new)}")


class MarginGuardedFlip(TopOrderFlip):
    key = "margin_guarded_flip"
    name = "Margin-Guarded Flip"
    description = ("Same mechanics, stricter: needs at least 1% margin after tax, chases at most 2%, "
                   "abandons a buy when the spread closes, and uses half the purse per order.")
    params = [p for p in COMMON]

    def __init__(self, **overrides):
        defaults = {"min_margin_pct": 1.0, "max_chase_pct": 2.0, "abandon_unprofitable": True, "budget_fraction": 0.5}
        super().__init__(**{**defaults, **overrides})


class PipelinedFlip(TopOrderFlip):
    key = "pipelined_flip"
    name = "Pipelined Flip"
    description = ("Keeps buying while previous items are still listed: a new buy order goes up as soon as the "
                   "last one is filled and listed. Highest throughput, uses more order slots.")
    pipelined = True

    def __init__(self, **overrides):
        defaults = {"budget_fraction": 0.5}
        super().__init__(**{**defaults, **overrides})


class PatientSpread(TopOrderFlip):
    key = "patient_spread"
    name = "Patient Spread"
    description = ("Bids and asks a fraction inside the spread instead of a single 0.1, and reprices only every "
                   "3 minutes: fewer actions and cooldowns, more margin per item, slower fills.")
    params = COMMON + [Param("spread_fraction", "Step into the spread (fraction)", 0.1, "float", 0.0, 0.5)]

    def __init__(self, **overrides):
        defaults = {"reprice_after_s": 180, "use_presets": False, "min_margin_pct": 0.5}
        super().__init__(**{**defaults, **overrides})

    def _step(self, m: Market) -> float:
        sp = m.product.spread or 0.0
        return max(TICK, round(sp * float(self.p["spread_fraction"]), 1))

    def _buy_price(self, m: Market) -> float | None:
        return None if m.bid is None else round(m.bid + self._step(m), 1)

    def _sell_price(self, m: Market) -> float | None:
        return None if m.ask is None else round(m.ask - self._step(m), 1)


STRATEGIES: dict[str, type[Strategy]] = {
    s.key: s for s in (TopOrderFlip, MarginGuardedFlip, PipelinedFlip, PatientSpread)
}


def create(key: str, **params) -> Strategy:
    if key not in STRATEGIES:
        raise KeyError(f"unknown strategy {key!r}; choose from {list(STRATEGIES)}")
    return STRATEGIES[key](**params)
