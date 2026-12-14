"""Command-line probe for the Bazaar Bridge mod.

    python -m bazaarbot.cli state              show the open screen (slots + lore), inventory, chat
    python -m bazaarbot.cli cmd "bz enchanted mithril"
    python -m bazaarbot.cli press "Create Buy Order"     click the slot with that name (guarded)
    python -m bazaarbot.cli click 15 --name "Create Buy Order"
    python -m bazaarbot.cli sign 64            fill line 0 of the open sign editor and submit
    python -m bazaarbot.cli close | sidebar | chat | watch | record fixtures/live/rec.jsonl

Every state the CLI prints is also appended to fixtures/live/session.jsonl (with the action that led
to it), so live GUIs become offline test fixtures for the parsers.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import sys
import time
from pathlib import Path

from .bridge import DEFAULT_PORT, Bridge, BridgeError
from .text import clean, norm

ROOT = Path(__file__).resolve().parents[1]
SESSION_LOG = ROOT / "fixtures" / "live" / "session.jsonl"


def _log(kind: str, payload: dict, action: str = "") -> None:
    SESSION_LOG.parent.mkdir(parents=True, exist_ok=True)
    rec = {"t": dt.datetime.now().isoformat(timespec="milliseconds"), "kind": kind, "action": action, **payload}
    with SESSION_LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def fmt_state(st: dict, lore: bool = True, lore_lines: int | None = None) -> str:
    out: list[str] = []
    sc = st.get("screen", {})
    head = f"[{sc.get('type')}] {sc.get('cls', '')} title={sc.get('title', '')!r}"
    if "containerId" in sc:
        head += f" id={sc['containerId']}"
    if "rows" in sc:
        head += f" rows={sc['rows']}"
    out.append(head + f"  (inGame={st.get('inGame')} seq={st.get('seq')} chatSeq={st.get('chatSeq')})")
    c = st.get("container")
    if c:
        out.append(f"  container size={c['size']} stateId={c['stateId']} filled={len(c['slots'])}")
        for it in c["slots"]:
            name = clean(it.get("name"))
            if name in ("", " ") and it["id"].endswith("glass_pane"):
                continue  # filler panes
            extra = f" sbid={it['sbid']}" if it.get("sbid") else ""
            out.append(f"  {it['i']:>3}  {name:<34} {it['id']} x{it['count']}{extra}")
            if lore:
                lines = it.get("lore", [])
                if lore_lines is not None:
                    lines = lines[:lore_lines]
                for ln in lines:
                    if clean(ln):
                        out.append(f"         | {clean(ln)}")
    sg = st.get("sign")
    if sg:
        out.append(f"  sign lines={sg['lines']} front={sg['front']}")
    inv = st.get("inventory")
    if inv:
        items = ", ".join(f"{clean(i['name'])} x{i['count']}@{i['inv']}" for i in inv["items"])
        out.append(f"  inventory free={inv['free']}/{inv['size']}: {items}")
    if st.get("carried"):
        out.append(f"  CARRIED: {clean(st['carried']['name'])} x{st['carried']['count']}")
    return "\n".join(out)


def _print_new_chat(br: Bridge, since: int) -> None:
    msgs = br.chat_history(since=since).get("messages", [])
    for m in msgs:
        print(f"  chat#{m['seq']}: {clean(m['text'])}")
    if msgs:
        _log("chat", {"messages": msgs})


def _show(br: Bridge, action: str, since_chat: int, events_before: int, lore: bool = True) -> None:
    """Wait for the server's reaction (first event after the action, then a quiet period) before reading,
    so a slow response is never mistaken for 'nothing happened'."""
    if not br.wait_event_after(events_before, timeout=4.0):
        print("  (no change observed within 4 s)")
    br.wait_quiet(quiet=0.35, max_wait=3.0)
    st = br.state(lore=True)
    _log("state", {"state": st}, action)
    print(fmt_state(st, lore=lore))
    _print_new_chat(br, since_chat)


def _find_slot(st: dict, name: str) -> dict | None:
    slots = (st.get("container") or {}).get("slots", [])
    want = norm(name)
    exact = [s for s in slots if norm(s.get("name")) == want]
    if exact:
        return exact[0]
    part = [s for s in slots if want in norm(s.get("name"))]
    return part[0] if len(part) == 1 else None


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass
    ap = argparse.ArgumentParser(prog="bazaarbot.cli", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("ping")
    p = sub.add_parser("state")
    p.add_argument("--no-lore", action="store_true")
    p.add_argument("--lore-lines", type=int)
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("click")
    p.add_argument("slot", type=int)
    p.add_argument("--name")
    p.add_argument("--exact", action="store_true")
    p.add_argument("--title")
    p.add_argument("--cid", type=int)
    p.add_argument("--button", type=int, default=0)
    p.add_argument("--mode", default="PICKUP")
    p = sub.add_parser("press", help="click the slot whose name matches (exact, else unique substring)")
    p.add_argument("name")
    p.add_argument("--button", type=int, default=0)
    p.add_argument("--mode", default="PICKUP")
    p = sub.add_parser("cmd")
    p.add_argument("text")
    p = sub.add_parser("sign")
    p.add_argument("text")
    p.add_argument("--line", type=int, default=0)
    p.add_argument("--no-submit", action="store_true")
    sub.add_parser("close")
    sub.add_parser("sidebar")
    p = sub.add_parser("chat")
    p.add_argument("--last", type=int, default=30)
    p = sub.add_parser("watch")
    p.add_argument("--seconds", type=float, default=30)
    p = sub.add_parser("record")
    p.add_argument("out")
    p.add_argument("--seconds", type=float, default=0, help="0 = until Ctrl+C")
    a = ap.parse_args(argv)

    with Bridge(port=a.port) as br:
        if a.cmd == "ping":
            t0 = time.perf_counter()
            r = br.ping()
            print(f"pong in {(time.perf_counter() - t0) * 1000:.1f} ms; hello={br.hello}; inGame={r.get('inGame')}")
        elif a.cmd == "state":
            st = br.state(lore=not a.no_lore)
            _log("state", {"state": st}, "state")
            print(json.dumps(st, indent=1, ensure_ascii=False) if a.json else fmt_state(st, lore=not a.no_lore, lore_lines=a.lore_lines))
        elif a.cmd in ("click", "press"):
            st = br.state(lore=False, inv=False)
            since = st.get("chatSeq", 0)
            ev0 = br.event_count
            if a.cmd == "press":
                slot = _find_slot(st, a.name)
                if slot is None:
                    print(f"no unique slot named {a.name!r}")
                    return 2
                res = br.click(slot["i"], name=clean(slot["name"]), exact=True, container_id=st["screen"].get("containerId"),
                               button=a.button, mode=a.mode)
                action = f"press {a.name!r} -> slot {slot['i']} button={a.button}"
            else:
                res = br.click(a.slot, name=a.name, exact=a.exact, title=a.title, container_id=a.cid, button=a.button, mode=a.mode)
                action = f"click {a.slot} button={a.button} name={a.name!r}"
            print(f"clicked: {res}")
            _show(br, action, since, ev0)
        elif a.cmd == "cmd":
            since = br.state(lore=False, inv=False).get("chatSeq", 0)
            ev0 = br.event_count
            br.command(a.text)
            _show(br, f"cmd {a.text!r}", since, ev0)
        elif a.cmd == "sign":
            since = br.state(lore=False, inv=False).get("chatSeq", 0)
            ev0 = br.event_count
            res = br.sign(a.text, line=a.line, submit=not a.no_submit)
            print(f"sign: {res}")
            _show(br, f"sign {a.text!r} line={a.line}", since, ev0)
        elif a.cmd == "close":
            since = br.state(lore=False, inv=False).get("chatSeq", 0)
            ev0 = br.event_count
            print(br.close_screen())
            _show(br, "close", since, ev0, lore=False)
        elif a.cmd == "sidebar":
            sb = br.sidebar()
            _log("sidebar", {"sidebar": sb}, "sidebar")
            print(f"title: {clean(sb.get('title'))}")
            for ln in sb.get("lines", []):
                print(f"  {clean(ln)}")
        elif a.cmd == "chat":
            for m in br.chat_history(since=0).get("messages", [])[-a.last:]:
                print(f"#{m['seq']}: {clean(m['text'])}")
        elif a.cmd == "watch":
            br.add_listener(lambda ev: print(json.dumps(ev, ensure_ascii=False)))
            time.sleep(a.seconds)
        elif a.cmd == "record":
            return _record(br, Path(a.out), a.seconds)
    return 0


def _record(br: Bridge, out: Path, seconds: float) -> int:
    """Write every event plus a full state snapshot whenever the GUI settles on something new."""
    out.parent.mkdir(parents=True, exist_ok=True)
    last_hash = ""
    with out.open("a", encoding="utf-8") as f:
        def on_event(ev: dict) -> None:
            f.write(json.dumps({"kind": "event", **ev}, ensure_ascii=False) + "\n")
            f.flush()

        br.add_listener(on_event)
        end = time.monotonic() + seconds if seconds > 0 else float("inf")
        try:
            while time.monotonic() < end and br.connected:
                br.wait_quiet(quiet=0.15, max_wait=1.0)
                st = br.state(lore=True)
                key = json.dumps([st.get("screen"), st.get("container", {}).get("slots"), st.get("sign")], sort_keys=True)
                h = hashlib.sha1(key.encode()).hexdigest()
                if h != last_hash:
                    last_hash = h
                    f.write(json.dumps({"kind": "state", "t": time.time(), "state": st}, ensure_ascii=False) + "\n")
                    f.flush()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (BridgeError, TimeoutError, ConnectionError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(1)
