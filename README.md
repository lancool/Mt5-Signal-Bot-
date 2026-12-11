# MT5 Signal Scanner

A Telegram signal bot that scans Twelve Data candles and reports signals for the selected watchlist. It does not connect to a MetaTrader terminal or place trades.

## Render setup

- **Build command:** `pip install -r requirements.txt`
- **Start command:** `python -u app.py`
- **Python version:** 3.12.7 (from `.python-version`)

Set these environment variables in Render:

- `BOT_TOKEN`: Telegram bot token
- `TWELVEDATA_API_KEY`: Twelve Data API key

Start the bot in Telegram with `/start`. The bot supports 5M, 15M, and 30M intervals. Add or remove watchlist symbols with `/addpair SYMBOL` and `/removepair SYMBOL`, or use the buttons. Symbols must be supported by Twelve Data; forex symbols such as `EURUSD` are normalized to `EUR/USD`.
