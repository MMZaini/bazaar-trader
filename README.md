<p align="center">
  <img src="bazaarbot/gui/assets/icon.png" width="160" height="160" alt="Bazaar Trader">
</p>

<h1 align="center">Bazaar Trader</h1>

<p align="center">An automated trading bot for the SkyBlock Bazaar. A Python engine reads the live order book through a Fabric mod, sizes positions based on available capital and executes trades in game.</p>

<hr>

> [!WARNING]
> **Built for educational purposes only. Do not use this bot on the official Hypixel server.**
> [Hypixel prohibits automated actions](https://support.hypixel.net/hc/en-us/articles/4508088842898-Hypixel-SkyBlock-Rules). Using this bot there can get your account banned and breaks [this project’s license](#license).

## Quick start

Use a private test server with a compatible Bazaar where the owner explicitly allows automation.

1. **Install the mod.** Set up [Fabric Loader 0.20.1](https://fabricmc.net/use/installer/) for Minecraft Java 26.4 in a separate game directory. Put [Fabric API 0.169.3](https://maven.fabricmc.net/net/fabricmc/fabric-api/fabric-api/0.169.3+26.4/fabric-api-0.169.3+26.4.jar) and [Bazaar Bridge](https://github.com/MMZaini/bazaar-trader/releases/download/v0.4.0/bazaarbridge-0.3.0.jar) in that profile’s `mods/` folder.
2. **Join the test server** with the Fabric profile. Keep Minecraft open and unminimized.
3. **Open [BazaarTrader.exe](https://github.com/MMZaini/bazaar-trader/releases/download/v0.4.0/BazaarTrader.exe)** from a writable folder on Windows x64. Python is included. In **Settings → Minecraft**, choose how to open the Bazaar.
   - **With an active Booster Cookie**, stand somewhere safe and select **`/bz` command**.
   - **Without a cookie**, stand right in front of the Bazaar NPC (within four blocks), close chat and menus, then select **Right-click the Bazaar NPC**.
4. **Choose items on the Dashboard.** Search the [list of Bazaar items](#choosing-items) and click the ones you want. Use **Trade all chosen** to split capital equally or **Auto: find the best** to benchmark them with live orders.
5. **Test the connection.** In **Settings**, click **Test (places no orders)**. Check the prices and your purse. To limit a session by time, profit, loss or cycles, switch on **Stop automatically**.
6. **Press Start** to trade and track orders, positions and profit on the dashboard. Both modes lock Minecraft input and can manage orders you placed manually for the chosen items. Any of those items already in your inventory are sold too.

**Pause** returns control of Minecraft. **Stop** leaves orders open. **Finish up** cancels open buys and sells remaining stock before stopping. It may wait for prices to recover to break-even.

![Bazaar Trader dashboard showing positions, open orders, realized profit and equity with simulated data](docs/dashboard.png)

*Dashboard preview with simulated trades.*

## Choosing items

![The item search with matching items on the left and the chosen items on the right, with simulated results](docs/items.png)

The list covers every product in Hypixel’s [public Bazaar API](https://api.hypixel.net/), which needs no key. The app downloads it again at startup when its copy is more than a day old. If the API can’t be reached, the app uses its last download or the copy included with it.

The bot can trade about half of the roughly 2,260 products. Enchanted books, attribute shards, essence and products without an item name are listed but greyed out, because the bot can’t search for them or count them in the inventory reliably.

## Trading strategy

Bazaar Trader is a tribute to [bazaar-item-price](https://github.com/MMZaini/bazaar-item-price), one of my first public projects. I built it as a kid in 2021, and it taught me how to work with APIs.

The original Python calculator told me how many items I could afford. With Bazaar Trader, I wanted to find out which orders would fill fast enough to make the best use of those coins.

- **Pricing** excludes the bot’s own orders and quotes one tick (0.1 coins) inside each side of the spread. The engine checks the margin after tax before buying.
- **Position sizing** splits capital equally across the chosen items. Each item’s budget accounts for stock at cost and coins in open buys. The default cap is two inventories per buy run.
- **Execution** checks orders every 15 seconds by default. When outbid, the engine reprices the unfilled quantity up to 5% above the initial bid. It keeps sell offers at or above estimated break-even.
- **Auto mode** trades up to four candidates for 15 minutes and ranks them by hourly profit, valuing unsold stock at the instant-sell price after tax. It keeps trading the best performer and repeats the benchmark when returns slow.

The reported profit for four hours of trading on the first day of testing was **over 63.4 million coins**. Results depend on available capital, spreads and fill times.

> [!NOTE]
> Some servers may cap Bazaar trading volume at **250 million coins per account per day**. Check the server’s rules to see which trades count toward the limit.

## Development

With Python 3.14 in a virtual environment and JDK 25 on Windows, run the following from the repository root.

```powershell
python -m pip install -r requirements-dev.txt
python -m pytest -q tests
.\mod\gradlew.bat -p mod build
python -m bazaarbot gui
```

The tests run without Minecraft. See the [developer guide](docs/development.md) for the CLI, strategy code, bridge protocol and portable build.

Settings and the SQLite ledger live in `config/` and `data/` beside the EXE. Keep both folders when updating.

## License

Free for noncommercial use under the [PolyForm Noncommercial License with additional terms](LICENSE.md). You can’t use any part of this code, in any project, for monetary gain or on the official Hypixel server.
