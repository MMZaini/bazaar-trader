"""Bazaar Trader desktop app (PySide6).

The main window: the pages (pages.py) and the buttons in the header, one status line under it. Looks: theme.py.
The engine runs on a background thread; it reports through Qt signals and the UI polls its snapshot once a
second. What is traded and the settings are locked while the bot runs so a change can never half-apply.
"""

from __future__ import annotations

import contextlib
import json
import logging
import sys
import threading
import time

from PySide6.QtCore import QByteArray, QObject, QTimer, Signal
from PySide6.QtWidgets import (QApplication, QButtonGroup, QMainWindow, QMessageBox, QStackedWidget, QVBoxLayout,
                               QWidget)

from .. import catalog
from ..bazaar.client import BazaarClient, ClientConfig
from ..bazaar.strings import Strings
from ..bridge import Bridge
from ..engine.auto import AutoPilot
from ..engine.config import CONFIG_DIR, DATA_DIR, BotConfig, write_json
from ..engine.core import AlreadyRunningError, Engine, InstanceLock, leftover_items
from ..engine.ledger import Ledger
from . import theme
from .pages import Dashboard, HistoryPage, SettingsPage
from .theme import set_tone
from .widgets import ElidedLabel, Pill, button, coins, duration, hbox, price, set_icon, text

log = logging.getLogger("bazaarbot")

CLICK_GUARD = 0.8       # seconds after Start during which Pause / Finish up / Stop ignore clicks (a double-click)


# =========================================================================== window preferences

class Prefs:
    """Theme and window position, in config/ui.json (bot.json is shared with the command line)."""

    def __init__(self):
        self.path = CONFIG_DIR / "ui.json"
        try:
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
            assert isinstance(self.data, dict)
        except (OSError, ValueError, AssertionError):
            self.data = {}

    def put(self, **values: str) -> None:
        self.data.update(values)
        try:
            write_json(self.path, self.data)
        except OSError:
            pass                        # (only looks: not worth interrupting anyone)


# =========================================================================== engine host

class EngineHost(QObject):
    """Owns the engine thread; re-emits engine events as Qt signals (safe to connect to widgets)."""
    event = Signal(str, object)
    finished = Signal()

    def __init__(self):
        super().__init__()
        self.engine: Engine | None = None
        self.pilot: AutoPilot | None = None
        self.thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def start(self, cfg: BotConfig, items: catalog.Catalog, finishing: bool = False) -> None:
        self.engine = Engine(cfg, on_event=lambda kind, data: self.event.emit(kind, data), items=items)
        self.engine.finishing = finishing
        self.pilot = AutoPilot(self.engine, cfg.auto, cfg.items) if cfg.auto.enabled and not finishing else None
        target = self.pilot.run if self.pilot else self.engine.run

        def runner() -> None:
            try:
                target()
            except Exception as e:  # never let the thread die silently
                log.exception("engine stopped by an error")
                self.event.emit("log", {"msg": f"engine stopped by an error: {e}", "level": "error", "t": time.time()})
            finally:
                self.finished.emit()

        self.thread = threading.Thread(target=runner, name="bazaarbot-engine", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        if self.pilot:
            self.pilot.stop()
        elif self.engine:
            self.engine.stop()

    def pause(self, paused: bool) -> None:
        if self.engine:
            self.engine.pause(paused)

    def finish(self) -> None:
        if self.engine:
            self.engine.finish()


class Worker(QObject):
    """Runs a function on a thread and hands its result back on the UI thread."""
    done = Signal(object, object)   # (result, error)

    def run(self, fn) -> None:
        def go() -> None:
            try:
                got = fn(), None
            except Exception as e:
                got = None, e
            with contextlib.suppress(RuntimeError):     # (the window was closed meanwhile)
                self.done.emit(*got)
        threading.Thread(target=go, daemon=True).start()


# =========================================================================== main window

def status_text(s: dict, now: float) -> str:
    """What the running bot is doing, in plain words."""
    status, detail, auto = s.get("status"), s.get("detail") or "", s.get("auto") or {}
    if s.get("paused") or status not in ("running", "finishing"):
        return detail[:1].upper() + detail[1:]
    if s.get("finishing"):
        return "Selling everything, then stopping"
    state = auto.get("state")
    if state == "start":
        return "Auto: starting"
    if state == "scan":
        return "Auto: reading each chosen item's page once"
    if state == "bench":
        rows = auto.get("bench") or []
        ends = [r["ends"] for r in rows if r.get("ends")]
        txt = f"Auto: benchmarking {len(rows)} item{'s' if len(rows) != 1 else ''}"
        if ends and len(ends) == len(rows):
            txt += f", {duration(max(0.0, max(ends) - now))} left"
        if auto.get("extended"):
            txt += " (longer: nothing had sold)"
        waiting = [r["item"] for r in rows if not r.get("started")]
        return txt + (f" · {', '.join(waiting)}: selling older stock first" if waiting else "")
    if state == "run":
        was, rate = auto.get("bench_rate"), auto.get("run_rate")
        txt = "Auto: trading " + ", ".join(auto.get("kept") or [])
        if was is not None:
            txt += f" · benchmark {coins(was, sign=True)}/h"
        return txt + (f", now {coins(rate, sign=True)}/h" if rate is not None else "")
    if state == "hold":
        why, wait = auto.get("hold_why"), auto.get("wait_until")
        return ("Auto: nothing worth trading right now" + (f" ({why})" if why else "")
                + (f" · looking again in {duration(max(0.0, wait - now))}" if wait else ""))
    items = s.get("items") or []
    return "Trading " + (", ".join(items) if len(items) <= 2 else f"{len(items)} items")


def ask(parent: QWidget, title: str, message: str, yes: str, style: str = "primary") -> bool:
    """A question whose buttons say what they do."""
    box = QMessageBox(parent)
    box.setWindowTitle("Bazaar Trader")
    box.setText(f"<b>{title}</b>")
    box.setInformativeText(message)
    ok = box.addButton(yes, QMessageBox.ButtonRole.AcceptRole)
    ok.setObjectName(style)
    theme.restyle(ok)
    box.setEscapeButton(box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole))
    box.setDefaultButton(ok)
    box.exec()
    return box.clickedButton() is ok


def tell(parent: QWidget, message: str) -> None:
    QMessageBox.information(parent, "Bazaar Trader", message)


class MainWindow(QMainWindow):
    conn_result = Signal(str, str)

    def __init__(self, prefs: Prefs):
        super().__init__()
        self.prefs = prefs
        self.cfg = BotConfig.load()
        self.ledger = Ledger(DATA_DIR / "bazaarbot.db")
        self.items = catalog.load()     # every bazaar item (a newer list is downloaded below when it is old)
        self.host = EngineHost()
        self._busy_test = False
        self._stopping = False
        self._waiting = False           # started, but Minecraft isn't there yet
        self._conn = ""
        self._guard_until = 0.0

        self.setWindowTitle("Bazaar Trader")
        rootw = QWidget()
        rootw.setObjectName("page")
        self.setCentralWidget(rootw)
        root = QVBoxLayout(rootw)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ---- header: name, pages, buttons
        header = QWidget()
        header.setObjectName("header")
        logo = text()
        logo.setPixmap(theme.logo(26, self.devicePixelRatio()))
        hl = hbox(logo, text("Bazaar Trader", "brand"), spacing=8, margins=(20, 8, 20, 8))
        hl.addSpacing(12)
        self.tabs = QButtonGroup(self)
        for i, (name, icon) in enumerate((("Dashboard", "dashboard"), ("Settings", "settings"), ("History", "history"))):
            b = button(name, "tab", icon=icon)
            b.setCheckable(True)
            self.tabs.addButton(b, i)
            hl.addWidget(b)
        hl.addStretch(1)
        self.pause_btn = button("Pause", icon="pause",
                                tip="Pause right away and unlock Minecraft. Resume re-checks purse, orders and "
                                    "inventory before carrying on.")
        self.finish_btn = button("Finish up", tip="Stop buying, cancel the buy orders, sell everything the bot holds, "
                                 "claim the coins, then stop. Sells as usual: best offer -0.1, never below break-even.")
        self.stop_btn = button("Stop", "danger", icon="stop",
                               tip="Stop at the next safe point. Open orders stay listed; the next Start picks them up.")
        self.start_btn = button("Start", "primary", icon="play",
                                tip="Start trading the items chosen on the Dashboard. Minecraft's mouse and keyboard are "
                                    "locked while the bot runs.")
        for b in (self.pause_btn, self.finish_btn, self.stop_btn, self.start_btn):
            b.setMinimumWidth(88)
            hl.addWidget(b)
        header.setLayout(hl)
        root.addWidget(header)

        # ---- status line
        self.status = QWidget()
        self.status.setObjectName("status")
        self.pill = Pill()
        self.detail = ElidedLabel("")
        self.conn_dot = text("", "dot", "muted")
        self.conn_dot.setFixedSize(8, 8)
        self.conn = text("", "small", "muted")
        self.status.setLayout(hbox(self.pill, self.detail, self.conn_dot, self.conn, margins=(20, 7, 20, 7)))
        self.status.layout().setStretch(1, 1)
        root.addWidget(self.status)

        # ---- pages
        self.dash = Dashboard(self.cfg, self.ledger, self.items)
        self.settings = SettingsPage(self.cfg, theme.mode)
        self.history = HistoryPage(self.ledger)
        self.pages = QStackedWidget()
        for p in (self.dash, self.settings, self.history):
            self.pages.addWidget(p)
        root.addWidget(self.pages, 1)

        # ---- wiring
        self.tabs.idToggled.connect(lambda i, on: on and self.show_page(i))
        self.dash.open_history.connect(self.open_history)
        self.start_btn.clicked.connect(lambda: self.start())
        self.pause_btn.clicked.connect(self.toggle_pause)
        self.finish_btn.clicked.connect(self.finish)
        self.stop_btn.clicked.connect(self.stop)
        self.host.event.connect(self.on_event)
        self.host.finished.connect(self.on_finished)
        self.settings.test_btn.clicked.connect(self.test_connection)
        self.settings.theme_changed.connect(self.set_theme)
        self.conn_result.connect(self._set_conn)
        self.test_worker = Worker()
        self.test_worker.done.connect(self._test_done)

        self.items_worker = Worker()
        self.items_worker.done.connect(self._items_updated)
        self.dash.trade.picker.update_asked.connect(self.update_items)

        self.save_timer = QTimer(self)          # settings are saved shortly after the last change
        self.save_timer.setSingleShot(True)
        self.save_timer.setInterval(400)
        self.save_timer.timeout.connect(self.save_config)
        self.settings.changed.connect(self.save_timer.start)
        self.dash.trade.changed.connect(self.save_timer.start)
        for every, fn in ((1000, self.refresh), (5000, self.refresh_chart), (5000, self.poll_connection)):
            timer = QTimer(self)
            timer.timeout.connect(fn)
            timer.start(every)
        self.tabs.button(0).setChecked(True)
        self.history.refresh()
        self.poll_connection()
        self._set_buttons()
        self.refresh()
        self._place()
        if self.items.stale():
            self.update_items()

    def _place(self) -> None:
        """The window's last size and position, or a default that fits the screen."""
        scr = QApplication.primaryScreen().availableGeometry()
        self.setMinimumSize(min(900, scr.width() - 20), min(560, scr.height() - 40))
        self.resize(min(1280, scr.width() - 40), min(900, scr.height() - 60))
        saved = self.prefs.data.get("window")
        if isinstance(saved, str):
            self.restoreGeometry(QByteArray.fromBase64(saved.encode("ascii", "ignore")))

    # ---------------------------------------------------------------- pages, theme, settings
    def show_page(self, i: int) -> None:
        self.pages.setCurrentIndex(i)
        if self.pages.currentWidget() is self.history:
            self.history.refresh()

    def open_history(self, view: str) -> None:
        self.history.which.set_value(view)
        self.tabs.button(2).setChecked(True)

    def set_theme(self, mode: str) -> None:
        theme.apply(QApplication.instance(), mode)
        self.prefs.put(theme=mode)

    def _config(self) -> BotConfig:
        """The settings page and the Dashboard's selection, in the config."""
        return self.dash.trade.apply(self.settings.apply())

    def save_config(self) -> None:
        if self.host.running:           # (saved when it started; locked since)
            return
        try:
            self._config().save()
            self.settings.show_saved("Changes are saved as you make them.")
        except OSError as e:
            self.settings.show_saved(f"Couldn't save: {e}", "bad")

    def update_items(self) -> None:
        """Download the item list (on a thread: the app stays usable with the one it has)."""
        self.dash.trade.picker.show_age("busy")
        self.items_worker.run(catalog.refresh)

    def _items_updated(self, result: object, error: object) -> None:
        if isinstance(result, catalog.Catalog):
            self.items = result
            self.dash.trade.picker.set_catalog(result)
            return
        log.info(f"the item list could not be updated: {error!r}")
        self.dash.trade.picker.show_age("failed", "no answer from api.hypixel.net" if isinstance(error, OSError)
                                        else str(error))

    # ---------------------------------------------------------------- control
    def start(self, finishing: bool = False) -> None:
        if self.host.running:
            return
        if self._busy_test:
            tell(self, "Wait for the connection test to finish.")
            return
        if not finishing and not self.dash.trade.names():
            tell(self, "Choose at least one item to trade (Dashboard).")
            return
        self.save_timer.stop()
        self.save_config()
        cfg = self._config()
        names = cfg.items
        what = ("finishing up" if finishing else
                f"auto mode, choosing among {', '.join(names)}" if cfg.auto.enabled else ", ".join(names))
        log.info(f"starting: {what}")
        self.on_event("log", {"msg": f"starting: {what}", "t": time.time()})
        self.dash.new_session()
        self.host.start(cfg, self.items, finishing=finishing)
        self.settings.set_locked(True)
        self._guard_until = time.monotonic() + CLICK_GUARD
        QTimer.singleShot(int(CLICK_GUARD * 1000) + 50, self._set_buttons)
        self.refresh()

    def stop(self) -> None:
        if not self.host.running:
            return
        self._stopping = True
        self.host.stop()
        self.refresh()

    def toggle_pause(self) -> None:
        e = self.host.engine
        if not e or not self.host.running:
            return
        self.host.pause(not e.paused)
        self.refresh()

    def finish(self) -> None:
        e = self.host.engine
        running = self.host.running
        if running and (self._stopping or (e is not None and e.finishing)):
            return
        if running and e is not None:
            traded = [ln.item for ln in list(e.lanes)]
        else:
            cfg = self._config()
            traded = [] if cfg.auto.enabled else cfg.items
        left = leftover_items(self.ledger, traded)
        if not ask(self, "Finish up now?",
                   "The bot stops buying, cancels its buy orders, sells everything it holds as usual (best offer -0.1, "
                   "never below break-even), claims the coins, then stops."
                   + (f"\n\nIt does the same for the offers left on {', '.join(left)}." if left else "")
                   + "\n\nYou can still press Stop if you change your mind.", "Finish up"):
            return
        if self.host.running:           # (it may have stopped, or been stopped, while the question was open)
            if not self._stopping:
                self.host.finish()
        else:
            self.start(finishing=True)
        self.refresh()

    def on_finished(self) -> None:
        self._stopping = False
        self.settings.set_locked(False)
        self.dash.refresh_results()
        self.history.refresh()
        self.refresh()
        self.refresh_chart()
        self.poll_connection()

    def _set_buttons(self) -> None:
        """Only the buttons that apply now."""
        running = self.host.running
        e = self.host.engine
        finishing = bool(running and e is not None and e.finishing)
        ready = running and not self._stopping and time.monotonic() >= self._guard_until
        for b in (self.pause_btn, self.stop_btn):
            b.setEnabled(ready)
        self.stop_btn.setVisible(running)
        self.pause_btn.setVisible(running and not self._waiting)
        self.finish_btn.setVisible(not self._waiting)
        self.start_btn.setVisible(not running)
        self.start_btn.setEnabled(not self._busy_test)
        self.finish_btn.setEnabled(ready and not finishing if running else not self._busy_test)
        self.finish_btn.setText("Finishing…" if finishing else "Finish up")
        paused = bool(running and e is not None and e.paused)
        self.pause_btn.setText("Resume" if paused else "Pause")
        set_icon(self.pause_btn, "play" if paused else "pause")

    # ---------------------------------------------------------------- engine events & refresh
    def on_event(self, kind: str, data: object) -> None:
        d = data if isinstance(data, dict) else {}
        if kind == "log":
            t = d.get("t") or time.time()
            self.history.log.add(t, d.get("msg", ""), d.get("level", "info"))
            self.dash.add_activity(t, d.get("msg", ""), d.get("level", "info"))
        elif kind == "cycle":
            self.history.refresh()

    def _show_status(self, status: str, label: str, detail: str, tone: str | None = None, tip: str = "") -> None:
        self.pill.set_state(status, label)
        self.detail.setText(detail, tip)
        set_tone(self.status, tone)

    def refresh(self) -> None:
        e = self.host.engine
        running = self.host.running
        try:
            s = e.snapshot() if e is not None else {}
        except Exception:
            self._set_buttons()
            return                      # (read while the engine was changing it: the next second gets it)
        status, detail, live = s.get("status") or "starting", s.get("detail") or "", bool(s.get("live"))
        if running and status == "stopped":     # (the thread is up, the engine isn't yet)
            status = "starting"
        ended = detail.startswith("session profit")
        # until the engine has looked for Minecraft, go by the last time the app did
        self._waiting = running and not live and (status == "waiting" or (status == "starting" and self._conn != "ok"))
        self._set_buttons()
        # (stopped before it went live: there is no session to show)
        self.dash.show_state("waiting" if self._waiting else "live" if running else "ended" if live else "idle")
        if live or running:
            self.dash.update_snapshot(s, running)
        if not running:
            if live or (detail and not ended):      # how the session ended, or why it couldn't start
                self._show_status("stopped", "Stopped", detail[:1].upper() + detail[1:],
                                  None if ended or not detail else "bad")
            else:
                self._show_status("stopped", "Stopped", {
                    "ok": "Choose what to trade, then press Start.", "warn": "Join the server in Minecraft.",
                    "bad": "Open Minecraft with the Bazaar Bridge mod."}.get(self._conn, ""))
            return
        if status != "starting":
            self._set_conn(*(("bad", "Minecraft not running") if not s.get("connected") else
                             ("warn", "Minecraft connected, not in a server") if status == "waiting" else
                             ("ok", "Minecraft connected" + (", input locked" if s.get("input_lock") == "on" else ""))))
        if self._waiting:
            self.dash.show_waiting(s)
        if self._stopping:
            status = "stopping"
        elif s.get("paused"):
            status = "paused"
        label = {"finishing": "Finishing up", "attention": "Needs you", "reconciling": "Checking orders"}.get(
            status, status.capitalize())
        if status == "stopping":
            msg = "Stopping at the next safe point. Minecraft is unlocked."
        elif status == "paused" and s.get("status") != "paused":
            msg = "Minecraft isn't connected." if not s.get("connected") else "Pausing. Minecraft is unlocked."
        else:
            msg = status_text(s, time.time())
        tone = {"attention": "bad", "waiting": "warn"}.get(status)
        if s.get("input_lock") == "unsupported":
            msg += (" · " if msg else "") + "Minecraft can't be locked: restart it to load the new mod"
            tone = tone or "warn"
        self._show_status(status, label, msg, tone)

    def refresh_chart(self) -> None:
        e = self.host.engine
        if e is not None:
            self.dash.chart.set_points([(r[0], r[1]) for r in self.ledger.samples_since(e.session_start)],
                                       getattr(e, "start_equity", None))

    # ---------------------------------------------------------------- connection
    def poll_connection(self) -> None:
        if self.host.running or self._busy_test:
            return

        def ping() -> None:
            try:
                with Bridge(port=self.cfg.port, timeout=3.0) as b:
                    p = b.ping()
                if p.get("inGame"):
                    self.conn_result.emit("ok", "Minecraft connected")
                else:
                    self.conn_result.emit("warn", "Minecraft connected, not in a server")
            except OSError:
                self.conn_result.emit("bad", "Minecraft not running")
            except Exception as ex:
                self.conn_result.emit("bad", f"Bridge error: {ex}")
        threading.Thread(target=ping, daemon=True).start()

    def _set_conn(self, state: str, msg: str) -> None:
        changed = state != self._conn
        self._conn = state
        set_tone(self.conn_dot, {"ok": "good", "warn": "warn"}.get(state, "bad"))
        self.conn.setText(msg)
        self.settings.set_connection(state, msg)
        if changed and not self.host.running:
            self.refresh()              # (what to do next depends on it)

    def test_connection(self) -> None:
        if self.host.running or self._busy_test:
            return
        cfg = self._config()
        item = (cfg.items or ["Enchanted Mithril"])[0]
        known = self.items.find(item)
        self._busy_test = True
        self.settings.test_btn.setEnabled(False)
        self._set_buttons()
        self.settings.set_test_result(f"Opening the bazaar ({item})…")

        def job() -> str:
            lock = InstanceLock(DATA_DIR / "engine.lock")
            lock.acquire()
            try:
                t0 = time.perf_counter()
                with Bridge(port=cfg.port) as b:
                    if not b.ping().get("inGame"):
                        raise RuntimeError("Minecraft is not in a server")
                    c = BazaarClient(b, Strings.load(CONFIG_DIR / "strings.json"),
                                     ClientConfig(item=item, item_sbid=known.id if known else None,
                                                  open_method=cfg.open_method, npc_name=cfg.npc_name,
                                                  command=cfg.command))
                    try:
                        p = c.read_product()
                        purse = c.purse()
                    finally:
                        c.close()
                ms = (time.perf_counter() - t0) * 1000
                return (f"Works ({ms:,.0f} ms). {p.name or item}: best buy order {price(p.best_bid)}, best sell offer "
                        f"{price(p.best_ask)}. Purse {coins(purse)}.")
            finally:
                lock.release()

        self.test_worker.run(job)

    def _test_done(self, result: object, error: object) -> None:
        self._busy_test = False
        self.settings.test_btn.setEnabled(not self.host.running)
        self._set_buttons()
        if error is not None:
            msg = ("another Bazaar Trader is running (stop it first)." if isinstance(error, AlreadyRunningError)
                   else str(error))
            self.settings.set_test_result(f"Failed: {msg}", "bad")
        else:
            self.settings.set_test_result(str(result), "good")

    # ---------------------------------------------------------------- closing
    def closeEvent(self, ev) -> None:  # noqa: N802
        if self.host.running:
            if not ask(self, "The bot is running. Stop it and quit?",
                       "Open orders stay listed and are picked up on the next start. To sell everything first, use "
                       "Finish up.", "Stop and quit", "danger"):
                ev.ignore()
                return
            self.host.stop()
            end = time.time() + 20
            while self.host.running and time.time() < end:
                QApplication.processEvents()
                time.sleep(0.05)
        else:
            self.save_config()          # (a change made less than the save delay ago)
        self.prefs.put(window=bytes(self.saveGeometry().toBase64()).decode("ascii"))
        ev.accept()


def create_app() -> tuple[QApplication, MainWindow]:
    """The application with its look, and its window (not shown yet)."""
    app = QApplication.instance() or QApplication(sys.argv)
    prefs = Prefs()
    theme.setup(app)
    theme.apply(app, prefs.data.get("theme", "system"))
    return app, MainWindow(prefs)


def main() -> int:
    from ..__main__ import setup_logging
    setup_logging(console=False)
    app, w = create_app()
    w.show()
    if "--start" in sys.argv:
        QTimer.singleShot(800, w.start)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
