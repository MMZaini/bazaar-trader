"""Item list and trading any item: the list (tests without a connection), then the real client and engine against a
simulated bazaar (fake_server.py) that answers /bz like the game's.

Run: python tests/test_items.py   (or python -m pytest tests)
"""

from __future__ import annotations

import contextlib
import gzip
import io
import json
import signal
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import bazaarbot.__main__ as cli  # noqa: E402
import bazaarbot.engine.auto as auto  # noqa: E402
import bazaarbot.engine.core as core  # noqa: E402
from bazaarbot import catalog  # noqa: E402
from bazaarbot.bazaar.client import BazaarClient, ClientConfig, ItemNotFoundError  # noqa: E402
from bazaarbot.engine.config import OLD_KEYS, AutoConfig, BotConfig, item_names  # noqa: E402
from bazaarbot.engine.core import Engine  # noqa: E402
from bazaarbot.engine.auto import AutoController  # noqa: E402
from bazaarbot.engine.ledger import Ledger  # noqa: E402
from bazaarbot.text import norm  # noqa: E402
from fake_server import TAX, Clock, FakeServer, patched  # noqa: E402

LIST = catalog.loads(catalog.BUNDLED.read_text(encoding="utf-8"))


def raises(exc, fn, *args, **kw) -> Exception:
    try:
        fn(*args, **kw)
    except exc as e:
        return e
    raise AssertionError(f"expected {exc}")


# --------------------------------------------------------------------------- the list

def test_the_bundled_list_is_complete_and_every_name_can_be_typed():
    assert len(LIST.items) > 2000 and len(LIST.tradable) > 1000
    names = [norm(i.name) for i in LIST.tradable]
    assert len(set(names)) == len(names)                        # a name means one item
    assert len({i.id for i in LIST.items}) == len(LIST.items)
    for i in LIST.tradable:
        assert i.name.isascii() and i.name.isprintable() and i.name == i.name.strip() and "," not in i.name, i
        assert i.stack in (1, 16, 64) and LIST.find(i.name) is i and LIST.find(i.name.upper()) is i
    for name in OLD_KEYS.values():                              # what older versions traded is still there
        assert not LIST.find(name).blocked
    assert all(i.why[0] and i.why[1] for i in LIST.items if i.blocked) and {i.blocked for i in LIST.items} <= {
        "", *catalog.BLOCKED}


def test_search_finds_items_by_part_of_the_name_id_or_a_typo():
    def top(q, n=1):
        return [i.name for i in LIST.search(q)][:n]
    assert top("enchanted mithril") == top("ench mith") == top("MITHRIL enchanted") == ["Enchanted Mithril"]
    assert top("ice") == ["Ice"] and top("onyx", 6)[-1] == "Black Diamond"     # (its id is ONYX)
    assert top("enchanted diam", 2) == ["Enchanted Diamond", "Enchanted Diamond Block"]
    assert top("sharpness", 4) == ["Sharpness I", "Sharpness II", "Sharpness III", "Sharpness IV"]
    assert top("jacobs ticket") == ["Jacob's Ticket"]
    assert "Lapis Lazuli" in [i.name for i in LIST.search("ink_sack:4")]
    assert top("enchnated mithrl") == ["Enchanted Mithril"] and top("qqqqqq") == []
    assert [i.blocked for i in LIST.search("sharpness 5")] == ["book"] and top("sharpness 5") == ["Sharpness V"]
    for q in ("", "   ", "'", "--"):
        assert len(LIST.search(q)) == len(LIST.items)
    blocked = [bool(i.blocked) for i in LIST.search("wither")]
    assert blocked == sorted(blocked) and any(blocked) and not blocked[0]       # those that can't be traded last
    for i in LIST.tradable:
        assert LIST.search(i.name)[0] is i, i                   # typing a whole name always puts it first


def answers(products=None, items=None) -> dict[str, dict]:
    """The API's two answers: the bundled list, changed by the arguments."""
    p = {i.id: {"quick_status": {"buyMovingWeek": 5}} for i in LIST.items}
    info = [{"id": i.id, "name": i.name, **({"unstackable": True} if i.stack == 1 else {})}
            for i in LIST.items if i.blocked in ("", "twin")]
    return {"skyblock/bazaar": {"success": True, "products": {**p, **(products or {})}},
            "resources/skyblock/items": {"success": True, "items": info + (items or [])}}


class Web:
    """Answers urlopen like the API does (or fails like it can)."""

    def __init__(self, data: dict | None = None, raw: bytes | None = None, error: Exception | None = None, packed=True):
        self.data, self.raw, self.error, self.packed, self.asked = data, raw, error, packed, []

    def __enter__(self):
        self.real, catalog.urllib.request.urlopen = catalog.urllib.request.urlopen, self.open
        return self

    def __exit__(self, *_a):
        catalog.urllib.request.urlopen = self.real

    def open(self, req, timeout):
        self.asked.append(req)
        if self.error:
            raise self.error
        body = self.raw if self.raw is not None else json.dumps(
            self.data[req.full_url.removeprefix(catalog.API)]).encode()
        r = io.BytesIO(gzip.compress(body) if self.packed and self.raw is None else body)
        r.headers = {"Content-Encoding": "gzip"} if self.packed else {}
        return r


def test_a_download_is_cleaned_used_and_kept_for_next_time():
    saved = Path(tempfile.mkdtemp()) / "data" / "items.json"
    new = {"NEW_THING": {}, "ENCHANTMENT_NEW_3": {}, "ENCHANTED_HAY_BLOCK": {"quick_status": {}}, "bad id\n": {}}
    with Web(answers(new, [{"id": "NEW_THING", "name": "%%red%%§cNew  Thing", "material": "ENDER_PEARL"}])) as web:
        cat = catalog.refresh(saved)
    assert all(not r.headers.keys() - {"Accept-encoding"} for r in web.asked)           # nothing about the user is sent
    assert cat.find("new thing") == catalog.Item("NEW_THING", "New Thing", 16)
    assert cat.find("New III").blocked == "book" and not any("\n" in i.id for i in cat.items)
    assert [i.id for i in cat.items if i.name == "Enchanted Hay Bale" and not i.blocked] == ["ENCHANTED_HAY_BALE"]
    again = catalog.load(saved)
    assert [(i.id, i.name, i.stack, i.blocked) for i in again.items] == [(i.id, i.name, i.stack, i.blocked) for i in cat.items]
    assert not again.stale() and again.stale(again.updated + 2 * catalog.STALE_S)
    with Web(answers(), packed=False):                                                  # (not compressed)
        assert len(catalog.refresh(saved).tradable) == len(LIST.tradable)


def test_a_failed_or_broken_download_keeps_the_list():
    saved = Path(tempfile.mkdtemp()) / "items.json"
    assert len(catalog.load(saved).items) == len(LIST.items)                            # nothing saved yet: the bundled
    short = answers()
    short["resources/skyblock/items"]["items"] = short["resources/skyblock/items"]["items"][:100]
    fail = {"skyblock/bazaar": {"success": False, "cause": "throttled"}}
    for web in (Web(error=OSError("no connection")), Web(error=TimeoutError()), Web(raw=b"<html>busy</html>", packed=False),
                Web(raw=b"not gzip"), Web(raw=gzip.compress(b'{"success": true, "prod')), Web(fail), Web(short),
                Web({k: {"success": True} for k in answers()}), Web({k: [] for k in answers()}),
                Web(error=catalog.http.client.IncompleteRead(b"x"))):
        with web:
            raises((OSError, ValueError), catalog.refresh, saved)
        assert not saved.exists()
    # a saved copy that is damaged, cut short, or holds something that can't be typed is ignored
    good = catalog.dumps(catalog.Catalog(LIST.items, LIST.updated + 60))
    for text in ("", "{", "[]", '{"updated": 1}', '{"updated": 9e12, "items": []}', good[:5000],
                 good.replace('"Sludge Juice"', '"Sludge\\nJuice"'), good.replace('"Sludge Juice"', '"§cSludge"'),
                 good.replace('"Sludge Juice"', '""'), good.replace('"SLUDGE_JUICE"', '"sludge juice"')):
        saved.write_text(text, encoding="utf-8")
        assert catalog.load(saved).updated == LIST.updated, text[:40]
    saved.write_text(good, encoding="utf-8")
    assert catalog.load(saved).updated == int(LIST.updated + 60)                        # newer and whole: used
    saved.write_text(catalog.dumps(catalog.Catalog(LIST.items, LIST.updated - 60)), encoding="utf-8")
    assert catalog.load(saved).updated == LIST.updated                                  # older than the app's own


def test_settings_of_older_versions_are_read():
    path = Path(tempfile.mkdtemp()) / "bot.json"

    def load(**data):
        path.write_text(json.dumps(data), encoding="utf-8")
        return BotConfig.load(path).items
    assert load(items=["ink_sac_flip", "onyx_flip"], item="Enchanted Ink Sac") == ["Enchanted Ink Sac",
                                                                                   "Flawless Onyx Gemstone"]
    assert load(item="Summoning Eye") == ["Summoning Eye"] and load(items=[], item="Summoning Eye") == []
    assert load(items=["Ice", "ice", " Ice ", 5, None, ""]) == ["Ice"] and load(items="Ice") == [] and load() == []
    assert item_names(list(OLD_KEYS)) == list(OLD_KEYS.values())


# --------------------------------------------------------------------------- the menus, for every item

def open_page(srv: FakeServer, item: catalog.Item, method: str = "command", sbid: bool = True):
    c = BazaarClient(srv, cfg=ClientConfig(item=item.name, item_sbid=item.id if sbid else None, open_method=method))
    p = c.read_product()
    c.close()
    return p


def test_every_item_is_found_through_the_bazaar_search():
    """Each search lists every product with the name in its own, as the game does, in either order."""
    clock = Clock()
    with patched(clock):
        for reverse in (False, True):
            srv = FakeServer(LIST.items, clock=clock, reverse=reverse)
            unlisted = []
            for item in LIST.tradable:
                try:
                    p = open_page(srv, item)
                except ItemNotFoundError as e:
                    unlisted.append(item.name)
                    assert "among its first 24 results" in str(e)
                    continue
                assert p.sbid == item.id and (p.best_bid, p.best_ask) == (1000.0, 1200.0), item
            # names this short are part of hundreds of others: they can be on a later page of results
            assert set(unlisted) <= {"X", "Y", "Z", "Ice"}, unlisted
            assert len(srv.commands) == len(LIST.tradable) + len(unlisted)      # one search each, two if unlisted
        srv = FakeServer(LIST.items, clock=clock)
        for item in LIST.tradable[::25]:                        # through the NPC's menu and its Search sign
            assert open_page(srv, item, method="npc").sbid == item.id
            assert open_page(srv, item, sbid=False).sbid == item.id             # by the name alone


def test_the_right_one_of_two_products_with_one_name_is_opened():
    twins = [i for i in LIST.items if i.name == "Enchanted Hay Bale"]
    assert len(twins) == 2
    with patched(Clock()) as clock:
        for reverse in (False, True):
            srv = FakeServer(LIST.items, clock=clock, reverse=reverse)
            assert open_page(srv, LIST.find("Enchanted Hay Bale")).sbid == "ENCHANTED_HAY_BALE"


def test_an_item_the_server_does_not_sell_is_searched_twice_then_reported():
    with patched(Clock()) as clock:
        srv = FakeServer(LIST.items, clock=clock, sold={"PACKED_ICE", "ENCHANTED_ICE"})
        srv.slots[0] = ["PACKED_ICE", 5]
        e = raises(ItemNotFoundError, open_page, srv, LIST.find("Ice"))
        assert str(e) == "the bazaar's search doesn't list Ice among its first 2 results"
        assert srv.commands == ["bz Ice", "bz Ice"]


# --------------------------------------------------------------------------- trading any item

def engine(srv: FakeServer, names: list[str], ledger: Ledger | None = None, finishing=False, **cfg) -> Engine:
    eng = Engine(BotConfig(items=names, **cfg), ledger=ledger or Ledger(Path(tempfile.mkdtemp()) / "t.db"),
                 bridge_factory=lambda: srv, items=LIST)
    eng.finishing = finishing
    eng._adopt_leftovers()
    eng._sleep = srv.clock.sleep
    eng._ensure_connected()
    eng._reconcile()
    return eng


def run(eng: Engine, srv: FakeServer, until, steps: int = 4000) -> None:
    """The engine's loop without its waits: what it would sleep passes on the clock."""
    for _ in range(steps):
        if until():
            return
        assert not eng.stopping, "the engine stopped"
        try:
            acted = eng._tick()
        except Exception as e:
            eng._handle_error(e)
            acted = False
        if not acted:
            srv.clock.sleep(5)
    raise AssertionError(f"never got there: {eng._describe()} {srv.orders}")


def trade_cycle(name: str, purse=200_000.0, stacks=None, part=1.0, **cfg) -> tuple[Engine, FakeServer, int]:
    """One whole cycle of ``name`` with the real client and engine; the books must match the server's purse."""
    with patched(Clock()) as clock:
        srv = FakeServer(LIST.items, purse=purse, clock=clock, stacks=stacks)
        srv.slots[:3] = [["DIAMOND", 64], ["COBBLESTONE", 12], ["SAND", 1]]             # the player's own things
        eng = engine(srv, [name], **cfg)
        most = {"n": 0}

        def done():
            most["n"] = max([most["n"]] + [o["amount"] for o in srv.orders if o["side"] == "BUY"])
            srv.fill(part)
            return eng.cycles == 1
        run(eng, srv, done)
        srv_profit = srv.purse - purse + sum(o["price"] * o["amount"] for o in srv.orders if o["side"] == "BUY")
        assert eng.errors == 0 and abs(eng.realized - srv_profit) < 2.0 and eng.realized > 0, (eng.realized, srv_profit)
        assert srv.slots[:3] == [["DIAMOND", 64], ["COBBLESTONE", 12], ["SAND", 1]]
        assert {o["pid"] for o in srv.orders} <= {LIST.find(name).id}
        return eng, srv, most["n"]


def test_a_whole_cycle_for_every_stack_size_and_kind_of_name():
    for name, per_slot in (("Enchanted Mithril", 64), ("Ender Pearl", 16), ("Booster Cookie", 1),
                           ("Flawless Ruby Gemstone", 64), ('"Fragranced" Brown Mushroom "Paste"', 64),
                           ("Jacob's Ticket", 64), ("Flawless Onyx Gemstone", 1), ("Enchanted Hay Bale", 64)):
        assert LIST.find(name).stack == per_slot, name
        eng, srv, bought = trade_cycle(name)
        # a buy run is at most two inventories' worth (33 free slots here), or what the purse can pay
        assert bought == min(2 * 33 * per_slot, int(199_999 // 1000.1)), (name, bought)
        assert eng.realized == round(bought * (round(1199.9 * (1 - TAX), 10) - 1000.1), 1) or abs(
            eng.realized - bought * (1199.9 * (1 - TAX) - 1000.1)) < 2


def test_a_wrong_stack_size_in_the_list_does_no_harm():
    # the list says 64, they really don't stack: the server's own limit applies, the inventory fills up, all is sold
    eng, srv, bought = trade_cycle("Enchanted Mithril", purse=5e6, stacks={"ENCHANTED_MITHRIL": 1}, part=0.4)
    assert bought == 256 and eng.client.stack == 1
    # the list says 1, they really stack to 64: a smaller first run, then the real size is known
    eng, srv, bought = trade_cycle("Flawless Onyx Gemstone", stacks={"FLAWLESS_ONYX_GEM": 64})
    assert bought == 66 and eng.client.stack == 64


def test_several_items_trade_at_once():
    names = ["Enchanted Mithril", "Booster Cookie", "Ender Pearl"]
    with patched(Clock()) as clock:
        srv = FakeServer(LIST.items, purse=300_000.0, clock=clock)
        eng = engine(srv, names)

        def done():
            srv.fill(0.5)
            return all(ln.cycles >= 1 for ln in eng.lanes)
        run(eng, srv, done)
        assert eng.errors == 0 and [ln.item for ln in eng.lanes] == names


def test_finishing_up_with_nothing_chosen_sells_what_is_left_and_stops():
    for leftover in (True, False):
        with patched(Clock()) as clock:
            srv = FakeServer(LIST.items, purse=300_000.0, clock=clock)
            ledger = Ledger(Path(tempfile.mkdtemp()) / "t.db")
            if leftover:                            # an earlier run, stopped while it held some and was buying more
                eng = engine(srv, ["Enchanted Mithril"], ledger)
                run(eng, srv, lambda: srv.fill(0.3) or eng.sells)
                assert core.saved_states(ledger)
            purse = srv.purse
            srv.commands.clear()
            eng = engine(srv, [], ledger, item="", finishing=True)
            assert [ln.item for ln in eng.lanes] == ["Enchanted Mithril"] * leftover
            run(eng, srv, lambda: srv.fill() or eng.stopping)
            assert srv.orders == [] and srv.held("ENCHANTED_MITHRIL") == 0 and (srv.purse > purse) == leftover
            assert all(c == "bz" or c == "bz Enchanted Mithril" for c in srv.commands), srv.commands    # (never "bz ")
            assert {norm(i) for i in core.saved_states(ledger)} <= {"enchanted mithril"}


def test_an_item_the_server_does_not_sell_is_dropped_and_the_others_share_its_coins():
    with patched(Clock()) as clock:
        srv = FakeServer(LIST.items, purse=300_000.0, clock=clock, sold={"ENCHANTED_MITHRIL", "PACKED_ICE"})
        eng = engine(srv, ["Enchanted Mithril", "Ice"])
        notes = []
        eng.note = lambda msg, level="info", **_k: notes.append((level, msg))
        run(eng, srv, lambda: len(eng.lanes) == 1 and eng.lanes[0].buy is not None)
        assert eng.lanes[0].item == "Enchanted Mithril" and eng.lanes[0].share == 1.0 and not eng.finishing
        assert [m for lv, m in notes if lv == "error"] == [
            "Ice isn't traded: the bazaar's search doesn't list Ice. This server's bazaar doesn't seem to sell it"]


def test_the_bot_stops_when_the_server_sells_none_of_the_items():
    with patched(Clock()) as clock:
        srv = FakeServer(LIST.items, clock=clock, sold={"PACKED_ICE"})
        eng = engine(srv, ["Ice"])
        for _ in range(50):
            if eng.stopping:
                break
            try:
                eng._tick()
            except Exception as e:
                eng._handle_error(e)
        assert eng.stopping and eng.lanes == [] and srv.orders == [] and srv.purse == 1e9


def test_a_search_that_fails_later_does_not_drop_an_item_that_was_traded():
    with patched(Clock()) as clock:
        srv = FakeServer(LIST.items, clock=clock)
        eng = engine(srv, ["Ice"])
        run(eng, srv, lambda: eng.lane.buy is not None)
        item = srv.items.pop("ICE")                             # the search stops listing it for a while
        for _ in range(4):
            eng.lane.buy.placed_at = eng.lane.buy.checked_at = 0.0
            try:
                eng._tick()
            except ItemNotFoundError as e:
                eng._acting = eng.lane
                eng._handle_error(e)
        srv.items["ICE"] = item
        assert [ln.item for ln in eng.lanes] == ["Ice"] and not eng.finishing
        run(eng, srv, lambda: (srv.fill() or eng.cycles == 1))


def test_auto_mode_skips_items_the_server_does_not_sell_and_remembers():
    with patched(Clock()) as clock:
        srv = FakeServer(LIST.items, purse=300_000.0, clock=clock, sold={"ENCHANTED_MITHRIL", "BOOSTER_COOKIE"})
        names = ["Enchanted Mithril", "Ice", "Booster Cookie"]
        cfg = BotConfig(items=names, auto=AutoConfig(enabled=True))
        eng = Engine(cfg, ledger=Ledger(Path(tempfile.mkdtemp()) / "t.db"), bridge_factory=lambda: srv, items=LIST)
        ctl = eng.auto = AutoController(eng, cfg.auto, names)
        eng._ensure_connected()
        eng._reconcile()
        run(eng, srv, lambda: ctl.state == "bench" and eng.lanes and all(ln.reconciled for ln in eng.lanes) or
            (eng._reconcile() if any(not ln.reconciled for ln in eng.lanes) else None))
        assert sorted(ln.item for ln in eng.lanes) == ["Booster Cookie", "Enchanted Mithril"] and ctl.missing == {"Ice"}
        assert {t.item: t.why for t in ctl.theory if t.why} == {"Ice": "this server's bazaar doesn't list it"}
        n = srv.commands.count("bz Ice")
        ctl._begin_round("again")
        assert n == 2 and "Ice" not in ctl._scan["todo"]


# --------------------------------------------------------------------------- the command line

def command(*argv, saved=()) -> tuple[BotConfig | None, str]:
    """Run ``python -m bazaarbot run`` with a stand-in engine: (the config it would trade with, what it printed)."""
    made = []

    class NoEngine:
        def __init__(self, cfg, items=None):
            assert items is LIST
            made.append(cfg)
            self.lanes, self.run, self.stop = [], (lambda: None), (lambda: None)

    class NoPilot(NoEngine):
        def __init__(self, _eng, _auto, candidates):
            assert candidates == made[0].items
            self.run = lambda: None

    out = io.StringIO()
    new = {(cli, "setup_logging"): lambda: None, (core, "Engine"): NoEngine, (auto, "AutoPilot"): NoPilot,
           (catalog, "load"): lambda: LIST, (BotConfig, "load"): lambda: BotConfig(items=list(saved))}
    old = {(on, name): getattr(on, name) for on, name in new}
    sigint = signal.getsignal(signal.SIGINT)
    try:
        for (on, name), fn in new.items():
            setattr(on, name, fn)
        with contextlib.redirect_stderr(out), contextlib.suppress(SystemExit):
            cli.run(list(argv))
    finally:
        signal.signal(signal.SIGINT, sigint)
        for (on, name), fn in old.items():
            setattr(on, name, fn)
    return made[0] if made else None, out.getvalue()


def test_items_on_the_command_line():
    def items(*argv, **kw):
        return command(*argv, **kw)[0].items
    assert items("--items", "enchanted mithril, JACOB'S TICKET,Ice") == ["Enchanted Mithril", "Jacob's Ticket", "Ice"]
    assert items("--preset", "mithril_flip,onyx_flip") == ["Enchanted Mithril", "Flawless Onyx Gemstone"]
    assert items(saved=["Ice", "Coal"]) == ["Ice", "Coal"]              # those chosen in the app
    cfg, _ = command("--auto", "--keep", "2", "--items", "Ice,Coal")
    assert cfg.auto.enabled and cfg.auto.keep == 2 and cfg.items == ["Ice", "Coal"]
    cfg, _ = command("--item", "Some Server Item", "--strategy", "top_order_flip", saved=["Ice"])
    assert cfg.items == [] and cfg.item == "Some Server Item"           # (--item trades what the list doesn't have too)
    assert command("--finish")[0].items == []                           # selling out needs no items

    for argv, said in (((), "no items to trade"), (("--items", "Enchanted Mithrl"), "did you mean Enchanted Mithril"),
                       (("--items", "Sharpness VI"), "Sharpness VI can't be traded"),
                       (("--item", "Sharpness VI"), "Sharpness VI can't be traded"),
                       (("--item", "Ice", "--auto"), "not with --items or --auto"),
                       (("--items", "Ice", "--strategy", "top_order_flip"), "--strategy applies to --item only")):
        cfg, out = command(*argv)
        assert cfg is None and said in out, (argv, out)


if __name__ == "__main__":
    n = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            n += 1
    print(f"{n} tests passed")
