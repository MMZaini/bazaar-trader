"""Bridge client against a tiny fake mod server on a loopback port (no Minecraft).

Run: python tests/test_bridge.py   (or python -m pytest tests)
"""

from __future__ import annotations

import json
import socket
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bazaarbot.bridge import Bridge  # noqa: E402


class FakeMod:
    """Answers every request with ok, and can push an event to every open connection."""

    def __init__(self):
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen()
        self.port = self.srv.getsockname()[1]
        self.conns: list[socket.socket] = []
        self.closed: list[socket.socket] = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            self.conns.append(c)
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    def _serve(self, c):
        buf = b""
        while True:
            try:
                data = c.recv(4096)
            except OSError:
                data = b""
            if not data:
                self.closed.append(c)       # the client really closed the connection
                return
            buf += data
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                req = json.loads(line)
                c.sendall((json.dumps({"id": req["id"], "ok": True, "result": {"version": "test"}}) + "\n").encode())

    def push(self, event: dict) -> int:
        """Send an event to every connection still open; returns how many were reached."""
        n = 0
        for c in self.conns:
            if c in self.closed:
                continue
            try:
                c.sendall((json.dumps(event) + "\n").encode())
                n += 1
            except OSError:
                pass
        return n

    def stop(self):
        self.srv.close()
        for c in self.conns:
            c.close()


def _wait(pred, timeout=2.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


def test_close_really_ends_the_connection_and_its_events():
    mod = FakeMod()
    try:
        old = Bridge(port=mod.port).connect()
        heard_old: list[dict] = []
        old.add_listener(heard_old.append)
        old.close()                                         # Stop
        assert _wait(lambda: len(mod.closed) == 1), "the mod still sees the old connection as open"
        new = Bridge(port=mod.port).connect()               # the next Start
        heard_new: list[dict] = []
        new.add_listener(heard_new.append)
        ev = {"event": "chat", "data": {"seq": 1, "t": 0, "text": "[Bazaar] Claiming order..."}}
        assert mod.push(ev) == 1                            # only the live connection gets it
        assert _wait(lambda: len(heard_new) == 1)
        time.sleep(0.2)
        assert heard_old == [], "a stopped engine's listener still hears chat (duplicate ledger lines)"
        new.close()
        assert _wait(lambda: len(mod.closed) == 2)
        assert not new.connected and not old.connected
    finally:
        mod.stop()


def test_close_is_safe_twice_and_before_connect():
    Bridge(port=1).close()
    mod = FakeMod()
    try:
        b = Bridge(port=mod.port).connect()
        b.close()
        b.close()
        assert not b.connected
    finally:
        mod.stop()


if __name__ == "__main__":
    n = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            n += 1
    print(f"{n} tests passed")
