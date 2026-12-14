# Development

## Project layout

| Directory | Responsibility |
| --- | --- |
| [bazaarbot/strategies](../bazaarbot/strategies) | Price selection, quantity limits, margin checks and repricing |
| [bazaarbot/engine](../bazaarbot/engine) | Capital allocation, order scheduling, benchmarks, SQLite accounting and restart recovery |
| [bazaarbot/bazaar](../bazaarbot/bazaar) | Menu parsing, navigation and order confirmation |
| [bazaarbot/gui](../bazaarbot/gui) | PySide6 dashboard, session controls, history and logs |
| [mod](../mod) | Client-only Fabric mod and Gradle wrapper |
| [tests](../tests) | Sanitized menus, simulated order book, socket tests and GUI integration tests |
| [tools](../tools) | Windows packaging, optional launcher setup and menu inspection |

## Local setup

Use 64-bit Python 3.14. The headless engine uses the standard library. For the desktop app, install `requirements.txt`. The development requirements include the app, pytest and Windows packaging tools.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.txt
python -m pytest -q tests
python -m bazaarbot run --help
```

Build the bridge with JDK 25. Gradle downloads Minecraft and Fabric dependencies on the first build. Versions are pinned in [gradle.properties](../mod/gradle.properties).

```powershell
.\mod\gradlew.bat -p mod build
python tools/build_windows.py
```

The bridge goes to `mod/build/libs/`. The standalone Windows app, its license and third-party notices go to `dist/`. The app stores settings, the database and logs next to the executable. Running from source uses the repository root.

On Windows, the optional `python tools/install.py` helper installs Fabric and the built bridge in a dedicated Minecraft Launcher profile. Close the launcher first. It backs up `launcher_profiles.json`, creates the game directory under `%APPDATA%\.minecraft\bazaarbot` and adjusts that profile’s focus and frame-rate settings. It leaves the server list empty.

## Inspect the bridge

[Bazaar Bridge](../mod/src/main/java/dev/bazaarbot/bridge/BridgeServer.java) accepts newline-delimited JSON on loopback port `47821`. [The Python client](../bazaarbot/bridge.py) opens with a protocol handshake, matches replies by request ID and receives screen, slot and chat events asynchronously. Local processes can send game actions through this port. Use a trusted machine and keep the port private.

For a local development client, run `.\mod\gradlew.bat -p mod runClient` and use `python -m bazaarbot --port 47822 ping` in a second terminal. The development client uses a separate port. With a normal install, use `python -m bazaarbot ping`.

On a test server that permits automation, run `python -m bazaarbot run --items "Enchanted Mithril" --cycles 1 --at-limit stop` for a single cycle. Separate several names with commas. This places orders. Ctrl+C stops the engine and leaves orders open.

## Item list

[catalog.py](../bazaarbot/catalog.py) builds the list from two endpoints of Hypixel’s public API: the products in `/v2/skyblock/bazaar` and their names in `/v2/resources/skyblock/items`. The app saves each download as `data/items.json` and falls back to the bundled [items.json](../bazaarbot/items.json). An incomplete or malformed answer never replaces a good list. Refresh the bundled copy before a release with `python tools/update_items.py`.

The bot opens a product by searching for its name, then picks the search result with the same product ID, or with exactly that name if the menu shows no IDs. `BLOCKED` in the same file lists the kinds of product it can’t trade and why.

[fake_server.py](../tests/fake_server.py) simulates the Bazaar menus, based on recorded ones. [test_items.py](../tests/test_items.py) uses it to open every tradable item through `/bz` and to run complete cycles for items of each stack size.

## Change a strategy

[TopOrderFlip](../bazaarbot/strategies/builtin.py) chooses prices and evaluates the after-tax margin. Every item is traded with the same strategy and settings. [AutoPilot](../bazaarbot/engine/auto.py) ranks eligible markets using previous results, depth near the top of the book and spread.

The dashboard books realized profit when a sale is claimed. Equity also includes open buys and inventory valued at the midpoint after tax. The hourly display sums per-item rates from completed cycles. Auto mode uses the more conservative instant-sell price to score unsold inventory.

Run `python -m pytest -q tests/test_engine.py tests/test_auto.py tests/test_items.py` after changing trading logic. For changed menus, update [the parser patterns](../bazaarbot/bazaar/strings.py) or override them locally in `config/strings.json`. Keep raw captures in `fixtures/live/` and use only sanitized menu data in parser tests. Captures, databases and logs can contain account activity.
