import asyncio
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import threading
import time
import urllib.parse
import urllib.request
import numpy as np
import pandas as pd


# ==============================================================================
# 1. INDICATOR ENGINE (EMA, RSI, ATR, ADX) - SIGNAL EVALUATION ONLY
# ==============================================================================
def compute_indicators(
    df: pd.DataFrame,
    ema_fast_period: int = 12,
    ema_slow_period: int = 26,
    rsi_period: int = 14,
    atr_period: int = 14,
    adx_period: int = 14,
) -> pd.DataFrame:
    out = df.copy()
    high = out["high"].astype(float)
    low = out["low"].astype(float)
    close = out["close"].astype(float)

    out["ema_fast"] = close.ewm(span=ema_fast_period, adjust=False).mean()
    out["ema_slow"] = close.ewm(span=ema_slow_period, adjust=False).mean()

    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1.0 / rsi_period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / rsi_period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    out["rsi"] = 100.0 - (100.0 / (1.0 + rs))
    out.loc[avg_loss == 0.0, "rsi"] = 100.0

    prev_close = close.shift(1)
    tr = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    out["atr"] = tr.ewm(alpha=1.0 / atr_period, adjust=False).mean()

    up_move = high.diff()
    down_move = -low.diff()

    plus_dm = np.where((up_move > down_move) & (up_move > 0.0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0.0), down_move, 0.0)

    atr_smooth = tr.ewm(alpha=1.0 / adx_period, adjust=False).mean().replace(0.0, np.nan)
    plus_di = 100.0 * pd.Series(plus_dm, index=out.index).ewm(alpha=1.0 / adx_period, adjust=False).mean() / atr_smooth
    minus_di = 100.0 * pd.Series(minus_dm, index=out.index).ewm(alpha=1.0 / adx_period, adjust=False).mean() / atr_smooth

    di_sum = (plus_di + minus_di).replace(0.0, np.nan)
    dx = 100.0 * (plus_di - minus_di).abs() / di_sum
    out["plus_di"] = plus_di
    out["minus_di"] = minus_di
    out["adx"] = dx.ewm(alpha=1.0 / adx_period, adjust=False).mean()

    return out


def evaluate_signal(
    df: pd.DataFrame,
    adx_threshold: float = 24.0,
    rsi_buy_max: float = 70.0,
    rsi_sell_min: float = 30.0,
) -> dict | None:
    min_bars = 40
    if df is None or len(df) < min_bars:
        return None

    ind = compute_indicators(df)
    latest = ind.iloc[-1]

    if pd.isna(latest["adx"]) or pd.isna(latest["rsi"]) or pd.isna(latest["ema_fast"]) or pd.isna(latest["ema_slow"]):
        return None

    if float(latest["adx"]) < adx_threshold:
        return None

    direction = None
    if latest["ema_fast"] > latest["ema_slow"] and latest["rsi"] < rsi_buy_max:
        direction = "BUY"
    elif latest["ema_fast"] < latest["ema_slow"] and latest["rsi"] > rsi_sell_min:
        direction = "SELL"

    if direction is None:
        return None

    return {
        "signal": direction,
        "close": float(latest["close"]),
        "ema_fast": float(latest["ema_fast"]),
        "ema_slow": float(latest["ema_slow"]),
        "rsi": float(latest["rsi"]),
        "atr": float(latest["atr"]),
        "adx": float(latest["adx"]),
        "timestamp": int(latest["timestamp"]),
    }


# ==============================================================================
# 2. QUOTEX GALE RECOVERY TRACKER (SIGNAL-ONLY PLANNING)
# ==============================================================================
@dataclass
class GaleTracker:
    enabled: bool
    base_unit: float = 1.0
    multiplier: float = 2.0
    max_steps: int = 2
    current_step: int = 0
    accumulated_loss: float = 0.0

    def next_stake(self) -> float:
        if not self.enabled:
            return self.base_unit
        return round(self.base_unit * (self.multiplier ** self.current_step), 4)

    def step_label(self) -> str:
        if not self.enabled:
            return "OFF"
        return "BASE" if self.current_step == 0 else f"GALE-{self.current_step}"

    def record_outcome(self, outcome: str | None) -> None:
        if not self.enabled or not outcome:
            return
        mode = outcome.strip().upper()
        if mode == "WIN":
            self.current_step = 0
            self.accumulated_loss = 0.0
        elif mode == "LOSS":
            self.accumulated_loss = round(self.accumulated_loss + self.next_stake(), 4)
            if self.current_step < self.max_steps:
                self.current_step += 1
            else:
                self.current_step = 0
                self.accumulated_loss = 0.0


# ==============================================================================
# 3. NORMALIZED CANDLE ADAPTERS (QUOTEX vs. EXNESS MT5)
# ==============================================================================
def normalize_candles(rows: list[dict]) -> pd.DataFrame:
    cols = ["timestamp", "open", "high", "low", "close"]
    if not rows:
        return pd.DataFrame(columns=cols)
    df = pd.DataFrame(rows)[cols].copy()
    df["timestamp"] = df["timestamp"].astype(int)
    for c in ["open", "high", "low", "close"]:
        df[c] = df[c].astype(float)
    df = df.sort_values("timestamp").drop_duplicates(subset=["timestamp"]).reset_index(drop=True)
    return df


async def _fetch_quotex_async(asset: str, period: int, count: int, ssid: str) -> list[dict]:
    """
    Fetch historical candles from Quotex using `ssid` (from QUOTEX_SSID).
    Strictly read-only candle retrieval—no trade/order execution calls.
    """
    try:
        from quotexapi.stable_api import Quotex
    except ImportError as exc:
        raise RuntimeError(
            "Quotex wrapper package is not installed. Add your Quotex wrapper to requirements.txt and redeploy."
        ) from exc

    client = Quotex(email="", password="", lang="en")
    if hasattr(client, "set_session_data"):
        client.set_session_data(ssid=ssid)
    else:
        setattr(client, "ssid", ssid)

    connected, _ = await client.connect()
    if not connected:
        raise RuntimeError("Quotex connection failed; check that QUOTEX_SSID is fresh and valid.")

    end_ts = int(time.time())
    raw_candles = await client.get_candles(asset, end_ts, count * period, period)

    normalized: list[dict] = []
    for item in raw_candles or []:
        ts = item.get("time") or item.get("timestamp")
        if ts is None:
            continue
        normalized.append(
            {
                "timestamp": int(ts),
                "open": float(item["open"]),
                "high": float(item["high"]),
                "low": float(item["low"]),
                "close": float(item["close"]),
            }
        )
    return normalized


def get_quotex_candles(asset: str, period: int = 60, count: int = 120) -> pd.DataFrame:
    ssid = os.environ.get("QUOTEX_SSID", "").strip()
    if not ssid:
        raise RuntimeError("QUOTEX_SSID environment variable is missing.")
    rows = asyncio.run(_fetch_quotex_async(asset=asset, period=period, count=count, ssid=ssid))
    return normalize_candles(rows)


def _mt5_timeframe_from_seconds(seconds: int):
    import MetaTrader5 as mt5

    mapping = {
        60: mt5.TIMEFRAME_M1,
        300: mt5.TIMEFRAME_M5,
        900: mt5.TIMEFRAME_M15,
        1800: mt5.TIMEFRAME_M30,
        3600: mt5.TIMEFRAME_H1,
        14400: mt5.TIMEFRAME_H4,
        86400: mt5.TIMEFRAME_D1,
    }
    if seconds not in mapping:
        raise ValueError(f"Unsupported MT5 timeframe seconds: {seconds}")
    return mapping[seconds]


def get_exness_mt5_candles(symbol: str, period_seconds: int = 60, count: int = 120) -> pd.DataFrame:
    import MetaTrader5 as mt5

    tf = _mt5_timeframe_from_seconds(period_seconds)
    if not mt5.initialize():
        raise RuntimeError(f"MT5 initialize() failed: {mt5.last_error()}")
    try:
        rates = mt5.copy_rates_from_pos(symbol, tf, 0, count)
        if rates is None or len(rates) == 0:
            return normalize_candles([])
        rows = [
            {
                "timestamp": int(r["time"]),
                "open": float(r["open"]),
                "high": float(r["high"]),
                "low": float(r["low"]),
                "close": float(r["close"]),
            }
            for r in rates
        ]
        return normalize_candles(rows)
    finally:
        mt5.shutdown()


def fetch_candles(broker: str, symbol: str, period_seconds: int = 60, count: int = 120) -> pd.DataFrame:
    choice = broker.strip().lower()
    if choice == "quotex":
        return get_quotex_candles(asset=symbol, period=period_seconds, count=count)
    if choice == "mt5":
        return get_exness_mt5_candles(symbol=symbol, period_seconds=period_seconds, count=count)
    raise ValueError(f"Unsupported BROKER '{broker}'. Choose 'quotex' or 'mt5'.")


# ==============================================================================
# 4. SIGNAL-ONLY ALERT DISPATCH (CONSOLE + OPTIONAL TELEGRAM)
# ==============================================================================
def send_alert(broker: str, symbol: str, sig: dict, gale: GaleTracker) -> None:
    gale_line = ""
    if broker.lower() == "quotex" and gale.enabled:
        gale_line = (
            f"\nGale Mode: {gale.step_label()} (step {gale.current_step}/{gale.max_steps}) | "
            f"Notional Stake: {gale.next_stake()} | Prior Loss Pool: {gale.accumulated_loss}"
        )

    msg = (
        f"[SIGNAL-ONLY | {broker.upper()}] {symbol} -> {sig['signal']}\n"
        f"Close: {sig['close']:.5f} | EMA Fast/Slow: {sig['ema_fast']:.5f}/{sig['ema_slow']:.5f}\n"
        f"RSI: {sig['rsi']:.2f} | ATR: {sig['atr']:.5f} | ADX: {sig['adx']:.2f}"
        f"{gale_line}"
    )
    print(msg, flush=True)

    bot_token = os.environ.get("BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if bot_token and chat_id:
        url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
        payload = urllib.parse.urlencode({"chat_id": chat_id, "text": msg}).encode("utf-8")
        req = urllib.request.Request(url, data=payload, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                resp.read()
        except Exception as exc:
            print(f"[WARN] Telegram alert failed: {exc}", flush=True)


# ==============================================================================
# 5. PORT LISTENER + BACKGROUND SIGNAL LOOP
# ==============================================================================
def start_health_server() -> None:
    port = int(os.environ.get("PORT", "10000"))

    class HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"OK - Signal-only bot running")

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    print(f"HTTP status listener bound on port {port}", flush=True)


def select_broker_for_testing() -> str:
    env_broker = os.environ.get("BROKER", "").strip().lower()
    if env_broker in {"quotex", "mt5"}:
        return env_broker

    if os.isatty(0):
        choice = input("Select broker for testing [quotex / mt5] (default: quotex): ").strip().lower()
        if choice in {"quotex", "mt5"}:
            return choice

    return "quotex"


def run_loop(
    broker: str,
    symbol: str,
    period_seconds: int = 60,
    poll_interval: int = 30,
    adx_threshold: float = 24.0,
    gale: GaleTracker | None = None,
) -> None:
    active_gale = gale or GaleTracker(enabled=(broker.lower() == "quotex"))
    last_alerted_ts: int | None = None
    print(
        f"Starting signal-only monitor | broker={broker} | symbol={symbol} | "
        f"ADX>={adx_threshold} | quotex_gale={active_gale.enabled}",
        flush=True,
    )

    while True:
        try:
            df = fetch_candles(broker=broker, symbol=symbol, period_seconds=period_seconds, count=120)
            sig = evaluate_signal(df, adx_threshold=adx_threshold)
            if sig and sig["timestamp"] != last_alerted_ts:
                send_alert(broker=broker, symbol=symbol, sig=sig, gale=active_gale)
                last_alerted_ts = sig["timestamp"]
        except Exception as exc:
            print(f"[ERROR] Cycle failed for {broker}/{symbol}: {type(exc).__name__}: {exc}", flush=True)

        time.sleep(poll_interval)


def main() -> None:
    # Bind port first so Render's port scan succeeds quickly before any loop work.
    start_health_server()

    chosen_broker = select_broker_for_testing()
    test_symbol = os.environ.get("SYMBOL", "EURUSD_otc" if chosen_broker == "quotex" else "EURUSD").strip()
    timeframe_sec = int(os.environ.get("TIMEFRAME_SEC", "60"))
    poll_sec = int(os.environ.get("POLL_INTERVAL", "30"))
    min_adx = float(os.environ.get("ADX_THRESHOLD", "24.0"))

    quotex_gale = GaleTracker(
        enabled=(chosen_broker == "quotex"),
        base_unit=float(os.environ.get("GALE_BASE_UNIT", "1.0")),
        multiplier=float(os.environ.get("GALE_MULTIPLIER", "2.0")),
        max_steps=int(os.environ.get("GALE_MAX_STEPS", "2")),
    )

    worker = threading.Thread(
        target=run_loop,
        kwargs={
            "broker": chosen_broker,
            "symbol": test_symbol,
            "period_seconds": timeframe_sec,
            "poll_interval": poll_sec,
            "adx_threshold": min_adx,
            "gale": quotex_gale,
        },
        daemon=True,
    )
    worker.start()

    while True:
        time.sleep(60)


if __name__ == "__main__":
    main()
 
