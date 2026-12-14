"""Every bazaar product: its name, its product id, how it stacks, and whether the bot can trade it.

The list comes from Hypixel's public API (no key needed):
    /v2/skyblock/bazaar          the products the bazaar sells
    /v2/resources/skyblock/items the items' names

``load`` reads the newest good copy on disk: the last one downloaded (data/items.json), else the one that comes with the
app (items.json next to this file, written by tools/update_items.py). ``refresh`` downloads a new one. So the list is
there without a connection, and an answer that is broken or cut short never replaces a good one.

Products the bot can't trade are listed too, with the reason (see ``BLOCKED``).
"""

from __future__ import annotations

import difflib
import http.client
import json
import re
import time
import urllib.request
import zlib
from dataclasses import dataclass, field
from pathlib import Path

from .engine.config import DATA_DIR, write_text
from .text import clean, norm

API = "https://api.hypixel.net/v2/"
BUNDLED = Path(__file__).parent / "items.json"
SAVED = DATA_DIR / "items.json"

STALE_S = 86400.0           # a list older than this is downloaded again when the app starts
MIN_TRADABLE = 500          # fewer than this (there are over 1,000): the answer is broken or cut short
MAX_BYTES = 64 * 2**20      # of an answer, unpacked (the larger one has 5 MB)

# why a product can't be traded: (short, for its row; in full, for the tooltip)
BLOCKED = {
    "book": ("Enchanted book",
             "Not supported yet: the bot can't tell one enchanted book from another in your inventory."),
    "shard": ("Attribute shard",
              "Not supported: shards are stored in the Hunting Box, so the bot can't count them in your inventory."),
    "essence": ("Essence",
                "Not supported: essence is a currency, so the bot can't count it in your inventory."),
    "unnamed": ("No item name", "Not supported: Hypixel's item list has no name for it, so the bot can't search for it."),
    "twin": ("Same name as another", "Not supported: another product, the one people trade, has the same name."),
}

# how many fit in a slot, where it isn't 64 (``material`` is the item's vanilla type). Only a first guess: the real size
# is used as soon as one of the item is in the inventory.
STACK = {**dict.fromkeys(("ENDER_PEARL", "SNOW_BALL", "EGG", "SIGN", "BUCKET", "BANNER", "ARMOR_STAND"), 16),
         **dict.fromkeys(("CAKE", "CARROT_STICK", "LAVA_BUCKET", "WATER_BUCKET", "MILK_BUCKET", "POTION", "BED",
                          "SADDLE", "MINECART", "BOAT", "MUSHROOM_SOUP", "ENCHANTED_BOOK"), 1)}

_ID = re.compile(r"[A-Z0-9_:.;-]{1,80}")
_NAME = re.compile(r"[\w '\"().,:&!+-]{1,60}")   # a name is typed into the game's chat: plain characters only
_COLOR_TAG = re.compile(r"%%\w+%%")             # "%%red%%Volcanic Rock"
ROMAN = ("I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X")


@dataclass(frozen=True)
class Item:
    id: str                 # the product id, e.g. "ENCHANTED_MITHRIL" (the game's items carry it too)
    name: str
    stack: int = 64
    blocked: str = ""       # a key of BLOCKED, or "" when the bot can trade it

    @property
    def why(self) -> tuple[str, str]:
        """Why it can't be traded: (short, in full)."""
        return BLOCKED.get(self.blocked, ("Not supported", "The bot can't trade this product."))


def _plain(s: str) -> str:
    """For searching: lower case, no apostrophes, anything else that isn't a letter or digit is a space."""
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s.lower().replace("'", "")).split())


@dataclass
class Catalog:
    items: list[Item]
    updated: float = 0.0                    # when the list was downloaded
    _names: dict[str, Item] = field(init=False, repr=False)
    _keys: list[tuple[Item, str, str]] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self.items = sorted(self.items, key=lambda i: (bool(i.blocked), i.name.lower(), i.id))
        self._names = {}
        for i in self.items:                # (those that can be traded come first)
            self._names.setdefault(norm(i.name), i)
        self._keys = [(i, _plain(i.name), _plain(i.name + " " + i.id)) for i in self.items]

    @property
    def tradable(self) -> list[Item]:
        return [i for i in self.items if not i.blocked]

    def find(self, name: str) -> Item | None:
        """The product with this name (any case)."""
        return self._names.get(norm(name))

    def stale(self, now: float | None = None) -> bool:
        return (time.time() if now is None else now) - self.updated > STALE_S

    def search(self, query: str) -> list[Item]:
        """The products matching every word of ``query`` (part of a word is enough), the closest first: the whole name,
        then names starting with it, then words starting with it (names of fewer words first). Products that can't be
        traded come last. When nothing matches, the words are taken as misspelt."""
        words = _plain(query).split()
        if not words:
            return list(self.items)
        hits = self._match(words)
        if not hits:
            known = sorted({w for _, _, both in self._keys for w in both.split()})
            fixed = [difflib.get_close_matches(w, known, 1, 0.7) for w in words]
            hits = self._match([f[0] for f in fixed]) if all(fixed) else []
        return hits

    def _match(self, words: list[str]) -> list[Item]:
        q = " ".join(words)
        out = []
        for item, name, both in self._keys:
            if not all(w in both for w in words):
                continue
            if name == q:
                rank = 0
            elif name.startswith(q):
                rank = 1
            elif all(any(part.startswith(w) for part in name.split()) for w in words):
                rank = 2
            else:
                rank = 3 if all(w in name for w in words) else 4        # 4: only its id matches
            out.append(((bool(item.blocked), rank, len(name.split()), name), item))
        return [item for _, item in sorted(out, key=lambda x: x[0])]


# --------------------------------------------------------------------------- the files

def dumps(cat: Catalog) -> str:
    """One product per line: [id, name, stack] or [id, name, stack, why not]."""
    rows = sorted(([i.id, i.name, i.stack] + ([i.blocked] if i.blocked else []) for i in cat.items), key=lambda r: r[0])
    return ('{"updated": %d, "items": [\n' % cat.updated
            + ",\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n]}\n")


def loads(text: str) -> Catalog:
    """Raises ValueError for anything that isn't a whole, sane list: names from it are typed into the game."""
    data = json.loads(text)
    try:
        updated, rows = float(data["updated"]), data["items"]
        items = [Item(str(r[0]), str(r[1]), min(99, max(1, int(r[2]))), str(r[3]) if len(r) > 3 else "") for r in rows]
    except (TypeError, KeyError, IndexError, AttributeError) as e:
        raise ValueError(f"not an item list: {e!r}") from None
    return _checked(Catalog(items, updated))


def _checked(cat: Catalog) -> Catalog:
    bad = next((i for i in cat.items if not _ID.fullmatch(i.id) or not _NAME.fullmatch(i.name)), None)
    if bad is not None:
        raise ValueError(f"not a product: {bad.id[:40]!r} {bad.name[:40]!r}")
    n = len(cat.tradable)
    if n < MIN_TRADABLE:
        raise ValueError(f"the list is incomplete ({n} items)")
    return cat


def load(saved: Path | None = None) -> Catalog:
    """The newest good list on disk (see the top of this file)."""
    bundled = loads(BUNDLED.read_text(encoding="utf-8"))
    try:
        cat = loads((saved or SAVED).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return bundled
    return cat if cat.updated > bundled.updated else bundled


# --------------------------------------------------------------------------- the API

def refresh(saved: Path | None = None, timeout: float = 15.0) -> Catalog:
    """Download the list and keep it for next time. Raises OSError (no connection) or ValueError (a bad answer)."""
    cat = build(_get("skyblock/bazaar", timeout), _get("resources/skyblock/items", timeout), time.time())
    try:
        write_text(saved or SAVED, dumps(cat))
    except OSError:
        pass                                # (it is used now and downloaded again next time)
    return cat


def _get(path: str, timeout: float) -> dict:
    req = urllib.request.Request(API + path, headers={"Accept-Encoding": "gzip"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read(MAX_BYTES)
            packed = r.headers.get("Content-Encoding") == "gzip"
    except http.client.HTTPException as e:
        raise ValueError(f"the answer was cut short: {e!r}") from None
    if packed:
        try:
            raw = zlib.decompressobj(31).decompress(raw, MAX_BYTES)
        except zlib.error as e:
            raise ValueError(f"a damaged answer: {e}") from None
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("success") is not True:
        raise ValueError("the API answered with an error")
    return data


def build(bazaar: dict, resources: dict, now: float) -> Catalog:
    """The list from the API's two answers."""
    products, listed = bazaar.get("products"), resources.get("items")
    if not isinstance(products, dict) or not isinstance(listed, list):
        raise ValueError("the API's answer has no products or items")
    info = {i["id"]: i for i in listed if isinstance(i, dict) and isinstance(i.get("id"), str)}
    items: list[Item] = []
    named: dict[str, list[Item]] = {}
    for pid in products:
        i = info.get(pid, {})
        name = " ".join(_COLOR_TAG.sub("", clean(str(i.get("name") or ""))).split())
        blocked = ("book" if pid.startswith("ENCHANTMENT_") else "shard" if pid.startswith("SHARD_") else
                   "essence" if pid.startswith("ESSENCE_") else "" if _NAME.fullmatch(name) else "unnamed")
        if not _ID.fullmatch(pid):
            continue
        stack = 1 if i.get("unstackable") is True else STACK.get(str(i.get("material")), 64)
        item = Item(pid, _spoken(pid) if blocked else name, stack, blocked)
        items.append(item)
        if not blocked:
            named.setdefault(norm(name), []).append(item)

    def traded(item: Item) -> tuple[float, str]:
        q = products[item.id]
        q = (q.get("quick_status") or {}) if isinstance(q, dict) else {}
        return (-sum(float(q.get(k) or 0) for k in ("buyMovingWeek", "sellMovingWeek", "buyOrders", "sellOrders")),
                item.id)

    # two products with one name can't be told apart by it: only the one that is traded can be picked
    twins = {i.id for same in named.values() for i in sorted(same, key=traded)[1:]}
    return _checked(Catalog([Item(i.id, i.name, i.stack, "twin") if i.id in twins else i for i in items], now))


def _spoken(pid: str) -> str:
    """A name for a product that has none in the item list: ENCHANTMENT_SHARPNESS_6 -> Sharpness VI."""
    kind, _, rest = pid.partition("_")
    if kind not in ("ENCHANTMENT", "SHARD", "ESSENCE") or not rest:
        kind, rest = "", pid
    words = re.sub(r"[^A-Z0-9]+", " ", rest).split()
    if kind == "ENCHANTMENT" and len(words) > 1 and words[-1].isdigit() and 1 <= int(words[-1]) <= len(ROMAN):
        words[-1] = ROMAN[int(words[-1]) - 1]
        return " ".join([w.capitalize() for w in words[:-1]] + words[-1:])
    return " ".join([w.capitalize() for w in words] + [kind.capitalize()] * (kind in ("SHARD", "ESSENCE")))
