import os
import re
import time
import uuid
import warnings
import threading
import logging
import sqlite3
from collections import deque
import ccxt
import requests
import pandas as pd
import yfinance as yf
from flask import Flask, jsonify, request
from analysis import StrategyEngine

warnings.filterwarnings("ignore", category=FutureWarning)
warnings.filterwarnings("ignore", category=DeprecationWarning)
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s"
)
logging.getLogger("yfinance").setLevel(logging.CRITICAL)
logger = logging.getLogger("MainBot")
app = Flask(__name__)

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
ALLOWED_CHAT_IDS = {
    c.strip() for c in os.environ.get("ALLOWED_CHAT_IDS", "").split(",") if c.strip()
}
if TELEGRAM_CHAT_ID:
    ALLOWED_CHAT_IDS.add(TELEGRAM_CHAT_ID)

DB_PATH = os.environ.get("DB_PATH", "/tmp/bot_state.db")
WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "").strip().rstrip("/")
if not WEBHOOK_URL:
    WEBHOOK_URL = os.environ.get("RENDER_EXTERNAL_URL", "").strip().rstrip("/")

bingx = ccxt.bingx(
    {
        "enableRateLimit": True,
        "timeout": 15000,
        "options": {"defaultType": "swap"},
    }
)

_http_session = requests.Session()
_http_session.headers.update(
    {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        )
    }
)

BASE_MIN_SCORE = 75
MAX_ALLOWED_RISK_PCT = 2.5
engine = StrategyEngine(capital=10000.0, risk_per_trade=0.01, min_score=BASE_MIN_SCORE)

db_lock = threading.RLock()
exchange_lock = threading.RLock()
scan_lock = threading.Lock()
cache_lock = threading.Lock()
stats_lock = threading.Lock()

scan_stats = {
    "scanned_pairs": 0,
    "signals_sent": 0,
    "guard_alerts_sent": 0,
    "errors": 0,
}

_seen_updates = deque(maxlen=500)
_seen_lock = threading.Lock()
_all_markets_cache = []
_markets_cache_time = 0.0
_sent_signals_cache = {}
_active_pos_cache = {"items": [], "ts": 0.0}
_btc_regime_cache = {"bullish": True, "ts": 0.0}
_ohlcv_cache = {}
OHLCV_CACHE_TTL_SECONDS = 300

SIGNAL_COOLDOWN_SECONDS = 43200
MAX_SAME_DIRECTION_PER_SCAN = 10
MAX_STOCKS_PER_SCAN = 4
MAX_CRYPTO_PER_SCAN = 6
MAX_TRACKED_POSITIONS = 20
POSITION_TTL_SECONDS = 86400 * 30
SCAN_INTERVAL_SECONDS = 21600

EXCLUDED_CRYPTO_PREFIXES = ("NCSK",)
EXCLUDED_CRYPTO_SUFFIXES = ("2USD", "2CHF", "2EUR", "2GBP", "2JPY")

US_STOCKS_AND_ETFS = [
    "SOXS",
    "SOXL",
    "SPY",
    "QQQ",
    "TQQQ",
    "SQQQ",
    "NVDA",
    "TSLA",
    "AAPL",
    "MSFT",
    "AMZN",
    "META",
    "AMD",
    "DIA",
    "IWM",
    "SMH",
    "COIN",
    "PLTR",
    "MARA",
]
FOREX_AND_METALS = [
    "GC=F",
    "EURUSD=X",
    "GBPUSD=X",
    "USDJPY=X",
    "USDCHF=X",
    "AUDUSD=X",
    "USDCAD=X",
    "NZDUSD=X",
    "EURJPY=X",
    "GBPJPY=X",
]
INDICES_TICKERS = [
    "^GSPC",
    "^IXIC",
    "^DJI",
    "^RUT",
    "^GDAXI",
    "^FTSE",
    "^N225",
    "^FCHI",
]
PRIORITY_SYMBOLS = [
    "SOXS",
    "SOXL",
    "SPY",
    "QQQ",
    "SQQQ",
    "TQQQ",
    "NVDA",
    "TSLA",
    "BTC/USDT:USDT",
    "ETH/USDT:USDT",
    "SOL/USDT:USDT",
    "BNB/USDT:USDT",
    "XRP/USDT:USDT",
    "SUI/USDT:USDT",
    "LINK/USDT:USDT",
    "AAVE/USDT:USDT",
    "GC=F",
    "EURUSD=X",
    "^GSPC",
    "^IXIC",
]


def _is_excluded_crypto(symbol):
    up = str(symbol or "").upper()
    base = up.split(":")[0].split("/")[0]
    if any(base.startswith(p) for p in EXCLUDED_CRYPTO_PREFIXES):
        return True
    if base.startswith("NC") and any(base.endswith(s) for s in EXCLUDED_CRYPTO_SUFFIXES):
        return True
    return False


def _evaluate_high_volume_candle(candles, current_price):
    """
    يرصد شمعة فوليوم عالٍ (مقارنة بمتوسط 20 شمعة) ويحسب منطقتها (Close -> High)
    ويتحقق من ذيل الرفض العلوي ("النيزك") والثبات فوق المنطقة.
    """
    default_out = {
        "has_hv": False,
        "hv_ratio": 0.0,
        "zone_low": 0.0,
        "zone_high": 0.0,
        "status": "NO_HV",
        "note": "لا توجد شمعة فوليوم بارزة حالياً",
        "wick_rejection": False,
    }
    try:
        if not candles or len(candles) < 22:
            return default_out
        recent_20 = candles[-21:-1]
        vols = [float(b[5] or 0.0) for b in recent_20 if float(b[5] or 0.0) > 0]
        if not vols:
            return default_out
        avg_vol_20 = sum(vols) / len(vols)
        if avg_vol_20 <= 0:
            return default_out

        # نبحث في آخر 6 شمعات عن أقوى شمعة فوليوم (>= 1.8x متوسط 20 شمعة)
        best_idx = None
        best_ratio = 0.0
        for idx in range(max(20, len(candles) - 6), len(candles)):
            v = float(candles[idx][5] or 0.0)
            ratio = v / avg_vol_20
            if ratio >= 1.8 and ratio > best_ratio:
                best_ratio = ratio
                best_idx = idx

        if best_idx is None:
            return default_out

        hv_bar = candles[best_idx]
        hv_open = float(hv_bar[1])
        hv_high = float(hv_bar[2])
        hv_low = float(hv_bar[3])
        hv_close = float(hv_bar[4])

        zone_low = min(hv_close, hv_high)
        zone_high = max(hv_close, hv_high)
        total_range = max(hv_high - hv_low, 1e-12)
        body_size = abs(hv_close - hv_open)
        upper_wick = max(0.0, hv_high - max(hv_open, hv_close))

        # ذيل علوي طويل ("النيزك") يشير لرفض الأسعار في القمة
        wick_rejection = bool(
            (upper_wick / total_range >= 0.45 and upper_wick > body_size * 1.2)
            or (hv_close < hv_open and upper_wick / total_range >= 0.35)
        )

        curr = float(current_price or hv_close)
        if wick_rejection and curr < zone_high:
            status = "UPPER_WICK_REJECTION"
            note = f"ذيل رفض علوي على فوليوم {best_ratio:.2f}x — انتظر ثبات فوق {zone_high}"
        elif curr > zone_high:
            status = "CONFIRMED_ABOVE_HV"
            note = f"تداول/ثبات فوق منطقة فوليوم {best_ratio:.2f}x ({zone_low} - {zone_high})"
        elif curr >= zone_low:
            status = "TESTING_HV_ZONE"
            note = f"داخل منطقة شمعة الفوليوم {best_ratio:.2f}x ({zone_low} - {zone_high}) — انتظر اختراق {zone_high}"
        else:
            status = "BELOW_HV_ZONE"
            note = f"أسفل منطقة شمعة الفوليوم {best_ratio:.2f}x ({zone_low} - {zone_high})"

        return {
            "has_hv": True,
            "hv_ratio": round(best_ratio, 2),
            "zone_low": zone_low,
            "zone_high": zone_high,
            "status": status,
            "note": note,
            "wick_rejection": wick_rejection,
        }
    except Exception:
        return default_out


def _passes_strict_filters(signal, details, hv_info, manual=False):
    if manual:
        return True
    if not signal or not details:
        return False

    tf_1d = str(details.get("tf_1d") or "").upper()
    regime = str(details.get("regime") or "").upper()
    if tf_1d != "BULLISH":
        return False
    if "BULLISH" not in regime:
        return False

    try:
        risk_pct = float(details.get("risk_pct") or 0.0)
    except Exception:
        risk_pct = 999.0
    if risk_pct <= 0 or risk_pct > MAX_ALLOWED_RISK_PCT:
        return False

    # منع الدخول العشوائي في حال وجود ذيل رفض علوي ("النيزك") على شمعة فوليوم عالٍ
    if hv_info and hv_info.get("has_hv") and hv_info.get("wick_rejection"):
        return False

    return True


def _inc_stat(key, delta=1):
    with stats_lock:
        scan_stats[key] = scan_stats.get(key, 0) + delta


def _db():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def db_query(sql, params=(), one=False):
    with db_lock:
        conn = _db()
        try:
            cur = conn.execute(sql, params)
            rows = cur.fetchall()
            conn.commit()
            return rows[0] if rows and one else (None if one else rows)
        finally:
            conn.close()


def db_init():
    try:
        db_query("CREATE TABLE IF NOT EXISTS bot_state (key TEXT PRIMARY KEY, value TEXT)")
        db_query(
            """
            CREATE TABLE IF NOT EXISTS tracked_positions (
                signal_id TEXT PRIMARY KEY,
                symbol_raw TEXT NOT NULL,
                resolved TEXT NOT NULL,
                direction TEXT NOT NULL,
                entry_price REAL NOT NULL,
                stop_loss REAL NOT NULL,
                tp1 REAL NOT NULL,
                tp2 REAL NOT NULL,
                tp3 REAL NOT NULL,
                last_action TEXT DEFAULT 'NEW',
                created_ts REAL NOT NULL,
                updated_ts REAL NOT NULL
            )
            """
        )
    except Exception as exc:
        logger.error("DB init error: %s", exc)


def _invalidate_positions_cache():
    with cache_lock:
        _active_pos_cache["ts"] = 0.0


def save_tracked_position(signal, symbol_raw, resolved):
    try:
        tps = list(signal.get("take_profits") or [])
        while len(tps) < 3:
            tps.append(0.0)
        e_low = float(signal.get("entry_low") or 0.0)
        e_high = float(signal.get("entry_high") or 0.0)
        entry_mid = (
            (e_low + e_high) / 2.0
            if (e_low > 0 and e_high > 0)
            else max(e_low, e_high)
        )
        now_ts = time.time()
        sig_id = str(signal.get("signal_id") or uuid.uuid4().hex[:16])
        db_query(
            """
            INSERT OR REPLACE INTO tracked_positions
            (signal_id, symbol_raw, resolved, direction, entry_price, stop_loss, tp1, tp2, tp3, last_action, created_ts, updated_ts)
            VALUES (?, ?, ?, 'LONG', ?, ?, ?, ?, ?, 'NEW', ?, ?)
            """,
            (
                sig_id,
                symbol_raw,
                resolved,
                entry_mid,
                float(signal.get("stop_loss") or 0.0),
                float(tps[0]),
                float(tps[1]),
                float(tps[2]),
                now_ts,
                now_ts,
            ),
        )
        rows = db_query("SELECT signal_id FROM tracked_positions ORDER BY created_ts DESC")
        if len(rows) > MAX_TRACKED_POSITIONS:
            stale = [r["signal_id"] for r in rows[MAX_TRACKED_POSITIONS:]]
            for sid in stale:
                db_query("DELETE FROM tracked_positions WHERE signal_id = ?", (sid,))
        _invalidate_positions_cache()
    except Exception as exc:
        logger.error("save_tracked_position error: %s", exc)


def clear_tracked_positions():
    try:
        db_query("DELETE FROM tracked_positions")
        _invalidate_positions_cache()
        return True
    except Exception as exc:
        logger.error("clear_tracked_positions error: %s", exc)
        return False


def get_active_positions(force_refresh=False):
    try:
        now_ts = time.time()
        with cache_lock:
            if not force_refresh and (now_ts - _active_pos_cache["ts"]) < 5.0:
                return list(_active_pos_cache["items"])
        db_query(
            "DELETE FROM tracked_positions WHERE (? - created_ts) > ?",
            (now_ts, POSITION_TTL_SECONDS),
        )
        rows = db_query("SELECT * FROM tracked_positions ORDER BY created_ts DESC")
        items = [dict(r) for r in rows]
        with cache_lock:
            _active_pos_cache["items"] = items
            _active_pos_cache["ts"] = now_ts
        return items
    except Exception as exc:
        logger.error("get_active_positions error: %s", exc)
        return []


def _find_active_position(resolved):
    try:
        base_sym = str(resolved or "").split("/")[0].upper()
        for pos in get_active_positions():
            pos_base = str(pos.get("resolved") or "").split("/")[0].upper()
            if pos_base == base_sym:
                return pos
        return None
    except Exception:
        return None


def _is_duplicate_active_position(resolved):
    return _find_active_position(resolved) is not None


def ex_call(fn, *args, **kwargs):
    with exchange_lock:
        return fn(*args, **kwargs)


def _prioritize_universe(symbols):
    seen = set()
    ordered = []
    for p in PRIORITY_SYMBOLS:
        if p in symbols and p not in seen:
            ordered.append(p)
            seen.add(p)
    for s in symbols:
        if s not in seen:
            ordered.append(s)
            seen.add(s)
    return ordered


def get_full_market_universe():
    global _all_markets_cache, _markets_cache_time
    try:
        with cache_lock:
            cached = list(_all_markets_cache)
            age = time.time() - _markets_cache_time
            if cached and age <= 1800:
                return cached
        markets = ex_call(bingx.load_markets, True)
        crypto = []
        for symbol, market in markets.items():
            if not market.get("swap") or not market.get("active", True):
                continue
            if market.get("quote") == "USDT" and market.get("settle") == "USDT":
                if not _is_excluded_crypto(symbol):
                    crypto.append(symbol)
        merged = sorted(
            set(crypto + US_STOCKS_AND_ETFS + FOREX_AND_METALS + INDICES_TICKERS)
        )
        ordered = _prioritize_universe(merged) or [
            "SOXS",
            "SPY",
            "BTC/USDT:USDT",
            "ETH/USDT:USDT",
            "GC=F",
        ]
        with cache_lock:
            _all_markets_cache = ordered
            _markets_cache_time = time.time()
        return ordered
    except Exception as exc:
        logger.error("Market universe error: %s", exc)
        return ["SOXS", "SPY", "BTC/USDT:USDT", "ETH/USDT:USDT", "GC=F"]


def clean_symbol_input(raw):
    s = str(raw).strip().upper().replace(" ", "")
    return s if len(s) >= 2 else None


def _yf_interval(timeframe):
    return {
        "1m": ("10y", "1mo"),
        "1w": ("10y", "1wk"),
        "1d": ("1y", "1d"),
        "4h": ("3mo", "1h"),
        "1h": ("3mo", "1h"),
        "15m": ("1mo", "15m"),
    }.get(timeframe)


def _fetch_yfinance_ohlcv(ticker, timeframe):
    try:
        cfg = _yf_interval(timeframe)
        if not cfg:
            return None
        period, interval = cfg

        df = None
        try:
            df = yf.download(
                ticker,
                period=period,
                interval=interval,
                progress=False,
                auto_adjust=False,
                threads=False,
                session=_http_session,
            )
        except Exception:
            df = None

        if df is None or df.empty:
            t_obj = yf.Ticker(ticker, session=_http_session)
            df = t_obj.history(period=period, interval=interval, auto_adjust=False)

        if df is None or df.empty:
            return None

        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)

        df = df.dropna().tail(180)
        bars = []
        for idx, row in df.iterrows():
            try:
                ts = int(pd.Timestamp(idx).timestamp() * 1000)
                vol = float(row.get("Volume", 1000) or 1000)
                if vol <= 0:
                    vol = 1000.0
                bars.append(
                    [
                        ts,
                        float(row["Open"]),
                        float(row["High"]),
                        float(row["Low"]),
                        float(row["Close"]),
                        vol,
                    ]
                )
            except Exception:
                continue

        if timeframe == "4h" and len(bars) >= 4:
            res = []
            for i in range(0, len(bars) - 3, 4):
                chunk = bars[i : i + 4]
                res.append(
                    [
                        chunk[0][0],
                        chunk[0][1],
                        max(x[2] for x in chunk),
                        min(x[3] for x in chunk),
                        chunk[-1][4],
                        sum(x[5] for x in chunk),
                    ]
                )
            return res if len(res) >= 4 else None

        return bars if len(bars) >= 4 else None
    except Exception as exc:
        logger.debug("yfinance fetch failed for %s %s: %s", ticker, timeframe, exc)
        return None


def _get_cached_ohlcv(cache_key, ttl_seconds=OHLCV_CACHE_TTL_SECONDS):
    now_ts = time.time()
    with cache_lock:
        entry = _ohlcv_cache.get(cache_key)
        if entry and (now_ts - entry["ts"]) <= ttl_seconds:
            return entry["data"]
    return None


def _set_cached_ohlcv(cache_key, data):
    now_ts = time.time()
    with cache_lock:
        if len(_ohlcv_cache) > 600:
            oldest_keys = sorted(
                _ohlcv_cache.keys(), key=lambda k: _ohlcv_cache[k]["ts"]
            )[:150]
            for k in oldest_keys:
                _ohlcv_cache.pop(k, None)
        _ohlcv_cache[cache_key] = {"data": data, "ts": now_ts}


def fetch_ohlcv(symbol_raw, timeframe, limit=120, use_cache=True):
    try:
        sym = clean_symbol_input(symbol_raw)
        if not sym:
            return None, None, "unknown"

        cache_key = f"{sym}:{timeframe}:{limit}"
        if use_cache:
            cached = _get_cached_ohlcv(cache_key)
            if cached is not None:
                return cached

        index_aliases = {
            "SPX": "^GSPC",
            "SP500": "^GSPC",
            "S&P500": "^GSPC",
            "NASDAQ": "^IXIC",
            "NDX": "^IXIC",
            "DOW": "^DJI",
            "DJI": "^DJI",
            "RUSSELL": "^RUT",
            "RUT": "^RUT",
            "DAX": "^GDAXI",
            "FTSE": "^FTSE",
            "NIKKEI": "^N225",
            "CAC40": "^FCHI",
            "CAC": "^FCHI",
        }
        if sym in index_aliases or sym.startswith("^"):
            idx_ticker = index_aliases.get(sym, sym)
            bars = _fetch_yfinance_ohlcv(idx_ticker, timeframe)
            if bars:
                res = (idx_ticker, bars, "index")
                if use_cache:
                    _set_cached_ohlcv(cache_key, res)
                return res
            return None, None, "unknown"

        if sym in ("XAU", "XAUUSD", "GOLD", "GC=F"):
            for g_ticker in ("GC=F", "XAUUSD=X"):
                bars = _fetch_yfinance_ohlcv(g_ticker, timeframe)
                if bars:
                    res = ("XAUUSD", bars, "forex")
                    if use_cache:
                        _set_cached_ohlcv(cache_key, res)
                    return res
            return None, None, "unknown"

        forex_aliases = {
            "EURUSD": "EURUSD=X",
            "EUR/USD": "EURUSD=X",
            "GBPUSD": "GBPUSD=X",
            "GBP/USD": "GBPUSD=X",
            "USDJPY": "USDJPY=X",
            "USD/JPY": "USDJPY=X",
            "USDCHF": "USDCHF=X",
            "USD/CHF": "USDCHF=X",
            "AUDUSD": "AUDUSD=X",
            "AUD/USD": "AUDUSD=X",
            "USDCAD": "USDCAD=X",
            "USD/CAD": "USDCAD=X",
            "NZDUSD": "NZDUSD=X",
            "NZD/USD": "NZDUSD=X",
            "EURJPY": "EURJPY=X",
            "EUR/JPY": "EURJPY=X",
            "GBPJPY": "GBPJPY=X",
            "GBP/JPY": "GBPJPY=X",
        }
        if sym in forex_aliases or sym.endswith("=X"):
            ticker = forex_aliases.get(sym, sym)
            bars = _fetch_yfinance_ohlcv(ticker, timeframe)
            if bars:
                res = (ticker.replace("=X", ""), bars, "forex")
                if use_cache:
                    _set_cached_ohlcv(cache_key, res)
                return res

        if sym in US_STOCKS_AND_ETFS:
            bars = _fetch_yfinance_ohlcv(sym, timeframe)
            if bars:
                res = (sym, bars, "stock")
                if use_cache:
                    _set_cached_ohlcv(cache_key, res)
                return res

        is_crypto_pair = ("/" in sym) or (":USDT" in sym)
        base = sym.split(":")[0].split("/")[0]
        if base.endswith("USDT") and len(base) > 4:
            base = base[:-4]
        min_bars = 4 if timeframe in ("1w", "1m") else 8
        for c_sym in (f"{base}/USDT:USDT", f"{base}/USDT"):
            try:
                bars = ex_call(bingx.fetch_ohlcv, c_sym, timeframe=timeframe, limit=limit)
                if bars and len(bars) >= min_bars:
                    res = (c_sym, bars, "crypto")
                    if use_cache:
                        _set_cached_ohlcv(cache_key, res)
                    return res
            except Exception as exc:
                logger.debug("BingX OHLCV %s %s: %s", c_sym, timeframe, exc)
            time.sleep(0.03)

        if is_crypto_pair:
            return None, None, "unknown"
        bars = _fetch_yfinance_ohlcv(sym, timeframe)
        if bars:
            res = (sym, bars, "stock")
            if use_cache:
                _set_cached_ohlcv(cache_key, res)
            return res
    except Exception as exc:
        logger.debug("Safe fetch_ohlcv warning for %s: %s", symbol_raw, exc)
    return None, None, "unknown"


def _sanitize_for_telegram(text):
    s = str(text or "").replace("\x00", "")
    allowed_tags = {"<b>", "</b>", "<code>", "</code>"}
    tokens = re.split(r"(</?(?:b|code)>)", s)
    out = []
    for tok in tokens:
        if tok in allowed_tags:
            out.append(tok)
        else:
            out.append(tok.replace("<", "&lt;").replace(">", "&gt;"))
    return "".join(out)


def tg_send(message, chat_id=None):
    target = chat_id or TELEGRAM_CHAT_ID
    if not TELEGRAM_BOT_TOKEN or not target:
        return False
    clean_msg = _sanitize_for_telegram(message)
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        response = _http_session.post(
            url,
            json={
                "chat_id": target,
                "text": clean_msg,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
        if response.ok:
            return True

        if response.status_code == 400:
            plain_msg = (
                clean_msg.replace("<b>", "")
                .replace("</b>", "")
                .replace("<code>", "")
                .replace("</code>", "")
                .replace("&lt;", "<")
                .replace("&gt;", ">")
            )
            fallback = _http_session.post(
                url,
                json={
                    "chat_id": target,
                    "text": plain_msg,
                    "disable_web_page_preview": True,
                },
                timeout=15,
            )
            if fallback.ok:
                return True
            logger.error(
                "Telegram fallback failed: %s %s",
                fallback.status_code,
                fallback.text[:300],
            )
            return False

        logger.error(
            "Telegram send failed: %s %s",
            response.status_code,
            response.text[:300],
        )
        return False
    except Exception as exc:
        logger.error("Telegram send error: %s", exc)
        return False


def configure_webhook():
    if not TELEGRAM_BOT_TOKEN:
        logger.warning("Telegram token missing; webhook not configured.")
        return
    if not WEBHOOK_URL:
        logger.warning(
            "WEBHOOK_URL/RENDER_EXTERNAL_URL missing; keeping existing Telegram webhook state."
        )
        return
    try:
        url = f"{WEBHOOK_URL}/tg-webhook"
        r = _http_session.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/setWebhook",
            json={"url": url, "drop_pending_updates": False},
            timeout=15,
        )
        logger.info("Telegram webhook setup: %s", r.text[:500])
    except Exception as exc:
        logger.error("Webhook setup error: %s", exc)


def get_btc_bullish_status(force=False):
    now_ts = time.time()
    with cache_lock:
        if not force and (now_ts - _btc_regime_cache["ts"]) < 900:
            return bool(_btc_regime_cache["bullish"])
    try:
        _, daily, _ = fetch_ohlcv("BTC/USDT:USDT", "1d", 80, use_cache=not force)
        _, h4, _ = fetch_ohlcv("BTC/USDT:USDT", "4h", 120, use_cache=not force)
        if not daily or len(daily) < 8:
            return True
        d_bias = engine._timeframe_bias(engine.prepare_dataframe(daily), "1D")
        h4_bias = (
            engine._timeframe_bias(engine.prepare_dataframe(h4), "4H")
            if h4
            else {"bias": "BULLISH"}
        )
        is_bull = bool(d_bias["bias"] == "BULLISH" and h4_bias["bias"] != "BEARISH")
        with cache_lock:
            _btc_regime_cache["bullish"] = is_bull
            _btc_regime_cache["ts"] = now_ts
        return is_bull
    except Exception:
        return True


def get_macro_long_regime(force=False):
    leaders = ["BTC/USDT:USDT", "ETH/USDT:USDT", "SPY", "^GSPC"]
    ready_count = 0
    lines = []

    for sym in leaders:
        resolved, d_bars, _ = fetch_ohlcv(sym, "1d", 80, use_cache=not force)
        _, h4_bars, _ = fetch_ohlcv(sym, "4h", 120, use_cache=not force)
        if not resolved or not d_bars or len(d_bars) < 8:
            continue
        d_tf = engine._timeframe_bias(engine.prepare_dataframe(d_bars), "1D")
        h4_tf = (
            engine._timeframe_bias(engine.prepare_dataframe(h4_bars), "4H")
            if h4_bars
            else {"bias": "NEUTRAL"}
        )
        short_name = resolved.split("/")[0]
        if d_tf["bias"] == "BULLISH":
            icon = "🟢"
            ready_count += 1
        elif d_tf["bias"] == "BEARISH":
            icon = "🔴"
        else:
            icon = "🟡"
        lines.append(f"{icon} {short_name} (1D/4H): {d_tf['bias']} / {h4_tf['bias']}")

    title = "🔥 رادار MULTI-MARKET PRE-MOVE SCANNER"
    summary = (
        f"{title}\n" + "\n".join(lines)
        if lines
        else f"{title}\nبيانات الأسواق غير كافية حالياً"
    )
    return {"summary": summary, "ready_count": ready_count}


def decimals_for(price):
    try:
        price = float(price)
        if price < 0.0001:
            return 10
        if price < 0.01:
            return 8
        if price < 0.1:
            return 7
        if price < 1:
            return 6
        if price < 100:
            return 4
        return 2
    except Exception:
        return 4


def format_num(value, decimals):
    try:
        value = float(value)
        return "N/A" if value <= 0 else f"{value:.{decimals}f}"
    except Exception:
        return "N/A"


def _calc_rr(entry_low, entry_high, stop_loss, target):
    try:
        entry_mid = (float(entry_low) + float(entry_high)) / 2.0
        sl = float(stop_loss)
        tgt = float(target)
        risk = abs(entry_mid - sl)
        reward = abs(tgt - entry_mid)
        if risk <= 0:
            return "N/A"
        return f"1 : {reward / risk:.2f}"
    except Exception:
        return "N/A"


def monitor_tracked_positions(chat_id=None):
    positions = get_active_positions(force_refresh=True)
    if not positions:
        return
    for pos in positions:
        try:
            _, m15, _ = fetch_ohlcv(pos["symbol_raw"], "15m", 40, use_cache=False)
            _, daily, _ = fetch_ohlcv(pos["symbol_raw"], "1d", 40, use_cache=False)
            if m15:
                current_price = float(m15[-1][4])
            elif daily:
                current_price = float(daily[-1][4])
            else:
                continue

            tps = [pos["tp1"], pos["tp2"], pos["tp3"]]
            res = engine.evaluate_open_position(
                direction="LONG",
                entry_price=pos["entry_price"],
                stop_loss=pos["stop_loss"],
                take_profits=tps,
                current_price=current_price,
                candles_15m=m15,
            )
            action = res.get("action", "HOLD")
            if action == "HOLD" or action == pos.get("last_action"):
                continue

            d = decimals_for(current_price)
            msg = (
                "🔥 <b>متابعة صفقة — MULTI-MARKET PRE-MOVE</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"💎 <b>الأصل:</b> <code>{pos['resolved']}</code> (LONG)\n"
                f"💵 <b>السعر الحالي:</b> <code>{format_num(current_price, d)}</code>\n"
                f"📍 <b>الدخول المرجعي:</b> <code>{format_num(pos['entry_price'], d)}</code>\n"
                f"🥇 <b>TP1:</b> <code>{format_num(pos['tp1'], d)}</code>\n"
                f"🥈 <b>TP2:</b> <code>{format_num(pos['tp2'], d)}</code>\n"
                f"🥉 <b>TP3:</b> <code>{format_num(pos['tp3'], d)}</code>\n\n"
                f"{res.get('message', '')}"
            )
            if tg_send(msg, chat_id):
                _inc_stat("guard_alerts_sent", 1)
            if action in ("STOP_HIT", "TP3_REACHED"):
                db_query(
                    "DELETE FROM tracked_positions WHERE signal_id = ?",
                    (pos["signal_id"],),
                )
            else:
                db_query(
                    "UPDATE tracked_positions SET last_action = ?, updated_ts = ? WHERE signal_id = ?",
                    (action, time.time(), pos["signal_id"]),
                )
            _invalidate_positions_cache()
            time.sleep(0.1)
        except Exception as exc:
            logger.debug(
                "Monitor position error for %s: %s", pos.get("resolved"), exc
            )


def analyze_symbol(
    symbol_raw, chat_id=None, manual=False, direction_counts=None, btc_bullish=None
):
    try:
        if not manual and _is_excluded_crypto(symbol_raw):
            return False, None

        use_cache = not manual
        resolved, daily, asset_type = fetch_ohlcv(symbol_raw, "1d", 100, use_cache=use_cache)
        if not resolved or not daily or len(daily) < 8:
            if manual:
                tg_send(
                    f"❌ الأصل <code>{symbol_raw}</code> غير متوفر أو بياناته غير كافية.",
                    chat_id,
                )
            return False, None

        _, h4, _ = fetch_ohlcv(symbol_raw, "4h", 140, use_cache=use_cache)
        _, h1, _ = fetch_ohlcv(symbol_raw, "1h", 160, use_cache=use_cache)
        _, m15, _ = fetch_ohlcv(symbol_raw, "15m", 140, use_cache=use_cache)

        if manual:
            active_pos = _find_active_position(resolved)
            if active_pos:
                d_pos = decimals_for(active_pos["entry_price"])
                curr_p = (
                    float(m15[-1][4])
                    if m15
                    else (
                        float(h1[-1][4])
                        if h1
                        else (float(h4[-1][4]) if h4 else float(daily[-1][4]))
                    )
                )
                tg_send(
                    f"📌 <b>صفقة نشطة (PRE-MOVE):</b> <code>{active_pos['resolved']}</code>\n"
                    "━━━━━━━━━━━━━━━━━━\n"
                    f"💵 <b>السعر الحالي:</b> <code>{format_num(curr_p, d_pos)}</code>\n"
                    f"📍 <b>الدخول:</b> <code>{format_num(active_pos['entry_price'], d_pos)}</code>\n"
                    f"🥇 <b>TP1:</b> <code>{format_num(active_pos['tp1'], d_pos)}</code>\n"
                    f"🥈 <b>TP2:</b> <code>{format_num(active_pos['tp2'], d_pos)}</code>\n"
                    f"🥉 <b>TP3:</b> <code>{format_num(active_pos['tp3'], d_pos)}</code>\n"
                    f"🛑 <b>الوقف:</b> <code>{format_num(active_pos['stop_loss'], d_pos)}</code>\n"
                    f"📊 <b>الحالة:</b> <code>{active_pos['last_action']}</code>",
                    chat_id,
                )
                return True, None

        if btc_bullish is None:
            btc_bullish = get_btc_bullish_status(force=False)

        _inc_stat("scanned_pairs", 1)
        direction, price, signal = engine.analyze_market_structure(
            daily,
            ohlcv_4h=h4,
            ohlcv_1h=h1,
            asset_type=asset_type,
            ohlcv_15m=m15,
            btc_bullish=btc_bullish,
        )

        hv_source = m15 if (m15 and len(m15) >= 22) else (h1 if (h1 and len(h1) >= 22) else daily)
        hv_info = _evaluate_high_volume_candle(hv_source, price)

        market_tag = {
            "crypto": "🪙 Crypto",
            "stock": "📈 Stocks / ETFs",
            "forex": "💱 Forex / Metals",
            "index": "🏦 Indices",
        }.get(asset_type, "📊 Market")
        venue_tag = "BingX / Binance" if asset_type == "crypto" else "Market Feed"
        details = (signal or {}).get("details", {}) or {}
        sig_score = int((signal or {}).get("score", 0))

        if direction == "LONG" and _passes_strict_filters(signal, details, hv_info, manual=manual):
            if not manual:
                if _is_duplicate_active_position(resolved):
                    return False, signal
                if direction_counts is not None:
                    if direction_counts.get("TOTAL", 0) >= MAX_SAME_DIRECTION_PER_SCAN:
                        return False, signal
                    if asset_type == "crypto" and direction_counts.get("CRYPTO", 0) >= MAX_CRYPTO_PER_SCAN:
                        return False, signal
                    if asset_type in ("stock", "forex", "index") and direction_counts.get("EQUITY_FX", 0) >= MAX_STOCKS_PER_SCAN:
                        return False, signal

            key = resolved.split("/")[0]
            now_ts = time.time()
            with cache_lock:
                last_sent = _sent_signals_cache.get(key, 0)
                if not manual and (now_ts - last_sent) < SIGNAL_COOLDOWN_SECONDS:
                    return False, signal

            d = decimals_for(price)
            tps = list(signal.get("take_profits", []))
            while len(tps) < 3:
                tps.append(0)
            rr_tp1 = _calc_rr(
                signal.get("entry_low"),
                signal.get("entry_high"),
                signal.get("stop_loss"),
                tps[0],
            )
            rr_tp2 = _calc_rr(
                signal.get("entry_low"),
                signal.get("entry_high"),
                signal.get("stop_loss"),
                tps[1],
            )

            extra_block = ""
            if asset_type == "crypto":
                extra_block = (
                    "🪙 <b>CRYPTO ONLY:</b> OI: N/A | Funding: N/A | Long/Short: N/A | Spot Flow: N/A\n"
                )
            elif asset_type == "forex":
                extra_block = (
                    "💱 <b>FOREX:</b> Strong/Weak Pair Check | News Risk: Check Calendar\n"
                )
            elif asset_type == "stock":
                extra_block = (
                    f"📈 <b>STOCK / ETF:</b> RVOL <code>{details.get('rvol', 1.0)}x</code> | Earnings/News: Check Filter\n"
                )
            elif asset_type == "index":
                extra_block = (
                    "🏦 <b>INDEX:</b> Breadth / Structure Check | Macro Risk: Check Events\n"
                )

            hv_line = ""
            if hv_info.get("has_hv"):
                hv_line = (
                    f"🕯️ <b>HV Candle ({hv_info['hv_ratio']}x):</b> "
                    f"<code>{format_num(hv_info['zone_low'], d)} - {format_num(hv_info['zone_high'], d)}</code> "
                    f"(<code>{hv_info['status']}</code>)\n"
                )

            msg = (
                "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "🔥 <b>BEST PRE-MOVE SETUP</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"📊 <b>Asset:</b> <code>{resolved}</code>\n"
                f"🏷️ <b>Market:</b> {market_tag} | 🏦 <b>Venue:</b> {venue_tag}\n"
                f"💰 <b>Current Price:</b> <code>{format_num(price, d)}</code>\n"
                f"⭐ <b>Score:</b> <code>{sig_score}/100</code> ({details.get('quality', 'GOOD')})\n"
                f"📈 <b>Market Regime:</b> {details.get('regime', '🟢 BULLISH')}\n"
                f"1D: <code>{details.get('tf_1d', 'N/A')}</code> | 4H: <code>{details.get('tf_4h', 'N/A')}</code> | "
                f"1H: <code>{details.get('tf_1h', 'N/A')}</code> | 15M: <code>{details.get('tf_15m', 'N/A')}</code>\n"
                f"📊 <b>Mode:</b> <code>{details.get('entry_mode', 'PULLBACK')}</code> | "
                f"📊 <b>Volume:</b> <code>{details.get('volume_label', 'Normal')}</code>\n"
                f"{hv_line}"
                f"{extra_block}"
                f"💧 <b>Liquidity Pool:</b> <code>{format_num(details.get('liquidity_pool'), d)}</code> | "
                f"🏦 <b>Support:</b> <code>{format_num(details.get('support'), d)}</code> | "
                f"🚧 <b>Resistance:</b> <code>{format_num(details.get('resistance'), d)}</code>\n\n"
                f"🟢 <b>Entry Zone:</b> <code>{format_num(signal.get('entry_low'), d)} - {format_num(signal.get('entry_high'), d)}</code>\n"
                f"🛑 <b>Stop Loss:</b> <code>{format_num(signal.get('stop_loss'), d)}</code> (Risk <code>{details.get('risk_pct', 0)}%</code>)\n"
                f"🎯 <b>TP1:</b> <code>{format_num(tps[0], d)}</code> ({rr_tp1})\n"
                f"🎯 <b>TP2:</b> <code>{format_num(tps[1], d)}</code> ({rr_tp2})\n"
                f"🎯 <b>TP3:</b> <code>{format_num(tps[2], d)}</code>\n"
                f"📐 <b>Position Size (1% Risk):</b> <code>{details.get('position_size_units', 'N/A')}</code> units\n\n"
                f"🧠 <b>SETUP REASON:</b>\n<code>{signal.get('reason', '')} | HV={hv_info.get('status')}</code>\n"
                f"⚠️ <b>INVALIDATION:</b> إغلاق شمعة واضح أسفل <code>{format_num(signal.get('stop_loss'), d)}</code> أو كسر الدعم؛ خفّف/أمّن عند كسر دعم أو متوسط صاعد."
            )
            sent = tg_send(msg, chat_id)
            if sent:
                _inc_stat("signals_sent", 1)
                with cache_lock:
                    _sent_signals_cache[key] = now_ts
                save_tracked_position(signal, symbol_raw, resolved)
                if not manual and direction_counts is not None:
                    direction_counts["TOTAL"] = direction_counts.get("TOTAL", 0) + 1
                    if asset_type == "crypto":
                        direction_counts["CRYPTO"] = direction_counts.get("CRYPTO", 0) + 1
                    else:
                        direction_counts["EQUITY_FX"] = direction_counts.get("EQUITY_FX", 0) + 1
            return sent, signal

        if manual:
            reason = (
                signal.get("reason", "WAIT — NO TRADE")
                if signal
                else "WAIT — NO TRADE"
            )
            l_d = ((details.get("diagnostics") or {}).get("LONG") or {})
            diag_text = (
                f"• المرشح: {details.get('best_candidate', 'PRE-MOVE')}\n"
                f"• Regime: {l_d.get('1m', 'N/A')}\n"
                f"• 1D/4H: {l_d.get('1w', 'N/A')}\n"
                f"• 1H/Vol: {l_d.get('1d', 'N/A')}\n"
                f"• 15m: {l_d.get('15m', 'N/A')}\n"
                f"• HV Candle: {hv_info.get('note')}"
            )
            tg_send(
                f"⚪ <code>{resolved}</code>\n"
                f"<code>{reason}</code>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "🔒 تم تفعيل منع مطاردة الـ Pump والرفض الصارم.\n"
                "النظام يبحث عن مرحلة التجميع أو الاختراق + إعادة الاختبار.\n\n"
                f"📋 <b>تفاصيل الفحص:</b>\n<code>{diag_text}</code>",
                chat_id,
            )
        return False, signal
    except Exception as exc:
        _inc_stat("errors", 1)
        logger.exception("Analyze %s error: %s", symbol_raw, exc)
        if manual:
            tg_send(f"❌ حدث خطأ مؤقت أثناء تحليل <code>{symbol_raw}</code>.", chat_id)
        return False, None


def run_full_scan(chat_id=None):
    if not scan_lock.acquire(blocking=False):
        if chat_id:
            tg_send("⏳ يوجد فحص PRE-MOVE قيد التشغيل حاليًا.", chat_id)
        return
    try:
        monitor_tracked_positions(chat_id=chat_id)
        btc_bullish = get_btc_bullish_status(force=True)
        macro_info = get_macro_long_regime(force=True)
        if chat_id:
            tg_send(
                "🔥 جارٍ فحص الأسواق عبر MULTI-MARKET PRE-MOVE SCANNER...\n"
                f"{macro_info.get('summary', '')}",
                chat_id,
            )
        symbols = get_full_market_universe()
        found = 0
        direction_counts = {"TOTAL": 0, "CRYPTO": 0, "EQUITY_FX": 0}
        for sym in symbols:
            try:
                ok, _ = analyze_symbol(
                    sym,
                    chat_id=None,
                    manual=False,
                    direction_counts=direction_counts,
                    btc_bullish=btc_bullish,
                )
                if ok:
                    found += 1
            except Exception as exc:
                _inc_stat("errors", 1)
                logger.debug("Scan skip %s: %s", sym, exc)
            time.sleep(0.08)

        with stats_lock:
            stats_snap = dict(scan_stats)
        logger.info(
            "PRE-MOVE scan complete: total=%s, found=%s, stats=%s",
            len(symbols),
            found,
            stats_snap,
        )
        if chat_id:
            tg_send(
                f"✅ انتهى فحص MULTI-MARKET PRE-MOVE.\n\n🔎 الأصول المفحوصة: {len(symbols)}\n🔥 فرص جاهزة: {found}",
                chat_id,
            )
    except Exception as exc:
        _inc_stat("errors", 1)
        logger.exception("Full scan error: %s", exc)
        if chat_id:
            tg_send("❌ حدث خطأ أثناء الفحص.", chat_id)
    finally:
        scan_lock.release()


def background_auto_scheduler():
    time.sleep(25)
    while True:
        try:
            if TELEGRAM_CHAT_ID:
                logger.info("PRE-MOVE scheduler starting cycle")
                run_full_scan()
                logger.info("PRE-MOVE scheduler finished cycle")
            else:
                logger.warning("PRE-MOVE scheduler skipped: TELEGRAM_CHAT_ID is empty")
        except Exception as exc:
            logger.exception("Scheduler error: %s", exc)
        time.sleep(SCAN_INTERVAL_SECONDS)


HELP_TEXT = (
    "🔥 MULTI-MARKET PRE-MOVE SCANNER\n━━━━━━━━━━━━━━━━━━\n\n"
    "🎯 الهدف: رصد التجميع / الانضغاط / الاختراق وإعادة الاختبار قبل الـ Pump\n"
    "🧭 الأسواق: Crypto + Forex + Stocks/ETFs + Indices\n"
    "📌 أرسل BTC أو ETH أو SOXS أو SPY أو EURUSD أو ^GSPC\n"
    "🔍 أرسل /scan لفحص الأسواق ومتابعة الصفقات.\n"
    "🌐 أرسل /regime لملخص حالة السوق للقيادات.\n"
    "🛡️ أرسل /positions لعرض الصفقات المتابعة، أو /clearpos لمسحها.\n"
    "📌 Signal Only — لا يتم تنفيذ أي أمر تلقائيًا."
)


def handle_update(data):
    try:
        message = data.get("message") or data.get("edited_message")
        if not message:
            return
        chat_id = message.get("chat", {}).get("id")
        text = (message.get("text") or "").strip()
        if not chat_id or not text:
            return
        if ALLOWED_CHAT_IDS and str(chat_id) not in ALLOWED_CHAT_IDS:
            return
        parts = text.split()
        cmd = parts[0].split("@")[0].lower()
        if cmd in ("/start", "/help"):
            tg_send(HELP_TEXT, chat_id)
        elif cmd == "/regime":
            info = get_macro_long_regime(force=True)
            tg_send(
                f"🔥 جاهزية السوق (PRE-MOVE)\n━━━━━━━━━━━━━━━━━━\n{info['summary']}",
                chat_id,
            )
        elif cmd in ("/scan", "/gainers"):
            threading.Thread(
                target=run_full_scan, args=(chat_id,), daemon=True
            ).start()
        elif cmd == "/positions":
            pos_list = get_active_positions()
            if not pos_list:
                tg_send("📭 لا توجد صفقات نشطة حالياً.", chat_id)
            else:
                lines = ["🔥 الصفقات النشطة (PRE-MOVE):\n"]
                for p in pos_list:
                    d = decimals_for(p["entry_price"])
                    lines.append(
                        f"• {p['resolved']} (LONG) | دخول: {format_num(p['entry_price'], d)} | "
                        f"TP1: {format_num(p['tp1'], d)} | TP2: {format_num(p['tp2'], d)} | "
                        f"حالة: {p['last_action']}"
                    )
                tg_send("\n".join(lines), chat_id)
        elif cmd == "/clearpos":
            clear_tracked_positions()
            tg_send("🧹 تم مسح قائمة الصفقات المتابعة.", chat_id)
        else:
            analyze_symbol(parts[0], chat_id=chat_id, manual=True)
    except Exception:
        logger.exception("handle_update error")


@app.route("/")
def index():
    with stats_lock:
        stats_snap = dict(scan_stats)
    return jsonify(
        {
            "status": "running",
            "strategy": "MULTI_MARKET_PRE_MOVE",
            "stats": stats_snap,
        }
    )


@app.route("/health")
def health():
    return "OK", 200


@app.route("/tg-webhook", methods=["POST"])
def telegram_webhook():
    data = request.get_json(silent=True) or {}
    uid = data.get("update_id")
    with _seen_lock:
        if uid is not None and uid in _seen_updates:
            return "OK", 200
        if uid is not None:
            _seen_updates.append(uid)
    threading.Thread(target=handle_update, args=(data,), daemon=True).start()
    return "OK", 200


def bootstrap():
    db_init()
    logger.info("Bot bootstrapped with MULTI_MARKET_PRE_MOVE strategy.")
    threading.Thread(target=configure_webhook, daemon=True).start()
    threading.Thread(target=background_auto_scheduler, daemon=True).start()


bootstrap()

if __name__ == "__main__":
    app.run(
        host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), threaded=True
    )
