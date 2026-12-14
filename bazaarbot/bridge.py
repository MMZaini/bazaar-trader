"""Client for the Bazaar Bridge Fabric mod.

Protocol: newline-delimited JSON over a loopback TCP socket (default 127.0.0.1:47821).
Requests get exactly one response with the same id; events are pushed at any time.

The client is synchronous (a background thread reads the socket), which keeps the trading
logic easy to follow: every call blocks until the client thread in Minecraft has answered.
"""

from __future__ import annotations

import collections
import itertools
import json
import re
import socket
import threading
import time
from typing import Any, Callable, TypeVar

from .text import clean

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 47821
PROTOCOL = 1

T = TypeVar("T")


class BridgeError(RuntimeError):
    """The mod rejected a request (wrong screen, guard mismatch, bad arguments...)."""


class BridgeDisconnected(BridgeError):
    """The socket to the mod closed (Minecraft quit or crashed)."""


class Bridge:
    def __init__(self, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, timeout: float = 8.0):
        self.host = host
        self.port = port
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._ids = itertools.count(1)
        self._wlock = threading.Lock()
        self._responses: dict[int, dict] = {}
        self._resp_cv = threading.Condition()
        self._event_cv = threading.Condition()
        self._event_count = 0
        self._listeners: list[Callable[[dict], None]] = []
        self._chat: collections.deque[dict] = collections.deque(maxlen=2000)
        self._closed = True
        self.hello: dict = {}

    # ---------------------------------------------------------------- connection

    def connect(self) -> "Bridge":
        sock = socket.create_connection((self.host, self.port), timeout=3.0)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.settimeout(None)
        self._sock = sock
        self._closed = False
        threading.Thread(target=self._read_loop, name="bridge-reader", daemon=True).start()
        self.hello = self.request("hello", proto=PROTOCOL)
        return self

    def close(self) -> None:
        self._closed = True
        if self._sock is not None:
            # shutdown first: close() alone leaves the connection open while the reader thread's makefile() still
            # holds it, so a stopped engine kept receiving the mod's events (seen as duplicated chat lines)
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self._sock.close()
            except OSError:
                pass

    def __enter__(self) -> "Bridge":
        return self.connect()

    def __exit__(self, *exc: Any) -> None:
        self.close()

    @property
    def connected(self) -> bool:
        return not self._closed

    def _read_loop(self) -> None:
        assert self._sock is not None
        try:
            with self._sock.makefile("r", encoding="utf-8", newline="\n") as f:
                for line in f:
                    if not line.strip():
                        continue
                    msg = json.loads(line)
                    if "event" in msg:
                        self._on_event(msg)
                    else:
                        with self._resp_cv:
                            self._responses[msg.get("id")] = msg
                            self._resp_cv.notify_all()
        except (OSError, ValueError):
            pass
        finally:
            self._closed = True
            with self._resp_cv:
                self._resp_cv.notify_all()
            with self._event_cv:
                self._event_cv.notify_all()

    def _on_event(self, msg: dict) -> None:
        if self._closed:
            return                          # closed: whatever was still in flight is not ours to act on
        if msg.get("event") == "chat":
            self._chat.append(msg.get("data", {}))
        with self._event_cv:
            self._event_count += 1
            self._event_cv.notify_all()
        for fn in list(self._listeners):
            try:
                fn(msg)
            except Exception:  # a broken listener must not kill the reader thread
                pass

    # ---------------------------------------------------------------- requests

    def request(self, op: str, timeout: float | None = None, **params: Any) -> dict:
        if self._closed or self._sock is None:
            raise BridgeDisconnected("not connected to the Bazaar Bridge mod")
        rid = next(self._ids)
        data = (json.dumps({"id": rid, "op": op, **params}) + "\n").encode("utf-8")
        with self._wlock:
            self._sock.sendall(data)
        deadline = time.monotonic() + (timeout if timeout is not None else self.timeout)
        with self._resp_cv:
            while rid not in self._responses:
                if self._closed:
                    raise BridgeDisconnected("connection to the Bazaar Bridge mod was lost")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"bridge op '{op}' timed out")
                self._resp_cv.wait(remaining)
            msg = self._responses.pop(rid)
        if not msg.get("ok"):
            raise BridgeError(msg.get("error", "unknown error"))
        return msg.get("result") or {}

    def ping(self) -> dict:
        return self.request("ping")

    def state(self, lore: bool = True, inv: bool = True) -> dict:
        return self.request("state", lore=lore, inv=inv)

    def click(
        self,
        slot: int,
        *,
        name: str | None = None,
        exact: bool = False,
        title: str | None = None,
        container_id: int | None = None,
        sbid: str | None = None,
        button: int = 0,
        mode: str = "PICKUP",
    ) -> dict:
        """Guarded click: the mod refuses unless every given expectation holds at click time."""
        expect: dict[str, Any] = {}
        if name is not None:
            expect["name"] = name
            expect["exact"] = exact
        if title is not None:
            expect["title"] = title
        if container_id is not None:
            expect["containerId"] = container_id
        if sbid is not None:
            expect["sbid"] = sbid
        return self.request("click", slot=slot, button=button, mode=mode, expect=expect)

    def command(self, text: str) -> dict:
        return self.request("command", text=text)

    def sign(self, text: str | None = None, *, line: int = 0, lines: list[str | None] | None = None,
             submit: bool = True) -> dict:
        if lines is not None:
            return self.request("sign", lines=lines, submit=submit)
        return self.request("sign", line=line, text=text or "", submit=submit)

    def close_screen(self) -> dict:
        return self.request("close")

    @property
    def features(self) -> list[str]:
        """Optional capabilities the mod announced in its hello (e.g. "lock" since 0.3.0)."""
        return list(self.hello.get("features") or [])

    def lock_input(self, on: bool, ttl: float = 15.0, message: str | None = None) -> bool:
        """Lock the player's mouse and keyboard for ``ttl`` s (renew before it lapses), or unlock. The mod drops the
        lock by itself when this connection closes or the lease runs out. Returns whether it is active."""
        return bool(self.request("lock", on=on, ttlMs=int(ttl * 1000), message=message).get("locked"))

    def sidebar(self) -> dict:
        return self.request("sidebar")

    def chat_history(self, since: int = 0, limit: int = 200) -> dict:
        return self.request("chat", since=since, limit=limit)

    # ---------------------------------------------------------------- events & waiting

    def add_listener(self, fn: Callable[[dict], None]) -> None:
        self._listeners.append(fn)

    def remove_listener(self, fn: Callable[[dict], None]) -> None:
        if fn in self._listeners:
            self._listeners.remove(fn)

    @property
    def event_count(self) -> int:
        return self._event_count

    def wait_for(self, check: Callable[[], T | None], timeout: float, poll: float = 0.25) -> T:
        """Re-run ``check`` whenever the mod pushes an event (or every ``poll`` s) until it returns
        something truthy; raise TimeoutError after ``timeout`` seconds."""
        deadline = time.monotonic() + timeout
        while True:
            seen = self._event_count
            result = check()
            if result:
                return result
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("condition not met in time")
            with self._event_cv:
                if self._event_count == seen and not self._closed:
                    self._event_cv.wait(min(poll, remaining))
            if self._closed:
                raise BridgeDisconnected("connection to the Bazaar Bridge mod was lost")

    def wait_event_after(self, count: int, timeout: float) -> bool:
        """Wait until at least one event arrives after ``event_count`` was ``count``. True if one did."""
        deadline = time.monotonic() + timeout
        with self._event_cv:
            while self._event_count == count and not self._closed:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._event_cv.wait(remaining)
        return self._event_count != count

    def wait_quiet(self, quiet: float = 0.3, max_wait: float = 3.0) -> None:
        """Block until no event has arrived for ``quiet`` seconds (GUI finished updating)."""
        end = time.monotonic() + max_wait
        while time.monotonic() < end:
            seen = self._event_count
            with self._event_cv:
                self._event_cv.wait(min(quiet, max(0.0, end - time.monotonic())))
            if self._event_count == seen:
                return

    def chat_seq(self) -> int:
        return self._chat[-1]["seq"] if self._chat else 0

    def chat_after(self, seq: int) -> list[dict]:
        return [m for m in list(self._chat) if m.get("seq", 0) > seq]

    def wait_chat(self, patterns: list[str | re.Pattern], since_seq: int, timeout: float) -> tuple[re.Match, dict]:
        """Wait for a chat line (after ``since_seq``) matching any pattern; returns (match, message)."""
        compiled = [p if isinstance(p, re.Pattern) else re.compile(p) for p in patterns]

        def check() -> tuple[re.Match, dict] | None:
            for m in self.chat_after(since_seq):
                text = clean(m.get("text"))
                for p in compiled:
                    hit = p.search(text)
                    if hit:
                        return hit, m
            return None

        return self.wait_for(check, timeout)
