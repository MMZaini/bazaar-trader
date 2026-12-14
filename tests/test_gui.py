"""Desktop app tests: the real window on a temporary config and ledger, with a fake engine and bridge. Nothing is
shown on screen, no Minecraft and no trading.

Run: python tests/test_gui.py   (or python -m pytest tests)
"""

from __future__ import annotations

import json
import logging
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import bazaarbot.engine.config as config  # noqa: E402
import bazaarbot.engine.core as core  # noqa: E402

TMP = Path(tempfile.mkdtemp())
for m in (config, core):                # before the app reads them
    m.CONFIG_DIR, m.DATA_DIR = TMP / "config", TMP / "data"

from PySide6.QtCore import QPoint, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QWheelEvent  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QLabel, QScrollArea  # noqa: E402

import bazaarbot.gui.app as gui  # noqa: E402
from bazaarbot.__main__ import setup_logging  # noqa: E402
from bazaarbot.bridge import BridgeDisconnected  # noqa: E402
from bazaarbot.engine.config import BotConfig  # noqa: E402
from bazaarbot.engine.presets import PRESETS  # noqa: E402
from bazaarbot.gui import pages, theme  # noqa: E402
from bazaarbot.gui.widgets import Table, compact, thin, tick_label, ticks  # noqa: E402
from test_auto import MI, SL, SLUDGE, fill_all, market  # noqa: E402
from test_auto import FakeBridge as EngineBridge  # noqa: E402
from test_engine import ITEM, FakeBazaar, _filled  # noqa: E402

assert gui.CONFIG_DIR == TMP / "config" and gui.DATA_DIR == TMP / "data"
BOT, UI = TMP / "config" / "bot.json", TMP / "config" / "ui.json"


class FakeBridge:
    """Minecraft, in a server."""

    def __init__(self, *_a, **_k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False

    def ping(self):
        return {"inGame": True}


class FakeEngine:
    """What the app uses of the engine. ``run`` lasts until it is stopped."""
    made: list["FakeEngine"] = []

    def __init__(self, cfg, on_event=None):
        self.cfg, self.on_event = cfg, on_event
        self.finishing = self.paused = self.stopped = False
        self.session_start, self.start_equity, self.lanes = time.time(), 1000.0, []
        self.data: dict = {"status": "running", "connected": True, "live": True, "input_lock": "on", "lanes": lanes(),
                           "items": []}
        FakeEngine.made.append(self)

    def run(self):
        while not self.stopped:
            time.sleep(0.01)

    def stop(self):
        self.stopped = True

    def pause(self, on):
        self.paused = on

    def finish(self):
        self.finishing = True

    def snapshot(self):
        status = {"status": "stopped", "detail": "session profit +5"} if self.stopped else {}
        return {**self.data, "paused": self.paused, "finishing": self.finishing, **status}


class FakePilot:
    def __init__(self, engine, cfg, candidates):
        self.engine, self.run, self.stop = engine, engine.run, engine.stop


RealEngine, RealPilot = gui.Engine, gui.AutoPilot
gui.Bridge, gui.Engine, gui.AutoPilot = FakeBridge, FakeEngine, FakePilot


def lanes(n: int = 4, scale: float = 1.0) -> list[dict]:
    now, out = time.time(), []
    for i, p in enumerate(list(PRESETS.values())[:n]):
        bid = 80_004.1 * scale * (i + 1)
        buy = dict(qty=1400, claimed=820, price=bid, placed_at=now - 95, checked_at=now, next_check=now + 9)
        sell = dict(qty=390, amount=512, sold=122, price=bid * 1.1, net_each=bid * 1.08, placed_at=now, next_check=now)
        out.append(dict(item=p.item, share=1 / n, bid=bid, ask=bid * 1.1, tax=0.0125, pos_qty=1210, pos_cost=bid * 1210,
                        avg_cost=bid, buy=buy, sells=[sell], realized=5e6 * scale, rate=-2e7 * scale, late_avg=1.8,
                        late_max=9.0, reconciled=True, reprice_interval=15, cycle_elapsed=60.0))
    return out


def pump(seconds: float = 0.05) -> None:
    end = time.time() + seconds
    while time.time() < end:
        QApplication.processEvents()
        time.sleep(0.005)


def window(**saved) -> gui.MainWindow:
    """A window on a fresh config (``saved``: what bot.json holds)."""
    for f in (BOT, UI):
        f.unlink(missing_ok=True)
    if saved:
        BOT.parent.mkdir(parents=True, exist_ok=True)
        BOT.write_text(json.dumps(saved), encoding="utf-8")
    return reopen()


def reopen() -> gui.MainWindow:
    _app, w = gui.create_app()
    w.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    w.show()
    pump()
    return w


def stop(w: gui.MainWindow) -> None:
    w.host.stop()
    w.host.thread.join(2)
    pump()


def click(button) -> None:
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)


# --------------------------------------------------------------------------- settings

def test_bz_is_first_and_the_default():
    w = window()
    box = w.settings.open_method
    assert box.itemText(0) == "/bz command" and box.currentIndex() == 0
    assert BotConfig().open_method == "command"
    w.close()
    assert json.loads(BOT.read_text())["open_method"] == "command"


def test_saved_npc_choice_survives():
    # the options were reordered: a saved choice must not turn into the other one
    w = window(open_method="npc", npc_name="Trader")
    assert w.settings.open_method.currentData() == "npc"
    w.close()
    saved = json.loads(BOT.read_text())
    assert saved["open_method"] == "npc" and saved["npc_name"] == "Trader"      # (kept, though not shown)


def test_npc_name_and_keep_are_gone():
    w = window(auto={"enabled": True, "keep": 3})
    texts = " ".join(x.text() for x in w.findChildren(QLabel)).lower()
    assert "npc name" not in texts and "keep the best" not in texts
    w.close()
    assert json.loads(BOT.read_text())["auto"] == {"enabled": True, "keep": 1}  # (no hidden leftover)


def test_settings_are_saved_when_changed():
    w = window(items=["onyx_flip"])
    w.settings.check.setValue(30)
    w.settings.stop_profit.setValue(5_000_000)
    w.settings.limit_action.setCurrentIndex(1)
    click(w.dash.trade.tiles["ink_sac_flip"])
    pump(0.6)
    c = BotConfig.load(BOT)
    assert (c.check_interval_s, c.stop_profit, c.limit_action) == (30.0, 5_000_000.0, "stop")
    assert c.items == ["onyx_flip", "ink_sac_flip"]
    w.close()
    w = reopen()
    assert w.settings.check.value() == 30 and w.settings.limit_action.currentData() == "stop"
    assert w.dash.trade.ticked() == ["onyx_flip", "ink_sac_flip"]
    w.close()


def test_every_setting_is_remembered():
    """Change everything, then read it back without closing the window first (as after a crash)."""
    w = window()
    s, t = w.settings, w.dash.trade
    s.open_method.setCurrentIndex(1)
    s.check.setValue(42)
    s.stop_on.click()
    s.stop_min.setValue(90)
    s.stop_profit.setValue(1_000_000)
    s.stop_loss.setValue(2_000_000)
    s.stop_cycles.setValue(7)
    s.limit_action.setCurrentIndex(1)
    s.theme.buttons["dark"].click()
    t.none_btn.click()
    t.tiles["tungsten_flip"].click()
    t.tiles["ink_sac_flip"].click()
    t.mode.buttons["auto"].click()
    pump(0.6)
    again = reopen()
    for win in (again, w):              # (w closes last and saves the same)
        s, t = win.settings, win.dash.trade
        assert (s.open_method.currentData(), s.check.value(), s.stop_on.isChecked()) == ("npc", 42, True)
        assert [n.value() for n in (s.stop_min, s.stop_profit, s.stop_loss, s.stop_cycles)] == [90, 10**6, 2 * 10**6, 7]
        assert s.limit_action.currentData() == "stop" and s.theme.value() == "dark"
        assert t.ticked() == ["ink_sac_flip", "tungsten_flip"] and t.auto()
    w.set_theme("system")
    again.close()
    w.close()


def test_stop_switch_greys_the_limits_but_keeps_them():
    w = window(stop_enabled=True, stop_loss=5_000_000.0)
    s = w.settings
    w.tabs.button(1).setChecked(True)
    assert s.stop_on.isChecked() and s.stop_loss.isEnabled() and "whichever comes first" in s.stop_help.text()
    click(s.stop_on)
    assert not any(x.isEnabled() for x in (s.stop_min, s.stop_profit, s.stop_loss, s.stop_cycles, s.limit_action))
    assert not any(x.isEnabled() for x in s.limits.findChildren(QLabel))        # (their names too)
    assert s.stop_loss.value() == 5_000_000 and "until you press Stop" in s.stop_help.text()
    click(w.start_btn)
    assert not FakeEngine.made[-1].cfg.stop_enabled and not s.stop_on.isEnabled()
    stop(w)
    assert s.stop_on.isEnabled() and s.check.isEnabled() and not s.stop_loss.isEnabled()    # (still switched off)
    w.close()
    w = reopen()
    assert not w.settings.stop_on.isChecked() and w.settings.stop_loss.value() == 5_000_000
    w.settings.stop_on.click()
    assert w.settings.stop_loss.isEnabled()
    w.settings.stop_loss.setValue(0)
    assert w.settings.stop_help.text() == "Set at least one limit"
    w.close()


def test_off_can_be_typed_over():
    w = window(stop_enabled=True)
    w.tabs.button(1).setChecked(True)
    box = w.settings.stop_min
    assert box.text() == "Off"
    w.activateWindow()
    click(box.lineEdit())               # selects it all, as a number
    pump()
    assert box.text() == "0 min" and box.lineEdit().selectedText() == "0"
    QTest.keyClicks(box, "90")
    assert box.value() == 90 and box.text() == "90 min"
    box.selectAll()
    QTest.keyClicks(box, "0")
    w.settings.stop_profit.setFocus()
    pump()
    assert box.value() == 0 and box.text() == "Off"
    w.close()


def test_wheel_never_changes_a_setting():
    w = window(check_interval_s=15)
    for box in (w.settings.check, w.settings.open_method):
        before = box.currentIndex() if hasattr(box, "currentIndex") else box.value()
        QApplication.sendEvent(box, QWheelEvent(QPointF(5, 5), QPointF(5, 5), QPoint(0, -120), QPoint(0, -120),
                                                Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                                                Qt.ScrollPhase.NoScrollPhase, False))
        assert (box.currentIndex() if hasattr(box, "currentIndex") else box.value()) == before
    w.close()


# --------------------------------------------------------------------------- running

def test_start_pause_stop():
    w = window(items=["ink_sac_flip", "onyx_flip"], auto={"enabled": True})
    assert w.start_btn.isVisible() and not w.stop_btn.isVisible() and w.dash.trade.isVisible()
    click(w.start_btn)
    e = FakeEngine.made[-1]
    assert w.host.pilot is not None and e.cfg.items == ["onyx_flip", "ink_sac_flip"] and e.cfg.auto.keep == 1
    assert w.stop_btn.isVisible() and not w.start_btn.isVisible()
    assert w.dash.items_card.isVisible() and not w.dash.trade.isVisible()
    assert not w.settings.check.isEnabled() and w.settings.theme.isEnabled()    # (only the theme can change)

    click(w.stop_btn)                   # the second click of a double-click on Start
    assert not e.stopped
    pump(gui.CLICK_GUARD + 0.15)
    click(w.pause_btn)
    assert e.paused and w.pause_btn.text() == "Resume" and w.pill.text() == "Paused"
    click(w.pause_btn)
    assert not e.paused and w.pause_btn.text() == "Pause"
    click(w.stop_btn)
    assert e.stopped
    w.host.thread.join(2)
    pump()
    assert w.start_btn.isVisible() and w.dash.trade.isVisible() and w.settings.check.isEnabled()
    assert w.pill.text() == "Stopped" and w.detail.full_text() == "Session profit +5"
    assert w.dash.stats.isVisible()     # the last session's numbers stay
    w.close()


def test_finish_up_asks_first():
    w = window(items=["onyx_flip"], auto={"enabled": False})
    asked, real = [], gui.ask
    try:
        gui.ask = lambda *a: asked.append(a) or False
        click(w.finish_btn)
        assert asked and not w.host.running
        gui.ask = lambda *a: True
        click(w.finish_btn)             # while stopped: starts only to sell out
        assert w.host.running and w.host.pilot is None and FakeEngine.made[-1].finishing
        assert w.finish_btn.text() == "Finishing…" and not w.finish_btn.isEnabled()
    finally:
        gui.ask = real
    stop(w)
    w.close()


def test_nothing_ticked_does_not_start():
    w = window(items=["onyx_flip"])
    said, real = [], gui.tell
    gui.tell = lambda _w, msg: said.append(msg)
    try:
        click(w.dash.trade.none_btn)
        click(w.start_btn)
    finally:
        gui.tell = real
    assert said and not w.host.running
    w.close()


def test_closing_while_running_asks():
    w = window(items=["onyx_flip"])
    click(w.start_btn)
    real = gui.ask
    try:
        gui.ask = lambda *a: False
        assert not w.close() and w.host.running
        gui.ask = lambda *a: True
        assert w.close() and not w.host.running
    finally:
        gui.ask = real


def test_status_line():
    now = time.time()

    def txt(**s):
        return gui.status_text({"status": "running", **s}, now)
    bench = [dict(item="Onyx", started=True, ends=now + 61), dict(item="Ink", started=False, ends=None)]
    assert txt(auto=dict(state="bench", bench=bench[:1])) == "Auto: benchmarking 1 item, 1m 01s left"
    assert txt(auto=dict(state="bench", bench=bench)) == ("Auto: benchmarking 2 items · Ink: selling older stock first")
    assert txt(auto=dict(state="run", kept=["Onyx"], bench_rate=10.0, run_rate=-5.0)) == \
        "Auto: trading Onyx · benchmark +10/h, now -5/h"
    assert "looking again in 7m 00s" in txt(auto=dict(state="hold", hold_why="no margin", wait_until=now + 420.5))
    assert txt(items=["A", "B", "C"]) == "Trading 3 items"
    assert txt(finishing=True) == "Selling everything, then stopping"
    assert txt(status="attention", detail="daily limit reached") == "Daily limit reached"


def test_needs_you_stands_out():
    w = window(items=["onyx_flip"])
    click(w.start_btn)
    e = FakeEngine.made[-1]
    e.data.update(status="attention", detail="Move the player next to the Bazaar NPC", input_lock="off")
    w.refresh()
    assert w.pill.text() == "Needs you" and w.status.property("tone") == "bad"
    e.data.update(status="running", detail="")
    w.refresh()
    assert w.pill.text() == "Running" and not w.status.property("tone")
    stop(w)
    w.close()


def cells(t: Table) -> list[list[str]]:
    return [[(t.item(r, c).text() if t.item(r, c) else "") for c in range(t.columnCount())] for r in range(t.rowCount())]


def wait(until, timeout: float = 12.0, each=None) -> None:
    end = time.time() + timeout
    while not until():
        assert time.time() < end, "not reached"
        if each:
            each()
        pump(0.05)


class Minecraft:
    """Minecraft as the real engine sees it: closed, then open in the menus, then in a server."""
    features: set = set()
    hello: dict = {}

    def __init__(self):
        self.open = self.joined = self.connected = False

    def connect(self):
        if not self.open:
            raise ConnectionRefusedError("closed")
        self.connected = True
        return self

    def close(self):
        self.connected = False

    def ping(self):
        if not self.connected:
            raise BridgeDisconnected("closed")
        return {"inGame": self.joined}

    def add_listener(self, _fn):
        pass

    def chat_seq(self):
        return 0


def test_starting_without_minecraft():
    """The dashboard says what is missing, step by step, and the session starts by itself (and only then)."""
    fake, mc = FakeBazaar(), Minecraft()
    market(fake)

    def engine(cfg, on_event=None):
        e = RealEngine(cfg, on_event=on_event, bridge_factory=lambda: mc)
        fake.interrupt = lambda: e.stopping or e.paused
        fake.on_filled = lambda side, item=ITEM: _filled(e, side, item)
        wait_for, e._stop.wait = e._stop.wait, lambda s=None: wait_for(min(s or 0, 0.1))     # (it looks every few s)
        return e

    real = gui.Engine, gui.Bridge, core.BazaarClient, gui.ask
    gui.Engine, gui.Bridge, core.BazaarClient = engine, _NoMinecraft, lambda *_a, **_k: fake
    gui.ask = lambda *a: True                                       # (closing while it runs)
    w = window(items=[MI, SL], auto={"enabled": False}, check_interval_s=5)
    d = w.dash
    try:
        wait(lambda: w.conn.text() == "Minecraft not running")
        assert "Bazaar Bridge" in w.detail.full_text()
        click(w.start_btn)
        assert d.waiting.isVisible() and d.steps.current == 0       # (at once, not after the first try)
        wait(lambda: w.pill.text() == "Waiting")
        assert w.detail.full_text() == "Open Minecraft with the Bazaar Bridge mod"
        assert not (d.items_card.isVisible() or d.orders_card.isVisible() or d.stats.isVisible() or d.trade.isVisible())
        assert "Trades the 2 items" in d.plan.text()
        assert w.stop_btn.isVisible() and not w.pause_btn.isVisible() and not w.finish_btn.isVisible()
        started = w.host.engine.session_start

        click_when_ready(w.stop_btn)                                # nothing happened: back to the setup
        wait(lambda: not w.host.running and d.trade.isVisible())
        assert not d.stats.isVisible() and d.recent.isVisible() and w.finish_btn.isVisible()
        assert "session profit" not in w.detail.full_text().lower()

        click(w.start_btn)
        mc.open = True
        wait(lambda: d.steps.current == 1)
        assert w.detail.full_text() == "Join the server in Minecraft" and "not in a server" in w.conn.text()
        mc.open = mc.connected = False                              # closed again before joining
        wait(lambda: d.steps.current == 0 and w.conn.text() == "Minecraft not running")
        mc.open = mc.joined = True
        wait(lambda: d.items_card.isVisible() and d.items.rowCount() == 2 and len(fake.orders) == 2)
        wait(lambda: w.pill.text() == "Running")
        assert not d.waiting.isVisible() and w.pause_btn.isVisible() and w.finish_btn.isVisible()
        assert w.host.engine.session_start > started + 0.2          # (a time limit doesn't count the wait)
        log = w.history.log.toPlainText()
        assert log.count("waiting for Minecraft with") >= 1 and "waiting for you to join" in log, log

        live = w.host.engine.session_start
        mc.open = mc.connected = False                              # lost while trading: the numbers stay
        wait(lambda: w.pill.text() == "Waiting")
        assert d.items_card.isVisible() and d.stats.isVisible() and not d.waiting.isVisible()
        mc.open = True
        wait(lambda: w.pill.text() == "Running")
        assert w.host.engine.session_start == live
    finally:
        w.close()
        gui.Engine, gui.Bridge, core.BazaarClient, gui.ask = real


class _NoMinecraft(FakeBridge):
    def __enter__(self):
        raise ConnectionRefusedError("closed")


def click_when_ready(button) -> None:
    wait(button.isEnabled)
    click(button)


def test_items_say_what_holds_them_up():
    ln = lanes(1)[0]
    new = {**ln, "reconciled": False}
    for snap, txt in ((dict(status="waiting", connected=False), "Waiting for Minecraft"),
                      (dict(status="waiting", connected=True), "Waiting for you to join the server"),
                      (dict(status="attention", connected=True), "On hold"),
                      (dict(status="running", paused=True), "Paused"),
                      (dict(status="reconciling", connected=True), "Starting: reading its orders")):
        assert pages._doing(new, None, 0.0, pages._held_up(snap)) == txt
    why = pages._held_up(dict(status="waiting", connected=False))
    assert pages._doing(ln, None, 0.0, why) == "Buying 820 / 1,400, selling 390"        # (they fill without the bot)
    idle = {**ln, "buy": None, "sells": [], "pos_qty": 0}
    assert pages._doing(idle, None, 0.0, why) == "Waiting for Minecraft"
    assert pages._doing(idle, None, 0.0) == "Waiting for a margin"


def test_paused_and_minecraft_closed():
    w = window(items=["onyx_flip"])
    click(w.start_btn)
    FakeEngine.made[-1].data.update(status="paused", paused=True, connected=False)
    FakeEngine.made[-1].paused = True
    w.refresh()
    assert w.pill.text() == "Paused" and w.conn.text() == "Minecraft not running"
    stop(w)
    w.close()


def test_with_the_real_engine():
    """Auto mode, pause, resume, finish up: the real engine and controller on the simulated bazaar."""
    fake = FakeBazaar()
    market(fake)

    def engine(cfg, on_event=None):
        def never():
            raise AssertionError("the test must not connect to Minecraft")
        e = RealEngine(cfg, on_event=on_event, bridge_factory=never)
        e.client, e.br = fake, EngineBridge()
        fake.interrupt = lambda: e.stopping or e.paused
        fake.on_filled = lambda side, item=ITEM: _filled(e, side, item)
        return e
    gui.Engine, gui.AutoPilot = engine, RealPilot
    real = gui.ask
    gui.ask = lambda *a: True
    w = window(items=[MI, SL], auto={"enabled": True}, check_interval_s=5)
    try:
        click(w.start_btn)
        wait(lambda: len(fake.orders) == 2 and w.dash.items.rowCount() == 2 and w.dash.orders.rowCount() == 3)
        assert w.pill.text() == "Running", w.pill.text()
        assert w.detail.full_text().startswith("Auto: benchmarking 2 items, 14m "), w.detail.full_text()
        assert sorted(r[0].split("\n")[0] for r in cells(w.dash.items)) == sorted([ITEM, SLUDGE])
        assert [r[1] for r in cells(w.dash.orders)] == ["Buy", "Buy", ""]
        wait(lambda: w.dash.s_purse.value.full_text() == f"{fake.purse_v:,.0f}")

        pump(gui.CLICK_GUARD)
        click(w.pause_btn)
        wait(lambda: w.pill.text() == "Paused")
        click(w.pause_btn)
        wait(lambda: w.pill.text() == "Running")

        click(w.finish_btn)
        wait(lambda: not w.host.running, 40.0, each=lambda: fill_all(fake, "SELL"))
        pump()
        assert w.pill.text() == "Stopped" and w.start_btn.isVisible() and w.dash.trade.isVisible()
        assert not fake.orders and fake.held == 0

        # every ticked item, bought and sold once
        w.dash.trade.mode.buttons["all"].click()
        click(w.start_btn)
        wait(lambda: w.host.engine.cycles >= 4, 30.0, each=lambda: fill_all(fake))
        # The simulated engine can finish four cycles before the next dashboard refresh.
        wait(lambda: w.detail.full_text().startswith(f"Trading {ITEM}, {SLUDGE}"))
        pump(gui.CLICK_GUARD)
        click(w.stop_btn)
        wait(lambda: not w.host.running)
        pump()
        done = w.host.engine.cycles
        assert w.dash.s_cycles.value.full_text() == f"{done}"
        assert w.dash.s_profit.value.full_text() == f"{w.host.engine.realized:+,.0f}"
        assert w.dash.recent_table.rowCount() == min(done, 10)
        w.tabs.button(2).setChecked(True)
        pump()
        rows = cells(w.history.cycles)
        assert len(rows) >= 2 and {r[1] for r in rows} <= {ITEM, SLUDGE}, rows
        assert "cycle" in w.dash.trade.tiles[MI].note + w.dash.trade.tiles[SL].note
        assert "ERROR" not in w.history.log.toPlainText(), w.history.log.toPlainText()
    finally:
        w.close()                       # (stops the engine if it still runs)
        gui.Engine, gui.AutoPilot, gui.ask = FakeEngine, FakePilot, real


# --------------------------------------------------------------------------- history

LOG = TMP / "data" / "bot.log"


def log_file(*lines: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    LOG.write_bytes("\n".join(lines).encode() + b"\n")


def test_dashboard_links_open_history():
    w = window()
    h = w.history
    for link, view, shown in ((w.dash.full_log, "log", h.log), (w.dash.all_cycles, "cycles", h.cycles)):
        w.tabs.button(0).setChecked(True)
        link.click()                        # (Activity is only on screen during and after a session)
        pump()
        assert w.tabs.button(2).isChecked() and h.which.value() == view and shown.isVisible()
    h.which.buttons["bench"].click()
    assert h.bench.isVisible() and not h.cycles.isVisible() and "auto mode" in h.summary.full_text()
    assert [b.text() for b in w.tabs.buttons()] == ["Dashboard", "Settings", "History"]
    w.close()


def test_log_is_still_there_after_a_restart():
    log_file("cut off line", "2026-12-12 23:59:58,101 INFO    bought 5",
             "2026-12-13 00:00:01,002 WARNING trying again", "2026-12-13 00:00:02,003 ERROR   it broke",
             "Traceback (most recent call last):", "  File \"x.py\"")
    with LOG.open("ab") as f:
        f.write(b"2026-12-13 00:00:03,004 INFO    odd \xff byte\n9999-99-99 00:00:04,005 INFO    odd date\n")
    w = window()
    view = w.history.log
    assert view.toPlainText().splitlines() == [
        "Saturday 12 December 2026", "23:59:58  bought 5", "",
        "Sunday 13 December 2026", "00:00:01  Warning: trying again", "00:00:02  Error: it broke",
        "          Traceback (most recent call last):", "            File \"x.py\"", "00:00:03  odd \ufffd byte",
        "00:00:04  odd date"]
    colors = {}
    b = view.document().begin()
    while b.isValid():
        colors[b.text()] = [(r.start, r.format.foreground().color().name()) for r in b.layout().formats()]
        b = b.next()
    c = theme.c
    assert colors["00:00:01  Warning: trying again"] == [(0, c.muted), (10, c.warn)]
    assert colors["00:00:02  Error: it broke"] == [(0, c.muted), (10, c.bad)]
    assert colors["23:59:58  bought 5"] == [(0, c.muted), (10, c.text)]

    w.on_event("log", {"msg": "sold 5\nfor 10", "t": time.time()})         # the first line of a new day, then more
    w.on_event("log", {"msg": "sold 6", "t": time.time(), "level": "warning"})
    new = view.toPlainText().splitlines()[10:]
    assert new[0] == "" and new[1] == time.strftime("%A ") + str(time.localtime().tm_mday) + time.strftime(" %B %Y")
    assert new[2].endswith("  sold 5") and new[3:] == ["          for 10", new[4]] and "  Warning: sold 6" in new[4]
    w.close()
    LOG.unlink()


def test_engine_error_is_logged():
    w = window()
    real = FakeEngine.run
    FakeEngine.run = lambda self: 1 / 0
    try:
        w.start()
        wait(lambda: not w.host.running)
        pump()
        assert w.history.log.toPlainText().endswith("  Error: engine stopped by an error: division by zero")
        assert w.start_btn.isVisible()
    finally:
        FakeEngine.run = real
        w.close()


def test_log_view_reads_what_the_app_writes():
    logger = logging.getLogger("bazaarbot")
    before = logger.handlers[:], logger.level
    logger.handlers.clear()
    setup_logging(console=False)
    try:
        w = window()
        click(w.start_btn)
        stop(w)
        try:
            raise ValueError("example")
        except ValueError:
            gui.log.exception("it broke")
        w.close()
        w = reopen()
        day, start, broke, *trace = w.history.log.toPlainText().splitlines()
        assert start.split("  ", 1)[1].startswith("starting: "), start
        assert broke.endswith("  Error: it broke") and trace[-1] == " " * 10 + "ValueError: example"
        w.close()
    finally:
        for h in logger.handlers:
            h.close()
        logger.handlers[:] = before[0]
        logger.setLevel(before[1])
        LOG.unlink()


def test_long_log_opens_at_the_newest_line():
    long = "a long message, " * 30
    log_file(*(f"2026-12-13 10:{i // 60 % 60:02}:{i % 60:02},000 INFO    {i} {long}" for i in range(5000)))
    old = LOG.with_name("bot.log.1")
    w = window()
    w.resize(900, 560)
    view, bar = w.history.log, w.history.log.verticalScrollBar()
    last = view.toPlainText().splitlines()
    assert 500 < len(last) <= 2001 and last[-1][10:].startswith("4999 ") and last[1][10:].split()[0].isdigit()
    w.open_history("log")
    pump()
    assert bar.value() == bar.maximum() > 0
    w.on_event("log", {"msg": "next", "t": time.time()})        # follows
    pump()
    assert bar.value() == bar.maximum()
    bar.setValue(3)
    w.on_event("log", {"msg": "next", "t": time.time()})        # unless scrolled up
    pump()
    assert bar.value() == 3
    w.close()

    LOG.rename(old)                                             # just rotated: the file before fills it up
    log_file("2026-12-14 08:00:00,000 INFO    after")
    assert pages.log_tail(LOG)[-1].endswith("after") and len(pages.log_tail(LOG)) > 500
    LOG.unlink()
    old.unlink()


# --------------------------------------------------------------------------- looks

def test_theme_switches_live_and_is_remembered():
    w = window()
    for mode, palette in (("light", theme.LIGHT), ("dark", theme.DARK)):
        w.settings.theme.buttons[mode].click()
        pump()
        assert theme.c is palette and json.loads(UI.read_text())["theme"] == mode
        bg = w.grab().toImage().pixelColor(3, w.height() - 3).name()
        assert bg == palette.bg
    w.close()
    w = reopen()
    assert theme.mode == "dark" and w.settings.theme.value() == "dark"
    w.set_theme("system")
    w.close()


def test_broken_preferences_are_ignored():
    w = window()
    w.close()
    for bad in ("{", "[]", '{"theme": 5, "window": 7}', '{"theme": "pink", "window": "zzz"}'):
        UI.write_text(bad, encoding="utf-8")
        w = reopen()
        assert theme.mode == "system" and w.settings.theme.value() == "system"
        w.close()


def test_everything_fits():
    w = window(items=["onyx_flip"])
    w.resize(1280, 900)
    pump()
    for i in range(3):
        w.tabs.button(i).setChecked(True)
        pump()
        for area in w.pages.currentWidget().findChildren(QScrollArea):
            assert area.verticalScrollBar().maximum() == 0, f"page {i} scrolls"
    w.tabs.button(0).setChecked(True)
    click(w.start_btn)
    for n, scale, size in ((4, 1.0, (1280, 900)), (8, 150.0, (900, 560))):
        FakeEngine.made[-1].data["lanes"] = lanes(n, scale)
        w.resize(*size)
        w.refresh()
        pump()
        for t in (w.dash.items, w.dash.orders):
            assert isinstance(t, Table) and t.horizontalScrollBar().maximum() == 0
            assert t.rowCount() == (n if t is w.dash.items else 2 * n + 1)
            assert t.height() >= 30 + t.rowCount() * t.row_height       # no row hidden
    stop(w)
    w.close()


def test_icon():
    w = window()
    sizes = {s.width() for s in w.windowIcon().availableSizes()}
    assert {16, 32, 256} <= sizes       # title bar, taskbar, large icons
    w.close()


def test_chart_helpers():
    marks, step = ticks(249.4e6, 260.6e6)
    assert marks == [250e6, 255e6, 260e6] and tick_label(marks[1], step, 260e6) == "255M"
    assert tick_label(256.5e6, 0.5e6, 260e6) == "256.5M" and tick_label(0.0, 1.0, 3.0) == "0"
    pts = [(float(i), 100.0) for i in range(10_000)]
    pts[4321] = (4321.0, 999.0)
    few = thin(pts, 1200)
    assert len(few) <= 1300 and (4321.0, 999.0) in few and few[0] == pts[0] and few[-1] == pts[-1]
    assert [t for t, _ in few] == sorted(t for t, _ in few)
    assert [compact(x) for x in (19_946_474, 4_390_209, 312_938, 999_999, 12, None)] == \
        ["19.9M", "4.39M", "313k", "1.00M", "12", "–"]


if __name__ == "__main__":
    n = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            n += 1
    print(f"{n} tests passed")
