"""Download the list of bazaar items that comes with the app (bazaarbot/items.json). Run it before a release:

    python tools/update_items.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bazaarbot import catalog  # noqa: E402


def main() -> None:
    old = catalog.loads(catalog.BUNDLED.read_text(encoding="utf-8")) if catalog.BUNDLED.exists() else None
    new = catalog.refresh(catalog.BUNDLED)
    print(f"{len(new.items):,} products, {len(new.tradable):,} of them tradable -> {catalog.BUNDLED}")
    if old:
        a, b = {i.name for i in old.tradable}, {i.name for i in new.tradable}
        print("added:", ", ".join(sorted(b - a)) or "none")
        print("removed:", ", ".join(sorted(a - b)) or "none")


if __name__ == "__main__":
    main()
