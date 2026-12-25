# Kalshi 15-minute bot

Trades Kalshi's "price up in next 15 mins?" crypto markets. Starts in paper mode (pretend money, live prices).

## Windows: the app

1. Install Python from python.org/downloads.
2. Double-click `START` (the Windows Batch File). The app opens.
3. On the Account page, choose the bot folder you used before, or enter a Kalshi key.
4. On the Dashboard, pick Practice or Real money and press Start.

**Updates:** a green Update button appears when there's a new version. It never installs by itself, and it doesn't touch your key, settings or trades. The version you had is kept in `previous_version`.

**Skipped:** lists windows with no bet, why it passed, and what the favorite would have made or lost.

**Waiting offers:** Practice tests two ways of buying side by side: at the listed price, and by making offers and waiting. Settings has a checkbox to use waiting offers with real money. It's off until you tick it.

## Manual setup

1. Install Python 3.11 or newer.
2. In this folder, run `pip install -r requirements.txt`
3. In your Kalshi account settings, create an API key. A read-only key is enough for paper trading. Save the private key file in this folder as `kalshi_private_key.pem`.
4. Copy `.env.example` to `.env` and put your key ID in it. Don't share either file.
5. Run `python bot.py check`. It places no orders.

Without a key, paper mode still runs, using approximate prices from Coinbase, Kraken and Bitstamp.

## Use

| Command | What it does |
|---|---|
| `python bot.py paper` | Trades pretend money. Leave it running for days. |
| `python bot.py report` | Shows profit after fees, and whether it looks like more than luck |
| `python bot.py live` | Trades real money. Needs a key that can trade. |

`live` refuses to start until paper trading has 200+ settled trades, a profit, and a t-statistic of 2+. `--override-gate` skips that.

**To stop:** press Ctrl+C, or create a file named `STOP` in this folder to block new trades. Open positions stay open until they settle.

## How it decides

1. Streams the CF Benchmarks index, the number Kalshi settles on.
2. Estimates the chance that the final 60-second average ends at or above the target, from the distance to the target, the time left and recent volatility.
3. Blends that with the market's own price.
4. Buys YES or NO only if the expected profit after fees is at least 2 cents per contract. Holds to settlement. One trade per window.

All settings are in `config.toml`. If you change them, set a new `database` name so the test starts fresh; tuning until old results look good proves nothing.

## Before going live

- Keep `max_risk_per_trade` at $1 to $2 for the first day and compare each trade with Kalshi's own history.
- Paper fills are estimates. Real ones are usually worse.
- If the bot can't confirm an order, it never resends it. It counts the trade as a loss and tells you to check Kalshi.
- The computer must stay awake and online, with its clock set automatically.
- Don't run two live copies at once.

Tests: `pip install pytest`, then `python -m pytest`
