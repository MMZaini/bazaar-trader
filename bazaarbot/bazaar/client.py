"""High-level bazaar operations on top of the bridge.

Design rules:
- Every click is guarded (containerId + exact slot name), so a GUI refresh can't redirect it.
- Every step waits for the *next* screen (a different container or screen kind), never on a timer.
- Flows that can be retried (navigation, reading) retry from a clean state; the final confirm click of an
  order is never retried blindly: if no confirmation arrives the caller must reconcile from the orders list.
"""

from __future__ import annotations

import contextlib
import functools
import re
import time
from dataclasses import dataclass
from typing import Callable, Iterable

from ..bridge import Bridge, BridgeError
from ..text import clean, norm, parse_number
from . import parse
from .parse import ConfirmInfo, OrderTile, Product, Screen, Slot, View  # noqa: F401
from .strings import Strings

BAZAAR_SCREENS = {
    Screen.MAIN, Screen.SEARCH, Screen.PRODUCT, Screen.BUY_AMOUNT, Screen.BUY_PRICE, Screen.BUY_CONFIRM,
    Screen.SELL_AMOUNT, Screen.SELL_PRICE, Screen.SELL_CONFIRM, Screen.ORDERS, Screen.ORDER_OPTIONS,
}


# --------------------------------------------------------------------------- errors

class BazaarError(Exception):
    """Base class. ``recoverable`` errors are retried by the engine after closing the GUI."""
    recoverable = True


class CooldownError(BazaarError):
    """The server refused because of its action cooldown; retry later."""


class NoSpaceError(BazaarError):
    """Not enough inventory space to claim."""


class CannotAffordError(BazaarError):
    pass


class OrderLimitError(BazaarError):
    pass


class DailyLimitError(BazaarError):
    recoverable = False


class CannotCancelError(BazaarError):
    """Cancelling refused (usually: goods still waiting to be claimed)."""


class PriceRejectedError(BazaarError):
    """The server refused the price: too far from the best order/offer ("isn't competitive enough")."""


class NavigationError(BazaarError):
    """Could not reach the expected screen / button."""


class VerifyError(BazaarError):
    """The confirm screen did not match what we intended to submit; nothing was submitted."""


class NotNearNpcError(BazaarError):
    """The Bazaar NPC is not in reach: the player must be moved back to it."""
    recoverable = False


class ScreenOpenError(BazaarError):
    """A screen the bot never closes (chat, the pause menu...) is open, so the NPC can't be right-clicked: the
    player has to close it."""
    recoverable = False


class ItemNotFoundError(BazaarError):
    """The bazaar's search doesn't list the item: this server doesn't sell it (or the first page of results, the only
    one the bot reads, doesn't show it)."""


class UnknownOutcomeError(BazaarError):
    """An order was submitted but no confirmation was seen: reconcile from the orders list."""


class Interrupted(BaseException):
    """Pause or stop was requested: the current step is abandoned at a safe point (before an action, never between
    an action and checking its result). A BaseException so that no ``except Exception`` can swallow it."""


class NotPlacedError(CooldownError):
    """The order was submitted but never appeared (no coins/items taken, no tile): almost always the server's
    order cooldown with the chat message missed. Handled like a cooldown: retry later."""


# --------------------------------------------------------------------------- data

@dataclass
class ClientConfig:
    item: str = "Enchanted Mithril"
    item_sbid: str | None = None        # its product id: the server's menus and items carry it too
    item_stack: int = 64                # how many fit in a slot, until one in the inventory tells
    open_method: str = "npc"            # "npc" (right-click the Bazaar NPC) or "command" (/bz)
    npc_name: str = "Bazaar"
    npc_reach: float = 4.5
    command: str = "bz"
    step_timeout: float = 6.0           # max wait for each GUI step
    button_timeout: float = 3.0         # max wait for a button to appear in an already-open menu
    chat_timeout: float = 6.0           # max wait for a chat confirmation
    claim_gap: float = 0.35             # spacing between claim clicks (fast claiming can get you kicked)
    order_options_button: int = 1       # mouse button that opens "Order options" on an order tile (1 = right)
    price_rel_tolerance: float = 0.02   # confirm-screen unit price vs expected
    price_decimals: int = 1


@dataclass
class PriceChoice:
    """How to price an order: a preset button (e.g. 'top_order_plus') or an exact custom price."""
    preset: str | None = None
    custom: float | None = None
    min_price: float | None = None      # refuse to submit below this (sell floor)
    max_price: float | None = None      # refuse to submit above this (buy cap)
    expected: float | None = None       # expected unit price, checked on the confirm screen
    fallback: float | None = None       # custom price to type if the preset button doesn't exist

    def describe(self) -> str:
        return f"custom {self.custom}" if self.custom is not None else f"preset {self.preset} (~{self.expected})"


@dataclass
class Placed:
    side: str
    qty: int
    unit_price: float
    total: float | None          # buy: coins escrowed; sell: coins we will earn after tax
    chat: str
    proof: str = ""              # chat | purse | inventory | tile
    net_each: float | None = None  # sell: coins per item after tax


@dataclass
class ClaimResult:
    side: str
    items: int = 0               # buy: items that arrived in the inventory
    coins: float = 0.0           # sell: coins claimed
    no_space: bool = False       # buy: items left behind because the inventory is full
    before: "OrderTile | None" = None
    after: "OrderTile | None" = None   # the same order after the claim (None = gone)
    chat: list = None  # type: ignore[assignment]
    sold: int | None = None      # sell: items the claim paid for (from the server's message; None = unknown)


@dataclass
class CancelResult:
    side: str
    refund_coins: float | None   # buy: coins refunded for the unfilled part
    qty: int | None              # buy: unfilled quantity; sell: unsold items returned
    chat: str = ""


@dataclass
class ChatHit:
    key: str
    match: re.Match
    text: str
    seq: int

    def num(self, group: str) -> float | None:
        try:
            return parse_number(self.match[group])
        except (IndexError, KeyError):
            return None


# --------------------------------------------------------------------------- client

def _timed(name: str):
    """Add the call's duration to ``client.steps[name]`` ([calls, seconds]) while the engine records a check.
    Spans nest (open_product includes open_bazaar), so they are read per step, not summed."""
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(self, *a, **k):
            steps = self.steps
            if steps is None:
                return fn(self, *a, **k)
            t0 = time.perf_counter()
            try:
                return fn(self, *a, **k)
            finally:
                n, secs = steps.get(name, (0, 0.0))
                steps[name] = (n + 1, secs + time.perf_counter() - t0)
        return wrapper
    return deco


class BazaarClient:
    def __init__(self, bridge: Bridge, strings: Strings | None = None, cfg: ClientConfig | None = None,
                 log: Callable[[str], None] | None = None):
        self.br = bridge
        self.s = strings or Strings()
        self.cfg = cfg or ClientConfig()
        self._log = log or (lambda m: None)
        self.timings: dict[str, float] = {}
        self.steps: dict[str, tuple[int, float]] | None = None   # per-step timings of the check being recorded
        self.book_version = 0           # +1 whenever we place or cancel an order (a cached order book is stale)
        self.interrupt: Callable[[], bool] = lambda: False   # set by the engine: True when pause/stop is requested
        self._critical = 0
        self._stacks: dict[str, int] = {}       # real stack sizes, seen in the inventory

    # ------------------------------------------------------------------ pause points

    def checkpoint(self) -> None:
        """Raise Interrupted if a pause/stop was requested, unless inside a critical section."""
        if self._critical == 0 and self.interrupt():
            raise Interrupted()

    @contextlib.contextmanager
    def critical(self):
        """An action and the check of its outcome (confirm -> proof, claim -> result, cancel -> result) must not be
        split by a pause: the result is needed for the accounting."""
        self._critical += 1
        try:
            yield
        finally:
            self._critical -= 1

    def log(self, msg: str) -> None:
        self._log(msg)

    # ------------------------------------------------------------------ snapshots & waits

    def view(self, lore: bool = True) -> View:
        """Current screen. A container whose items haven't arrived yet is waited for (up to 2 s), so callers
        never mistake a half-open screen for an empty one."""
        v = parse.view(self.br.state(lore=lore, inv=True), self.s)
        if v.loaded:
            return v
        try:
            return self.br.wait_for(lambda: (lambda x: x if x.loaded else None)(
                parse.view(self.br.state(lore=lore, inv=True), self.s)), 2.0, poll=0.1)
        except TimeoutError:
            return parse.view(self.br.state(lore=lore, inv=True), self.s)

    def wait_view(self, accept: set[Screen] | Callable[[View], bool], timeout: float | None = None,
                  differs_from: View | None = None, what: str = "") -> View:
        pred = accept if callable(accept) else (lambda v: v.screen in accept)

        def check() -> View | None:
            self.checkpoint()
            v = self.view(lore=True)
            if differs_from is not None and not _differs(v, differs_from):
                return None
            if not v.loaded:
                return None
            return v if pred(v) else None

        mark = self.chat_mark()
        try:
            v = self.br.wait_for(check, timeout or self.cfg.step_timeout, poll=0.25)
            return self.settle(v) if v.screen in SETTLE_SCREENS else v
        except TimeoutError:
            # a refusal (cooldown, ...) can show up at any step, not only on the final confirm
            self.raise_chat_errors(max(0, mark - 5))
            cur = self.view(lore=False)
            raise NavigationError(f"timed out waiting for {what or accept}; on {cur.screen.value} '{cur.title}'") from None

    def press(self, v: View, key_or_name: str, *, exact: bool = True, button: int = 0) -> None:
        self.checkpoint()
        name = self.s.buttons.get(key_or_name, key_or_name)
        slot = v.find(name, exact=exact)
        if slot is None:
            # menus fill in over several packets: give the button a moment to appear in the same container
            def appeared() -> View | None:
                cur = self.view()
                if cur.container_id != v.container_id or cur.screen != v.screen:
                    raise NavigationError(f"screen changed while waiting for '{name}' (now {cur.screen.value})")
                return cur if cur.find(name, exact=exact) else None
            try:
                v = self.br.wait_for(appeared, self.cfg.button_timeout, poll=0.1)
                slot = v.find(name, exact=exact)
            except TimeoutError:
                slot = None
        if slot is None:
            raise NavigationError(f"button '{name}' not found on {v.screen.value} '{v.title}'")
        try:
            self.br.click(slot.i, name=slot.name, exact=True, container_id=v.container_id, button=button)
        except BridgeError as e:
            raise NavigationError(f"click on '{name}' refused: {e}") from None

    def press_to(self, v: View, key_or_name: str, accept: set[Screen], *, exact: bool = True, button: int = 0,
                 timeout: float | None = None) -> View:
        self.press(v, key_or_name, exact=exact, button=button)
        return self.wait_view(accept, timeout, differs_from=v, what=f"{accept} after '{key_or_name}'")

    def settle(self, v: View, quiet: float = 0.25, max_wait: float = 2.5) -> View:
        """Menus are filled by several packets: wait until this container's items stop changing, so a list
        (orders, order book) is never parsed half-filled."""
        sig = _signature(v)
        end = time.time() + max_wait
        changed = time.time()
        while time.time() < end:
            self.checkpoint()
            time.sleep(0.08)
            cur = self.view()
            if cur.container_id != v.container_id or cur.screen != v.screen:
                return cur
            s2 = _signature(cur)
            if s2 != sig:
                sig, v, changed = s2, cur, time.time()
            elif time.time() - changed >= quiet:
                return cur
        return v

    def fill_sign(self, text: str, line: int = 0) -> None:
        self.wait_view({Screen.SIGN}, what="sign editor")
        self.checkpoint()
        try:
            self.br.sign(text, line=line)
        except BridgeError as e:
            raise NavigationError(f"sign input refused: {e}") from None

    @_timed("close")
    def close(self) -> None:
        """Close a container or sign editor. Never touches other screens (disconnect, pause, title, chat...)."""
        v = self.view(lore=False)
        if v.screen == Screen.NONE or (v.raw.get("screen") or {}).get("type") not in ("container", "sign"):
            return
        try:
            self.br.close_screen()
        except BridgeError:
            pass
        try:
            self.br.wait_for(lambda: self.view(lore=False).screen == Screen.NONE, 2.0, poll=0.1)
        except TimeoutError:
            pass

    # ------------------------------------------------------------------ chat

    def chat_mark(self) -> int:
        return self.br.chat_seq()

    def scan_chat(self, since: int, keys: Iterable[str]) -> list[ChatHit]:
        hits: list[ChatHit] = []
        for m in self.br.chat_after(since):
            text = clean(m.get("text"))
            for k in keys:
                mm = self.s.rx("chat", k).search(text)
                if mm:
                    hits.append(ChatHit(k, mm, text, m.get("seq", 0)))
                    break
        return hits

    def wait_chat(self, since: int, keys: list[str], timeout: float | None = None) -> ChatHit | None:
        try:
            return self.br.wait_for(lambda: (self.scan_chat(since, keys) or [None])[0], timeout or self.cfg.chat_timeout)
        except TimeoutError:
            return None

    ERROR_KEYS = ["cooldown", "cant_afford", "order_limit", "daily_limit", "no_space", "cannot_cancel",
                  "not_competitive"]

    def raise_chat_errors(self, since: int) -> None:
        for h in self.scan_chat(since, self.ERROR_KEYS):
            if h.key != "no_space":
                self._raise_for(h)

    def _raise_for(self, hit: ChatHit) -> None:
        errors = {
            "cooldown": CooldownError, "no_space": NoSpaceError, "cant_afford": CannotAffordError,
            "order_limit": OrderLimitError, "daily_limit": DailyLimitError, "cannot_cancel": CannotCancelError,
            "not_competitive": PriceRejectedError,
        }
        if hit.key in errors:
            raise errors[hit.key](hit.text)

    # ------------------------------------------------------------------ reading

    def purse(self) -> float:
        p = self.purse_or_none()
        if p is None:
            raise NavigationError("purse line not found in the sidebar")
        return p

    def purse_or_none(self) -> float | None:
        try:
            return parse.parse_purse(self.br.sidebar(), self.s)
        except BridgeError:
            return None

    def inventory_count(self, v: View | None = None) -> int:
        return parse.inventory_count(self._inventory(v), self.cfg.item, self.cfg.item_sbid)

    def inventory_capacity(self, v: View | None = None) -> int:
        return parse.inventory_capacity(self._inventory(v), self.cfg.item, self.cfg.item_sbid, self.stack)

    def _inventory(self, v: View | None) -> View:
        v = v or self.view(lore=False)
        seen = parse.stack_size(v, self.cfg.item, self.cfg.item_sbid)
        if seen:
            self._stacks[norm(self.cfg.item)] = seen
        return v

    @property
    def stack(self) -> int:
        """How many of the item fit in a slot: as seen in the inventory, else as the item list says."""
        return self._stacks.get(norm(self.cfg.item), self.cfg.item_stack)

    # ------------------------------------------------------------------ navigation

    @_timed("open_bazaar")
    def open_bazaar(self) -> View:
        """Open the bazaar from scratch (NPC right-click or command)."""
        t0 = time.perf_counter()
        self.close()
        self.checkpoint()
        if self.cfg.open_method == "command":
            self.br.command(self.cfg.command)
        else:
            try:
                self.br.request("interact", name=self.cfg.npc_name, maxDist=self.cfg.npc_reach)
            except BridgeError as e:
                if "no matching entity" in str(e) or "blocks away" in str(e):
                    raise NotNearNpcError(f"Bazaar NPC not in reach: {e}") from None
                if "a screen is open" in str(e):
                    raise ScreenOpenError("a Minecraft screen (chat or a menu) is open, so the bot can't "
                                          "right-click the Bazaar NPC") from None
                raise NavigationError(f"NPC interaction failed: {e}") from None
        v = self.wait_view(BAZAAR_SCREENS, what="bazaar menu")
        self.timings["open_bazaar"] = time.perf_counter() - t0
        return v

    def _ours(self, name: str, sbid: str | None) -> bool:
        return norm(name) == norm(self.cfg.item) or bool(sbid and sbid == self.cfg.item_sbid)

    def _is_our_product(self, v: View) -> bool:
        if v.screen != Screen.PRODUCT:
            return False
        p = parse.parse_product(v, self.s)
        return not p.name or self._ours(p.name, p.sbid)

    def _open_result(self, v: View) -> View:
        """Search results -> our product's page. The search also lists every product with the name in its own ("Ice":
        Packed Ice, Enchanted Ice, ...): ours is the one with the product id, else with exactly the name."""
        def ours(x: View) -> Slot | None:
            hits = [s for s in x.own_slots if self._ours(s.name, s.sbid)]
            return max(hits, key=lambda s: (bool(s.sbid and s.sbid == self.cfg.item_sbid),
                                            norm(s.name) == norm(self.cfg.item)), default=None)

        def listed() -> tuple[View, Slot] | None:
            self.checkpoint()
            cur = self.view()
            if cur.container_id != v.container_id or cur.screen != v.screen:
                raise NavigationError(f"the search results closed (now {cur.screen.value} '{cur.title}')")
            s = ours(cur)
            return (cur, s) if s else None

        self.checkpoint()
        slot = ours(v)
        if slot is None:                    # (menus fill in over several packets)
            try:
                v, slot = self.br.wait_for(listed, self.cfg.button_timeout, poll=0.1)
            except TimeoutError:
                n = sum(1 for s in v.own_slots if s.sbid)
                raise ItemNotFoundError(f"the bazaar's search doesn't list {self.cfg.item}"
                                        + (f" among its first {n} results" if n > 1 else "")) from None
        try:
            self.br.click(slot.i, name=slot.name, exact=True, container_id=v.container_id)
        except BridgeError as e:
            raise NavigationError(f"click on '{slot.name}' refused: {e}") from None
        return self.wait_view({Screen.PRODUCT}, differs_from=v, what=f"the {self.cfg.item} page")

    @_timed("open_product")
    def open_product(self) -> View:
        """Reach our product page from wherever we are (reuses the open GUI when possible)."""
        t0 = time.perf_counter()
        v = self.view()
        if self._is_our_product(v):
            return self.settle(v)
        last: Exception | None = None
        for attempt in range(3):
            try:
                if self.cfg.open_method == "command":
                    self.close()
                    self.br.command(f"{self.cfg.command} {self.cfg.item}")
                    v = self.wait_view({Screen.SEARCH, Screen.PRODUCT, Screen.MAIN}, what="bazaar search")
                elif v.screen not in BAZAAR_SCREENS or attempt > 0:
                    v = self.open_bazaar()
                # climb back to a page with Search (main/category page)
                hops = 0
                while v.screen not in (Screen.MAIN, Screen.SEARCH) and not self._is_our_product(v) and hops < 4:
                    if not v.has(self.s.button("go_back")):
                        v = self.open_bazaar()
                        if v.screen in (Screen.MAIN, Screen.SEARCH) or self._is_our_product(v):
                            break
                        if not v.has(self.s.button("go_back")):
                            raise NavigationError(f"stuck on {v.screen.value} '{v.title}'")
                    v = self.press_to(v, "go_back", BAZAAR_SCREENS)
                    hops += 1
                if v.screen == Screen.MAIN:
                    v = self.press_to(v, "search", {Screen.SIGN})
                    self.fill_sign(self.cfg.item)
                    v = self.wait_view({Screen.SEARCH, Screen.PRODUCT}, what="search results")
                if v.screen == Screen.SEARCH:
                    v = self._open_result(v)
                if self._is_our_product(v):
                    self.timings["open_product"] = time.perf_counter() - t0
                    return v
                raise NavigationError(f"reached {v.screen.value} '{v.title}' instead of the {self.cfg.item} page")
            except (NavigationError, ItemNotFoundError) as e:
                if isinstance(e, ItemNotFoundError) and isinstance(last, ItemNotFoundError):
                    raise                   # searched twice
                last = e
                self.log(f"open_product attempt {attempt + 1} failed: {e}")
        raise last or NavigationError("could not open the product page")

    def set_item(self, item: str, sbid: str | None = None, stack: int = 64) -> None:
        """Work on another item from now on (its page, its order tiles, its stacks in the inventory). The engine
        switches between the items it trades; a cached order book is kept per item there (``book_version``
        still counts every order placed or cancelled, of any item)."""
        self.cfg.item, self.cfg.item_sbid, self.cfg.item_stack = item, sbid, stack

    def read_product_of(self, item: str, sbid: str | None = None) -> Product:
        """Read another item's product page (auto mode's market scan); the client stays on its own item."""
        if norm(item) == norm(self.cfg.item):
            return self.read_product()
        old = (self.cfg.item, self.cfg.item_sbid)
        self.cfg.item, self.cfg.item_sbid = item, sbid
        try:
            return self.read_product()
        finally:
            self.cfg.item, self.cfg.item_sbid = old

    @_timed("read_product")
    def read_product(self, v: View | None = None) -> Product:
        v = self.settle(v) if v is not None and v.screen == Screen.PRODUCT else self.open_product()
        p = parse.parse_product(v, self.s)
        if not p.name:
            p.name = self.cfg.item
        return p

    @_timed("open_orders")
    def open_orders(self) -> View:
        v = self.view()
        if v.screen == Screen.ORDERS:
            return self.settle(v)
        if v.screen == Screen.ORDER_OPTIONS and v.has(self.s.button("go_back")):
            return self.press_to(v, "go_back", {Screen.ORDERS})
        if v.screen not in (Screen.MAIN, Screen.PRODUCT, Screen.SEARCH) or not v.has(self.s.button("manage_orders")):
            v = self.open_bazaar()
        if not v.has(self.s.button("manage_orders")):
            v = self.open_product()
        return self.press_to(v, "manage_orders", {Screen.ORDERS})

    def read_orders(self, v: View | None = None) -> list[OrderTile]:
        v = v if v is not None and v.screen == Screen.ORDERS else self.open_orders()
        return parse.parse_orders(v, self.s)

    def our_orders(self, tiles: list[OrderTile]) -> list[OrderTile]:
        return [t for t in tiles if self._ours(t.item, t.sbid)]

    # ------------------------------------------------------------------ placing orders

    def _enter_amount(self, v: View, qty: int, next_screen: Screen) -> View:
        v = self.press_to(v, "custom_amount", {Screen.SIGN})
        self.fill_sign(str(int(qty)))
        return self.wait_view({next_screen}, what=f"{next_screen.value} after amount")

    def _choose_price(self, v: View, choice: PriceChoice, confirm: Screen) -> View:
        if choice.custom is not None:
            price = round(choice.custom, self.cfg.price_decimals)
            self._check_bounds(price, choice)
            v = self.press_to(v, "custom_price", {Screen.SIGN})
            self.fill_sign(f"{price:.{self.cfg.price_decimals}f}")
            return self.wait_view({confirm}, what=f"{confirm.value} after custom price")
        name = self.s.buttons.get(choice.preset or "", choice.preset or "")
        if not v.has(name):
            if choice.fallback is None:
                raise NavigationError(f"price button '{name}' not found on {v.screen.value}")
            self.log(f"price button '{name}' not found; typing {choice.fallback} instead")
            choice.custom = choice.fallback
            return self._choose_price(v, choice, confirm)
        shown = parse.preset_price(v, name, self.s)
        if shown is not None:
            buy_side = confirm == Screen.BUY_CONFIRM
            if choice.expected is not None and choice.fallback is not None and (
                    (buy_side and shown > choice.expected + 0.05) or (not buy_side and shown < choice.expected - 0.05)):
                # the preset would pay more / sell for less than decided (the book moved, or the top is ours)
                self.log(f"preset shows {shown}, decided {choice.expected}: typing {choice.fallback}")
                choice.custom = round(choice.fallback, self.cfg.price_decimals)
                return self._choose_price(v, choice, confirm)
            if (choice.max_price is not None and shown > choice.max_price + 1e-9 or
                    choice.min_price is not None and shown < choice.min_price - 1e-9) and choice.fallback is not None:
                # the preset moved past our limit since we read the book: type the bounded price instead
                bounded = choice.fallback
                if choice.max_price is not None:
                    bounded = min(bounded, choice.max_price)
                if choice.min_price is not None:
                    bounded = max(bounded, choice.min_price)
                choice.custom = round(bounded, self.cfg.price_decimals)
                return self._choose_price(v, choice, confirm)
            self._check_bounds(shown, choice)
            choice.expected = shown
        return self.press_to(v, name, {confirm})

    def _check_bounds(self, price: float, choice: PriceChoice) -> None:
        if choice.min_price is not None and price < choice.min_price - 1e-9:
            raise VerifyError(f"price {price} below floor {choice.min_price}")
        if choice.max_price is not None and price > choice.max_price + 1e-9:
            raise VerifyError(f"price {price} above cap {choice.max_price}")

    def _verify_confirm(self, info: ConfirmInfo | None, qty: int | None, choice: PriceChoice) -> float | None:
        if info is None:
            raise VerifyError("confirm button not found")
        if info.unit_price is not None:
            self._check_bounds(info.unit_price, choice)
            exp = choice.custom if choice.custom is not None else choice.expected
            if exp is not None and abs(info.unit_price - exp) > max(0.11, abs(exp) * self.cfg.price_rel_tolerance):
                raise VerifyError(f"confirm shows {info.unit_price}/unit, expected ~{exp}")
        if qty is not None and info.qty is not None and info.qty != qty:
            raise VerifyError(f"confirm shows {info.qty}x, expected {qty}x")
        return info.unit_price

    @_timed("place_buy")
    def place_buy_order(self, qty: int, choice: PriceChoice) -> Placed:
        """Product page -> Create Buy Order -> amount -> price -> verified confirm -> proof it exists."""
        if qty <= 0:
            raise VerifyError("quantity must be positive")
        self.book_version += 1
        t0 = time.perf_counter()
        v = self.open_product()
        v = self.press_to(v, "create_buy", {Screen.BUY_AMOUNT})
        most = parse.max_amount(v, self.s)
        if most and qty > most:             # (lower for items that don't stack)
            self.log(f"the server takes at most {most:,} {self.cfg.item} in one order")
            qty = most
        v = self._enter_amount(v, qty, Screen.BUY_PRICE)
        v = self._choose_price(v, choice, Screen.BUY_CONFIRM)
        info = parse.parse_confirm(v, self.s.button("confirm_buy"), self.s)
        if info is not None and any(self.s.rx("lore", "cant_afford").search(ln) for ln in info.lore):
            raise CannotAffordError(f"the server says the purse can't pay for {qty}x (purse changed?)")
        unit = self._verify_confirm(info, qty, choice)
        if unit is None:
            raise VerifyError("confirm screen shows no unit price")
        total = info.total if info and info.total else unit * qty
        placed = self._submit(v, "BUY", "confirm_buy", qty, unit, total)
        self.timings["place_buy"] = time.perf_counter() - t0
        self.log(f"BUY ORDER placed: {placed.qty}x @ {unit:,.1f} (total {total:,.1f}, proof {placed.proof}) "
                 f"in {self.timings['place_buy']:.1f}s")
        return placed

    @_timed("place_sell")
    def place_sell_offer(self, qty: int | None, choice: PriceChoice) -> Placed:
        """Product page -> Create Sell Offer -> (amount) -> price -> verified confirm -> proof it exists.

        A left click on Create Sell Offer lists everything of the item in the inventory (verified live)."""
        self.book_version += 1
        t0 = time.perf_counter()
        v = self.open_product()
        held = self.inventory_count(v)
        if held <= 0:
            raise VerifyError("nothing to sell in the inventory")
        v = self.press_to(v, "create_sell", {Screen.SELL_AMOUNT, Screen.SELL_PRICE})
        if v.screen == Screen.SELL_AMOUNT:
            v = self._enter_amount(v, qty or held, Screen.SELL_PRICE)
        v = self._choose_price(v, choice, Screen.SELL_CONFIRM)
        info = parse.parse_confirm(v, self.s.button("confirm_sell"), self.s)
        unit = self._verify_confirm(info, None, choice)
        if unit is None or info is None:
            raise VerifyError("confirm screen shows no unit price")
        n = info.qty or qty or held
        earn = info.earn
        placed = self._submit(v, "SELL", "confirm_sell", n, unit, earn, inv_before=held)
        placed.net_each = (earn / n) if earn and n else None
        if info.tax is not None:
            self.last_tax = info.tax
        self.timings["place_sell"] = time.perf_counter() - t0
        self.log(f"SELL OFFER placed: {placed.qty}x @ {unit:,.1f} (earn {earn}, proof {placed.proof}) "
                 f"in {self.timings['place_sell']:.1f}s")
        return placed

    last_tax: float | None = None

    def _submit(self, v: View, side: str, key: str, qty: int, unit: float, total: float | None,
                inv_before: int | None = None) -> Placed:
        """Click the confirm button, then prove the order exists: the setup chat line, the purse dropping by the
        total (buy) or the items leaving the inventory (sell) - whichever comes first. Chat can be unavailable
        (the first lines after joining are never read), so it is only one of the proofs."""
        with self.critical():
            purse0 = self.purse_or_none() if side == "BUY" else None
            mark = self.chat_mark()
            self.press(v, key)
            setup_key = "buy_setup" if side == "BUY" else "sell_setup"
            keys = [setup_key, "cooldown", "cant_afford", "order_limit", "daily_limit", "not_competitive"]

            def proof() -> tuple[str, ChatHit | None] | None:
                hits = self.scan_chat(mark, keys)
                if hits:
                    return "chat", hits[0]
                if side == "BUY" and purse0 is not None and total:
                    p = self.purse_or_none()
                    if p is not None and purse0 - p >= total * 0.99 - 2:
                        return "purse", None
                if side == "SELL" and inv_before is not None:
                    if self.inventory_count(self.view(lore=False)) <= inv_before - qty:
                        return "inventory", None
                return None

            try:
                how, hit = self.br.wait_for(proof, self.cfg.chat_timeout, poll=0.2)
            except TimeoutError:
                how, hit = "", None
            if hit is not None:
                self._raise_for(hit)
            if how and side == "SELL" and inv_before is not None:
                # the chat line can arrive before the inventory update: don't return until the items have left,
                # or the caller would see (and try to list) them again
                try:
                    self.br.wait_for(lambda: self.inventory_count(self.view(lore=False)) <= inv_before - qty or None,
                                     3.0, poll=0.1)
                except TimeoutError:
                    self.log("sell offer placed but the inventory still shows the items")
            if not how:
                # last resort: look for the order on the orders screen
                self.raise_chat_errors(mark)
                if self._order_listed(side, qty, unit):
                    how = "tile"
                else:
                    self.raise_chat_errors(mark)
                    raise NotPlacedError(f"{side} order {qty}x @ {unit} did not appear (probably the order cooldown)")
            return Placed(side, qty, float(unit), total, hit.text if hit else "", proof=how)

    def _order_listed(self, side: str, qty: int, unit: float) -> bool:
        try:
            v = self.open_orders()
        except BazaarError:
            return False
        return any(t.side == side and t.price is not None and abs(t.price - unit) < 0.051 and t.amount == qty
                   for t in self.our_orders(parse.parse_orders(v, self.s)))

    # ------------------------------------------------------------------ managing orders

    def find_tile(self, side: str, price: float | None = None, v: View | None = None) -> tuple[View, OrderTile | None]:
        v = v if v is not None and v.screen == Screen.ORDERS else self.open_orders()
        tiles = [t for t in self.our_orders(parse.parse_orders(v, self.s)) if t.side == side]
        if price is not None:
            exact = [t for t in tiles if t.price is not None and abs(t.price - price) < 0.051]
            tiles = exact or tiles
        return v, (tiles[0] if tiles else None)

    def _click_tile(self, v: View, tile: OrderTile, button: int = 0) -> None:
        """Click an order tile by its exact slot (two orders for one item share the same name)."""
        self.checkpoint()
        name = next((s.name for s in v.slots if s.i == tile.slot), f"{tile.side} {tile.item}")
        try:
            self.br.click(tile.slot, name=name, exact=True, container_id=v.container_id, button=button)
        except BridgeError as e:
            raise NavigationError(f"click on order tile refused: {e}") from None

    @staticmethod
    def same_tile(v: View, tile: OrderTile, strings: Strings) -> OrderTile | None:
        """The same order on a refreshed orders screen (same side, price and amount; same slot preferred)."""
        cands = [t for t in parse.parse_orders(v, strings) if t.side == tile.side and t.item == tile.item
                 and t.amount == tile.amount and t.price is not None and tile.price is not None
                 and abs(t.price - tile.price) < 0.051]
        for t in cands:
            if t.slot == tile.slot:
                return t
        return cands[0] if cands else None

    @_timed("claim")
    def claim_tile(self, v: View, tile: OrderTile) -> ClaimResult:
        """Left-click an order tile to claim what it holds. Items = the inventory delta. Coins (see
        _claimed_coins) = the server's claim message, else the purse change, else the tile's delta."""
        inv0 = self.inventory_count(v)
        purse0 = self.purse_or_none() if tile.side == "SELL" else None
        mark = self.chat_mark()
        with self.critical():
            self._click_tile(v, tile, 0)
            keys = ["claim_items", "claim_coins", "no_space", "stash", "nothing_to_claim", "cooldown"]
            try:
                nv = self.wait_view({Screen.ORDERS}, timeout=4.0, differs_from=v, what="orders after claim")
            except NavigationError:
                hits = self.scan_chat(mark, keys)
                if any(h.key in ("no_space", "stash") for h in hits):
                    return ClaimResult(tile.side, no_space=True, before=tile, after=tile, chat=hits)
                r = self._claim_without_screen(tile, inv0, purse0, mark, hits)
                if r is None:
                    raise                           # no sign the claim went through: the caller retries
                time.sleep(self.cfg.claim_gap)
                return r
            if tile.side == "BUY" and tile.claim_items > 0:
                # inventory slot packets can trail the re-opened screen by a tick or two
                try:
                    self.br.wait_for(lambda: self.inventory_count(self.view(lore=False)) != inv0 or None, 1.0, poll=0.1)
                except TimeoutError:
                    pass
                nv = self.view()
            after = self.same_tile(nv, tile, self.s) if nv.screen == Screen.ORDERS else None
            hits = self.scan_chat(mark, keys)
            r = ClaimResult(tile.side, before=tile, after=after, chat=hits)
            if tile.side == "BUY":
                r.items = max(0, self.inventory_count(nv) - inv0)
                left = after.claim_items if after else 0
                r.no_space = any(h.key in ("no_space", "stash") for h in hits) or (left > 0 and r.items < tile.claim_items)
            else:
                r.coins, r.sold = self._claimed_coins(tile, after, mark, purse0)
        time.sleep(self.cfg.claim_gap)
        return r

    def _claim_without_screen(self, tile: OrderTile, inv0: int, purse0: float | None, mark: int,
                              hits: list[ChatHit]) -> ClaimResult | None:
        """The orders screen didn't refresh after the claim click, but the claim may still have gone through.
        Book it only on evidence: the server's claim line, or the inventory / purse change. Never the tile."""
        if tile.side == "BUY":
            items = max(0, self.inventory_count(self.view(lore=False)) - inv0)
            if items == 0:
                return None
            self.log(f"claim: the orders screen did not refresh; {items}x arrived in the inventory")
            return ClaimResult("BUY", items=items, no_space=items < tile.claim_items, before=tile, after=None,
                               chat=hits)
        lines = [h for h in self.scan_chat(mark, ["claim_coins"]) if norm(h.match["item"]) == norm(tile.item)]
        if lines:
            coins, sold = sum(h.num("coins") or 0.0 for h in lines), sum(int(h.num("qty") or 0) for h in lines)
        else:
            p = self.purse_or_none()
            cap = (tile.price or 0.0) * (tile.amount or 0)
            if purse0 is None or p is None or not 1 <= p - purse0 <= cap + 1:
                return None
            coins, sold = p - purse0, None
        self.log(f"claim: the orders screen did not refresh; {coins:,.1f} coins were claimed")
        return ClaimResult("SELL", coins=coins, sold=sold, before=tile, after=None, chat=hits)

    def _claimed_coins(self, tile: OrderTile, after: OrderTile | None, mark: int,
                       purse0: float | None) -> tuple[float, int | None]:
        """Coins (and items) a sell claim paid. Offers keep filling around the click, so the tile's 'coins to
        claim' read before it can be short, and the tile after it can already hold new coins (a claim of
        215,139 coins was once booked as 107,569). The server's message is exact; it is missing only while
        chat is not live yet (just after joining), and then the purse change is used."""
        def from_chat() -> tuple[float, int] | None:
            hits = [h for h in self.scan_chat(mark, ["claim_coins"]) if norm(h.match["item"]) == norm(tile.item)]
            if not hits:
                return None
            return sum(h.num("coins") or 0.0 for h in hits), sum(int(h.num("qty") or 0) for h in hits)

        end = time.time() + 2.0
        while time.time() < end:
            got = from_chat()
            if got:
                return got[0], got[1]
            time.sleep(0.1)
        cap = (tile.price or 0.0) * (tile.amount or 0)          # an offer can never pay more than this
        p = self.purse_or_none()
        if purse0 is not None and p is not None and tile.claim_coins - 1 <= p - purse0 <= cap + 1:
            return p - purse0, None
        left = after.claim_coins if after else 0.0
        return max(0.0, tile.claim_coins - left), None

    def open_order_options(self, v: View, tile: OrderTile) -> View:
        """Right-click opens Order options (verified); a left click would claim a claimable tile instead."""
        buttons = [self.cfg.order_options_button, 1 - self.cfg.order_options_button]
        last: Exception | None = None
        for b in buttons:
            if b == 0 and tile.claimable:
                continue  # left click would claim
            try:
                self._click_tile(v, tile, b)
                nv = self.wait_view({Screen.ORDER_OPTIONS}, timeout=3.0, differs_from=v, what="order options")
                if b != self.cfg.order_options_button:
                    self.log(f"order options opened with mouse button {b}; remembering it")
                    self.cfg.order_options_button = b
                return nv
            except NavigationError as e:
                last = e
                v = self.open_orders()
                t = self.same_tile(v, tile, self.s)
                if t is None:
                    raise NavigationError("order disappeared while opening its options") from None
                tile = t
        raise NavigationError(f"could not open order options: {last}")

    @_timed("cancel")
    def cancel_tile(self, v: View, tile: OrderTile) -> CancelResult:
        """Order options -> Cancel Order. Success = the order is gone from the refreshed orders screen."""
        self.book_version += 1
        ov = self.open_order_options(v, tile)
        info = parse.parse_options(ov, self.s)
        if info is None:
            raise NavigationError("no Cancel Order button in Order options")
        mark = self.chat_mark()
        with self.critical():
            self.press(ov, "cancel_order")
            keys = ["cancel_buy", "cancel_sell", "cannot_cancel", "cooldown", "stash", "no_space"]
            try:
                nv = self.wait_view(lambda x: True, timeout=4.0, differs_from=ov, what="screen after cancel")
            except NavigationError:
                nv = self.view()
            qty = info.missing_items if tile.side == "BUY" else info.refund_items
            if nv.screen != Screen.ORDERS:
                try:
                    nv = self.open_orders()
                except (BazaarError, BridgeError, TimeoutError) as e:
                    # the orders screen can't be re-opened (e.g. the player is no longer at the NPC)
                    ok = next((h for h in self.scan_chat(mark, keys) if h.key in ("cancel_buy", "cancel_sell")), None)
                    if ok is not None:
                        return CancelResult(tile.side, self._refund(info.refund_coins, ok), qty, ok.text)   # confirmed
                    raise UnknownOutcomeError(f"cancel of the {tile.side} order @ {tile.price}: no confirmation, "
                                              f"and the orders screen could not be re-opened ({e})") from None
            still = self.same_tile(nv, tile, self.s)
            hits = self.scan_chat(mark, keys)
            ok = next((h for h in hits if h.key in ("cancel_buy", "cancel_sell")), None)
            if still is not None and ok is None:
                # still listed and no "Cancelled!" line: refused (or a fill arrived to claim first) -> caller retries
                for h in hits:
                    self._raise_for(h)
                raise CannotCancelError(f"{tile.side} order @ {tile.price} still listed after Cancel"
                                        + (" (has goods to claim)" if still.claimable else ""))
            return CancelResult(tile.side, self._refund(info.refund_coins, ok), qty, ok.text if ok else "")

    @staticmethod
    def _refund(from_lore: float | None, hit: "ChatHit | None") -> float | None:
        """Coins refunded by a buy order cancel: the Order options lore, else the server's "Refunded X coins"."""
        if from_lore is not None:
            return from_lore
        return hit.num("coins") if hit is not None and hit.key == "cancel_buy" else None

    def claim_all_coins(self) -> float:
        v = self.open_orders()
        btn = v.find(self.s.button("claim_all_coins"))
        if not btn:
            return 0.0
        coins = _first_num(btn.lore, self.s.rx("lore", "to_claim_coins"), "coins")
        if not coins:
            return 0.0
        with self.critical():
            self.press(v, "claim_all_coins")
            try:
                self.wait_view({Screen.ORDERS}, timeout=4.0, differs_from=v, what="orders after claim all")
            except NavigationError:
                pass
        return coins


def _first_num(lore: list[str], rx: re.Pattern, group: str) -> float | None:
    return parse._first(lore, rx, group)


SETTLE_SCREENS = {Screen.ORDERS, Screen.PRODUCT, Screen.MAIN, Screen.SEARCH, Screen.ORDER_OPTIONS,
                  Screen.BUY_PRICE, Screen.SELL_PRICE, Screen.BUY_CONFIRM, Screen.SELL_CONFIRM}


def _signature(v: View) -> tuple:
    return tuple((s.i, s.name, s.count, tuple(s.lore)) for s in v.slots if s.i < v.size)


def _differs(a: View, b: View) -> bool:
    return a.screen != b.screen or a.container_id != b.container_id
