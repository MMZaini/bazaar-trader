"""A bazaar to test against without Minecraft: it answers like the mod does (tests/fixtures/screens.json holds the
recorded menus it copies), sells every product of the item list, and keeps orders, inventory and purse.

It stands in for ``Bridge``: the real BazaarClient and the real Engine run on top of it, on its clock (``patched``).
"""

from __future__ import annotations

import contextlib
import math
import sys
import time as real_time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bazaarbot import catalog  # noqa: E402
from bazaarbot.bazaar import client as client_module  # noqa: E402
from bazaarbot.bridge import BridgeError  # noqa: E402
from bazaarbot.engine import core as core_module  # noqa: E402

TAX = 0.0125
RESULTS = [r * 9 + c for r in range(1, 5) for c in range(2, 8)]     # where the menus put products: 24 to a page


class Clock:
    """Stands in for the ``time`` module: sleeping takes no time."""

    def __init__(self):
        self.t = real_time.time()

    def time(self) -> float:
        return self.t

    perf_counter = monotonic = time

    def sleep(self, s: float) -> None:
        self.t += max(0.0, s)

    def __getattr__(self, name):
        return getattr(real_time, name)


@contextlib.contextmanager
def patched(clock: Clock):
    mods = (client_module, core_module)
    for m in mods:
        m.time = clock
    try:
        yield clock
    finally:
        for m in mods:
            m.time = real_time


def shown(item: catalog.Item) -> str:
    """The name as the game may show it: coloured, gemstones with an icon or a symbol in front."""
    if item.name.endswith("Gemstone"):
        return (" " if "Onyx" in item.name else "§c❤ ") + item.name
    return "§9" + item.name


class FakeServer:
    connected, features, hello = True, [], {"version": "test"}

    def __init__(self, items: list[catalog.Item], purse: float = 1e9, clock: Clock | None = None,
                 stacks: dict[str, int] | None = None, sold: set[str] | None = None, reverse: bool = False):
        self.clock = clock or Clock()
        self.items = {i.id: i for i in items if sold is None or i.id in sold}
        self.stacks = stacks or {}                      # real stack sizes, where the list is wrong
        self.reverse = reverse                          # the order of the search results
        self.purse = purse
        self.slots: list[list | None] = [None] * 36     # the inventory: [product id, count]
        self.orders: list[dict] = []
        self.chat: list[dict] = []
        self.commands: list[str] = []
        self.bid, self.ask = 1000.0, 1200.0             # of every product
        self.screen: dict | None = None
        self.cid = 0
        self.new: dict = {}                             # the order being set up
        self.sign_for = None

    # ---- the Bridge methods the client and the engine use
    def connect(self):
        return self

    def close(self):
        pass

    def add_listener(self, fn):
        self.listener = fn

    def ping(self):
        return {"inGame": True}

    def chat_seq(self):
        return len(self.chat)

    def chat_after(self, seq):
        return self.chat[seq:]

    def sidebar(self):
        return {"lines": [f"Purse: {self.purse:,.1f}"]}

    def wait_for(self, check, timeout, poll=0.25):
        end = self.clock.t + timeout
        while True:
            r = check()
            if r:
                return r
            if self.clock.t >= end:
                raise TimeoutError("condition not met in time")
            self.clock.sleep(poll)

    def state(self, lore=True, inv=True):
        out: dict = {"screen": {"type": "none"}, "inventory": {
            "free": sum(1 for s in self.slots if s is None), "size": 36,
            "items": [{"name": shown(self.items[s[0]]), "sbid": s[0], "count": s[1], "max": self.stack(s[0])}
                      for s in self.slots if s]}}
        if self.sign_for:
            out["screen"] = {"type": "sign"}
        elif self.screen:
            out["screen"] = {"type": "container", "title": self.screen["title"], "containerId": self.cid}
            # (the player's own slots follow the menu's, as in the game)
            below = [{"i": self.screen["size"] + n, "name": shown(self.items[s[0]]), "sbid": s[0], "id": "minecraft:paper",
                      "lore": [], "count": s[1]} for n, s in enumerate(self.slots) if s]
            out["container"] = {"size": self.screen["size"], "slots": list(self.screen["slots"].values()) + below}
        return out

    def command(self, text):
        self.commands.append(text)
        cmd, _, query = text.partition(" ")
        assert cmd == "bz" and not self.screen and len(text) <= 256 and text.isprintable() and "§" not in text
        self.search(query) if query else self.main()

    def request(self, op, **_kw):
        assert op == "interact"
        self.main()

    def sign(self, text, line=0):
        assert self.sign_for and len(text) <= 384
        fn, self.sign_for = self.sign_for, None
        fn(text)

    def close_screen(self):
        self.screen = self.sign_for = None

    def click(self, slot, *, name=None, exact=False, container_id=None, button=0, **_kw):
        if container_id != self.cid or not self.screen:
            raise BridgeError("guard: container changed")
        s = self.screen["slots"].get(slot)
        if s is None or catalog.clean(s["name"]) != catalog.clean(name):
            raise BridgeError(f"guard: slot {slot} isn't {name!r}")
        s["do"](button)

    # ---- menus
    def stack(self, pid):
        return self.stacks.get(pid, self.items[pid].stack)

    def show(self, title, rows, slots):
        """``slots``: slot -> (name, lore, product id, what a click does)."""
        self.cid += 1
        self.sign_for = None
        self.screen = {"title": title[:32], "size": rows * 9, "slots": {
            i: {"i": i, "name": n, "lore": lo, "sbid": pid, "id": "minecraft:paper", "count": 1,
                "do": do or (lambda _b: None)} for i, (n, lo, pid, do) in slots.items()}}

    def _frame(self, back):
        cats = {i * 9: (n, ["Category"], None, None)
                for i, n in enumerate(("Farming", "Mining", "Combat", "Woods & Fishes", "Oddities"))}
        return {**cats, 45: ("Search", ["Find products by name!"], None, lambda _b: self.ask_text(self.search)),
                49: (back, [], None, lambda _b: self.main()),
                50: ("Manage Orders", [], None, lambda _b: self.show_orders())}

    def ask_text(self, fn):
        self.sign_for = fn

    def main(self):
        self.show("Bazaar ➜ Mining", 6, {**self._frame("Close"), 11: ("Cobblestone", ["2 products"], "COBBLESTONE", None),
                                         30: ("Ice", ["5 products"], "ICE", None)})

    def search(self, query):
        hits = sorted((i for i in self.items.values() if query.lower() in i.name.lower()),
                      key=lambda i: (i.name, i.id), reverse=self.reverse)
        self.show(f'Bazaar ➜ "{query}"', 6, {**self._frame("Go Back"), **{
            at: (shown(i), ["Rare commodity"], i.id, lambda _b, i=i: self.product(i))
            for at, i in zip(RESULTS, hits)}})

    def held(self, pid):
        return sum(s[1] for s in self.slots if s and s[0] == pid)

    def best(self, pid):
        """(best buy order, best sell offer) of ``pid``, ours included."""
        ours = [o for o in self.orders if o["pid"] == pid and o["filled"] < o["amount"]]
        return (max([self.bid] + [o["price"] for o in ours if o["side"] == "BUY"]),
                min([self.ask] + [o["price"] for o in ours if o["side"] == "SELL"]))

    def product(self, item):
        pid, n = item.id, self.held(item.id)
        bid, ask = self.best(pid)
        self.show(f"Oddities ➜ {item.name}", 4, {
            10: ("Buy Instantly", [f"Price per unit: {ask:,.1f} coins"], None, None),
            11: ("Sell Instantly", [f"Inventory: {n:,} items" if n else "Inventory: None!", "",
                                    f"Price per unit: {bid:,.1f} coins", "Current tax: 1.25%"], None, None),
            13: (shown(item), ["RARE"], pid, None),
            15: ("Create Buy Order", ["Top Orders:", f"- {bid:,.1f} coins each | 800x in 1 order"], None,
                 lambda _b: self.amount(item)),
            16: ("Create Sell Offer", ["Top Offers:", f"- {ask:,.1f} coins each | 468x from 1 offer"], None,
                 (lambda _b: self.price(item, "SELL", self.held(pid))) if n else None),
            30: ("Go Back", ["To Oddities"], None, lambda _b: self.main()),
            32: ("Manage Orders", [], None, lambda _b: self.show_orders())})

    def amount(self, item):
        most = 256 if self.stack(item.id) == 1 else 71680

        def typed(text):
            assert 0 < int(text) <= most, f"{text} of {item.name}, the server takes {most}"
            self.price(item, "BUY", int(text))
        self.show("How many do you want?", 4, {
            16: ("Custom Amount", ["Buy Order Quantity", "", f"Buy up to {most:,}x."], None,
                 lambda _b: self.ask_text(typed))})

    def price(self, item, side, qty):
        bid, ask = self.best(item.id)
        buy = side == "BUY"
        best = round(bid + 0.1 if buy else ask - 0.1, 1)
        self.show("How much do you want to pay?" if buy else "At what price are you selling?", 4, {
            12: ("Top Order +0.1" if buy else "Best Offer -0.1", [f"Unit price: {best:,.1f} coins"], item.id,
                 lambda _b: self.confirm(item, side, qty, best)),
            16: ("Custom Price", [], None, lambda _b: self.ask_text(
                lambda text: self.confirm(item, side, qty, float(text))))})

    def confirm(self, item, side, qty, price):
        total = round(price * qty, 1)
        earn = round(total * (1 - TAX), 1)
        lore = ([f"Price per unit: {price:,.1f} coins", "", f"Order: {qty:,}x {item.name}", f"Total price: {total:,.1f} coins"]
                if side == "BUY" else
                [f"Price per unit: {price:,.1f} coins", "", f"Selling: {qty:,}x {item.name}", f"You earn: {earn:,.1f} coins"])
        self.show("Confirm Buy Order" if side == "BUY" else "Confirm Sell Offer", 4, {
            13: ("Buy Order" if side == "BUY" else "Sell Offer", lore, item.id,
                 lambda _b: self.submit(item, side, qty, price, total, earn))})

    def submit(self, item, side, qty, price, total, earn):
        if side == "BUY":
            assert self.purse >= total
            self.purse -= total
        else:
            assert self.held(item.id) == qty
            self.slots = [None if s and s[0] == item.id else s for s in self.slots]
        self.orders.append({"pid": item.id, "side": side, "price": price, "amount": qty, "filled": 0, "claimed": 0})
        self.screen = None
        self.say(f"{'Buy Order' if side == 'BUY' else 'Sell Offer'} Setup! {qty:,}x {item.name} for "
                 f"{total if side == 'BUY' else earn:,.1f} coins.")

    def show_orders(self):
        slots, at = {}, {"SELL": 10, "BUY": 19}
        for o in self.orders:
            left = o["filled"] - o["claimed"]
            lore = [f"{'Order' if o['side'] == 'BUY' else 'Offer'} amount: {o['amount']:,}x"]
            lore += [f"Filled: {o['filled']:,}/{o['amount']:,}"] if o["filled"] else []
            lore += ["", f"Price per unit: {o['price']:,.1f} coins", ""]
            if left:
                lore.append(f"You have {left:,} items to claim!" if o["side"] == "BUY" else
                            f"You have {left * o['price'] * (1 - TAX):,.1f} coins to claim!")
            slots[at[o["side"]]] = (f"§a§l{o['side']} {shown(self.items[o['pid']])}", lore, o["pid"],
                                    lambda b, o=o: self.claim(o) if b == 0 and o["filled"] > o["claimed"] else
                                    self.options(o))
            at[o["side"]] += 1
        self.show("Your Bazaar Orders", 4, {**slots, 30: ("Go Back", [], None, lambda _b: self.main()),
                                            32: ("Claim All Coins", [], None, None)})

    def claim(self, o):
        item, n = self.items[o["pid"]], o["filled"] - o["claimed"]
        if o["side"] == "BUY":
            n = self.give(o["pid"], n)
            if n:
                self.say(f"Claimed {n:,}x {item.name} worth {n * o['price']:,.1f} coins bought for {o['price']:,.1f} each!")
            if o["claimed"] + n < o["filled"]:
                self.say("You don't have the space required to claim that!")
        else:
            coins = round(n * o["price"] * (1 - TAX), 1)
            self.purse += coins
            self.say(f"Claimed {coins:,.1f} coins from selling {n:,}x {item.name} at {o['price']:,.1f} each!")
        o["claimed"] += n
        if o["claimed"] >= o["amount"]:
            self.orders.remove(o)
        self.show_orders()

    def options(self, o):
        left = o["amount"] - o["filled"]

        def cancel(_b):
            self.orders.remove(o)
            if o["side"] == "BUY":
                self.purse += left * o["price"]
                self.say(f"Cancelled! Refunded {left * o['price']:,.1f} coins from cancelling Buy Order!")
            else:
                assert self.give(o["pid"], left) == left, "no room for the items of a cancelled offer"
                self.say(f"Cancelled! Refunded {left:,}x {self.items[o['pid']].name} from cancelling Sell Offer!")
            self.show_orders()
        self.show("Order options", 4, {
            11: ("Cancel Order", [f"You will be refunded {left * o['price']:,.1f} coins", f"from {left:,}x missing items."]
                 if o["side"] == "BUY" else [f"You will be refunded {left:,}x items."], None, cancel),
            30: ("Go Back", [], None, lambda _b: self.show_orders())})

    # ---- the world
    def say(self, text):
        self.chat.append({"seq": len(self.chat) + 1, "text": "[Bazaar] " + text, "t": self.clock.t * 1000})
        if getattr(self, "listener", None):
            self.listener({"event": "chat", "data": self.chat[-1]})

    def give(self, pid, n):
        """Put up to ``n`` of ``pid`` into the inventory; how many fit."""
        size, left = self.stack(pid), n
        for s in self.slots:
            if s and s[0] == pid and left:
                k = min(size - s[1], left)
                s[1] += k
                left -= k
        for i, s in enumerate(self.slots):
            if s is None and left:
                self.slots[i] = [pid, min(size, left)]
                left -= self.slots[i][1]
        return n - left

    def fill(self, part: float = 1.0):
        """The market trades with our orders: ``part`` of what is left of each."""
        for o in self.orders:
            n = math.ceil((o["amount"] - o["filled"]) * part)
            if n:
                o["filled"] += n
                if o["filled"] == o["amount"]:
                    self.say(f"Your {'Buy Order' if o['side'] == 'BUY' else 'Sell Offer'} for {o['amount']:,}x "
                             f"{self.items[o['pid']].name} was filled!")
