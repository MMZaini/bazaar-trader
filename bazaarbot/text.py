"""Text helpers shared by the bazaar parsers: formatting-code stripping and number parsing."""

from __future__ import annotations

import re

_FORMAT = re.compile(r"§.")
_NUM = re.compile(r"(-?[\d,]*\.?\d+)\s*([kKmMbB])?")
_SUFFIX = {"k": 1e3, "m": 1e6, "b": 1e9}


def clean(text: str | None) -> str:
    """Strip legacy formatting codes (servers sometimes embed them in literal text) and outer whitespace."""
    return _FORMAT.sub("", text or "").strip()


# icon glyphs from the server's resource pack (Unicode private use areas), e.g. "\ue007 Flawless Onyx Gemstone"
_GLYPH = re.compile("[\ue000-\uf8ff\U000f0000-\U000ffffd\U00100000-\U0010fffd]")
# a symbol in front of the name, e.g. "\u2764 Flawless Ruby Gemstone"
_SYMBOL = re.compile("^[\u2010-\u2e7f\ufe0f\\s]+(?=\\w)")
_SPACE = re.compile(r"\s+")


def norm(text: str | None) -> str:
    """Lower-cased, formatting-free text for case-insensitive matching. Icon glyphs and a symbol in front are dropped
    and runs of spaces collapsed, so "\ue007 Flawless Onyx Gemstone" matches "Flawless Onyx Gemstone"."""
    return _SPACE.sub(" ", _SYMBOL.sub("", _GLYPH.sub("", clean(text)))).strip().lower()


def parse_number(text: str | None) -> float | None:
    """Parse '1,234.5', '4.8M', '202k', '71,680x' -> float. Returns None if no number is present."""
    if not text:
        return None
    m = _NUM.search(clean(text))
    if not m:
        return None
    value = float(m.group(1).replace(",", ""))
    if m.group(2):
        value *= _SUFFIX[m.group(2).lower()]
    return value


def parse_int(text: str | None) -> int | None:
    v = parse_number(text)
    return None if v is None else int(round(v))
