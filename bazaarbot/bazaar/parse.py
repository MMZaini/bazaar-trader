"""Pure parsers: bridge state JSON -> typed bazaar data. No I/O, so they are unit-tested on fixtures."""

from __future__ import annotations

import re

from dataclasses import dataclass, field
from enum import Enum

from ..text import clean, norm, parse_number
from .strings import Strings


class Screen(Enum):
    NONE = "none"
    SIGN = "sign"
    MAIN = "main"
    SEARCH = "search"
    PRODUCT = "product"
    BUY_AMOUNT = "buy_amount"
    BUY_PRICE = "buy_price"
    BUY_CONFIRM = "buy_confirm"
    SELL_AMOUNT = "sell_amount"
    SELL_PRICE = "sell_price"
    SELL_CONFIRM = "sell_confirm"
    ORDERS = "orders"
    ORDER_OPTIONS = "order_options"
    OTHER_CONTAINER = "other_container"
    OTHER = "other"


@dataclass
class Slot:
    i: int
    name: str
    lore: list[str]
    item_id: str
    count: int
    sbid: str | None = None

    @classmethod
    def from_json(cls, o: dict) -> "Slot":
        return cls(i=o["i"], name=clean(o.get("name")), lore=[clean(x) for x in o.get("lore", [])],
                   item_id=o.get("id", ""), count=o.get("count", 1), sbid=o.get("sbid"))


@dataclass
class View:
    """A parsed bridge snapshot."""
    raw: dict
    screen: Screen
    title: str
    container_id: int | None
    slots: list[Slot]
    size: int = 0                # non-player slots of the open container

    @property
    def loaded(self) -> bool:
        """A container's title arrives before its items: true once at least one of its own slots has an item."""
        if self.screen in (Screen.NONE, Screen.SIGN, Screen.OTHER):
            return True
        return any(s.i < self.size and s.item_id not in ("", "minecraft:air") for s in self.slots)

    def find(self, name: str, exact: bool = True) -> Slot | None:
        want = norm(name)
        for s in self.slots:
            n = norm(s.name)
            if (n == want) if exact else (want in n):
                return s
        return None

    def has(self, name: str, exact: bool = True) -> bool:
        return self.find(name, exact) is not None

    @property
    def own_slots(self) -> list[Slot]:
        """The menu's slots, without the player's inventory below it."""
        return [s for s in self.slots if s.i < self.size] if self.size else self.slots

    @property
    def sign_lines(self) -> list[str]:
        return [clean(x) for x in (self.raw.get("sign") or {}).get("lines", [])]

    @property
    def inventory(self) -> dict:
        return self.raw.get("inventory") or {"items": [], "free": 0, "size": 36}


def classify(raw: dict, strings: Strings) -> Screen:
    sc = raw.get("screen") or {}
    kind = sc.get("type")
    if kind == "none":
        return Screen.NONE
    if kind == "sign":
        return Screen.SIGN
    if kind != "container":
        return Screen.OTHER
    title = clean(sc.get("title"))
    for key, screen in (
        ("buy_confirm", Screen.BUY_CONFIRM),
        ("sell_confirm", Screen.SELL_CONFIRM),
        ("buy_amount", Screen.BUY_AMOUNT),
        ("buy_price", Screen.BUY_PRICE),
        ("sell_amount", Screen.SELL_AMOUNT),
        ("sell_price", Screen.SELL_PRICE),
        ("order_options", Screen.ORDER_OPTIONS),
        ("orders", Screen.ORDERS),
    ):
        if strings.rx("titles", key).search(title):
            return screen
    names = {norm(s.get("name")) for s in (raw.get("container") or {}).get("slots", [])}
    if norm(strings.button("create_buy")) in names and norm(strings.button("create_sell")) in names:
        return Screen.PRODUCT
    if strings.rx("titles", "search").search(title):
        return Screen.SEARCH
    if strings.rx("titles", "main").search(title) or norm(strings.button("manage_orders")) in names and norm(strings.button("search")) in names:
        return Screen.MAIN
    return Screen.OTHER_CONTAINER


def view(raw: dict, strings: Strings) -> View:
    sc = raw.get("screen") or {}
    slots = [Slot.from_json(o) for o in (raw.get("container") or {}).get("slots", [])]
    size = int((raw.get("container") or {}).get("size") or 0)
    return View(raw=raw, screen=classify(raw, strings), title=clean(sc.get("title")),
                container_id=sc.get("containerId"), slots=slots, size=size)


# --------------------------------------------------------------------------- product page

@dataclass
class BookLevel:
    price: float
    qty: int
    orders: int


@dataclass
class Product:
    name: str
    instant_buy: float | None = None   # "Buy Instantly" price per unit  (~ lowest sell offer)
    instant_sell: float | None = None  # "Sell Instantly" price per unit (~ highest buy order)
    tax: float | None = None           # fraction, e.g. 0.0125
    bids: list[BookLevel] = field(default_factory=list)  # buy orders, best (highest) first
    asks: list[BookLevel] = field(default_factory=list)  # sell offers, best (lowest) first
    inventory_qty: int | None = None
    sbid: str | None = None            # the product id on the page's icon

    @property
    def best_bid(self) -> float | None:
        return self.bids[0].price if self.bids else self.instant_sell

    @property
    def best_ask(self) -> float | None:
        return self.asks[0].price if self.asks else self.instant_buy

    @property
    def spread(self) -> float | None:
        if self.best_bid is None or self.best_ask is None:
            return None
        return self.best_ask - self.best_bid


def _book(lore: list[str], strings: Strings) -> tuple[str | None, list[BookLevel]]:
    side: str | None = None
    levels: list[BookLevel] = []
    line_rx = strings.rx("lore", "book_line")
    for ln in lore:
        if strings.rx("lore", "book_header_bids").search(ln):
            side = "bids"
            continue
        if strings.rx("lore", "book_header_asks").search(ln):
            side = "asks"
            continue
        if side:
            m = line_rx.search(ln)
            if m:
                levels.append(BookLevel(price=parse_number(m["price"]) or 0.0, qty=int(parse_number(m["qty"]) or 0),
                                        orders=int(parse_number(m["n"]) or 0)))
    return side, levels


def _search(lore: list[str], pattern):
    """First match of ``pattern`` in a lore line, else in the lore joined into one line: the server wraps long
    lines at a fixed width, so a big number can push its unit onto the next line (live: "You will be refunded
    32,4xx,xxx" / "coins from 20,887x missing items." on a 33M order, while 800.0 coins fits on one line)."""
    for ln in lore:
        m = pattern.search(ln)
        if m:
            return m
    return pattern.search(" ".join(ln.strip() for ln in lore)) if len(lore) > 1 else None


def _first(lore: list[str], pattern, group: str) -> float | None:
    m = _search(lore, pattern)
    return parse_number(m[group]) if m else None


def parse_product(v: View, strings: Strings) -> Product:
    p = Product(name="")
    # the product icon: a slot that is none of the known buttons (Hypixel puts it in slot 13)
    known = {norm(x) for x in strings.buttons.values()}
    icon = next((s for s in v.slots if s.i == 13 and norm(s.name) not in known), None)
    if icon:
        p.name, p.sbid = icon.name, icon.sbid
    ppu = strings.rx("lore", "price_per_unit")
    for key, attr in (("buy_instantly", "instant_buy"), ("sell_instantly", "instant_sell")):
        s = v.find(strings.button(key))
        if s:
            setattr(p, attr, _first(s.lore, ppu, "price"))
    si = v.find(strings.button("sell_instantly"))
    if si:
        t = _first(si.lore, strings.rx("lore", "tax"), "tax")
        p.tax = None if t is None else t / 100.0
        q = _first(si.lore, strings.rx("lore", "inventory_count"), "qty")
        p.inventory_qty = None if q is None else int(q)
    for key in ("create_buy", "create_sell"):
        s = v.find(strings.button(key))
        if not s:
            continue
        side, levels = _book(s.lore, strings)
        if side == "bids" and levels:
            p.bids = sorted(levels, key=lambda b: -b.price)
        elif side == "asks" and levels:
            p.asks = sorted(levels, key=lambda b: b.price)
    return p


def preset_price(v: View, button_name: str, strings: Strings) -> float | None:
    """Price per unit shown in a price-preset button's lore (e.g. 'Top Order +0.1')."""
    s = v.find(button_name)
    return _first(s.lore, strings.rx("lore", "price_per_unit"), "price") if s else None


def max_amount(v: View, strings: Strings) -> int | None:
    """The most items one order can have, as the amount menu says ("Buy up to 71,680x.")."""
    s = v.find(strings.button("custom_amount"))
    n = _first(s.lore, strings.rx("lore", "max_amount"), "qty") if s else None
    return int(n) if n else None


# --------------------------------------------------------------------------- confirm screens

@dataclass
class ConfirmInfo:
    unit_price: float | None
    qty: int | None
    total: float | None          # buy: total price
    lore: list[str]
    earn: float | None = None    # sell: "You earn" (after tax)

    @property
    def tax(self) -> float | None:
        """Exact tax fraction implied by a sell confirm screen (the displayed % is rounded)."""
        if self.earn is None or not self.unit_price or not self.qty:
            return None
        gross = self.unit_price * self.qty
        return None if gross <= 0 else max(0.0, min(0.2, 1 - self.earn / gross))


def parse_confirm(v: View, button_name: str, strings: Strings) -> ConfirmInfo | None:
    s = v.find(button_name)
    if not s:
        return None
    unit = _first(s.lore, strings.rx("lore", "price_per_unit"), "price")
    total = _first(s.lore, strings.rx("lore", "total_price"), "total")
    qty = _first(s.lore, strings.rx("lore", "confirm_amount"), "qty")
    earn = _first(s.lore, strings.rx("lore", "earn"), "coins")
    return ConfirmInfo(unit_price=unit, qty=None if qty is None else int(qty), total=total, lore=s.lore, earn=earn)


@dataclass
class OptionsInfo:
    """What the Order options -> Cancel Order button says it will refund."""
    refund_coins: float | None   # buy order: coins for the unfilled part
    missing_items: int | None    # buy order: unfilled quantity
    refund_items: int | None     # sell offer: unsold quantity


def parse_options(v: View, strings: Strings) -> OptionsInfo | None:
    s = v.find(strings.button("cancel_order"))
    if not s:
        return None
    mi = _first(s.lore, strings.rx("lore", "missing_items"), "qty")
    ri = _first(s.lore, strings.rx("lore", "refund_items"), "qty")
    return OptionsInfo(refund_coins=_first(s.lore, strings.rx("lore", "refund_coins"), "coins"),
                       missing_items=None if mi is None else int(mi), refund_items=None if ri is None else int(ri))


# --------------------------------------------------------------------------- orders screen

@dataclass
class OrderTile:
    slot: int
    side: str            # "BUY" | "SELL"
    item: str
    amount: int | None
    price: float | None
    filled: float | None
    claim_items: int
    claim_coins: float
    expired: bool
    lore: list[str]
    sbid: str | None = None      # the product id
    filled_exact: bool = True    # False when the lore abbreviates the count ("1.1k"): only approximate then

    @property
    def claimable(self) -> bool:
        return self.claim_items > 0 or self.claim_coins > 0

    @property
    def fully_filled(self) -> bool:
        return self.amount is not None and self.filled is not None and self.filled >= self.amount


def parse_orders(v: View, strings: Strings) -> list[OrderTile]:
    out: list[OrderTile] = []
    name_rx = strings.rx("lore", "order_tile_name")
    for s in v.slots:
        m = name_rx.match(s.name)
        if not m:
            continue
        amount = _first(s.lore, strings.rx("lore", "order_amount"), "qty")
        filled_m = _search(s.lore, strings.rx("lore", "filled"))
        out.append(OrderTile(
            slot=s.i,
            side=m["side"].upper(),
            item=m["item"].strip(),
            amount=None if amount is None else int(amount),
            price=_first(s.lore, strings.rx("lore", "price_per_unit"), "price"),
            filled=parse_number(filled_m["done"]) if filled_m else 0.0,
            claim_items=int(_first(s.lore, strings.rx("lore", "to_claim_items"), "qty") or 0),
            claim_coins=float(_first(s.lore, strings.rx("lore", "to_claim_coins"), "coins") or 0.0),
            expired=any(strings.rx("lore", "expired").search(ln) for ln in s.lore),
            lore=s.lore,
            sbid=s.sbid,
            filled_exact=not (filled_m and re.search(r"[kKmMbB]", filled_m["done"])),
        ))
    return out


# --------------------------------------------------------------------------- misc

def parse_purse(sidebar: dict, strings: Strings) -> float | None:
    for ln in sidebar.get("lines", []):
        m = strings.rx("lore", "purse").search(clean(ln))
        if m:
            return parse_number(m["coins"])
    return None


def _held(raw_or_view: dict | View, item_name: str, sbid: str | None) -> tuple[dict, list[dict]]:
    """The inventory, and the stacks of the item in it."""
    inv = raw_or_view.inventory if isinstance(raw_or_view, View) else (raw_or_view.get("inventory") or {})
    want = norm(item_name)
    return inv, [it for it in inv.get("items", [])
                 if (sbid and it.get("sbid") == sbid) or norm(it.get("name")) == want]


def inventory_count(raw_or_view: dict | View, item_name: str, sbid: str | None = None) -> int:
    return sum(int(it.get("count", 0)) for it in _held(raw_or_view, item_name, sbid)[1])


def stack_size(raw_or_view: dict | View, item_name: str, sbid: str | None = None) -> int | None:
    """How many of the item fit in a slot, from one in the inventory (None: there is none)."""
    return next((int(it["max"]) for it in _held(raw_or_view, item_name, sbid)[1] if it.get("max")), None)


def inventory_capacity(raw_or_view: dict | View, item_name: str, sbid: str | None = None, stack: int = 64) -> int:
    """How many more of this item fit: empty slots x stack size + room left in partial stacks. ``stack`` is used
    while there is none of it in the inventory to tell."""
    inv, held = _held(raw_or_view, item_name, sbid)
    stack = stack_size(raw_or_view, item_name, sbid) or stack
    return int(inv.get("free", 0)) * stack + sum(max(0, stack - int(it.get("count", 0))) for it in held)
