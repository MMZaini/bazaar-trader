import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bazaarbot.text import clean, norm, parse_int, parse_number  # noqa: E402


def test_clean_strips_legacy_codes_anywhere():
    # Hypixel scoreboards embed non-standard codes mid-number
    assert clean("§6§fPiggy: §6301,788§j§6,444") == "Piggy: 301,788,444"


def test_norm_is_case_insensitive():
    assert norm("  §aCreate Buy Order ") == "create buy order"


def test_norm_ignores_icon_glyphs():
    # live: the bazaar search result is named "\ue007 Flawless Onyx Gemstone" (a resource-pack icon)
    assert norm("\ue007 Flawless Onyx Gemstone") == norm("Flawless Onyx Gemstone")
    assert norm("BUY  \ue007  Flawless Onyx Gemstone") == "buy flawless onyx gemstone"
    assert norm("Summoning Eye") == "summoning eye"


def test_parse_numbers():
    assert parse_number("Price per unit: 1,234.5 coins") == 1234.5
    assert parse_number("worth 4.8M coins") == 4_800_000
    assert parse_number("bought for 202k each") == 202_000
    assert parse_int("Buy up to 71,680x.") == 71_680
    assert parse_number("nothing here") is None


if __name__ == "__main__":
    n = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            n += 1
    print(f"{n} tests passed")
