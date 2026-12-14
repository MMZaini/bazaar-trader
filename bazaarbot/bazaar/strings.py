"""Every string the bot matches against, in one place.

Defaults were calibrated against the live server (fixtures/live/probe.jsonl holds the recorded screens).
A JSON file (``config/strings.json``) can override any entry without code changes:
    {"buttons": {"best_offer_minus": "Best Offer -0.1"}, "chat": {"cooldown": "..."}}

Matching rules: titles and button names are compared case-insensitively on formatting-free text.
Titles use ``re.search``; buttons use exact (case-insensitive) equality unless noted.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_TITLES: dict[str, str] = {
    "search": r'^bazaar ➜ "',
    "main": r"^bazaar ➜ ",
    "buy_amount": r"how many do you want",
    "buy_price": r"how much do you want to pay",
    "buy_confirm": r"confirm buy order",
    "sell_amount": r"how many are you selling",
    "sell_price": r"at what price are you selling",
    "sell_confirm": r"confirm sell offer",
    "orders": r"bazaar orders",
    "order_options": r"order options",
}

DEFAULT_BUTTONS: dict[str, str] = {
    "create_buy": "Create Buy Order",
    "create_sell": "Create Sell Offer",
    "buy_instantly": "Buy Instantly",
    "sell_instantly": "Sell Instantly",
    "manage_orders": "Manage Orders",
    "search": "Search",
    "custom_amount": "Custom Amount",
    "custom_price": "Custom Price",
    "top_order_plus": "Top Order +0.1",
    "same_as_top_order": "Same as Top Order",
    "best_offer_minus": "Best Offer -0.1",
    "same_as_best_offer": "Same as Best Offer",
    "confirm_buy": "Buy Order",
    "confirm_sell": "Sell Offer",
    "cancel_order": "Cancel Order",
    "flip_order": "Flip Order",
    "claim_all_coins": "Claim All Coins",
    "go_back": "Go Back",
    "close": "Close",
}

# Chat patterns run on formatting-free text. Named groups are parsed by the client.
NUM = r"[\d,]+(?:\.\d+)?[kKmMbB]?"
DEFAULT_CHAT: dict[str, str] = {
    # verified: "[Bazaar] Buy Order Setup! 1x Enchanted Mithril for 800.0 coins."
    "buy_setup": rf"Buy Order Setup! (?P<qty>[\d,]+)x (?P<item>.+?) for (?P<total>{NUM}) coins",
    "sell_setup": rf"Sell Offer Setup! (?P<qty>[\d,]+)x (?P<item>.+?) for (?P<total>{NUM}) coins",
    "buy_filled": r"Your Buy Order for (?P<qty>[\d,]+)x (?P<item>.+?) was filled!",
    "sell_filled": r"Your Sell Offer for (?P<qty>[\d,]+)x (?P<item>.+?) was filled!",
    "claim_items": rf"Claimed (?P<qty>[\d,]+)x (?P<item>.+?) worth (?P<total>{NUM}) coins bought for (?P<each>{NUM}) each",
    "claim_coins": rf"Claimed (?P<coins>{NUM}) coins from selling (?P<qty>[\d,]+)x (?P<item>.+?) at (?P<each>{NUM}) each",
    # verified: "[Bazaar] Cancelled! Refunded 800.0 coins from cancelling Buy Order!"
    "cancel_buy": rf"(?i)Cancelled! Refunded (?P<coins>{NUM}) coins from cancelling (?:a )?Buy Order",
    "cancel_sell": r"(?i)Cancelled! Refunded (?P<qty>[\d,]+)x (?P<item>.+?) from cancelling (?:a )?Sell Offer",
    "cooldown": r"(?i)on cooldown|doing that too fast|too fast|slow down|try again (?:in|later)|wait before",
    "no_space": r"(?i)don't have the space|do not have the space|inventory is full|didn't fit in your inventory",
    "stash": r"(?i)item stash",
    "daily_limit": r"(?i)daily limit",
    "cant_afford": r"(?i)can(?:no|')t afford|not enough coins|don't have enough coins|do not have enough coins",
    "order_limit": r"(?i)(?:maximum|max|too many) (?:amount of )?(?:orders|offers)|order limit|reached the limit",
    "nothing_to_claim": r"(?i)nothing to claim",
    "cannot_cancel": r"(?i)cannot cancel|can't cancel",
    # verified: "[Bazaar] Your price isn't competitive enough with the best order/offer's price." (a 1x buy order
    # at 100,000 against a 3.13M best bid)
    "not_competitive": r"(?i)(?:isn't|is not|not) competitive enough",
}

# Lore patterns (formatting-free text, one line at a time).
DEFAULT_LORE: dict[str, str] = {
    # "Price per unit: 1,538.1 coins" (tiles, confirm) / "Unit price: 1,538.1 coins" (price presets)
    "price_per_unit": rf"(?i)(?:price per unit|unit price): (?P<price>{NUM}) coins",
    "book_header_bids": r"(?i)^(?:top orders|only order)\b",
    "book_header_asks": r"(?i)^(?:top offers|only offer)\b",
    "book_line": rf"^-?\s*(?P<price>{NUM}) coins each \| (?P<qty>[\d,]+)x (?:in|from) (?P<n>[\d,]+) (?:orders?|offers?)",
    "tax": r"(?i)current tax: (?P<tax>[\d.]+)%",
    "inventory_count": r"(?i)inventory: (?P<qty>[\d,]+) items?",
    "order_amount": r"(?i)(?:order|offer) amount: (?P<qty>[\d,]+)x",
    "filled": rf"(?i)filled: (?P<done>{NUM})/(?P<total>{NUM})",
    "to_claim_items": r"(?i)you have (?P<qty>[\d,]+) items? to claim",
    "to_claim_coins": rf"(?i)you have (?P<coins>{NUM}) coins to claim",
    "expired": r"(?i)expired",
    "max_amount": r"(?i)(?:buy|sell) up to (?P<qty>[\d,]+)x",
    "purse": rf"(?i)(?:purse|piggy): (?P<coins>{NUM})",
    "order_tile_name": r"^(?P<side>BUY|SELL) (?P<item>.+)$",
    "total_price": rf"(?i)total(?: price)?: (?P<total>{NUM}) coins",
    "earn": rf"(?i)you earn: (?P<coins>{NUM}) coins",
    # verified on the buy confirm button when the purse is too small
    "cant_afford": r"(?i)don't have enough coins|not enough coins",
    # Order options -> Cancel Order lore
    "refund_coins": rf"(?i)you will be refunded (?P<coins>{NUM}) coins",
    "missing_items": r"(?i)from (?P<qty>[\d,]+)x missing items",
    "refund_items": r"(?i)you will be refunded (?P<qty>[\d,]+)x items",
    "confirm_amount": r"(?i)(?:order|offer|amount|selling|buying)[^:]*: (?P<qty>[\d,]+)x",
}


@dataclass
class Strings:
    titles: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_TITLES))
    buttons: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_BUTTONS))
    chat: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_CHAT))
    lore: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_LORE))

    def __post_init__(self) -> None:
        self._compiled: dict[str, re.Pattern] = {}

    @classmethod
    def load(cls, path: Path | None) -> "Strings":
        s = cls()
        if path and path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            for section in ("titles", "buttons", "chat", "lore"):
                getattr(s, section).update(data.get(section, {}))
        return s

    def rx(self, section: str, key: str) -> re.Pattern:
        ck = f"{section}.{key}"
        if ck not in self._compiled:
            pattern = getattr(self, section)[key]
            flags = re.IGNORECASE if section == "titles" else 0
            self._compiled[ck] = re.compile(pattern, flags)
        return self._compiled[ck]

    def button(self, key: str) -> str:
        return self.buttons[key]
