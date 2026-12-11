import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json 
import os
import threading
import time
import urllib.error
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
    """Attach EMA, RSI, ATR, and ADX columns to a normalized OHLC DataFrame."""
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
    sl_atr_mult: float = 1.5,
    tp_atr_mult: float = 2.0,
) -> dict | None:
    """Evaluate latest candle for BUY/SELL signal when ADX >= adx_threshold."""
    min_bars = 40
    if df is None or len(df) < min_bars:
        return None

    ind = compute_indicators(df)
    latest = ind.iloc[-1]

    if (
        pd.isna(latest["adx"])
        or pd.isna(latest["rsi"])
        or pd.isna(latest["ema_fast"])
        or pd.isna(latest["ema_slow"])
        or pd.isna(latest["atr"])
    ):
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

    score = sum(
        [
            float(latest["adx"]) >= adx_threshold,
            (latest["ema_fast"] > latest["ema_slow"]) if direction == "BUY" else (latest["ema_fast"] < latest["ema_slow"]),
            (latest["rsi"] < rsi_buy_max) if direction == "BUY" else (latest["rsi"] > rsi_sell_min),
            float(latest["atr"]) > 0.0,
        ]
    )

    atr_val = float(latest["atr"])
    avg_atr = float(ind["atr"].tail(20).mean()) or atr_val
    atr_ratio = atr_val / avg_atr if avg_atr else 1.0

    entry_open = float(latest.get("current_open", latest["open"]))
    if direction == "BUY":
        sl_price = entry_open - (atr_val * sl_atr_mult)
        tp_price = entry_open + (atr_val * tp_atr_mult)
    else:
        sl_price = entry_open + (atr_val * sl_atr_mult)
        tp_price = entry_open - (atr_val * tp_atr_mult)

    return {
        "signal": direction,
        "score": score,
        "open": float(latest["open"]),
        "close": float(latest["close"]),
        "current_open": entry_open,
        "sl": sl_price,
        "tp": tp_price,
        "atr": atr_val,
        "atr_ratio": atr_ratio,
        "adx": float(latest["adx"]),
        "timestamp": int(latest["timestamp"]),
    }


# ==============================================================================
# 2. QUOTEX 3-GALE SESSION TRACKER (SIGNAL-ONLY PLANNING)
# ==============================================================================
GALE_STEP_LABELS = {
    0: "1. Initial Trade (0m)",
    1: "2. 1st Gale (+5m)",
    2: "3. 2nd Gale (+10m)",
}


@dataclass
class GaleTracker:
    """Signal-only 3-stage Gale tracker for Quotex (5m spacing between steps)."""

    enabled: bool
    base_unit: float = 1.0
    multiplier: float = 2.0
    max_steps: int = 2
    step_interval_sec: int = 300
    current_step: int = 0
    accumulated_loss: float = 0.0
    direct_wins: int = 0
    gale_wins: int = 0
    losses: int = 0

    def next_stake(self) -> float:
        if not self.enabled:
            return self.base_unit
        return round(self.base_unit * (self.multiplier ** self.current_step), 4)

    def step_label(self) -> str:
        if not self.enabled:
            return "OFF"
        return GALE_STEP_LABELS.get(self.current_step, f"Gale Step {self.current_step}")

    def schedule_summary(self) -> str:
        offset_min = self.current_step * (self.step_interval_sec // 60)
        return (
            f"Timeframe: 5m | Current: {self.step_label()} | "
            f"Offset: +{offset_min}m | Stake: {self.next_stake()} | "
            f"Wins (Direct/Gale): {self.direct_wins}/{self.gale_wins} | Losses: {self.losses}"
        )

    def apply_outcome(self, outcome: str) -> str:
        if not self.enabled:
            return "Gale tracking is only active when Quotex is selected."
        mode = outcome.strip().upper()

        if mode == "DIRECT_WIN":
            self.direct_wins += 1
            self.current_step = 0
            self.accumulated_loss = 0.0
            return f"Recorded Direct Win ✅ -> Reset to {self.step_label()}."

        if mode == "GALE_WIN":
            self.gale_wins += 1
            self.current_step = 0
            self.accumulated_loss = 0.0
            return f"Recorded Win with Gale ✅ -> Reset to {self.step_label()}."

        if mode == "LOSS":
            self.accumulated_loss = round(self.accumulated_loss + self.next_stake(), 4)
            if self.current_step < self.max_steps:
                self.current_step += 1
                return (
                    f"Recorded Loss ❌ -> Moved to {self.step_label()} "
                    f"(next stake: {self.next_stake()}, prior loss: {self.accumulated_loss})."
                )
            self.losses += 1
            self.current_step = 0
            self.accumulated_loss = 0.0
            return f"Recorded Loss ❌ at 2nd Gale -> Cycle closed as Loss; reset to {self.step_label()}."

        return "Unknown outcome."

    def record_outcome(self, outcome: str | None) -> str:
        if not outcome:
            return self.schedule_summary()
        up = outcome.strip().upper()
        if up == "WIN":
            return self.apply_outcome("GALE_WIN" if self.current_step > 0 else "DIRECT_WIN")
        return self.apply_outcome(up)


# ==============================================================================
# 3. THREAD-SAFE WATCHLIST & SESSION STATE REGISTRY
# ==============================================================================
@dataclass
class BotState:
    broker: str
    symbols: list[str] = field(default_factory=list)
    period_seconds: int = 300
    poll_interval: int = 30
    adx_threshold: float = 24.0
    gale: GaleTracker = field(default_factory=lambda: GaleTracker(enabled=True))
    last_alerted_ts: dict[str, int] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def set_broker(self, broker: str) -> str:
        choice = broker.strip().lower()
        if choice not in {"quotex", "mt5"}:
            return "Unsupported broker."
        with self.lock:
            self.broker = choice
            self.last_alerted_ts.clear()
            if choice == "quotex":
                self.period_seconds = 300
                self.gale = GaleTracker(
                    enabled=True,
                    base_unit=float(os.environ.get("GALE_BASE_UNIT", "1.0")),
                    multiplier=float(os.environ.get("GALE_MULTIPLIER", "2.0")),
                    max_steps=2,
                    step_interval_sec=300,
                )
                if not self.symbols or all(not s.endswith("_otc") and "_" not in s for s in self.symbols):
                    default_q = os.environ.get("QUOTEX_SYMBOL", "EURUSD_otc").strip() or "EURUSD_otc"
                    self.symbols = [default_q]
                return (
                    "Broker set to Quotex (Signal-Only).\n"
                    "Default timeframe: 5m with 3 steps spaced 5m apart:\n"
                    "1. Initial Trade (0m)\n"
                    "2. 1st Gale (+5m)\n"
                    "3. 2nd Gale (+10m)\n"
                    "Use Next to mark Direct Win ✅, Win with Gale ✅, or Loss ❌."
                )

            self.gale.enabled = False
            self.gale.current_step = 0
            self.gale.accumulated_loss = 0.0
            if not self.symbols or any(s.lower().endswith("_otc") for s in self.symbols):
                default_m = os.environ.get("MT5_SYMBOL", "EURUSD").strip() or "EURUSD"
                self.symbols = [default_m]
            return "Broker set to MT5 (Signal-Only). Choose a timeframe below:"

    def set_mt5_timeframe(self, seconds: int, label: str) -> str:
        with self.lock:
            self.broker = "mt5"
            self.period_seconds = seconds
            self.gale.enabled = False
            self.last_alerted_ts.clear()
            return f"MT5 timeframe set to {label} ({seconds}s). Active pairs: {', '.join(self.symbols)}"

    def add_pair(self, symbol: str) -> tuple[bool, str]:
        cleaned = (symbol or "").strip()
        if not cleaned:
            return False, "Provide a valid symbol, e.g. /addpair EURUSD_otc"
        with self.lock:
            existing_upper = {s.upper() for s in self.symbols}
            if cleaned.upper() in existing_upper:
                return False, f"{cleaned} is already in the watch list."
            self.symbols.append(cleaned)
            return True, f"Added {cleaned}. Active pairs: {', '.join(self.symbols)}"

    def remove_pair(self, symbol: str) -> tuple[bool, str]:
        cleaned = (symbol or "").strip()
        with self.lock:
            for idx, existing in enumerate(self.symbols):
                if existing.upper() == cleaned.upper():
                    removed = self.symbols.pop(idx)
                    self.last_alerted_ts.pop(removed, None)
                    return True, f"Removed {removed}. Active pairs: {', '.join(self.symbols) or '(none)'}"
            return False, f"{cleaned} was not in the watch list."

    def get_symbols(self) -> list[str]:
        with self.lock:
            return list(self.symbols)


# ==============================================================================
# 4. NORMALIZED CANDLE ADAPTERS (QUOTEX vs. TWELVEDATA) - READ-ONLY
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
    """Read-only candle retrieval via quotexpy using QUOTEX_SSID (no trade calls)."""
    try:
        from quotexpy import Quotex
    except ImportError as exc:
        raise RuntimeError(
            "Could not import quotexpy (the package or one of its dependencies may be missing): "
            f"{exc}. Confirm 'quotexpy==1.40.7' is installed in the Render build."
        ) from exc

    client = Quotex(email="", password="", lang="en")
    if hasattr(client, "set_session_data"):
        client.set_session_data(ssid=ssid)
    else:
        setattr(client, "ssid", ssid)

    connected, _ = await client.connect()
    if not connected:
        raise RuntimeError("Quotex connection failed; check that QUOTEX_SSID is fresh and valid.")

    try:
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
    finally:
        if hasattr(client, "close"):
            await client.close()


def get_quotex_candles(asset: str, period: int = 300, count: int = 120) -> pd.DataFrame:
    ssid = os.environ.get("QUOTEX_SSID", "").strip()
    if not ssid:
        raise RuntimeError("QUOTEX_SSID environment variable is missing.")
    rows = asyncio.run(_fetch_quotex_async(asset=asset, period=period, count=count, ssid=ssid))
    return normalize_candles(rows)


TWELVEDATA_INTERVALS = {
    60: "1min",
    300: "5min",
    900: "15min",
    1800: "30min",
    3600: "1h",
    14400: "4h",
    86400: "1day",
}


def _twelvedata_symbol(symbol: str) -> str:
    cleaned = symbol.strip().upper()
    if cleaned.endswith("_OTC"):
        raise ValueError("Twelve Data does not provide Quotex OTC symbols; use a Twelve Data symbol.")
    if "/" not in cleaned and len(cleaned) == 6 and cleaned.isalpha():
        return f"{cleaned[:3]}/{cleaned[3:]}"
    return cleaned


def get_twelvedata_candles(symbol: str, period_seconds: int = 300, count: int = 120) -> pd.DataFrame:
    """Read candle data from Twelve Data for the MT5 signal option."""
    api_key = os.environ.get("TWELVEDATA_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("TWELVEDATA_API_KEY environment variable is missing.")
    try:
        interval = TWELVEDATA_INTERVALS[period_seconds]
    except KeyError:
        raise ValueError(f"Unsupported Twelve Data timeframe: {period_seconds} seconds.") from None

    api_symbol = _twelvedata_symbol(symbol)
    query = urllib.parse.urlencode(
        {
            "symbol": api_symbol,
            "interval": interval,
            "outputsize": count,
            "timezone": "UTC",
            "apikey": api_key,
        }
    )
    url = f"https://api.twelvedata.com/time_series?{query}"
    try:
        with urllib.request.urlopen(url, timeout=15) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Twelve Data returned HTTP {exc.code} for {api_symbol}.") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Could not reach Twelve Data: {exc.reason}") from None

    values = payload.get("values") if isinstance(payload, dict) else None
    if not isinstance(values, list):
        message = (
            payload.get("message", "no candle values returned")
            if isinstance(payload, dict)
            else "invalid response"
        )
        raise RuntimeError(f"Twelve Data candle request failed for {api_symbol}: {message}")
    if not values:
        raise RuntimeError(f"Twelve Data returned no candles for {api_symbol}.")

    rows = []
    try:
        for item in reversed(values):
            candle_time = datetime.fromisoformat(str(item["datetime"]).replace("Z", "+00:00"))
            if candle_time.tzinfo is None:
                candle_time = candle_time.replace(tzinfo=timezone.utc)
            rows.append(
                {
                    "timestamp": int(candle_time.timestamp()),
                    "open": float(item["open"]),
                    "high": float(item["high"]),
                    "low": float(item["low"]),
                    "close": float(item["close"]),
                }
            )
    except (KeyError, TypeError, ValueError) as exc:
        raise RuntimeError(f"Twelve Data returned malformed candle data for {api_symbol}: {exc}") from exc
    return normalize_candles(rows)


def fetch_candles(broker: str, symbol: str, period_seconds: int = 300, count: int = 120) -> pd.DataFrame:
    choice = broker.strip().lower()
    if choice == "quotex":
        return get_quotex_candles(asset=symbol, period=period_seconds, count=count)
    if choice == "mt5":
        return get_twelvedata_candles(symbol=symbol, period_seconds=period_seconds, count=count)
    raise ValueError(f"Unsupported BROKER '{broker}'. Choose 'quotex' or 'mt5'.")


# ==============================================================================
# 5. TELEGRAM MENUS, CALLBACKS, COMMANDS & SIGNAL-ONLY ALERTS
# ==============================================================================
MT5_TIMEFRAMES = [
    ("1m", 60),
    ("5m", 300),
    ("15m", 900),
    ("30m", 1800),
    ("1h", 3600),
    ("4h", 14400),
    ("1d", 86400),
]


def _telegram_api_call(method: str, params: dict) -> dict | None:
    bot_token = os.environ.get("BOT_TOKEN", "").strip()
    if not bot_token:
        return None
    url = f"https://api.telegram.org/bot{bot_token}/{method}"
    poll_timeout = int(params.get("timeout", 0))
    http_timeout = max(15, poll_timeout + 5)

    if "reply_markup" in params and not isinstance(params["reply_markup"], str):
        body = json.dumps(params).encode("utf-8")
        headers = {"Content-Type": "application/json; charset=utf-8"}
    else:
        body = urllib.parse.urlencode(params).encode("utf-8")
        headers = {"Content-Type": "application/x-www-form-urlencoded; charset=utf-8"}

    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=http_timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        print(f"[WARN] Telegram API '{method}' failed: {exc}", flush=True)
        return None


def _broker_keyboard() -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "Quotex (5m + 3 Gale)", "callback_data": "broker:quotex"},
                {"text": "MT5 (Timeframes)", "callback_data": "broker:mt5"},
            ]
        ]
    }


def _quotex_next_keyboard() -> dict:
    return {
        "inline_keyboard": [
            [{"text": "Next ➡️", "callback_data": "q:next_menu"}],
            [{"text": "Switch Broker", "callback_data": "menu:start"}],
        ]
    }


def _quotex_outcome_keyboard() -> dict:
    return {
        "inline_keyboard": [
            [{"text": "Direct Win ✅", "callback_data": "q:out:DIRECT_WIN"}],
            [{"text": "Win with Gale ✅", "callback_data": "q:out:GALE_WIN"}],
            [{"text": "Loss ❌", "callback_data": "q:out:LOSS"}],
        ]
    }


def _mt5_timeframe_keyboard() -> dict:
    rows = []
    row = []
    for label, secs in MT5_TIMEFRAMES:
        row.append({"text": label, "callback_data": f"mt5:tf:{secs}:{label}"})
        if len(row) == 4:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([{"text": "Switch Broker", "callback_data": "menu:start"}])
    return {"inline_keyboard": rows}


def _fmt_hhmm(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%H:%M")


def send_alert(broker: str, symbol: str, sig: dict, state: BotState) -> None:
    sig_ts = int(sig["timestamp"])
    tf_min = max(1, state.period_seconds // 60)
    entry_ts = sig_ts + state.period_seconds
    gale1_ts = entry_ts + 300
    gale2_ts = entry_ts + 600

    direction_badge = "BUY 🟩" if sig["signal"] == "BUY" else "SELL 🟥"
    closed_utc = datetime.fromtimestamp(sig_ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    if broker.lower() == "quotex":
        detail_block = (
            f"\n⏱️TIME TO {_fmt_hhmm(entry_ts)}\n"
            f"🔁1️⃣ GALE -> {_fmt_hhmm(gale1_ts)}\n"
            f"🔂2️⃣ GALE -> {_fmt_hhmm(gale2_ts)}"
        )
        reply_markup = _quotex_next_keyboard()
    else:
        detail_block = (
            f"\n⏱️TF: {tf_min}M | OPEN: {sig['current_open']:.5f}\n"
            f"🛑SL: {sig['sl']:.5f} | 🎯TP: {sig['tp']:.5f}"
        )
        reply_markup = _mt5_timeframe_keyboard()

    msg = (
        f"💹 {symbol} [LIVE SPOT]; {_fmt_hhmm(entry_ts)} ; {direction_badge}\n"
        f"{detail_block}\n\n"
        f"💯 SCORE {sig['score']}/4 ¦ ADX {sig['adx']:.1f} ¦ ATRx {sig['atr_ratio']:.2f}\n"
        f"——————————————————\n"
        f"🕯️ Last Closed {tf_min}M ({closed_utc}): O={sig['open']:.5f} | C={sig['close']:.5f}"
    )
    print(msg, flush=True)

    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if chat_id:
        payload = {"chat_id": chat_id, "text": msg}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        _telegram_api_call("sendMessage", payload)


def handle_telegram_command(text: str, chat_id: str, state: BotState) -> None:
    parts = text.strip().split()
    if not parts:
        return
    cmd = parts[0].split("@")[0].lower()
    arg = parts[1] if len(parts) > 1 else ""

    if cmd == "/start":
        _telegram_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": "Welcome (Signal-Only Mode). Choose a broker to begin:",
                "reply_markup": _broker_keyboard(),
            },
        )
        return

    if cmd == "/addpair":
        _, reply = state.add_pair(arg)
    elif cmd == "/removepair":
        _, reply = state.remove_pair(arg)
    elif cmd == "/pairs":
        pairs = state.get_symbols()
        reply = (
            f"Broker: {state.broker} | TF: {state.period_seconds}s | "
            f"Active pairs: {', '.join(pairs) or '(none)'}"
        )
    elif cmd == "/gale":
        if arg.upper() in {"WIN", "LOSS", "DIRECT_WIN", "GALE_WIN"}:
            with state.lock:
                reply = state.gale.record_outcome(arg.upper())
        else:
            with state.lock:
                reply = f"{state.gale.schedule_summary()}\nUse /gale WIN or /gale LOSS."
    else:
        return

    _telegram_api_call("sendMessage", {"chat_id": chat_id, "text": reply})


def handle_callback_query(cb: dict, allowed_chat: str, state: BotState) -> None:
    cb_id = cb.get("id")
    data = cb.get("data", "")
    msg = cb.get("message") or {}
    chat_id = str((msg.get("chat") or {}).get("id", ""))

    if cb_id:
        _telegram_api_call("answerCallbackQuery", {"callback_query_id": cb_id})

    if not chat_id or (allowed_chat and chat_id != allowed_chat):
        return

    if data == "menu:start":
        _telegram_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": "Choose a broker:",
                "reply_markup": _broker_keyboard(),
            },
        )
        return

    if data == "broker:quotex":
        text = state.set_broker("quotex")
        _telegram_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": text,
                "reply_markup": _quotex_next_keyboard(),
            },
        )
        return

    if data == "broker:mt5":
        text = state.set_broker("mt5")
        _telegram_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": text,
                "reply_markup": _mt5_timeframe_keyboard(),
            },
        )
        return

    if data == "q:next_menu":
        with state.lock:
            status = state.gale.schedule_summary()
        _telegram_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": f"Select outcome for current step:\n{status}",
                "reply_markup": _quotex_outcome_keyboard(),
            },
        )
        return

    if data.startswith("q:out:"):
        outcome = data.split(":", 2)[2]
        with state.lock:
            summary = state.gale.apply_outcome(outcome)
            after = state.gale.schedule_summary()
        _telegram_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": f"{summary}\n{after}",
                "reply_markup": _quotex_next_keyboard(),
            },
        )
        return

    if data.startswith("mt5:tf:"):
        _, _, raw_secs, label = data.split(":", 3)
        text = state.set_mt5_timeframe(int(raw_secs), label)
        _telegram_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": text,
                "reply_markup": _mt5_timeframe_keyboard(),
            },
        )
        return


def telegram_poller_loop(state: BotState) -> None:
    if not os.environ.get("BOT_TOKEN", "").strip():
        return
    allowed_chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    offset: int | None = None

    while True:
        params = {"timeout": 20}
        if offset is not None:
            params["offset"] = offset
        data = _telegram_api_call("getUpdates", params)
        if data and data.get("ok"):
            for upd in data.get("result", []):
                offset = upd["update_id"] + 1
                if "callback_query" in upd:
                    handle_callback_query(upd["callback_query"], allowed_chat, state)
                    continue
                msg = upd.get("message") or {}
                txt = msg.get("text", "")
                cid = str((msg.get("chat") or {}).get("id", ""))
                if allowed_chat and cid != allowed_chat:
                    continue
                if txt.startswith("/"):
                    handle_telegram_command(txt, cid, state)
        time.sleep(2)


# ==============================================================================
# 6. HTTP STATUS + ENDPOINTS, BROKER SELECTOR & SIGNAL LOOP
# ==============================================================================
def start_http_server(state: BotState) -> None:
    port = int(os.environ.get("PORT", "10000"))

    class BotHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)

            if parsed.path == "/addpair":
                sym = (qs.get("symbol", [""])[0]).strip()
                ok, info = state.add_pair(sym)
                code = 200 if ok else 400
                self._send_json(code, {"ok": ok, "message": info, "pairs": state.get_symbols()})
                return

            if parsed.path == "/gale":
                outcome = (qs.get("outcome", [""])[0]).strip().upper()
                with state.lock:
                    info = state.gale.record_outcome(outcome if outcome else None)
                    gale_info = {
                        "enabled": state.gale.enabled,
                        "step": state.gale.step_label(),
                        "next_stake": state.gale.next_stake(),
                        "accumulated_loss": state.gale.accumulated_loss,
                    }
                self._send_json(200, {"ok": True, "message": info, "gale": gale_info})
                return

            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            body = (
                f"OK | broker={state.broker} | tf={state.period_seconds}s | "
                f"pairs={','.join(state.get_symbols())}\n"
            )
            self.wfile.write(body.encode("utf-8"))

        def _send_json(self, status_code: int, payload: dict):
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("0.0.0.0", port), BotHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    print(f"HTTP listener bound on port {port}", flush=True)


def select_broker_for_testing() -> str:
    env_broker = os.environ.get("BROKER", "").strip().lower()
    if env_broker in {"quotex", "mt5"}:
        return env_broker
    if os.isatty(0):
        choice = input("Select broker for testing [quotex / mt5] (default: quotex): ").strip().lower()
        if choice in {"quotex", "mt5"}:
            return choice
    return "quotex"


def parse_initial_symbols(broker: str) -> list[str]:
    raw_multi = os.environ.get("SYMBOLS", "").strip()
    if raw_multi:
        items = [s.strip() for s in raw_multi.split(",") if s.strip()]
        if items:
            return items
    default_sym = "EURUSD_otc" if broker == "quotex" else "EURUSD"
    single = os.environ.get("SYMBOL", default_sym).strip()
    return [single or default_sym]


def run_signal_loop(state: BotState) -> None:
    print(
        f"Starting signal-only monitor | broker={state.broker} | tf={state.period_seconds}s | "
        f"pairs={state.get_symbols()} | ADX>={state.adx_threshold} | quotex_gale={state.gale.enabled}",
        flush=True,
    )

    while True:
        symbols = state.get_symbols()
        for sym in symbols:
            try:
                df = fetch_candles(
                    broker=state.broker,
                    symbol=sym,
                    period_seconds=state.period_seconds,
                    count=120,
                )
                sig = evaluate_signal(df, adx_threshold=state.adx_threshold)
                if sig:
                    with state.lock:
                        prev_ts = state.last_alerted_ts.get(sym)
                        if sig["timestamp"] != prev_ts:
                            send_alert(broker=state.broker, symbol=sym, sig=sig, state=state)
                            state.last_alerted_ts[sym] = sig["timestamp"]
            except Exception as exc:
                print(f"[ERROR] Cycle failed for {state.broker}/{sym}: {type(exc).__name__}: {exc}", flush=True)

        time.sleep(state.poll_interval)


def main() -> None:
    chosen_broker = select_broker_for_testing()
    initial_symbols = parse_initial_symbols(chosen_broker)

    state = BotState(
        broker=chosen_broker,
        symbols=initial_symbols,
        period_seconds=int(os.environ.get("TIMEFRAME_SEC", "300" if chosen_broker == "quotex" else "60")),
        poll_interval=int(os.environ.get("POLL_INTERVAL", "30")),
        adx_threshold=float(os.environ.get("ADX_THRESHOLD", "24.0")),
        gale=GaleTracker(
            enabled=(chosen_broker == "quotex"),
            base_unit=float(os.environ.get("GALE_BASE_UNIT", "1.0")),
            multiplier=float(os.environ.get("GALE_MULTIPLIER", "2.0")),
            max_steps=2,
            step_interval_sec=300,
        ),
    )

    start_http_server(state)
    threading.Thread(target=run_signal_loop, args=(state,), daemon=True).start()
    threading.Thread(target=telegram_poller_loop, args=(state,), daemon=True).start()

    while True:
        time.sleep(60)


if __name__ == "__main__":
    main()
