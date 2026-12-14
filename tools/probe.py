"""Live calibration helper: run one action against the bridge, then dump the resulting screen and new chat.

    python tools/probe.py dump
    python tools/probe.py interact Bazaar
    python tools/probe.py click 13 [--name "Create Buy Order"] [--button 1]
    python tools/probe.py sign "Enchanted Mithril"
    python tools/probe.py close

Every dump is appended to fixtures/live/probe.jsonl so parsers can be tested offline later.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bazaarbot.bridge import Bridge, BridgeError  # noqa: E402

LOG = ROOT / "fixtures" / "live" / "probe.jsonl"


def dump(b: Bridge, label: str, chat_from: int, t_action: float | None) -> None:
    s = b.state(lore=True, inv=True)
    scr = s.get("screen") or {}
    took = f"  ({(time.time() - t_action) * 1000:.0f} ms)" if t_action else ""
    print(f"== {label}{took}: {scr.get('type')} | {scr.get('title')!r} | cid={scr.get('containerId')} rows={scr.get('rows')}")
    c = s.get("container") or {}
    size = c.get("size", 0)
    for sl in c.get("slots", []):
        if sl["i"] >= size or sl.get("id") == "minecraft:air":
            continue
        name = sl.get("name") or ""
        if name.strip() in ("", " "):
            continue
        lore = " / ".join(x for x in (sl.get("lore") or []) if x.strip())
        print(f"  [{sl['i']:2}] {sl.get('id','').replace('minecraft:','')} x{sl.get('count')} {name!r} sbid={sl.get('sbid')}")
        if lore:
            print(f"        {lore[:400]}")
    sign = s.get("sign")
    if sign:
        print("  sign:", sign)
    inv = s.get("inventory") or {}
    print(f"  inventory free={inv.get('free')} / {inv.get('size')}")
    for m in b.chat_after(chat_from):
        print("  chat:", m.get("text"))
    with LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"t": time.time(), "label": label, "state": s}) + "\n")


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["dump", "interact", "click", "sign", "close", "cmd", "entities"])
    ap.add_argument("arg", nargs="?")
    ap.add_argument("--name")
    ap.add_argument("--button", type=int, default=0)
    ap.add_argument("--wait", type=float, default=5.0)
    a = ap.parse_args()
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with Bridge() as b:
        seq = b.chat_seq()
        ev = b.event_count
        t0 = time.time()
        try:
            if a.action == "interact":
                print("interact ->", b.request("interact", name=a.arg or "Bazaar"))
            elif a.action == "click":
                print("click ->", b.click(int(a.arg), name=a.name, button=a.button))
            elif a.action == "sign":
                print("sign ->", b.sign(a.arg or ""))
            elif a.action == "close":
                t = (b.state(lore=False, inv=False).get("screen") or {}).get("type")
                print("close ->", b.close_screen() if t in ("container", "sign") else f"skipped (screen type {t})")
            elif a.action == "cmd":
                print("cmd ->", b.command(a.arg or ""))
            elif a.action == "entities":
                for x in b.request("entities", maxDist=float(a.arg or 8))["entities"]:
                    print(round(x["dist"], 1), x["type"], repr(x["label"]), "H" if x["hologram"] else "", x["id"])
                return
        except BridgeError as e:
            print("ERROR:", e)
        if a.action != "dump":
            b.wait_event_after(ev, a.wait)
            b.wait_quiet(0.5, a.wait)
        dump(b, f"{a.action} {a.arg or ''}".strip(), seq, None if a.action == "dump" else t0)


if __name__ == "__main__":
    main()
