"""Parser + strategy tests on sanitized Bazaar menus (tests/fixtures/screens.json).

Run: python -m pytest tests   (or: python tests/test_parse.py)
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bazaarbot.bazaar import parse  # noqa: E402
from bazaarbot.bazaar.parse import BookLevel, Product, Screen  # noqa: E402
from bazaarbot.bazaar.strings import Strings  # noqa: E402
from bazaarbot.strategies import ActiveBuy, ActiveSell, Ctx, Market, create  # noqa: E402

S = Strings()
FIX = json.loads((Path(__file__).parent / "fixtures" / "screens.json").read_text(encoding="utf-8"))


def v(key: str) -> parse.View:
    return parse.view(FIX[key], S)


def test_classify_every_screen():
    expect = {
        "main": Screen.MAIN, "search": Screen.SEARCH, "product": Screen.PRODUCT, "product_inv": Screen.PRODUCT,
        "buy_amount": Screen.BUY_AMOUNT, "buy_price": Screen.BUY_PRICE, "buy_confirm": Screen.BUY_CONFIRM,
        "sell_price": Screen.SELL_PRICE, "sell_confirm": Screen.SELL_CONFIRM, "orders_empty": Screen.ORDERS,
        "order_options_buy": Screen.ORDER_OPTIONS, "order_options_sell": Screen.ORDER_OPTIONS,
    }
    for key, screen in expect.items():
        assert v(key).screen == screen, key
        assert v(key).loaded, key


def test_product_book():
    p = parse.parse_product(v("product"), S)
    assert p.name == "Enchanted Mithril"
    assert p.best_bid and p.best_ask and p.best_bid < p.best_ask
    assert len(p.bids) == 7 and len(p.asks) == 7
    assert [b.price for b in p.bids] == sorted((b.price for b in p.bids), reverse=True)
    assert [a.price for a in p.asks] == sorted(a.price for a in p.asks)
    assert all(b.qty > 0 and b.orders > 0 for b in p.bids + p.asks)
    assert p.tax is None                       # no tax line while the inventory holds none
    q = parse.parse_product(v("product_inv"), S)
    assert abs(q.tax - 0.011) < 1e-9 and q.inventory_qty == 1


def test_presets_and_confirms():
    assert parse.preset_price(v("buy_price"), "Top Order +0.1", S) is not None
    assert parse.preset_price(v("sell_price"), "Best Offer -0.1", S) is not None
    c = parse.parse_confirm(v("buy_confirm"), "Buy Order", S)
    assert c.unit_price and c.qty and c.total and abs(c.total - c.unit_price * c.qty) < 0.11
    s = parse.parse_confirm(v("sell_confirm"), "Sell Offer", S)
    assert s.qty == 1 and s.earn and 0.0105 < s.tax < 0.0115


def test_order_tiles():
    t = parse.parse_orders(v("orders_BUYC"), S)[0]
    assert (t.side, t.amount, t.filled, t.claim_items, t.claimable, t.fully_filled) == ("BUY", 1, 1.0, 1, True, True)
    tiles = {x.side: x for x in parse.parse_orders(v("orders_BUY_SELLC"), S)}
    assert tiles["SELL"].claim_coins == 1726.2 and tiles["SELL"].claimable
    assert tiles["BUY"].amount == 160 and not tiles["BUY"].claimable and tiles["BUY"].filled == 0
    assert parse.parse_orders(v("orders_empty"), S) == []


def test_order_options():
    b = parse.parse_options(v("order_options_buy"), S)
    assert b.missing_items and b.refund_coins and b.refund_items is None
    s = parse.parse_options(v("order_options_sell"), S)
    assert s.refund_items == 1 and s.missing_items is None


def _market(own_bids=None, own_asks=None, purse=263233.0):
    p = Product(name="x", bids=[BookLevel(1527.2, 160, 1), BookLevel(1527.0, 7400, 2)],
                asks=[BookLevel(1745.8, 10, 1), BookLevel(1746.0, 3069, 1)])
    return Market(product=p, tax=0.01123, purse=purse, own_bids=own_bids or {}, own_asks=own_asks or {})


def test_market_excludes_own_orders():
    m = _market({1527.2: 160}, {1745.8: 10})
    assert m.bid == 1527.0 and m.ask == 1746.0
    assert not m.top_bid_is_competitor and not m.top_ask_is_competitor
    m2 = _market()
    assert m2.bid == 1527.2 and m2.top_bid_is_competitor



def test_market_own_orders_by_order_count():
    # our remaining quantity can be approximate; a level's order count is exact and decides
    p = Product(name="x", bids=[BookLevel(1527.2, 160, 1), BookLevel(1527.0, 7400, 2)],
                asks=[BookLevel(1745.8, 10, 1), BookLevel(1746.0, 3069, 1)])
    m = Market(product=p, tax=0.01123, purse=1e6, own_bids={1527.2: 100}, own_asks={1745.8: 4},
               own_bid_orders={1527.2: 1}, own_ask_orders={1745.8: 1})
    assert m.bid == 1527.0 and m.ask == 1746.0           # quantities disagree, but those levels are only ours
    m2 = Market(product=p, tax=0.01123, purse=1e6, own_bids={1527.0: 7400}, own_bid_orders={1527.0: 1})
    assert m2.bid == 1527.2                              # the top level isn't ours
    p3 = Product(name="x", bids=[BookLevel(1527.0, 7400, 2)])
    m3 = Market(product=p3, tax=0.01123, purse=1e6, own_bids={1527.0: 7400}, own_bid_orders={1527.0: 1})
    assert m3.bid == 1527.0                              # 2 orders there, 1 is ours: a competitor ties us

def test_buy_qty_is_the_affordable_maximum():
    s = create("top_order_flip")
    m = _market(purse=263233.0)
    q = s.buy_qty(m, 1527.1)
    assert q * 1527.1 <= 263233.0 - 1 and (q + 1) * 1527.1 > 263233.0 - 1
    assert create("top_order_flip", max_budget=0).buy_qty(m, 1527.1) == q      # 0 = no cap
    assert create("top_order_flip", max_qty=16).buy_qty(m, 1527.1) == 16


def test_reprice_decisions():
    s = create("top_order_flip")
    now = time.time()
    keep = s.buy_reprice(_market({1527.2: 160}), ActiveBuy(1527.2, 160, 160, 1527.2, now), Ctx(0, None, 0, now))
    assert keep.action == "keep"
    up = s.buy_reprice(_market(), ActiveBuy(1520.0, 160, 160, 1520.0, now), Ctx(0, None, 0, now))
    assert up.action == "reprice" and up.choice.expected == 1527.3
    sell = s.sell_choice(_market({}, {1745.8: 10}), Ctx(10, 1527.2, 10, now))
    assert sell.custom == 1745.9                     # never undercuts our own offer
    still = s.sell_reprice(_market({}, {1745.8: 10}), ActiveSell(1745.8, 10, now, 10), Ctx(0, 1527.2, 10, now))
    assert still.action == "keep"



class _FakeBridge:
    """Just enough bridge for claim accounting: a chat log and a sidebar purse."""
    def __init__(self, chat=(), purse=None):
        self.chat = [{"seq": i + 1, "text": t} for i, t in enumerate(chat)]
        self.purse = purse

    def chat_after(self, since):
        return [m for m in self.chat if m["seq"] > since]

    def sidebar(self):
        return {"lines": [] if self.purse is None else [f"Purse: {self.purse:,.1f}"]}


def test_sell_claim_coins_prefer_the_server_message():
    from bazaarbot.bazaar.client import BazaarClient
    from bazaarbot.bazaar.parse import OrderTile
    # the tile said 107,569 coins (64x) but 128x had sold by the click: the message is what was paid
    before = OrderTile(5, "SELL", "Enchanted Mithril", 1355, 1699.9, 64, 0, 107569.0, False, [])
    after = OrderTile(5, "SELL", "Enchanted Mithril", 1355, 1699.9, 192, 0, 107570.0, False, [])
    c = BazaarClient(_FakeBridge(["[Bazaar] Claiming order...", "[Bazaar] Claimed 215,139 coins from selling 128x "
                                  "Enchanted Mithril at 1,699.9 each!"]))
    assert c._claimed_coins(before, after, 0, None) == (215139.0, 128)
    # chat not live: the purse change, if it is plausible
    c = BazaarClient(_FakeBridge([], purse=1000.0 + 215139.0))
    assert c._claimed_coins(before, after, 0, 1000.0) == (215139.0, None)
    # no message and an implausible purse change: the tile delta is the last resort
    c = BazaarClient(_FakeBridge([], purse=1000.0))
    assert c._claimed_coins(before, None, 0, 1000.0) == (107569.0, None)


def test_lore_wrapped_by_a_big_number_still_parses():
    # live, 33M buy order: the server wraps at a fixed width, so "coins" moved to the next line and the refund
    # was missed (the run then ended for "not enough coins")
    import copy
    raw = copy.deepcopy(FIX["order_options_buy"])
    slot = next(x for x in raw["container"]["slots"] if x.get("name") == "Cancel Order")
    slot["lore"] = ["You will be refunded 32,437,511", "coins from 20,887x missing items."]
    b = parse.parse_options(parse.view(raw, S), S)
    assert b.refund_coins == 32_437_511 and b.missing_items == 20_887
    # a line that fits is still read on its own (no joining needed)
    b = parse.parse_options(v("order_options_buy"), S)
    assert b.refund_coins == 244_352 and b.missing_items == 160


def test_orders_and_search_match_items_with_icon_glyphs():
    import copy
    raw = copy.deepcopy(FIX["orders_BUY"])
    tile = next(x for x in raw["container"]["slots"] if str(x.get("name", "")).startswith("BUY "))
    tile["name"] = tile["name"].replace("BUY ", "BUY \ue007 ", 1)
    view = parse.view(raw, S)
    t = parse.parse_orders(view, S)[0]
    from bazaarbot.text import norm
    assert norm(t.item) == norm(tile["name"][4:].replace("\ue007 ", "", 1))
    raw = copy.deepcopy(FIX["search"])
    first = next(x for x in raw["container"]["slots"] if x.get("name") == "Enchanted Mithril")
    first["name"] = "\ue007 Enchanted Mithril"
    assert parse.view(raw, S).find("Enchanted Mithril") is not None


def test_a_book_side_with_a_single_order_or_offer_is_read():
    # live, Refined Tungsten: one sell offer is headed "Only Offer:" instead of "Top Offers:"
    lore = ["Refined Tungsten", "", "Only Offer:", "- 5,300,000.0 coins each | 8x from 1 offer", "",
            "None in inventory!"]
    side, levels = parse._book(lore, S)
    assert side == "asks" and [(x.price, x.qty, x.orders) for x in levels] == [(5_300_000.0, 8, 1)]
    side, levels = parse._book(["Refined Tungsten", "", "Only Order:",
                                "- 4,000,000.0 coins each | 1x in 1 order"], S)
    assert side == "bids" and [(x.price, x.qty, x.orders) for x in levels] == [(4_000_000.0, 1, 1)]


if __name__ == "__main__":
    n = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            n += 1
    print(f"{n} tests passed")
