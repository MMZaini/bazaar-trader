"""Settings tests: what is saved and read back, the stop limits and their switch, in the engine and on the command line.

Run: python tests/test_config.py   (or python -m pytest tests)
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import bazaarbot.__main__ as cli  # noqa: E402
import bazaarbot.engine.config as config  # noqa: E402
import bazaarbot.engine.core as core  # noqa: E402
from bazaarbot.engine.config import BotConfig, write_json  # noqa: E402
from test_engine import FakeBazaar, make_engine  # noqa: E402


def saved(**data) -> Path:
    path = Path(tempfile.mkdtemp()) / "bot.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_a_limit_saved_before_the_switch_existed_still_applies():
    assert BotConfig.load(saved(stop_loss=2_000_000.0)).stop_enabled
    assert not BotConfig.load(saved(stop_loss=0.0, stop_cycles=0)).stop_enabled
    assert not BotConfig().stop_enabled


def test_limits_are_kept_while_the_switch_is_off():
    path = saved()
    BotConfig(stop_enabled=False, stop_after_min=90.0, stop_loss=5e6, stop_cycles=3).save(path)
    c = BotConfig.load(path)
    assert not c.stop_enabled and (c.stop_after_min, c.stop_loss, c.stop_cycles) == (90.0, 5e6, 3)


def test_the_engine_stops_only_while_the_switch_is_on():
    for limit, reach in ((dict(stop_after_min=1.0), lambda e: setattr(e, "session_start", time.time() - 61)),
                         (dict(stop_profit=100.0), lambda e: setattr(e, "realized", 100.0)),
                         (dict(stop_loss=100.0), lambda e: setattr(e, "realized", -100.0)),
                         (dict(stop_cycles=2), lambda e: setattr(e, "cycles", 2))):
        for action in ("stop", "finish"):
            eng = make_engine(FakeBazaar())
            for k, v in {**limit, "limit_action": action}.items():
                setattr(eng.cfg, k, v)
            reach(eng)
            assert not eng._check_stop_conditions() and not eng.stopping and not eng.finishing, limit
            eng.cfg.stop_enabled = True
            assert eng._check_stop_conditions() == (action == "stop"), limit
            assert (eng.stopping, eng.finishing) == (action == "stop", action == "finish"), limit


def test_a_failed_save_keeps_the_old_file():
    path = saved(items=["onyx_flip"])
    real = os.replace

    def crash(*_a):
        raise OSError("the disk is full")
    os.replace = crash
    try:
        BotConfig(items=["ink_sac_flip"]).save(path)
        raise AssertionError("expected the error")
    except OSError:
        pass
    finally:
        os.replace = real
    assert BotConfig.load(path).items == ["onyx_flip"]
    write_json(path, {"items": []})
    assert json.loads(path.read_text()) == {"items": []} and not path.with_suffix(".tmp").exists()


def test_a_file_open_elsewhere_is_still_saved():
    path = saved(items=["onyx_flip"])
    with open(path, encoding="utf-8"):                  # (on Windows it can't be replaced now)
        BotConfig(items=["ink_sac_flip"]).save(path)
    assert BotConfig.load(path).items == ["ink_sac_flip"] and not path.with_suffix(".tmp").exists()


def run_cli(path: Path, *args: str) -> BotConfig:
    """The config ``python -m bazaarbot run`` starts the engine with."""
    seen = []

    class FakeEngine:
        def __init__(self, cfg):
            self.lanes = []
            seen.append(cfg)

        def run(self):
            pass
    real = config.CONFIG_DIR, core.Engine, cli.setup_logging, cli.signal.signal
    config.CONFIG_DIR, core.Engine, cli.setup_logging, cli.signal.signal = (path.parent, FakeEngine, lambda: None,
                                                                            lambda *_a: None)
    try:
        assert cli.run(list(args)) == 0
    finally:
        config.CONFIG_DIR, core.Engine, cli.setup_logging, cli.signal.signal = real
    return seen[0]


def test_command_line_limits_apply_whatever_the_app_saved():
    off = saved(stop_enabled=False, stop_loss=5e6, stop_after_min=30.0)
    c = run_cli(off, "--items", "onyx_flip", "--cycles", "1")
    assert c.stop_enabled and (c.stop_cycles, c.stop_loss, c.stop_after_min) == (1, 0, 0)   # (the app's are off)
    assert not run_cli(off, "--items", "onyx_flip").stop_enabled
    on = saved(stop_enabled=True, stop_loss=5e6)
    c = run_cli(on, "--items", "onyx_flip", "--minutes", "10")
    assert c.stop_enabled and (c.stop_after_min, c.stop_loss) == (10.0, 5e6)
    assert json.loads(off.read_text())["stop_loss"] == 5e6                                  # (nothing is saved)


if __name__ == "__main__":
    n = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            n += 1
    print(f"{n} tests passed")
