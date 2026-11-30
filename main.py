# ============================================================
# main.py — MY EXPERT CRYPTO BOT V138.1
# Telegram + Flask + BingX + yfinance
# LONG + SHORT | Signal-only | Anti-Chase V138.1
# ============================================================

import os
import time
import warnings
import threading
import logging
import sqlite3

import ccxt
import requests
import pandas as pd
import yfinance as yf
from flask import Flask, request, jsonify

from analysis import StrategyEngine

warnings.filterwarnings("ignore")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
logger = logging.getLogger("MY_EXPERT_CRYPTO_BOT")
logging.getLogger("yfinance").setLevel(logging.ERROR)

# ---------------- ENV ----------------
BOT_TOKEN = (os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("BOT_TOKEN") or "").strip()
DEFAULT_CHAT_ID = (os.getenv("TELEGRAM_CHAT_ID") or os.getenv("CHAT_ID") or "").strip()
ALLOWED_CHAT_IDS = {
    x.strip() for x in os.getenv("ALLOWED_CHAT_IDS", "").split(",") if x.strip()
}
if DEFAULT_CHAT_ID:
    ALLOWED_CHAT_IDS.add(str(DEFAULT_CHAT_ID))

DB_PATH = os.getenv("DB_PATH", "/tmp/bot_state.db")
WEBHOOK_URL = (os.getenv("WEBHOOK_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").strip()

CAPITAL = float(os.getenv("BOT_CAPITAL_USD", "10000"))
RISK_PER_TRADE = float(os.getenv("RISK_PER_TRADE", "0.01"))
MIN_SCORE = int(os.getenv("MIN_SCORE", "80"))

SIGNAL_COOLDOWN_SECONDS = int(os.getenv("SIGNAL_COOLDOWN_SECONDS", str(48 * 3600)))
POSITION_TTL_SECONDS = int(os.getenv("POSITION_TTL_SECONDS", str(30 * 86400)))
MAX_SAME_DIRECTION_PER_SCAN = int(os.getenv("MAX_SAME_DIRECTION_PER_SCAN", "4"))
SCAN_INTERVAL_SECONDS = int(os.getenv("SCAN_INTERVAL_SECONDS", str(2 * 3600)))

API_MIN_INTERVAL_SECONDS = float(os.getenv("API_MIN_INTERVAL_SECONDS", "0.35"))
SYMBOL_PAUSE_SECONDS = float(os.getenv("SYMBOL_PAUSE_SECONDS", "0.08"))
MAX_API_RETRIES = 3
RETRY_DELAYS = (1.5, 3.0, 6.0)

engine = StrategyEngine(
    capital=CAPITAL,
    risk_per_trade=RISK_PER_TRADE,
    min_score=MIN_SCORE,
)

# ---------------- Exchange ----------------
exchange = ccxt.bingx({
    "enableRateLimit": True,
    "timeout": 20000,
    "options": {"defaultType": "swap"},
})

exchange_lock = threading.Lock()
scan_lock = threading.Lock()
db_lock = threading.Lock()
cache_lock = threading.Lock()
last_api_call = 0.0

_markets_cache = None
_markets_cache_ts = 0.0
_signal_cooldown = {}

CCXT_TIMEFRAMES = {
    "15m": "15m",
    "1h": "1h",
    "4h": "4h",
    "1D": "1d",
    "1W": "1w",
    "1M": "1M",
}

US_STOCKS_AND_ETFS = [
    "SOXS", "SOXL", "SPY", "QQQ", "TQQQ", "SQQQ",
    "NVDA", "TSLA", "AAPL", "MSFT", "AMZN", "META", "AMD",
]

FOREX_AND_METALS = [
    "XAUUSD=X", "EURUSD=X", "GBPUSD=X", "USDJPY=X", "AUDUSD=X",
]

PRIORITY_SYMBOLS = [
    "BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT",
    "BNB/USDT:USDT", "XRP/USDT:USDT",
]

app = Flask(__name__)


# ---------------- DB ----------------
def db():
    con = sqlite3.connect(DB_PATH, timeout=20)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    with db_lock:
        con = db()
        con.execute("""
            CREATE TABLE IF NOT EXISTS tracked_positions (
                signal_id TEXT PRIMARY KEY,
                symbol_raw TEXT NOT NULL,
                resolved TEXT NOT NULL,
                direction TEXT NOT NULL,
                entry_price REAL NOT NULL,
                entry_low REAL,
                entry_high REAL,
                stop_loss REAL NOT NULL,
                tp1 REAL NOT NULL,
                tp2 REAL NOT NULL,
                tp3 REAL NOT NULL,
                last_action TEXT,
                created_ts REAL NOT NULL,
                updated_ts REAL NOT NULL
            )
        """)
        con.commit()
        con.close()


def normalize_symbol(symbol):
    s = str(symbol or "").strip().upper()
    if not s:
        return ""

    aliases = {
        "XAU": "XAUUSD=X",
        "XAUUSD": "XAUUSD=X",
        "GOLD": "XAUUSD=X",
        "EURUSD": "EURUSD=X",
        "GBPUSD": "GBPUSD=X",
        "USDJPY": "USDJPY=X",
        "AUDUSD": "AUDUSD=X",
    }
    if s in aliases:
        return aliases[s]

    if s.endswith(".P"):
        s = s[:-2]

    if "/" not in s and s.endswith("USDT") and len(s) > 4:
        base = s[:-4]
        return f"{base}/USDT:USDT"

    if "/" in s:
        if s.endswith(":USDT"):
            return s
        if s.endswith("/USDT"):
            return s + ":USDT"
        return s

    return s


def symbol_base(symbol):
    s = normalize_symbol(symbol)
    return s.split("/")[0].upper()


def is_yf_symbol(symbol):
    s = str(symbol or "").upper()
    return s.endswith("=X") or s in US_STOCKS_AND_ETFS


def asset_type_for(symbol):
    s = normalize_symbol(symbol)
    if is_yf_symbol(s):
        return "forex" if s.endswith("=X") else "stock"
    return "crypto"


def save_tracked_position(symbol_raw, signal):
    now = time.time()
    entry_low = float(signal["entry_low"])
    entry_high = float(signal["entry_high"])
    entry = (entry_low + entry_high) / 2.0
    tps = list(signal.get("take_profits") or [])
    while len(tps) < 3:
        tps.append(0.0)
    resolved = normalize_symbol(symbol_raw)

    with db_lock:
        con = db()
        con.execute("""
            INSERT OR REPLACE INTO tracked_positions
            (signal_id, symbol_raw, resolved, direction, entry_price,
             entry_low, entry_high, stop_loss, tp1, tp2, tp3,
             last_action, created_ts, updated_ts)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            signal["signal_id"], symbol_raw, resolved,
            signal["direction"], entry,
            entry_low, entry_high,
            float(signal["stop_loss"]), float(tps[0]), float(tps[1]), float(tps[2]),
            "OPEN", now, now,
        ))
        con.commit()
        con.close()


def load_positions():
    with db_lock:
        con = db()
        rows = con.execute(
            "SELECT * FROM tracked_positions ORDER BY created_ts DESC"
        ).fetchall()
        con.close()
    return [dict(x) for x in rows]


def delete_position(signal_id):
    with db_lock:
        con = db()
        con.execute("DELETE FROM tracked_positions WHERE signal_id=?", (signal_id,))
        con.commit()
        con.close()


def update_position_state(signal_id, stop_loss, action):
    with db_lock:
        con = db()
        con.execute("""
            UPDATE tracked_positions
            SET stop_loss=?, last_action=?, updated_ts=?
            WHERE signal_id=?
        """, (float(stop_loss), action, time.time(), signal_id))
        con.commit()
        con.close()


# ---------------- Telegram ----------------
def telegram_url(method):
    return f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"


def sanitize_html(text):
    if text is None:
        return ""
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def send_telegram(text, chat_id=None):
    if not BOT_TOKEN:
        logger.error("TELEGRAM_BOT_TOKEN is missing")
        return False

    cid = str(chat_id or DEFAULT_CHAT_ID or "").strip()
    if not cid:
        logger.error("No Telegram chat id")
        return False

    payload = {
        "chat_id": cid,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        r = requests.post(telegram_url("sendMessage"), json=payload, timeout=20)
        if r.ok:
            return True

        plain_payload = {
            "chat_id": cid,
            "text": text,
            "disable_web_page_preview": True,
        }
        r2 = requests.post(telegram_url("sendMessage"), json=plain_payload, timeout=20)
        if not r2.ok:
            logger.error("Telegram send failed: %s %s", r2.status_code, r2.text[:300])
        return bool(r2.ok)
    except Exception:
        logger.exception("Telegram send failed")
        return False


def allowed_chat(chat_id):
    if not ALLOWED_CHAT_IDS:
        return True
    return str(chat_id) in ALLOWED_CHAT_IDS


# ---------------- Market / API ----------------
def ex_call(fn, *args, **kwargs):
    global last_api_call
    with exchange_lock:
        for attempt in range(MAX_API_RETRIES):
            wait = API_MIN_INTERVAL_SECONDS - (time.time() - last_api_call)
            if wait > 0:
                time.sleep(wait)
            try:
                result = fn(*args, **kwargs)
                last_api_call = time.time()
                return result
            except Exception as exc:
                last_api_call = time.time()
                msg = str(exc)
                is_retryable = any(code in msg for code in ("100410", "100415", "109429", "109400", "429", "timeout", "timed out"))
                if attempt < MAX_API_RETRIES - 1 and is_retryable:
                    time.sleep(RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)])
                    continue
                raise


def load_markets_cached(force=False):
    global _markets_cache, _markets_cache_ts
    now = time.time()
    with cache_lock:
        if not force and _markets_cache is not None and (now - _markets_cache_ts) < 1800:
            return _markets_cache
    try:
        markets = ex_call(exchange.load_markets, True)
        with cache_lock:
            _markets_cache = markets
            _markets_cache_ts = time.time()
        return markets
    except Exception as exc:
        logger.warning("load_markets failed: %s", exc)
        with cache_lock:
            return _markets_cache


def _yf_fetch(symbol, timeframe, limit=150):
    yf_map = {
        "15m": ("5d", "15m"),
        "1h": ("1mo", "1h"),
        "4h": ("3mo", "1h"),
        "1D": ("1y", "1d"),
        "1W": ("10y", "1wk"),
        "1M": ("10y", "1mo"),
    }
    cfg = yf_map.get(timeframe)
    if not cfg:
        return None
    period, interval = cfg
    df = yf.download(symbol, period=period, interval=interval, progress=False, auto_adjust=False, threads=False)
    if df is None or df.empty:
        return None
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)

    df = df.reset_index()
    ts_col = "Datetime" if "Datetime" in df.columns else ("Date" if "Date" in df.columns else df.columns[0])
    out = pd.DataFrame({
        "timestamp": pd.to_datetime(df[ts_col], utc=True, errors="coerce"),
        "open": pd.to_numeric(df.get("Open"), errors="coerce"),
        "high": pd.to_numeric(df.get("High"), errors="coerce"),
        "low": pd.to_numeric(df.get("Low"), errors="coerce"),
        "close": pd.to_numeric(df.get("Close"), errors="coerce"),
        "volume": pd.to_numeric(df.get("Volume", 1000.0), errors="coerce").fillna(1000.0),
    }).dropna(subset=["timestamp", "open", "high", "low", "close"])

    if out.empty:
        return None

    if timeframe == "4h":
        out = out.set_index("timestamp").resample("4h").agg({
            "open": "first",
            "high": "max",
            "low": "min",
            "close": "last",
            "volume": "sum",
        }).dropna(subset=["open", "high", "low", "close"]).reset_index()

    return out.tail(limit).reset_index(drop=True)


def fetch_ohlcv(symbol, timeframe, limit=150):
    resolved = normalize_symbol(symbol)
    if not resolved:
        return None

    if asset_type_for(resolved) != "crypto":
        try:
            df = _yf_fetch(resolved, timeframe, limit)
            if df is not None and not df.empty:
                return df.tail(limit).copy()
        except Exception as exc:
            logger.warning("yfinance fetch %s %s failed: %s", symbol, timeframe, exc)
        return None

    ccxt_tf = CCXT_TIMEFRAMES.get(timeframe, timeframe)
    try:
        raw = ex_call(exchange.fetch_ohlcv, resolved, ccxt_tf, None, limit)
        if not raw:
            return None

        df = pd.DataFrame(
            raw,
            columns=["timestamp", "open", "high", "low", "close", "volume"],
        )
        df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
        for col in ["open", "high", "low", "close", "volume"]:
            df[col] = pd.to_numeric(df[col], errors="coerce")

        df = df.dropna(subset=["open", "high", "low", "close"]).reset_index(drop=True)
        return df.tail(limit).copy() if not df.empty else None
    except Exception as exc:
        logger.warning("fetch_ohlcv %s %s failed: %s", resolved, timeframe, exc)
        return None


def get_current_price(symbol):
    resolved = normalize_symbol(symbol)
    if not resolved:
        return None

    if is_yf_symbol(resolved):
        df = _yf_fetch(resolved, "1D", 5)
        if df is None or df.empty:
            return None
        return float(df["close"].iloc[-1])

    try:
        ticker = ex_call(exchange.fetch_ticker, resolved)
        p = ticker.get("last") or ticker.get("close") or ticker.get("mark")
        return float(p) if p is not None else None
    except Exception:
        return None


# ---------------- BTC regime ----------------
_btc_cache = {"ts": 0.0, "bullish": None, "bearish": None}


def get_btc_regime():
    now = time.time()
    with cache_lock:
        if (now - _btc_cache["ts"]) < 900:
            return _btc_cache["bullish"], _btc_cache["bearish"]

    try:
        d = fetch_ohlcv("BTC/USDT:USDT", "1D", 120)
        h4 = fetch_ohlcv("BTC/USDT:USDT", "4h", 120)
        if d is None or h4 is None:
            with cache_lock:
                _btc_cache.update({"ts": time.time(), "bullish": None, "bearish": None})
            return None, None

        dc = engine._closed(d, 40)
        hc = engine._closed(h4, 40)
        if dc is None or hc is None:
            return None, None

        d_close = float(dc["close"].iloc[-1])
        d_ema = float(engine._ema(dc["close"], 50).iloc[-1])
        h_close = float(hc["close"].iloc[-1])
        h_ema = float(engine._ema(hc["close"], 50).iloc[-1])

        bullish = bool(d_close > d_ema and h_close > h_ema)
        bearish = bool(d_close < d_ema and h_close < h_ema)

        with cache_lock:
            _btc_cache.update({"ts": time.time(), "bullish": bullish, "bearish": bearish})
        return bullish, bearish
    except Exception:
        logger.exception("BTC regime failed")
        with cache_lock:
            _btc_cache.update({"ts": time.time(), "bullish": None, "bearish": None})
        return None, None


# ---------------- Signal formatting ----------------
def fmt_price(x):
    try:
        x = float(x)
        if x >= 100:
            return f"{x:.2f}"
        if x >= 1:
            return f"{x:.4f}"
        if x >= 0.01:
            return f"{x:.6f}"
        return f"{x:.8f}"
    except Exception:
        return "-"


def signal_message(symbol, signal):
    d = signal["direction"]
    icon = "🟢" if d == "LONG" else "🔴"
    details = signal.get("details") or {}
    risk = details.get("risk") or {}
    tps = list(signal.get("take_profits") or [])
    while len(tps) < 3:
        tps.append(0.0)

    return (
        f"{icon} <b>MY EXPERT CRYPTO BOT V138.1</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"🪙 <b>{sanitize_html(symbol)}</b>\n"
        f"📌 الاتجاه: <b>{d}</b>\n"
        f"⭐ القوة: <b>{signal['score']}/100</b>\n\n"
        f"🎯 منطقة الدخول: <b>{fmt_price(signal['entry_low'])} - {fmt_price(signal['entry_high'])}</b>\n"
        f"🛑 وقف رئيسي: <b>{fmt_price(signal['stop_loss'])}</b>\n"
        f"🛡️ وقف أوسع: <b>{fmt_price(details.get('stop_loss_far'))}</b>\n"
        f"🥇 TP1: <b>{fmt_price(tps[0])}</b>\n"
        f"🥈 TP2: <b>{fmt_price(tps[1])}</b>\n"
        f"🥉 TP3: <b>{fmt_price(tps[2])}</b>\n\n"
        f"📊 RSI (15M): <b>{fmt_price(signal.get('rsi'))}</b>\n"
        f"📐 ATR (1H): <b>{fmt_price(signal.get('atr'))}</b>\n"
        f"⚠️ مخاطرة المسافة: <b>{fmt_price(risk.get('risk_pct'))}%</b>\n\n"
        f"🧠 السبب:\n{sanitize_html(signal.get('reason'))}\n\n"
        f"🔒 <b>Anti-Chase: فعال</b>\n"
        f"✅ <b>15M Confirmation: مؤكد</b>\n"
        f"📌 Signal Only — لا يتم تنفيذ أي أمر تلقائيًا."
    )


# ---------------- Active position ----------------
def active_for_symbol(symbol):
    base = symbol_base(symbol)
    for p in load_positions():
        if symbol_base(p["symbol_raw"]) == base:
            return p
    return None


def monitor_tracked_positions():
    positions = load_positions()
    now = time.time()

    for p in positions:
        if now - float(p["created_ts"]) > POSITION_TTL_SECONDS:
            delete_position(p["signal_id"])
            continue

        price = get_current_price(p["resolved"])
        if price is None:
            continue

        action = engine.evaluate_open_position(price, p)
        direction = p["direction"]

        if action == "STOP_HIT":
            send_telegram(
                f"🛑 <b>STOP HIT</b>\n"
                f"{sanitize_html(p['symbol_raw'])} | {direction}\n"
                f"السعر: <b>{fmt_price(price)}</b>\n"
                f"الوقف: <b>{fmt_price(p['stop_loss'])}</b>"
            )
            delete_position(p["signal_id"])

        elif action == "TP1_REACHED" and p.get("last_action") != "TP1_REACHED":
            update_position_state(p["signal_id"], p["entry_price"], "TP1_REACHED")
            send_telegram(
                f"🥇 <b>TP1 REACHED</b>\n"
                f"{sanitize_html(p['symbol_raw'])} | {direction}\n"
                f"السعر: <b>{fmt_price(price)}</b>\n"
                f"🔒 تم نقل الوقف إلى نقطة الدخول: <b>{fmt_price(p['entry_price'])}</b>"
            )

        elif action == "TP2_REACHED" and p.get("last_action") != "TP2_REACHED":
            update_position_state(p["signal_id"], p["stop_loss"], "TP2_REACHED")
            send_telegram(
                f"🥈 <b>TP2 REACHED</b>\n"
                f"{sanitize_html(p['symbol_raw'])} | {direction}\n"
                f"السعر: <b>{fmt_price(price)}</b>"
            )

        elif action == "TP3_REACHED":
            send_telegram(
                f"🏆 <b>TP3 REACHED — POSITION COMPLETE</b>\n"
                f"{sanitize_html(p['symbol_raw'])} | {direction}\n"
                f"السعر: <b>{fmt_price(price)}</b>"
            )
            delete_position(p["signal_id"])


# ---------------- Analysis ----------------
def analyze_symbol(symbol, manual=False):
    raw = str(symbol or "").strip()
    resolved = normalize_symbol(raw)
    if not resolved:
        return None

    existing = active_for_symbol(resolved)
    if existing and not manual:
        return None

    try:
        d1 = fetch_ohlcv(resolved, "1D", 100)
        h4 = fetch_ohlcv(resolved, "4h", 120)
        h1 = fetch_ohlcv(resolved, "1h", 160)
        m15 = fetch_ohlcv(resolved, "15m", 180)
        w1 = fetch_ohlcv(resolved, "1W", 100)
        mn1 = fetch_ohlcv(resolved, "1M", 60)

        if any(x is None for x in [d1, h4, h1, m15, w1]):
            if manual:
                send_telegram(
                    f"⚠️ <b>{sanitize_html(raw)}</b>\n"
                    f"البيانات غير كافية على أحد الفواصل: 1D/4H/1H/15M/1W."
                )
            return None

        asset_type = asset_type_for(resolved)
        btc_bullish = btc_bearish = None
        if asset_type == "crypto" and symbol_base(resolved) != "BTC":
            btc_bullish, btc_bearish = get_btc_regime()

        result = engine.analyze_multi_timeframe(
            ohlcv_1d=d1,
            ohlcv_4h=h4,
            ohlcv_1h=h1,
            ohlcv_15m=m15,
            ohlcv_1w=w1,
            ohlcv_1m=mn1,
            btc_bullish=btc_bullish,
            btc_bearish=btc_bearish,
            asset_type=asset_type,
        )

        if result.get("direction") not in ("LONG", "SHORT"):
            if manual:
                send_telegram(
                    f"⚪ <b>{sanitize_html(raw)}</b>\n"
                    f"{sanitize_html(result.get('reason', 'لا توجد صفقة مؤكدة الآن.'))}\n\n"
                    f"🔒 تم تفعيل منع مطاردة السعر.\n"
                    f"النظام ينتظر منطقة دخول + تأكيد 15M."
                )
            return result

        key = f"{symbol_base(resolved)}:{result['direction']}"
        with cache_lock:
            last = _signal_cooldown.get(key, 0.0)
            if time.time() - last < SIGNAL_COOLDOWN_SECONDS and not manual:
                return None
            _signal_cooldown[key] = time.time()

        save_tracked_position(resolved, result)
        send_telegram(signal_message(raw, result))
        return result

    except Exception:
        logger.exception("analyze_symbol failed: %s", raw)
        if manual:
            send_telegram(
                f"❌ حصل خطأ أثناء تحليل <b>{sanitize_html(raw)}</b>.\n"
                f"راجع Render Logs."
            )
        return None


# ---------------- Universe ----------------
def crypto_universe():
    markets = load_markets_cached()
    if not markets:
        return PRIORITY_SYMBOLS[:]

    out = []
    for sym, m in markets.items():
        try:
            if not m.get("active", True):
                continue
            if m.get("swap") is not True:
                continue
            if str(m.get("quote", "")).upper() != "USDT":
                continue
            if str(m.get("settle", "")).upper() != "USDT":
                continue
            out.append(sym)
        except Exception:
            continue

    seen = set()
    final = []
    for s in PRIORITY_SYMBOLS + out:
        if s in seen:
            continue
        seen.add(s)
        final.append(s)

    return final[:300]


def full_universe():
    return crypto_universe() + US_STOCKS_AND_ETFS + FOREX_AND_METALS


def run_full_scan():
    if not scan_lock.acquire(blocking=False):
        logger.info("scan already running")
        return

    try:
        monitor_tracked_positions()

        long_count = 0
        short_count = 0

        symbols = full_universe()
        for symbol in symbols:
            if long_count >= MAX_SAME_DIRECTION_PER_SCAN and short_count >= MAX_SAME_DIRECTION_PER_SCAN:
                break

            result = analyze_symbol(symbol, manual=False)
            if not result:
                time.sleep(SYMBOL_PAUSE_SECONDS)
                continue

            if result.get("direction") == "LONG":
                long_count += 1
            elif result.get("direction") == "SHORT":
                short_count += 1

            time.sleep(SYMBOL_PAUSE_SECONDS)

        logger.info("scan complete | LONG=%s SHORT=%s", long_count, short_count)

    except Exception:
        logger.exception("full scan failed")
    finally:
        scan_lock.release()


# ---------------- Telegram commands ----------------
HELP = """
<b>MY EXPERT CRYPTO BOT V138.1</b>

/scan — فحص واسع للعملات والأسهم والفوركس
/positions — الصفقات المتابعة
/clearpos — حذف الصفقات المتابعة
/regime — حالة BTC
/health — حالة الخدمة
/start — المساعدة

أرسل رمزًا مباشرة مثل:
BTC
ETH
SOL
XAUUSD=X
NVDA

النظام يعمل LONG + SHORT.
لا يطارد الحركة التي انتهت.
لا ينفذ أوامر تلقائيًا.
"""


def handle_message(message):
    chat_id = str(message.get("chat", {}).get("id", ""))
    if not allowed_chat(chat_id):
        return

    text = str(message.get("text", "")).strip()
    if not text:
        return

    low = text.lower()

    if low in ("/start", "/help", "help"):
        send_telegram(HELP, chat_id)
        return

    if low in ("/health", "health"):
        send_telegram(
            "🟢 <b>V138.1 ONLINE</b>\n"
            "LONG + SHORT | Anti-Chase | 1D/4H/1H/15M\n"
            "Signal-only",
            chat_id,
        )
        return

    if low in ("/positions", "positions"):
        ps = load_positions()
        if not ps:
            send_telegram("⚪ لا توجد صفقات قيد المتابعة.", chat_id)
            return
        lines = ["📋 <b>Tracked Positions</b>"]
        for p in ps:
            lines.append(
                f"{p['symbol_raw']} | {p['direction']} | "
                f"Entry {fmt_price(p['entry_price'])} | "
                f"SL {fmt_price(p['stop_loss'])} | "
                f"TP1 {fmt_price(p['tp1'])} | TP2 {fmt_price(p['tp2'])} | TP3 {fmt_price(p['tp3'])}"
            )
        send_telegram("\n".join(lines), chat_id)
        return

    if low in ("/clearpos", "clearpos"):
        with db_lock:
            con = db()
            con.execute("DELETE FROM tracked_positions")
            con.commit()
            con.close()
        send_telegram("🗑️ تم حذف الصفقات المتابعة.", chat_id)
        return

    if low in ("/regime", "regime"):
        b, br = get_btc_regime()
        if b is True:
            status = "🟢 BTC BULLISH"
        elif br is True:
            status = "🔴 BTC BEARISH"
        else:
            status = "⚪ BTC NEUTRAL / UNKNOWN"
        send_telegram(status, chat_id)
        return

    if low in ("/scan", "scan"):
        send_telegram(
            "🔎 <b>بدأ الفحص الواسع V138.1...</b>\n"
            "1M/1W → 1D → 4H → 1H → 15M\n"
            "سيتم إرسال الصفقات المؤكدة فقط.",
            chat_id,
        )
        threading.Thread(target=run_full_scan, daemon=True).start()
        return

    symbol = text.replace("$", "").strip()
    if symbol:
        send_telegram(
            f"🔍 جارٍ تحليل <b>{sanitize_html(symbol)}</b>...\n"
            f"انتظر تأكيد 1D + 4H + 1H + 15M.",
            chat_id,
        )
        threading.Thread(target=analyze_symbol, args=(symbol, True), daemon=True).start()


# ---------------- Webhook ----------------
@app.route("/", methods=["GET"])
def home():
    return "MY EXPERT CRYPTO BOT V138.1 ONLINE", 200


@app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "status": "ok",
        "version": "V138.1",
        "signal_only": True,
        "directions": ["LONG", "SHORT"],
    })


@app.route("/tg-webhook", methods=["POST"])
def tg_webhook():
    try:
        update = request.get_json(silent=True) or {}
        message = update.get("message") or update.get("edited_message")
        if message:
            threading.Thread(target=handle_message, args=(message,), daemon=True).start()
        return jsonify({"ok": True})
    except Exception:
        logger.exception("webhook error")
        return jsonify({"ok": False}), 500


# ---------------- Scheduler ----------------
def scheduler_loop():
    time.sleep(15)
    while True:
        try:
            run_full_scan()
        except Exception:
            logger.exception("scheduler scan failed")
        time.sleep(SCAN_INTERVAL_SECONDS)


def configure_webhook():
    if not BOT_TOKEN:
        logger.error("TELEGRAM_BOT_TOKEN missing")
        return

    if not WEBHOOK_URL:
        logger.info("WEBHOOK_URL/RENDER_EXTERNAL_URL not set; webhook setup skipped.")
        return

    url = WEBHOOK_URL.rstrip("/") + "/tg-webhook"
    try:
        requests.get(telegram_url("deleteWebhook"), params={"drop_pending_updates": False}, timeout=15)
        r = requests.post(telegram_url("setWebhook"), json={"url": url}, timeout=20)
        logger.info("setWebhook: %s", r.text[:500])
    except Exception:
        logger.exception("webhook configuration failed")


_bootstrapped = False
_boot_lock = threading.Lock()


def bootstrap():
    global _bootstrapped
    with _boot_lock:
        if _bootstrapped:
            return
        _bootstrapped = True
    init_db()
    threading.Thread(target=configure_webhook, daemon=True).start()
    threading.Thread(target=scheduler_loop, daemon=True).start()
    logger.info("MY EXPERT CRYPTO BOT V138.1 STARTED | LONG + SHORT | Signal-only")


bootstrap()

if __name__ == "__main__":
    port = int(os.getenv("PORT", "10000"))
    app.run(host="0.0.0.0", port=port)
