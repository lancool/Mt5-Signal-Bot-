import asyncio
from datetime import datetime
import json
import math
from pathlib import Path
import subprocess
import sys
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent


def install_dependencies() -> None:
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "-r",
            str(ROOT / "requirements.txt"),
        ],
        check=True,
    )


if __name__ == "__main__":
    install_dependencies()

import requests
from dotenv import dotenv_values
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

ENV_FILE = Path(__file__).with_name(".env")


def load_credentials(env_file: Path = ENV_FILE) -> tuple[str, str]:
    credentials = dotenv_values(env_file)
    bot_token = (
        credentials.get("TELEGRAM_BOT_TOKEN") or credentials.get("BOT_TOKEN") or ""
    ).strip()
    api_key = (credentials.get("TWELVEDATA_API_KEY") or "").strip()
    return bot_token, api_key


BOT_TOKEN, TWELVEDATA_API_KEY = load_credentials()

HARARE_TZ = ZoneInfo("Africa/Harare")
STATE_FILE = Path(__file__).with_name("mt5_state.json")

DEFAULT_PAIRS = ["XAU/USD", "EUR/USD", "GBP/USD", "USD/JPY", "EUR/JPY"]
MT5_TIMEFRAMES = {
    "5M": "5min",
    "15M": "15min",
    "30M": "30min",
}


def validate_credentials() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is missing from the .env file.")
    if not TWELVEDATA_API_KEY:
        raise RuntimeError("TWELVEDATA_API_KEY is missing from the .env file.")

    try:
        telegram_response = requests.get(
            f"https://api.telegram.org/bot{BOT_TOKEN}/getMe",
            timeout=10,
        )
        telegram_data = telegram_response.json()
    except (requests.RequestException, ValueError):
        raise RuntimeError("Could not validate the Telegram bot token.") from None
    if (
        not telegram_response.ok
        or not isinstance(telegram_data, dict)
        or not telegram_data.get("ok")
    ):
        error_code = (
            telegram_data.get("error_code")
            if isinstance(telegram_data, dict)
            else None
        )
        if telegram_response.status_code == 401 or error_code == 401:
            raise RuntimeError(
                "Telegram rejected TELEGRAM_BOT_TOKEN (401 Unauthorized). "
                "Replace it in the .env file with the current token copied from "
                "@BotFather; regenerate it there if the token was revoked. "
                "Do not include a 'bot' prefix."
            )
        description = (
            telegram_data.get("description")
            if isinstance(telegram_data, dict)
            else None
        )
        detail = description if isinstance(description, str) else "unexpected response"
        raise RuntimeError(
            "Telegram credential validation failed "
            f"(HTTP {telegram_response.status_code}): {detail}"
        )

    try:
        twelvedata_response = requests.get(
            "https://api.twelvedata.com/price",
            params={"symbol": "EUR/USD", "apikey": TWELVEDATA_API_KEY},
            timeout=15,
        )
        twelvedata_data = twelvedata_response.json()
    except (requests.RequestException, ValueError):
        raise RuntimeError("Could not validate the Twelve Data API key.") from None
    if (
        not twelvedata_response.ok
        or not isinstance(twelvedata_data, dict)
        or twelvedata_data.get("status") == "error"
        or not twelvedata_data.get("price")
    ):
        raise RuntimeError("Twelve Data rejected the API key or the validation request.")


def normalize_symbol(raw: str) -> str:
    cleaned = " ".join(raw.strip().upper().split())
    if not cleaned or len(cleaned) > 25:
        return ""
    for ch in cleaned:
        if not (ch.isalnum() or ch in ("/", "-", ".", "_", ":")):
            return ""
    if "/" not in cleaned and len(cleaned) == 6 and cleaned.isalpha():
        cleaned = f"{cleaned[:3]}/{cleaned[3:]}"
    return cleaned


def load_state() -> dict[str, Any]:
    default_state: dict[str, Any] = {
        "timeframe": "15M",
        "running": False,
        "pairs": list(DEFAULT_PAIRS),
        "wins": 0,
        "losses": 0,
        "history": [],
        "active_signal": None,
    }
    if STATE_FILE.exists():
        try:
            saved = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                default_state.update(saved)
        except Exception:
            pass

    if str(default_state.get("timeframe", "")).upper() not in MT5_TIMEFRAMES:
        default_state["timeframe"] = "15M"

    clean_pairs: list[str] = []
    raw_pairs = default_state.get("pairs")
    if isinstance(raw_pairs, list):
        for item in raw_pairs:
            norm = normalize_symbol(str(item))
            if norm and norm not in clean_pairs:
                clean_pairs.append(norm)
    default_state["pairs"] = clean_pairs if clean_pairs else list(DEFAULT_PAIRS)
    return default_state


def save_state(state: dict[str, Any]) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


STATE = load_state()
PENDING_ADD_PAIR: dict[int, bool] = {}


def active_tf_label() -> str:
    lbl = str(STATE.get("timeframe") or "15M").upper()
    return lbl if lbl in MT5_TIMEFRAMES else "15M"


def active_td_interval() -> str:
    return MT5_TIMEFRAMES[active_tf_label()]


def get_pairs() -> list[str]:
    pairs = STATE.get("pairs")
    if isinstance(pairs, list) and pairs:
        return [str(p) for p in pairs]
    return list(DEFAULT_PAIRS)


def price_decimals(symbol: str, sample_price: float = 0.0) -> int:
    sym = symbol.upper()
    if "/" in sym:
        base, quote = sym.split("/", 1)
        if quote == "JPY" or base in ("XAU", "XAG", "XPT", "XPD", "WTI", "BRENT"):
            return 2
        if sample_price >= 100.0:
            return 2
        if sample_price >= 10.0:
            return 3
        return 5
    return 2


def main_keyboard() -> InlineKeyboardMarkup:
    tf = active_tf_label()
    tf_row = [
        InlineKeyboardButton(("✅ 5M" if tf == "5M" else "5M"), callback_data="mt5_tf:5M"),
        InlineKeyboardButton(("✅ 15M" if tf == "15M" else "15M"), callback_data="mt5_tf:15M"),
        InlineKeyboardButton(("✅ 30M" if tf == "30M" else "30M"), callback_data="mt5_tf:30M"),
    ]
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(f"Scan Signal ({tf})", callback_data="mt5_scan")],
            tf_row,
            [
                InlineKeyboardButton("Add Pair", callback_data="mt5_addpair_prompt"),
                InlineKeyboardButton("Pairs List", callback_data="mt5_pairs"),
            ],
            [
                InlineKeyboardButton("Recent Activity", callback_data="mt5_activity"),
                InlineKeyboardButton("Signal Log", callback_data="mt5_log"),
            ],
            [
                InlineKeyboardButton("Stop", callback_data="mt5_stop"),
                InlineKeyboardButton("Reset", callback_data="mt5_reset"),
            ],
        ]
    )


def outcome_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Win", callback_data="mt5_win"),
                InlineKeyboardButton("Loss", callback_data="mt5_loss"),
            ],
            [
                InlineKeyboardButton("Stop", callback_data="mt5_stop"),
                InlineKeyboardButton("Next", callback_data="mt5_next"),
            ],
        ]
    )


def fetch_candles_with_status(
    symbol: str, interval: str, outputsize: int = 60
) -> tuple[list[dict[str, Any]], str]:
    try:
        resp = requests.get(
            "https://api.twelvedata.com/time_series",
            params={
                "symbol": symbol,
                "interval": interval,
                "outputsize": outputsize,
                "apikey": TWELVEDATA_API_KEY,
            },
            timeout=15,
        )
        data = resp.json()
    except Exception as exc:
        return [], f"Request error: {exc}"

    if not isinstance(data, dict):
        return [], "Unexpected API response format."

    if data.get("status") == "error" or ("code" in data and "values" not in data):
        msg = str(data.get("message") or "API returned an error.")
        return [], msg

    values = data.get("values")
    if not isinstance(values, list) or len(values) < 25:
        return [], "Not enough candle bars returned for this symbol."

    bars: list[dict[str, Any]] = []
    for row in reversed(values):
        try:
            bars.append(
                {
                    "datetime": str(row["datetime"]),
                    "open": float(row["open"]),
                    "high": float(row["high"]),
                    "low": float(row["low"]),
                    "close": float(row["close"]),
                }
            )
        except (KeyError, TypeError, ValueError):
            continue

    if len(bars) < 25:
        return [], "Not enough valid OHLC candles returned."
    return bars, "OK"


def fetch_candles(symbol: str, interval: str, outputsize: int = 60) -> list[dict[str, Any]]:
    bars, _ = fetch_candles_with_status(symbol, interval, outputsize)
    return bars


def calc_ema(values: list[float], period: int) -> float:
    k = 2.0 / (period + 1)
    ema = sum(values[:period]) / period
    for v in values[period:]:
        ema = v * k + ema * (1.0 - k)
    return ema


def calc_rsi(closes: list[float], period: int = 14) -> float:
    gains, losses = [], []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_gain = sum(gains[-period:]) / period
    avg_loss = sum(losses[-period:]) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def calc_atr_adx(bars: list[dict[str, Any]], period: int = 14) -> tuple[float, float]:
    trs, plus_dm, minus_dm = [], [], []
    for i in range(1, len(bars)):
        h, l, pc = bars[i]["high"], bars[i]["low"], bars[i - 1]["close"]
        ph, pl = bars[i - 1]["high"], bars[i - 1]["low"]
        tr = max(h - l, abs(h - pc), abs(l - pc))
        up = h - ph
        dn = pl - l
        trs.append(tr)
        plus_dm.append(up if (up > dn and up > 0) else 0.0)
        minus_dm.append(dn if (dn > up and dn > 0) else 0.0)

    atr = sum(trs[-period:]) / period
    if atr <= 0:
        return 0.0, 0.0
    pdi = 100.0 * (sum(plus_dm[-period:]) / period) / atr
    mdi = 100.0 * (sum(minus_dm[-period:]) / period) / atr
    denom = pdi + mdi
    adx = (100.0 * abs(pdi - mdi) / denom) if denom > 0 else 0.0
    return atr, adx


def evaluate_pair(pair: str, bars: list[dict[str, Any]], tf_label: str) -> dict[str, Any] | None:
    closed = bars[:-1] if len(bars) > 35 else bars
    if len(closed) < 25:
        return None

    closes = [b["close"] for b in closed]
    highs = [b["high"] for b in closed]
    lows = [b["low"] for b in closed]

    ema_fast = calc_ema(closes, 9)
    ema_slow = calc_ema(closes, 21)
    rsi_val = calc_rsi(closes, 14)

    bb_slice = closes[-20:]
    bb_mid = sum(bb_slice) / len(bb_slice)
    bb_std = math.sqrt(sum((x - bb_mid) ** 2 for x in bb_slice) / len(bb_slice))
    bb_lower = bb_mid - 2.0 * bb_std
    bb_upper = bb_mid + 2.0 * bb_std

    atr_val, adx_val = calc_atr_adx(closed, 14)
    if atr_val <= 0:
        return None

    recent_ranges = [(h - l) for h, l in zip(highs[-15:], lows[-15:]) if (h - l) > 0]
    avg_range = (sum(recent_ranges) / len(recent_ranges)) if recent_ranges else atr_val
    atr_ratio = (atr_val / avg_range) if avg_range > 0 else 1.0

    range_high = max(highs[-15:-1])
    range_low = min(lows[-15:-1])

    last_bar = closed[-1]
    prev_bar = closed[-2]
    c_open = last_bar["open"]
    c_close = last_bar["close"]
    body = abs(c_close - c_open)

    is_bull = c_close > c_open
    is_bear = c_close < c_open
    atr_impulse = body >= (atr_val * 0.65)
    bull_breakout = prev_bar["close"] <= range_high and c_close > range_high
    bear_breakout = prev_bar["close"] >= range_low and c_close < range_low

    bull_overext = c_close > bb_upper + 0.5 * max(bb_std, 1e-9)
    bear_overext = c_close < bb_lower - 0.5 * max(bb_std, 1e-9)

    buy_pts = 0
    if ema_fast > ema_slow:
        buy_pts += 1
    if 40.0 <= rsi_val <= 58.0:
        buy_pts += 1
    if (is_bull and atr_impulse) or bull_breakout or (bb_lower <= c_close <= bb_mid):
        buy_pts += 1
    if adx_val >= 24.0 and not bull_overext:
        buy_pts += 1

    sell_pts = 0
    if ema_fast < ema_slow:
        sell_pts += 1
    if 42.0 <= rsi_val <= 65.0:
        sell_pts += 1
    if (is_bear and atr_impulse) or bear_breakout or (bb_mid <= c_close <= bb_upper):
        sell_pts += 1
    if adx_val >= 24.0 and not bear_overext:
        sell_pts += 1

    if buy_pts >= 3 and buy_pts > sell_pts:
        side = "BUY"
        score = buy_pts
        entry_px = c_close
        sl_px = entry_px - 1.5 * atr_val
        tp1_px = entry_px + 1.5 * atr_val
        tp2_px = entry_px + 2.5 * atr_val
    elif sell_pts >= 3 and sell_pts > buy_pts:
        side = "SELL"
        score = sell_pts
        entry_px = c_close
        sl_px = entry_px + 1.5 * atr_val
        tp1_px = entry_px - 1.5 * atr_val
        tp2_px = entry_px - 2.5 * atr_val
    else:
        return None

    return {
        "pair": pair,
        "side": side,
        "timeframe": tf_label,
        "score": score,
        "adx": adx_val,
        "atr_ratio": atr_ratio,
        "entry_price": entry_px,
        "sl_price": sl_px,
        "tp1_price": tp1_px,
        "tp2_price": tp2_px,
        "bar_datetime": last_bar["datetime"],
        "bar_open": c_open,
        "bar_close": c_close,
    }


def format_signal_message(sig: dict[str, Any], entry_dt: datetime) -> str:
    pair = str(sig["pair"])
    side = str(sig["side"]).upper()
    tf_label = str(sig["timeframe"]).upper()
    side_emoji = "🟢" if side == "BUY" else "🔴"
    entry_str = entry_dt.strftime("%H:%M")

    entry_px = float(sig["entry_price"])
    sl_px = float(sig["sl_price"])
    tp1_px = float(sig["tp1_price"])
    tp2_px = float(sig["tp2_price"])
    bar_open = float(sig["bar_open"])
    bar_close = float(sig["bar_close"])
    decimals = price_decimals(pair, entry_px)

    return (
        f"📈 *{pair}* [MT5 {tf_label}] | *{entry_str} CAT* | *{side}* {side_emoji}\n\n"
        f"🎯 *Entry:* `{entry_px:.{decimals}f}`\n"
        f"🛑 *SL:* `{sl_px:.{decimals}f}`\n"
        f"✅ *TP1:* `{tp1_px:.{decimals}f}`  |  🚀 *TP2:* `{tp2_px:.{decimals}f}`\n\n"
        f"💯 *SCORE {sig['score']}/4* ¦ *ADX {sig['adx']:.1f}* ¦ *ATRx {sig['atr_ratio']:.2f}*\n"
        f"——————————————————\n"
        f"🕯️ Last Closed {tf_label} ({sig['bar_datetime']}): O={bar_open:.{decimals}f} | C={bar_close:.{decimals}f}"
    )


async def add_symbol_for_user(update: Update, raw_symbol: str) -> None:
    symbol = normalize_symbol(raw_symbol)
    if not symbol:
        await update.message.reply_text(
            "⚠️ Please enter a valid symbol (e.g. `BTC/USD`, `AAPL`, `XAG/AUD`, `EUR/USD`).",
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
        return

    current_pairs = get_pairs()
    if symbol in current_pairs:
        await update.message.reply_text(
            f"ℹ️ *{symbol}* is already in your watchlist.",
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
        return

    status_msg = await update.message.reply_text(
        f"🔎 Verifying *{symbol}* on Twelve Data...",
        parse_mode="Markdown",
    )
    bars, status = await asyncio.to_thread(
        fetch_candles_with_status, symbol, active_td_interval(), 35
    )
    if not bars:
        await status_msg.edit_text(
            f"❌ Could not add *{symbol}*.\nReason: `{status}`\nCheck the exact Twelve Data symbol format and try again.",
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
        return

    current_pairs.append(symbol)
    STATE["pairs"] = current_pairs
    save_state(STATE)

    await status_msg.edit_text(
        f"✅ Added *{symbol}* to your watchlist (*{len(current_pairs)}* active symbols).",
        parse_mode="Markdown",
        reply_markup=main_keyboard(),
    )


async def scan_best_setup() -> dict[str, Any] | None:
    tf_label = active_tf_label()
    interval = active_td_interval()
    candidates = []
    for pair in get_pairs():
        bars = await asyncio.to_thread(fetch_candles, pair, interval, 60)
        sig = evaluate_pair(pair, bars, tf_label)
        if sig:
            candidates.append(sig)
    if not candidates:
        return None
    candidates.sort(key=lambda s: (s["score"], s["adx"]), reverse=True)
    return candidates[0]


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    STATE["running"] = True
    save_state(STATE)
    pairs_text = ", ".join(f"`{p}`" for p in get_pairs())
    await update.message.reply_text(
        f"📊 *MT5 Signal Scanner Ready*\n"
        f"Timeframe: *{active_tf_label()}* (`{active_td_interval()}`)\n"
        f"Watchlist ({len(get_pairs())}): {pairs_text}\n\n"
        f"Use `/addpair SYMBOL` or tap *Add Pair* to add currencies, commodities, stocks, or crypto.",
        parse_mode="Markdown",
        reply_markup=main_keyboard(),
    )


async def addpair_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        user_id = update.effective_user.id if update.effective_user else 0
        if user_id:
            PENDING_ADD_PAIR[user_id] = True
        await update.message.reply_text(
            "➕ Send the symbol you want to add (currency, commodity, stock, or crypto)—for example `BTC/USD`, `AAPL`, `XAG/AUD`, or `AUD/USD`.",
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
        return

    raw = " ".join(context.args)
    await add_symbol_for_user(update, raw)


async def removepair_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text(
            "Usage: `/removepair SYMBOL` (e.g., `/removepair BTC/USD`).",
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
        return

    symbol = normalize_symbol(" ".join(context.args))
    current_pairs = get_pairs()
    if symbol not in current_pairs:
        await update.message.reply_text(
            f"⚠️ *{symbol}* is not in your current watchlist.",
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
        return

    if len(current_pairs) <= 1:
        await update.message.reply_text(
            "⚠️ Keep at least one symbol in your watchlist.",
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
        return

    current_pairs.remove(symbol)
    STATE["pairs"] = current_pairs
    save_state(STATE)
    await update.message.reply_text(
        f"🗑️ Removed *{symbol}* from your watchlist.",
        parse_mode="Markdown",
        reply_markup=main_keyboard(),
    )


async def text_message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.text:
        return
    user_id = update.effective_user.id if update.effective_user else 0
    if user_id and PENDING_ADD_PAIR.get(user_id):
        PENDING_ADD_PAIR[user_id] = False
        await add_symbol_for_user(update, update.message.text)


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    data = query.data or ""

    if data == "mt5_addpair_prompt":
        user_id = update.effective_user.id if update.effective_user else 0
        if user_id:
            PENDING_ADD_PAIR[user_id] = True
        await query.message.reply_text(
            "➕ *Add Pair / Asset*\nReply with any symbol supported by Twelve Data:\n"
            "• *Currencies:* `AUD/USD`, `USD/CHF`\n"
            "• *Commodities:* `XAU/USD`, `XAG/AUD`\n"
            "• *Stocks:* `AAPL`, `TSLA`, `MSFT`\n"
            "• *Crypto:* `BTC/USD`, `ETH/USD`\n\n"
            "Or run `/addpair SYMBOL` anytime.",
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )

    elif data == "mt5_pairs":
        pairs_list = "\n".join(f"• `{p}`" for p in get_pairs())
        await query.message.reply_text(
            f"📋 *Active Watchlist ({len(get_pairs())})*\n{pairs_list}\n\n"
            f"Add with `/addpair SYMBOL` or remove with `/removepair SYMBOL`.",
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )

    elif data.startswith("mt5_tf:"):
        chosen = data.split(":", 1)[1].upper()
        if chosen in MT5_TIMEFRAMES:
            STATE["timeframe"] = chosen
            save_state(STATE)
            try:
                await query.edit_message_reply_markup(reply_markup=main_keyboard())
            except Exception:
                await query.message.reply_text(
                    f"⏱️ Active timeframe set to *{chosen}* (`{MT5_TIMEFRAMES[chosen]}`).",
                    parse_mode="Markdown",
                    reply_markup=main_keyboard(),
                )

    elif data in ("mt5_scan", "mt5_next"):
        now_cat = datetime.now(HARARE_TZ)
        sig = await scan_best_setup()
        if not sig:
            await query.message.reply_text(
                f"🔍 No qualifying setup on *{active_tf_label()}* at {now_cat.strftime('%H:%M')} CAT (ADX >= 24 filter active).",
                parse_mode="Markdown",
                reply_markup=main_keyboard(),
            )
            return
        sig["entry_time_str"] = now_cat.strftime("%H:%M")
        STATE["active_signal"] = sig
        save_state(STATE)
        await query.message.reply_text(
            format_signal_message(sig, now_cat),
            parse_mode="Markdown",
            reply_markup=outcome_keyboard(),
        )

    elif data in ("mt5_win", "mt5_loss"):
        outcome = "WIN" if data == "mt5_win" else "LOSS"
        if outcome == "WIN":
            STATE["wins"] = int(STATE.get("wins", 0)) + 1
        else:
            STATE["losses"] = int(STATE.get("losses", 0)) + 1

        active = STATE.get("active_signal")
        if active:
            entry = f"{active.get('entry_time_str', '')} CAT | {active.get('pair')} [{active.get('timeframe')}] {active.get('side')} -> {outcome}"
            hist = list(STATE.get("history") or [])
            hist.append(entry)
            STATE["history"] = hist[-25:]
        STATE["active_signal"] = None
        save_state(STATE)

        await query.message.reply_text(
            f"📌 Recorded *{outcome}* | Total: *{STATE['wins']}W - {STATE['losses']}L*",
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )

    elif data == "mt5_activity":
        w, l = int(STATE.get("wins", 0)), int(STATE.get("losses", 0))
        total = w + l
        wr = (w / total * 100.0) if total > 0 else 0.0
        await query.message.reply_text(
            f"📈 *Session Stats*\nTimeframe: *{active_tf_label()}*\nWins: *{w}* | Losses: *{l}* | Win Rate: *{wr:.1f}%*",
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )

    elif data == "mt5_log":
        hist = list(STATE.get("history") or [])
        body = "\n".join(f"• {row}" for row in hist[-10:]) if hist else "No closed trades logged yet."
        await query.message.reply_text(
            f"🗒️ *Recent Signal Log*\n{body}",
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )

    elif data == "mt5_stop":
        STATE["running"] = False
        STATE["active_signal"] = None
        save_state(STATE)
        await query.message.reply_text(
            "⏸️ Scanner paused. Tap Reset or Scan Signal to resume.",
            reply_markup=main_keyboard(),
        )

    elif data == "mt5_reset":
        STATE["running"] = True
        STATE["active_signal"] = None
        save_state(STATE)
        await query.message.reply_text(
            f"🔄 Scanner reset and ready on *{active_tf_label()}*.",
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )


def main() -> None:
    validate_credentials()
    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("addpair", addpair_cmd))
    app.add_handler(CommandHandler("removepair", removepair_cmd))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_message_handler))
    print("MT5 Signal Bot polling started...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
