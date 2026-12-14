# Bazaar Trader

An automated trading system for the player-driven Bazaar in Hypixel SkyBlock. A Python engine reads the live order book through a local Fabric mod, sizes positions against available capital and executes orders in game.

This started as a Python flip calculator I built as a kid with the Hypixel API. Finding wide spreads was easy. The harder question was which orders would fill fast enough to make the best use of my coins.

[![CI](https://github.com/MMZaini/bazaar-trader/actions/workflows/ci.yml/badge.svg)](https://github.com/MMZaini/bazaar-trader/actions/workflows/ci.yml)

| Download | Requirements | Purpose |
| --- | --- | --- |
| [BazaarTrader.exe](https://github.com/MMZaini/bazaar-trader/releases/download/v0.3.0/BazaarTrader.exe) | Windows x64 | Portable dashboard and trading engine, Python included |
| [bazaarbridge-0.3.0.jar](https://github.com/MMZaini/bazaar-trader/releases/download/v0.3.0/bazaarbridge-0.3.0.jar) | Minecraft Java 26.4, Fabric Loader and Fabric API | Reads menus and submits orders through the client |

> Use only on servers that explicitly allow automation. [Hypixel prohibits automated actions](https://support.hypixel.net/hc/en-us/articles/4508088842898-Hypixel-SkyBlock-Rules) and can ban accounts.

![Bazaar Trader dashboard showing positions, open orders, realized profit and equity with simulated data](docs/dashboard.png)

*Dashboard preview with simulated trades.*

## Trading strategy

- **Pricing** excludes the bot’s own orders and quotes one tick (0.1 coins) inside each side of the spread. The engine checks the margin after tax before buying.
- **Position sizing** splits capital equally across selected items. Each item’s budget accounts for stock at cost and coins in open buys. The default cap is two inventories per buy run.
- **Execution** checks orders every 15 seconds by default. When outbid, the engine reprices the unfilled quantity up to 5% above the initial bid. It keeps sell offers at or above estimated break-even.
- **Auto mode** trades up to four candidates for 15 minutes and ranks them by hourly profit, valuing unsold stock at the instant-sell price after tax. It keeps trading the best performer and repeats the benchmark when returns slow.

During a peak hour, the ledger recorded **31.6 million coins in realized profit** across 13 completed cycles and four items. Results depend on capital, spreads and fill times.

## Quick start

1. Install [Fabric Loader 0.20.1](https://fabricmc.net/use/installer/) for Minecraft 26.4 in a separate game directory. Put [Fabric API 0.169.3](https://maven.fabricmc.net/net/fabricmc/fabric-api/fabric-api/0.169.3+26.4/fabric-api-0.169.3+26.4.jar) and the **Bazaar Bridge** JAR in its `mods/` folder.
2. Launch that profile and join a compatible server. Keep Minecraft open and unminimized. Run `BazaarTrader.exe` from a writable folder.
3. Select items on **Dashboard**. Under **Settings**, choose `/bz` or the nearby Bazaar NPC, then press **Test (places no orders)** to check prices and your purse.
4. Set any session limits, then press **Start**. Both modes place in-game orders and lock game input. **Pause** restores game input. **Stop** leaves orders open. **Finish up** cancels outstanding buys and sells remaining stock, which can take time.

The engine can manage existing orders for the same items, including orders placed by hand. Settings and the SQLite ledger live in `config/` and `data/` beside the EXE. Keep both folders when updating.

## Development

With Python 3.14 in a virtual environment and JDK 25 on Windows, run the following from the repository root.

```powershell
python -m pip install -r requirements-dev.txt
python -m pytest -q tests
.\mod\gradlew.bat -p mod build
python -m bazaarbot gui
```

The tests run without Minecraft. See the [developer guide](docs/development.md) for the CLI, strategy code, bridge protocol and portable build.
