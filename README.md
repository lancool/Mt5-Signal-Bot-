# MT5 / Quotex Signal Bot

The broker selector offers two **signal-only** candle sources:

- **MT5** uses Twelve Data candles; it does not connect to a MetaTrader terminal.
- **Quotex** uses `quotexpy` and the `QUOTEX_SSID` session value.

## Render setup

- **Build command:** `python -m pip install -r requirements.txt && python -c "from quotexpy import Quotex; print('quotexpy import OK')"`
- **Start command:** `python -u app.py`
- **Python version:** 3.12.7 (from `.python-version`)

`setuptools` is included because a dependency used by `quotexpy` imports `distutils`, which Python 3.12 no longer includes.

Set these Render environment variables as needed:

- `BROKER`: `mt5` or `quotex`; this selects the initial broker. The bot can also switch brokers in Telegram.
- `TWELVEDATA_API_KEY`: required for the MT5 option.
- `QUOTEX_SSID`: required for the Quotex option.

For Twelve Data, use supported symbols such as `EUR/USD` or `EURUSD`; six-letter forex symbols without a slash are converted automatically. Quotex OTC symbols such as `EURUSD_otc` are not valid Twelve Data symbols. `SYMBOLS` can specify a comma-separated watchlist. The Twelve Data API plan applies per watched symbol and poll, so increase `POLL_INTERVAL` if you reach its request limit.
