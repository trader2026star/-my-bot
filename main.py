import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
import warnings
from collections import deque

import ccxt
import requests
from flask import Flask, jsonify, request

from analysis import StrategyEngine

warnings.filterwarnings("ignore", category=FutureWarning)
warnings.filterwarnings("ignore", category=DeprecationWarning)
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s"
)
logger = logging.getLogger("SweepStructureAtrBot")
app = Flask(__name__)

# ------------------------------------------------------------------
# Telegram & Connection Tools
# ------------------------------------------------------------------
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

# ------------------------------------------------------------------
# Liquidity Sweep + Structure Confirmation (SMC + ATR) Configuration
# ------------------------------------------------------------------
BASE_MIN_SCORE = max(int(os.environ.get("MIN_SIGNAL_SCORE", "75")), 50)
AUTO_MIN_SCORE = max(int(os.environ.get("AUTO_MIN_SCORE", "75")), 50)
AUTO_MIN_RVOL = float(os.environ.get("AUTO_MIN_RVOL", "0.70"))
MAX_ALLOWED_RISK_PCT = min(float(os.environ.get("MAX_RISK_PCT", "3.0")), 3.0)
MAX_AUTO_RISK_PCT = min(max(float(os.environ.get("MAX_AUTO_RISK_PCT", "2.0")), 1.0), 2.0)
MAX_STOP_PCT = min(float(os.environ.get("MAX_STOP_PCT", "3.0")), 3.0)
BOT_CAPITAL = float(os.environ.get("BOT_CAPITAL", "10000.0"))
BOT_RISK_PER_TRADE = min(
    max(float(os.environ.get("BOT_RISK_PER_TRADE", "0.015")), 0.01), 0.02
)
MIN_24H_VOLUME_USD = float(os.environ.get("MIN_24H_VOLUME_USD", "50000000"))
MAX_FUNDING_RATE_8H = float(os.environ.get("MAX_FUNDING_RATE_8H", "0.001"))

engine = StrategyEngine(
    capital=BOT_CAPITAL,
    risk_per_trade=BOT_RISK_PER_TRADE,
    min_score=BASE_MIN_SCORE,
    max_stop_pct=MAX_STOP_PCT,
    auto_min_score=AUTO_MIN_SCORE,
    max_auto_risk_pct=MAX_AUTO_RISK_PCT,
)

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
_volume_24h_cache = {}
OHLCV_CACHE_TTL_SECONDS = int(os.environ.get("OHLCV_CACHE_TTL_SECONDS", "30"))

SIGNAL_COOLDOWN_SECONDS = int(os.environ.get("SIGNAL_COOLDOWN_SECONDS", "7200"))
LIMIT_ORDER_EXPIRY_SECONDS = 4 * 3600  # 4 hours limit order expiry
MAX_TOTAL_SIGNALS_PER_SCAN = 3
MAX_PER_DIRECTION_PER_SCAN = 2
MAX_AUTO_SCAN_SYMBOLS = int(os.environ.get("MAX_AUTO_SCAN_SYMBOLS", "120"))
MAX_MANUAL_SCAN_SYMBOLS = int(os.environ.get("MAX_MANUAL_SCAN_SYMBOLS", "160"))
MAX_POSITIONS_PER_SYMBOL = 3
MAX_TRACKED_POSITIONS = 12
POSITION_TTL_SECONDS = 86400 * 7
SCAN_INTERVAL_SECONDS = int(os.environ.get("SCAN_INTERVAL_SECONDS", "900"))

EXCLUDED_CRYPTO_PREFIXES = ("NCSK",)
EXCLUDED_CRYPTO_SUFFIXES = ("2USD", "2CHF", "2EUR", "2GBP", "2JPY")

LEAD_CRYPTO_SYMBOLS = [
    "BTC/USDT:USDT",
    "ETH/USDT:USDT",
    "SOL/USDT:USDT",
    "SUI/USDT:USDT",
]

PRIORITY_SYMBOLS = [
    "BTC/USDT:USDT",
    "ETH/USDT:USDT",
    "SOL/USDT:USDT",
    "BNB/USDT:USDT",
    "XRP/USDT:USDT",
    "SUI/USDT:USDT",
    "LINK/USDT:USDT",
    "AAVE/USDT:USDT",
    "ADA/USDT:USDT",
    "LTC/USDT:USDT",
    "NEAR/USDT:USDT",
    "RENDER/USDT:USDT",
    "TAO/USDT:USDT",
    "DOGE/USDT:USDT",
    "PEPE/USDT:USDT",
    "WLD/USDT:USDT",
    "ONDO/USDT:USDT",
    "PENDLE/USDT:USDT",
    "INJ/USDT:USDT",
    "TIA/USDT:USDT",
    "AVAX/USDT:USDT",
    "TRX/USDT:USDT",
    "TON/USDT:USDT",
    "ARB/USDT:USDT",
    "OP/USDT:USDT",
    "SEI/USDT:USDT",
    "KAS/USDT:USDT",
]


def _extract_base_symbol(symbol):
    up = str(symbol or "").strip().upper()
    base = up.split(":")[0].split("/")[0]
    if base.endswith("USDT") and len(base) > 4:
        base = base[:-4]
    return base


def _is_excluded_crypto(symbol):
    base = _extract_base_symbol(symbol)
    if any(base.startswith(p) for p in EXCLUDED_CRYPTO_PREFIXES):
        return True
    if base.startswith("NC") and any(base.endswith(s) for s in EXCLUDED_CRYPTO_SUFFIXES):
        return True
    return False


def _passes_strategy_filters(direction, signal, details, manual=False):
    if direction not in ("LONG", "SHORT") or not signal or not details:
        return False
    try:
        score = int(signal.get("score") or 0)
    except Exception:
        score = 0

    req_score = BASE_MIN_SCORE if manual else AUTO_MIN_SCORE
    if score < req_score:
        return False

    try:
        stop_pct = float(details.get("risk_pct") or 0.0)
    except Exception:
        stop_pct = 999.0
    if stop_pct <= 0 or stop_pct > MAX_STOP_PCT:
        return False

    return True


def _is_signal_stale_by_live_price(direction, live_price, signal):
    try:
        lp = float(live_price or 0.0)
        if lp <= 0:
            return False
        sl = float(signal.get("stop_loss") or 0.0)
        if direction == "LONG" and sl > 0 and lp <= sl:
            return True
        if direction == "SHORT" and sl > 0 and lp >= sl:
            return True
        return False
    except Exception:
        return False


def _inc_stat(key, delta=1):
    with stats_lock:
        scan_stats[key] = scan_stats.get(key, 0) + delta


def _db():
    db_dir = os.path.dirname(DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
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


def _set_state_kv(key, value):
    try:
        db_query(
            "INSERT OR REPLACE INTO bot_state (key, value) VALUES (?, ?)",
            (key, json.dumps(value, ensure_ascii=False)),
        )
    except Exception as exc:
        logger.debug("set_state_kv error for %s: %s", key, exc)


def _get_state_kv(key, default=None):
    try:
        row = db_query("SELECT value FROM bot_state WHERE key = ?", (key,), one=True)
        if not row:
            return default
        return json.loads(row["value"])
    except Exception:
        return default


def _ensure_position_columns():
    try:
        cols = db_query("PRAGMA table_info(tracked_positions)")
        col_names = {c["name"] for c in cols}
        if "tp4" not in col_names:
            db_query("ALTER TABLE tracked_positions ADD COLUMN tp4 REAL DEFAULT 0.0")
        if "filter_path" not in col_names:
            db_query("ALTER TABLE tracked_positions ADD COLUMN filter_path TEXT DEFAULT ''")
        if "r_result" not in col_names:
            db_query("ALTER TABLE tracked_positions ADD COLUMN r_result REAL DEFAULT 0.0")
    except Exception as exc:
        logger.debug("ensure columns note: %s", exc)


def db_init():
    try:
        db_query(
            "CREATE TABLE IF NOT EXISTS bot_state (key TEXT PRIMARY KEY, value TEXT)"
        )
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
                tp4 REAL DEFAULT 0.0,
                filter_path TEXT DEFAULT '',
                r_result REAL DEFAULT 0.0,
                last_action TEXT DEFAULT 'NEW',
                created_ts REAL NOT NULL,
                updated_ts REAL NOT NULL
            )
            """
        )
        db_query(
            """
            CREATE TABLE IF NOT EXISTS trade_journal (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                signal_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                direction TEXT NOT NULL,
                filter_path TEXT NOT NULL,
                r_result REAL NOT NULL,
                outcome TEXT NOT NULL,
                closed_ts REAL NOT NULL
            )
            """
        )
        _ensure_position_columns()
    except Exception as exc:
        logger.error("DB init error: %s", exc)


def record_trade_outcome(signal_id, symbol, direction, filter_path, r_result, outcome):
    try:
        db_query(
            """
            INSERT INTO trade_journal
            (signal_id, symbol, direction, filter_path, r_result, outcome, closed_ts)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(signal_id or ""),
                str(symbol or ""),
                str(direction or ""),
                str(filter_path or "SWEEP->RECLAIM->STRUCT"),
                round(float(r_result or 0.0), 2),
                str(outcome or ""),
                time.time(),
            ),
        )
    except Exception as exc:
        logger.debug("record_trade_outcome error: %s", exc)


def get_journal_summary(limit=30):
    try:
        rows = db_query(
            "SELECT * FROM trade_journal ORDER BY id DESC LIMIT ?", (int(limit),)
        )
        items = [dict(r) for r in rows]
        total = len(items)
        if total == 0:
            return {
                "count": 0,
                "win_rate": 0.0,
                "avg_r": 0.0,
                "review_needed": False,
                "items": [],
            }
        wins = sum(1 for x in items if float(x.get("r_result") or 0.0) > 0)
        avg_r = sum(float(x.get("r_result") or 0.0) for x in items) / total
        win_rate = (wins / total) * 100.0
        review_needed = total >= 30 and (win_rate <= 35.0 or avg_r <= 0.0)
        return {
            "count": total,
            "win_rate": round(win_rate, 1),
            "avg_r": round(avg_r, 2),
            "review_needed": review_needed,
            "items": items,
        }
    except Exception:
        return {
            "count": 0,
            "win_rate": 0.0,
            "avg_r": 0.0,
            "review_needed": False,
            "items": [],
        }


def _sync_positions_snapshot():
    try:
        rows = db_query("SELECT * FROM tracked_positions ORDER BY created_ts DESC")
        _set_state_kv("positions_snapshot", [dict(r) for r in rows])
    except Exception:
        pass


def _invalidate_positions_cache():
    with cache_lock:
        _active_pos_cache["ts"] = 0.0
    _sync_positions_snapshot()


def save_tracked_position(signal, symbol_raw, resolved):
    try:
        tps = list(signal.get("take_profits") or [])
        while len(tps) < 4:
            tps.append(0.0)
        tp3_v = float(tps[2] or 0.0)
        tp4_v = float(signal.get("tp4") or tps[3] or tp3_v)
        entry_price = float(signal.get("entry_price") or 0.0)
        direction = str(signal.get("direction") or "LONG").upper()
        filter_path = str(signal.get("filter_path") or "SWEEP->RECLAIM->STRUCT")
        now_ts = time.time()
        sig_id = str(signal.get("signal_id") or uuid.uuid4().hex[:16])

        # Enforce max 3 open positions per symbol
        base_sym = _extract_base_symbol(resolved)
        same_sym_rows = db_query(
            "SELECT signal_id FROM tracked_positions WHERE resolved LIKE ? ORDER BY created_ts ASC",
            (f"{base_sym}/%",),
        )
        if len(same_sym_rows) >= MAX_POSITIONS_PER_SYMBOL:
            excess = len(same_sym_rows) - MAX_POSITIONS_PER_SYMBOL + 1
            for r in same_sym_rows[:excess]:
                db_query(
                    "DELETE FROM tracked_positions WHERE signal_id = ?",
                    (r["signal_id"],),
                )

        db_query(
            """
            INSERT OR REPLACE INTO tracked_positions
            (signal_id, symbol_raw, resolved, direction, entry_price, stop_loss, tp1, tp2, tp3, tp4, filter_path, r_result, last_action, created_ts, updated_ts)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, 'LIMIT_PENDING', ?, ?)
            """,
            (
                sig_id,
                symbol_raw,
                resolved,
                direction,
                entry_price,
                float(signal.get("stop_loss") or 0.0),
                float(tps[0] or 0.0),
                float(tps[1] or 0.0),
                tp3_v,
                tp4_v,
                filter_path,
                now_ts,
                now_ts,
            ),
        )
        _invalidate_positions_cache()
    except Exception as exc:
        logger.error("save_tracked_position error: %s", exc)


def clear_tracked_positions():
    try:
        db_query("DELETE FROM tracked_positions")
        _set_state_kv("positions_snapshot", [])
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

        # Expire unexecuted limit orders after 4 hours
        expired_limits = db_query(
            "SELECT * FROM tracked_positions WHERE last_action = 'LIMIT_PENDING' AND (? - created_ts) > ?",
            (now_ts, LIMIT_ORDER_EXPIRY_SECONDS),
        )
        for row in expired_limits:
            record_trade_outcome(
                row["signal_id"],
                row["resolved"],
                row["direction"],
                row["filter_path"] or "SWEEP->RECLAIM->STRUCT",
                0.0,
                "LIMIT_EXPIRED_4H",
            )
            db_query(
                "DELETE FROM tracked_positions WHERE signal_id = ?",
                (row["signal_id"],),
            )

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


def _count_symbol_positions(resolved):
    base_sym = _extract_base_symbol(resolved)
    return sum(
        1
        for pos in get_active_positions()
        if _extract_base_symbol(pos.get("resolved")) == base_sym
    )


def ex_call(fn, *args, **kwargs):
    with exchange_lock:
        return fn(*args, **kwargs)


def fetch_live_price(symbol_raw, fallback_price=0.0):
    try:
        base = _extract_base_symbol(symbol_raw)
        if not base:
            return float(fallback_price or 0.0)
        for c_sym in (f"{base}/USDT:USDT", f"{base}/USDT"):
            try:
                t = ex_call(bingx.fetch_ticker, c_sym)
                if isinstance(t, dict):
                    px = float(
                        t.get("last")
                        or t.get("close")
                        or t.get("mark")
                        or 0.0
                    )
                    if px > 0:
                        return px
            except Exception:
                continue
    except Exception:
        pass
    return float(fallback_price or 0.0)


def fetch_market_metrics(symbol_raw):
    """Returns (volume_24h_usd, funding_rate_8h) when available."""
    vol_24h = None
    funding = None
    try:
        base = _extract_base_symbol(symbol_raw)
        if not base:
            return None, None
        c_sym = f"{base}/USDT:USDT"
        now_ts = time.time()
        with cache_lock:
            cached = _volume_24h_cache.get(c_sym)
            if cached and (now_ts - cached["ts"]) < 300:
                return cached["vol_24h"], cached["funding"]
        try:
            t = ex_call(bingx.fetch_ticker, c_sym)
            if isinstance(t, dict):
                q_vol = t.get("quoteVolume")
                if q_vol is not None and float(q_vol) > 0:
                    vol_24h = float(q_vol)
        except Exception:
            pass
        try:
            if hasattr(bingx, "fetch_funding_rate"):
                fr = ex_call(bingx.fetch_funding_rate, c_sym)
                if isinstance(fr, dict) and fr.get("fundingRate") is not None:
                    funding = float(fr["fundingRate"])
        except Exception:
            pass
        with cache_lock:
            _volume_24h_cache[c_sym] = {
                "vol_24h": vol_24h,
                "funding": funding,
                "ts": now_ts,
            }
    except Exception:
        pass
    return vol_24h, funding


def _prioritize_universe(symbols, hot_symbols=None):
    seen = set()
    ordered = []
    for p in PRIORITY_SYMBOLS:
        if p in symbols and p not in seen:
            ordered.append(p)
            seen.add(p)
    if hot_symbols:
        for h in hot_symbols:
            if h in symbols and h not in seen:
                ordered.append(h)
                seen.add(h)
    for s in symbols:
        if s not in seen:
            ordered.append(s)
            seen.add(s)
    return ordered


def _get_hot_crypto_symbols(valid_crypto):
    hot = []
    try:
        tickers = ex_call(bingx.fetch_tickers)
        if isinstance(tickers, dict):
            scored = []
            valid_set = set(valid_crypto)
            for sym, t in tickers.items():
                if sym not in valid_set or _is_excluded_crypto(sym):
                    continue
                q_vol = float(t.get("quoteVolume") or 0.0)
                if q_vol < MIN_24H_VOLUME_USD:
                    continue
                bid = float(t.get("bid") or 0.0)
                ask = float(t.get("ask") or 0.0)
                last = float(t.get("last") or t.get("close") or 0.0)
                if bid > 0 and ask > 0 and last > 0:
                    spread_pct = ((ask - bid) / last) * 100.0
                    if spread_pct > 0.35:
                        continue
                chg = abs(float(t.get("percentage") or 0.0))
                if chg > 45.0:
                    continue
                scored.append((min(q_vol / 1e7, 80.0) + chg * 5.0, sym))
            scored.sort(key=lambda x: x[0], reverse=True)
            hot = [sym for _, sym in scored[:80]]
    except Exception as exc:
        logger.debug("Hot tickers rank fallback: %s", exc)
    return hot


def get_full_market_universe(auto_scan=False, manual_scan=False):
    global _all_markets_cache, _markets_cache_time
    try:
        with cache_lock:
            cached = list(_all_markets_cache)
            age = time.time() - _markets_cache_time
            if not cached or age > 1800:
                cached = []
        if not cached:
            crypto = []
            try:
                markets = ex_call(bingx.load_markets, True)
                for symbol, market in markets.items():
                    if not market.get("swap") or not market.get("active", True):
                        continue
                    if market.get("quote") == "USDT" and market.get("settle") == "USDT":
                        if not _is_excluded_crypto(symbol):
                            crypto.append(symbol)
            except Exception as exc:
                logger.warning("load_markets fallback: %s", exc)
                crypto = [s for s in PRIORITY_SYMBOLS if "/USDT:USDT" in s]

            hot_syms = _get_hot_crypto_symbols(crypto)
            merged = sorted(set(crypto))
            cached = _prioritize_universe(merged, hot_symbols=hot_syms) or [
                s for s in PRIORITY_SYMBOLS if "/USDT:USDT" in s
            ]
            with cache_lock:
                _all_markets_cache = cached
                _markets_cache_time = time.time()

        if auto_scan and len(cached) > MAX_AUTO_SCAN_SYMBOLS:
            return cached[:MAX_AUTO_SCAN_SYMBOLS]
        if manual_scan and len(cached) > MAX_MANUAL_SCAN_SYMBOLS:
            return cached[:MAX_MANUAL_SCAN_SYMBOLS]
        return cached
    except Exception as exc:
        logger.error("Market universe error: %s", exc)
        return [s for s in PRIORITY_SYMBOLS if "/USDT:USDT" in s]


def clean_symbol_input(raw):
    s = str(raw or "").strip().upper().replace(" ", "")
    return s if len(s) >= 2 else None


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


def fetch_ohlcv(symbol_raw, timeframe, limit=220, use_cache=True):
    try:
        sym = clean_symbol_input(symbol_raw)
        if not sym:
            return None, None, "unknown"

        cache_key = f"{sym}:{timeframe}:{limit}"
        if use_cache:
            cached = _get_cached_ohlcv(cache_key)
            if cached is not None:
                return cached

        base = _extract_base_symbol(sym)
        min_bars = 8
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
            time.sleep(0.015)
    except Exception as exc:
        logger.debug("Safe fetch_ohlcv warning for %s: %s", symbol_raw, exc)
    return None, None, "unknown"


def _safe_secondary_tf(symbol_raw, tf, limit, use_cache):
    try:
        _, bars, _ = fetch_ohlcv(symbol_raw, tf, limit, use_cache=use_cache)
        return bars if bars and len(bars) >= 8 else None
    except Exception:
        return None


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
        payload = {
            "chat_id": target,
            "text": clean_msg,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        response = _http_session.post(url, json=payload, timeout=15)
        if response.ok:
            return True

        if response.status_code == 429:
            retry_after = 0.0
            try:
                err_json = response.json()
                retry_after = float(
                    (err_json.get("parameters") or {}).get("retry_after") or 0.0
                )
            except Exception:
                retry_after = 0.0
            if 0 < retry_after <= 15.0:
                time.sleep(retry_after + 0.5)
                retry_resp = _http_session.post(url, json=payload, timeout=15)
                if retry_resp.ok:
                    return True
            logger.error("Telegram send failed: 429 %s", response.text[:300])
            return False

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


def _simple_trend_label(bars, tf_name):
    try:
        df = engine._closed_df(engine.prepare_dataframe(bars))
        if df is None or len(df) < 5:
            return f"{tf_name}: NEUTRAL"
        c = float(df["close"].iloc[-1])
        ema50 = float(engine.calculate_ema(df["close"], min(50, len(df))).iloc[-1])
        ema200 = float(engine.calculate_ema(df["close"], min(200, len(df))).iloc[-1])
        if ema50 > ema200 and c >= ema200 * 0.99:
            return f"{tf_name}: BULLISH (EMA50>EMA200)"
        if ema50 < ema200 and c <= ema200 * 1.01:
            return f"{tf_name}: BEARISH (EMA50<EMA200)"
        return f"{tf_name}: NEUTRAL"
    except Exception:
        return f"{tf_name}: NEUTRAL"


def get_btc_bullish_status(force=False):
    now_ts = time.time()
    with cache_lock:
        if not force and (now_ts - _btc_regime_cache["ts"]) < 900:
            return bool(_btc_regime_cache["bullish"])
    try:
        _, h4_bars, _ = fetch_ohlcv("BTC/USDT:USDT", "4h", 220, use_cache=not force)
        if not h4_bars or len(h4_bars) < 8:
            return True
        lbl = _simple_trend_label(h4_bars, "4H")
        is_bull = "BEARISH" not in lbl
        with cache_lock:
            _btc_regime_cache["bullish"] = is_bull
            _btc_regime_cache["ts"] = now_ts
        return is_bull
    except Exception:
        return True


def get_btc_closes(force=False):
    try:
        _, h4_bars, _ = fetch_ohlcv("BTC/USDT:USDT", "4h", 220, use_cache=not force)
        if not h4_bars or len(h4_bars) < 8:
            return None
        df_b = engine._closed_df(engine.prepare_dataframe(h4_bars))
        if df_b is None or len(df_b) < 6:
            return None
        return [float(x) for x in df_b["close"].tolist() if float(x) > 0]
    except Exception:
        return None


def get_macro_long_regime(force=False):
    ready_count = 0
    lines = []

    for sym in LEAD_CRYPTO_SYMBOLS:
        try:
            resolved, h4_bars, _ = fetch_ohlcv(sym, "4h", 220, use_cache=not force)
            h1_bars = _safe_secondary_tf(sym, "1h", 150, not force)
            if not resolved or not h4_bars or len(h4_bars) < 8:
                continue
            h4_lbl = _simple_trend_label(h4_bars, "4H")
            h1_lbl = _simple_trend_label(h1_bars, "1H") if h1_bars else "1H: NEUTRAL"
            short_name = _extract_base_symbol(resolved)
            if "BULLISH" in h4_lbl:
                icon = "🟢"
                ready_count += 1
            elif "BEARISH" in h4_lbl:
                icon = "🔴"
            else:
                icon = "🟡"
            lines.append(f"{icon} {short_name}: {h4_lbl} / {h1_lbl}")
        except Exception:
            continue

    title = "⚡ MY EXPERT - LIQUIDITY SWEEP + BOS/CHoCH + ATR — 4H BIAS"
    summary = (
        f"{title}\n" + "\n".join(lines)
        if lines
        else f"{title}\nبيانات العملات غير كافية حالياً"
    )
    return {"summary": summary, "ready_count": ready_count}


def _build_leaders_diagnostics(btc_bullish=True):
    btc_closes = get_btc_closes(force=False)
    lines = []
    for sym in LEAD_CRYPTO_SYMBOLS:
        try:
            resolved, h4, asset_type = fetch_ohlcv(sym, "4h", 220, use_cache=True)
            if not resolved or not h4 or len(h4) < 8:
                continue
            daily = _safe_secondary_tf(sym, "1d", 100, True)
            h1 = _safe_secondary_tf(sym, "1h", 150, True)
            m15 = _safe_secondary_tf(sym, "15m", 120, True)
            vol_24h, funding = fetch_market_metrics(resolved)
            _, _, sig = engine.analyze_multi_timeframe(
                ohlcv_daily=daily,
                ohlcv_4h=h4,
                ohlcv_1h=h1,
                ohlcv_15m=m15,
                asset_type=asset_type,
                btc_bullish=btc_bullish,
                btc_closes=btc_closes,
                funding_rate=funding,
                volume_24h_usd=vol_24h,
            )
            det = (sig or {}).get("details") or {}
            rvol = det.get("rvol", "N/A")
            cand = det.get("best_candidate", "SWEEP-BOS-CHOCH-ATR")
            reason = str((sig or {}).get("reason") or "")
            short_reason = (
                reason.split("(")[-1].split(")")[0]
                if "(" in reason and ")" in reason
                else reason[:50]
            )
            lines.append(
                f"• {_extract_base_symbol(resolved)}: {cand} | {rvol}x | {short_reason}"
            )
        except Exception:
            continue
    return (
        "\n".join(lines)
        if lines
        else "• لا تتوفر قراءة إضافية للعملات القيادية حالياً."
    )


def decimals_for(price):
    try:
        price = float(price)
        if price <= 0:
            return 4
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
            m15 = _safe_secondary_tf(pos["symbol_raw"], "15m", 60, False)
            _, h4, _ = fetch_ohlcv(pos["symbol_raw"], "4h", 60, use_cache=False)
            fallback_p = (
                float(m15[-1][4]) if m15 else (float(h4[-1][4]) if h4 else 0.0)
            )
            current_price = fetch_live_price(pos["symbol_raw"], fallback_price=fallback_p)
            if current_price <= 0:
                continue

            side = str(pos.get("direction") or "LONG").upper()
            entry_px = float(pos.get("entry_price") or 0.0)
            last_act = str(pos.get("last_action") or "LIMIT_PENDING")

            # Check if limit order got filled
            if last_act == "LIMIT_PENDING" and entry_px > 0:
                filled = (side == "LONG" and current_price <= entry_px) or (
                    side == "SHORT" and current_price >= entry_px
                )
                if filled:
                    db_query(
                        "UPDATE tracked_positions SET last_action = 'ACTIVE', updated_ts = ? WHERE signal_id = ?",
                        (time.time(), pos["signal_id"]),
                    )
                    _invalidate_positions_cache()
                    last_act = "ACTIVE"

            tp4_val = float(pos.get("tp4") or pos.get("tp3") or 0.0)
            tps = [pos["tp1"], pos["tp2"], pos["tp3"], tp4_val]
            res = engine.evaluate_open_position(
                direction=side,
                entry_price=entry_px,
                stop_loss=pos["stop_loss"],
                take_profits=tps,
                current_price=current_price,
                candles_15m=m15,
            )
            action = res.get("action", "HOLD")
            if action == "HOLD" or action == last_act:
                continue

            new_sl = float(pos["stop_loss"])
            if float(res.get("new_stop_loss") or 0.0) > 0:
                new_sl = float(res["new_stop_loss"])
            elif action == "TP1_REACHED" and entry_px > 0:
                new_sl = entry_px

            r_val = float(res.get("r_result") or 0.0)
            d = decimals_for(current_price)
            msg = (
                "🛡️ <b>متابعة صفقة — SWEEP + BOS/CHoCH + ATR</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"💎 <b>الأصل:</b> <code>{pos['resolved']}</code> ({side})\n"
                f"💵 <b>السعر اللحظي:</b> <code>{format_num(current_price, d)}</code>\n"
                f"📍 <b>سعر الحد (Limit):</b> <code>{format_num(entry_px, d)}</code>\n"
                f"🛑 <b>الوقف المحدّث:</b> <code>{format_num(new_sl, d)}</code>\n"
                f"🎯 <b>الأهداف:</b> +1R <code>{format_num(pos['tp1'], d)}</code> | 2R <code>{format_num(pos['tp2'], d)}</code> | 2.5R <code>{format_num(pos['tp3'], d)}</code> | 3R <code>{format_num(tp4_val, d)}</code>\n\n"
                f"{res.get('message', '')}"
            )
            target_chat = chat_id or TELEGRAM_CHAT_ID
            if tg_send(msg, target_chat):
                _inc_stat("guard_alerts_sent", 1)

            if action in ("STOP_HIT", "TP4_REACHED", "EMA20_EXIT"):
                record_trade_outcome(
                    pos["signal_id"],
                    pos["resolved"],
                    side,
                    pos.get("filter_path") or "SWEEP->RECLAIM->STRUCT",
                    r_val,
                    action,
                )
                db_query(
                    "DELETE FROM tracked_positions WHERE signal_id = ?",
                    (pos["signal_id"],),
                )
            else:
                db_query(
                    "UPDATE tracked_positions SET stop_loss = ?, last_action = ?, r_result = ?, updated_ts = ? WHERE signal_id = ?",
                    (new_sl, action, r_val, time.time(), pos["signal_id"]),
                )
            _invalidate_positions_cache()
            time.sleep(0.1)
        except Exception as exc:
            logger.debug(
                "Monitor position error for %s: %s", pos.get("resolved"), exc
            )


def analyze_symbol(
    symbol_raw,
    chat_id=None,
    manual=False,
    direction_counts=None,
    btc_bullish=None,
    send_wait_report=True,
):
    sym_label = str(symbol_raw or "").strip() or "UNKNOWN"
    try:
        if not manual and _is_excluded_crypto(symbol_raw):
            return False, None

        use_cache = not manual
        resolved, h4, asset_type = fetch_ohlcv(
            symbol_raw, "4h", 220, use_cache=use_cache
        )
        if not resolved or not h4 or len(h4) < 8:
            if manual and send_wait_report:
                tg_send(
                    f"❌ الأصل <code>{sym_label}</code> غير متوفر حالياً على BingX Futures أو بياناته غير كافية.",
                    chat_id,
                )
            return False, None

        daily = _safe_secondary_tf(symbol_raw, "1d", 100, use_cache)
        h1 = _safe_secondary_tf(symbol_raw, "1h", 150, use_cache)
        m15 = _safe_secondary_tf(symbol_raw, "15m", 120, use_cache)

        vol_24h, funding = fetch_market_metrics(resolved)
        if not manual and vol_24h is not None and vol_24h < MIN_24H_VOLUME_USD:
            return False, None
        if not manual and funding is not None and funding > MAX_FUNDING_RATE_8H:
            return False, None

        sym_open_count = _count_symbol_positions(resolved)

        if btc_bullish is None:
            try:
                btc_bullish = get_btc_bullish_status(force=not manual)
            except Exception:
                btc_bullish = True

        btc_closes = None
        try:
            btc_closes = get_btc_closes(force=not manual)
        except Exception:
            btc_closes = None

        _inc_stat("scanned_pairs", 1)
        direction, closed_price, signal = engine.analyze_multi_timeframe(
            ohlcv_daily=daily,
            ohlcv_4h=h4,
            ohlcv_1h=h1,
            ohlcv_15m=m15,
            asset_type=asset_type,
            btc_bullish=btc_bullish,
            btc_closes=btc_closes,
            funding_rate=funding,
            volume_24h_usd=vol_24h,
        )

        live_price = fetch_live_price(resolved, fallback_price=closed_price)
        display_price = live_price if live_price > 0 else closed_price

        details = (signal or {}).get("details") or {}
        try:
            sig_score = int((signal or {}).get("score") or 0)
        except Exception:
            sig_score = 0

        if direction in ("LONG", "SHORT") and _passes_strategy_filters(
            direction, signal, details, manual=manual
        ):
            if not manual:
                if _is_signal_stale_by_live_price(direction, live_price, signal):
                    return False, signal
                if sym_open_count >= MAX_POSITIONS_PER_SYMBOL:
                    return False, signal
                if direction_counts is not None:
                    if direction_counts.get("TOTAL", 0) >= MAX_TOTAL_SIGNALS_PER_SCAN:
                        return False, signal
                    if direction_counts.get(direction, 0) >= MAX_PER_DIRECTION_PER_SCAN:
                        return False, signal

            key = f"{_extract_base_symbol(resolved)}:{direction}"
            now_ts = time.time()
            with cache_lock:
                last_sent = _sent_signals_cache.get(key, 0)
                if not manual and (now_ts - last_sent) < SIGNAL_COOLDOWN_SECONDS:
                    return False, signal

            d = decimals_for(display_price)
            tps = list(signal.get("take_profits") or [])
            while len(tps) < 4:
                tps.append(0)
            tp4_val = signal.get("tp4") or details.get("tp4") or tps[3] or tps[2]
            final_target = (
                signal.get("final_target")
                or details.get("final_target")
                or tp4_val
                or tps[2]
            )
            rr_text = (
                signal.get("rr_ratio")
                or details.get("rr_ratio")
                or _calc_rr(
                    signal.get("entry_low"),
                    signal.get("entry_high"),
                    signal.get("stop_loss"),
                    tps[1],
                )
            )
            invalidation_val = (
                signal.get("invalidation_level")
                or details.get("invalidation_level")
                or signal.get("stop_loss")
            )
            expiry_text = (
                signal.get("signal_expiry")
                or details.get("time_window")
                or "Limit 0.5*ATR (إلغاء الأمر إذا لم يُنفذ خلال 4 ساعات)"
            )
            entry_status_txt = (
                signal.get("entry_status")
                or details.get("entry_status")
                or "LIMIT_0.5ATR"
            )
            align_status_txt = (
                signal.get("alignment_status")
                or details.get("alignment_status")
                or "ALIGNED_4H"
            )
            news_status = details.get(
                "news_filter", "UNAVAILABLE (No verified live news feed configured)"
            )
            oi_status = details.get(
                "oi_status", "UNAVAILABLE (No verified live Open Interest feed configured)"
            )
            funding_txt = (
                f"{funding * 100:.4f}% (<= 0.1%)" if funding is not None else "N/A"
            )
            vol24_txt = (
                f"${vol_24h / 1e6:.1f}M (>= $50M)" if vol_24h is not None else "N/A"
            )

            dir_badge = "🟢 LONG (شراء)" if direction == "LONG" else "🔴 SHORT (بيع)"
            invalidation_txt = (
                f"إغلاق أسفل وقف 2×ATR <code>{format_num(invalidation_val, d)}</code> أو إغلاق أسفل EMA20."
                if direction == "LONG"
                else f"إغلاق أعلى وقف 2×ATR <code>{format_num(invalidation_val, d)}</code> أو إغلاق أعلى EMA20."
            )

            msg = (
                "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"⚡ <b>SWEEP + BOS/CHoCH + ATR — {dir_badge}</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"📊 <b>اسم الأصل:</b> <code>{resolved}</code>\n"
                f"🏷️ <b>السوق:</b> 🪙 Crypto Only (SMC + ATR) | 🏦 <b>المنصة:</b> BingX Futures\n"
                f"💵 <b>السعر اللحظي (Live):</b> <code>{format_num(live_price, d)}</code> | <b>إغلاق التحليل:</b> <code>{format_num(closed_price, d)}</code>\n"
                f"⭐ <b>التقييم من 100:</b> <code>{sig_score}/100</code> ({details.get('quality', 'QUALIFIED')})\n"
                f"🎯 <b>أمر الحد (0.5×ATR):</b> <code>{format_num(signal.get('entry_price'), d)}</code> | <b>الحالة:</b> <code>{entry_status_txt}</code>\n"
                f"🧭 <b>تأكيد الفلاتر:</b> <code>{details.get('tf_alignment', 'N/A')}</code>\n"
                f"🌊 <b>حالة السوق:</b> <code>{details.get('regime', 'Trend')}</code> | <code>{align_status_txt}</code>\n"
                f"💧 <b>مستوى السيولة:</b> <code>{details.get('liquidity_zone_desc', 'N/A')}</code>\n"
                f"🛑 <b>وقف الخسارة (2×ATR):</b> <code>{format_num(signal.get('stop_loss'), d)}</code> (<code>{details.get('risk_pct', 'N/A')}%</code>)\n"
                f"🥇 <b>+1R (نصف المركز + Breakeven):</b> <code>{format_num(tps[0], d)}</code>\n"
                f"🥈 <b>2R (TP2):</b> <code>{format_num(tps[1], d)}</code>\n"
                f"🥉 <b>2.5R (TP3):</b> <code>{format_num(tps[2], d)}</code>\n"
                f"🏆 <b>3R (TP4 النهائي):</b> <code>{format_num(tp4_val, d)}</code>\n"
                f"🏁 <b>الهدف النهائي:</b> <code>{format_num(final_target, d)}</code>\n"
                f"⚖️ <b>نسبة العائد إلى المخاطرة:</b> <code>{rr_text}</code>\n"
                f"⚙️ <b>الرافعة المقترحة:</b> <code>{details.get('suggested_leverage', '2x (معتدلة)')}</code>\n"
                f"⏳ <b>صلاحية الأمر / الإدارة:</b> <code>{expiry_text}</code>\n"
                f"📐 <b>Size ({details.get('effective_risk_budget_pct', 1.5)}% Risk):</b> <code>{details.get('position_size_units', 'N/A')}</code> units\n"
                f"💰 <b>سيولة 24h / Funding:</b> <code>{vol24_txt}</code> | <code>{funding_txt}</code>\n"
                f"📈 <b>بيانات Open Interest:</b> <code>{oi_status}</code>\n"
                f"📰 <b>فلتر الأخبار:</b> <code>{news_status}</code>\n\n"
                f"✅ <b>مسار الفلاتر:</b> <code>{details.get('confirmation_evidence', '')}</code>\n"
                f"🧠 <b>تفصيل التقييم:</b>\n<code>{signal.get('reason', '')}</code>\n"
                f"⚠️ <b>مستوى الإبطال:</b> <code>{format_num(invalidation_val, d)}</code> — {invalidation_txt}"
            )
            sent = tg_send(msg, chat_id)
            if sent:
                _inc_stat("signals_sent", 1)
                with cache_lock:
                    _sent_signals_cache[key] = now_ts
                save_tracked_position(signal, symbol_raw, resolved)
                if not manual and direction_counts is not None:
                    direction_counts["TOTAL"] = direction_counts.get("TOTAL", 0) + 1
                    direction_counts[direction] = direction_counts.get(direction, 0) + 1
            return sent, signal

        if manual and send_wait_report:
            reason = (signal or {}).get("reason") or "WAIT — NO TRADE"
            best_cand_str = str(
                details.get("best_candidate") or "SWEEP-BOS-CHOCH-LONG"
            )
            pref_side = "SHORT" if "SHORT" in best_cand_str.upper() else "LONG"
            diag_map = details.get("diagnostics") or {}
            dir_d = diag_map.get(pref_side) or diag_map.get("LONG") or {}
            d_live = decimals_for(display_price)
            diag_text = (
                f"• السعر اللحظي (Live): {format_num(live_price, d_live)} | إغلاق التحليل: {format_num(closed_price, d_live)}\n"
                f"• المرشح: {details.get('best_candidate', 'SWEEP-BOS-CHOCH')}\n"
                f"• الدخول/التوافق: {details.get('entry_status', 'N/A')} | {details.get('alignment_status', 'N/A')}\n"
                f"• الحالة: {dir_d.get('1m', 'N/A')}\n"
                f"• السيولة/الهيكل: {dir_d.get('1w', 'N/A')}\n"
                f"• ATR/المخاطرة: {dir_d.get('1d', 'N/A')}\n"
                f"• تأكيد الفلتر: {dir_d.get('15m', 'N/A')}"
            )
            tg_send(
                f"⚪ <code>{resolved}</code>\n"
                f"<code>{reason}</code>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"📌 MY EXPERT - SWEEP + BOS/CHoCH + ATR (Min {BASE_MIN_SCORE}/100 | Max Stop {MAX_STOP_PCT}%)\n\n"
                f"📋 <b>تفاصيل الفحص:</b>\n<code>{diag_text}</code>",
                chat_id,
            )
        return False, signal
    except Exception as exc:
        _inc_stat("errors", 1)
        logger.exception("Analyze %s error: %s", symbol_raw, exc)
        if manual and send_wait_report:
            tg_send(
                f"⚪ <code>{sym_label}</code>\n"
                "<code>WAIT — NO TRADE (تعذر إتمام الفحص المؤقت لبعض الفريمات، جرّب مجدداً بعد قليل)</code>",
                chat_id,
            )
        return False, None


def run_full_scan(chat_id=None):
    is_manual_scan = chat_id is not None
    if not scan_lock.acquire(blocking=False):
        if is_manual_scan:
            tg_send("⏳ يوجد فحص قيد التشغيل حاليًا.", chat_id)
        return
    try:
        try:
            monitor_tracked_positions(chat_id=chat_id)
        except Exception as exc:
            logger.debug("Monitor step error: %s", exc)

        btc_bullish = get_btc_bullish_status(force=True)
        macro_info = get_macro_long_regime(force=True)
        if is_manual_scan:
            tg_send(
                f"⚡ جارٍ فحص أزواج BingX Futures وفق SWEEP + BOS/CHoCH + ATR (Min {BASE_MIN_SCORE}/100)...\n"
                f"{macro_info.get('summary', '')}",
                chat_id,
            )
        symbols = get_full_market_universe(
            auto_scan=(not is_manual_scan), manual_scan=is_manual_scan
        )
        found = 0
        direction_counts = {
            "TOTAL": 0,
            "LONG": 0,
            "SHORT": 0,
        }
        for sym in symbols:
            try:
                ok, _ = analyze_symbol(
                    sym,
                    chat_id=chat_id,
                    manual=is_manual_scan,
                    direction_counts=direction_counts,
                    btc_bullish=btc_bullish,
                    send_wait_report=False,
                )
                if ok:
                    found += 1
            except Exception as exc:
                _inc_stat("errors", 1)
                logger.debug("Scan skip %s: %s", sym, exc)
            time.sleep(0.03)

        leaders_diag = _build_leaders_diagnostics(btc_bullish=btc_bullish)
        logger.info("SWEEP-STRUCT-ATR Leaders check:\n%s", leaders_diag)

        journal = get_journal_summary(limit=30)
        if journal["review_needed"]:
            tg_send(
                f"📊 <b>مراجعة بعد {journal['count']} صفقات:</b>\n"
                f"• معدل الفوز: <code>{journal['win_rate']}%</code> (الهدف > 35%)\n"
                f"• متوسط العائد: <code>{journal['avg_r']:+.2f}R</code>\n"
                f"⚠️ يُنصح بمراجعة وتعديل الفلاتر حالياً.",
                chat_id,
            )

        with stats_lock:
            stats_snap = dict(scan_stats)
        logger.info(
            "SWEEP-STRUCT-ATR Market scan complete: total=%s, found=%s, stats=%s",
            len(symbols),
            found,
            stats_snap,
        )
        if is_manual_scan:
            tg_send(
                f"✅ انتهى فحص BingX Futures (SWEEP + BOS/CHoCH + ATR).\n\n"
                f"🔎 الأزواج المفحوصة: {len(symbols)}\n"
                f"🔥 فرص مؤهلة ({BASE_MIN_SCORE}+): {found} (LONG: {direction_counts['LONG']} | SHORT: {direction_counts['SHORT']})\n\n"
                f"🧭 <b>حالة العملات القيادية:</b>\n<code>{leaders_diag}</code>",
                chat_id,
            )
    except Exception as exc:
        _inc_stat("errors", 1)
        logger.exception("Full scan error: %s", exc)
        if is_manual_scan:
            tg_send("❌ حدث خطأ أثناء الفحص.", chat_id)
    finally:
        scan_lock.release()


def background_auto_scheduler():
    time.sleep(12)
    while True:
        try:
            if TELEGRAM_CHAT_ID:
                logger.info(
                    "Auto scheduler starting cycle (every %ss)",
                    SCAN_INTERVAL_SECONDS,
                )
                run_full_scan()
                logger.info("Auto scheduler finished cycle")
            else:
                logger.warning("Scheduler skipped: TELEGRAM_CHAT_ID is empty")
        except Exception as exc:
            logger.exception("Scheduler error: %s", exc)
        time.sleep(SCAN_INTERVAL_SECONDS)


HELP_TEXT = (
    "⚡ MY EXPERT - SWEEP + BOS/CHoCH + ATR\n━━━━━━━━━━━━━━━━━━\n\n"
    "📌 أرسل أي رمز عملة (مثل BTC أو ETH أو SOL) للفحص الفوري.\n"
    "🔍 أرسل /scan لفحص أزواج BingX Futures ومتابعة الصفقات.\n"
    "🌐 أرسل /regime لعرض اتجاه EMA50/EMA200 على 4H.\n"
    "🛡️ أرسل /positions لعرض الصفقات المتابعة، أو /clearpos لمسحها.\n"
    "📒 أرسل /journal لعرض سجل النتائج بـ R ومعدل الفوز.\n"
    "💚 أرسل /health للتحقق من حالة البوت.\n"
    "📌 Telegram Signals Only — لا يتم تنفيذ أي أمر شراء أو بيع تلقائياً على المنصة."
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
        elif cmd == "/health":
            tg_send(
                f"🟢 <b>BOT ONLINE</b> — SWEEP + BOS/CHoCH + ATR (Min {BASE_MIN_SCORE}/100 | Max Stop {MAX_STOP_PCT}%)",
                chat_id,
            )
        elif cmd == "/regime":
            info = get_macro_long_regime(force=True)
            tg_send(
                f"🌐 حالة الاتجاه العام (4H EMA50 / EMA200)\n━━━━━━━━━━━━━━━━━━\n{info['summary']}",
                chat_id,
            )
        elif cmd in ("/scan", "/gainers"):
            threading.Thread(
                target=run_full_scan, args=(chat_id,), daemon=True
            ).start()
        elif cmd == "/journal":
            j = get_journal_summary(limit=30)
            lines = [
                f"📒 <b>سجل الصفقات (آخر {j['count']} صفقة)</b>",
                "━━━━━━━━━━━━━━━━━━",
                f"• معدل الفوز: <code>{j['win_rate']}%</code>",
                f"• متوسط العائد: <code>{j['avg_r']:+.2f}R</code>",
                f"• تنبيه مراجعة الفلاتر (بعد 30 صفقة): <code>{'نعم' if j['review_needed'] else 'لا'}</code>",
            ]
            for it in j["items"][:8]:
                lines.append(
                    f"• {it['symbol']} ({it['direction']}) | {it['filter_path']} | <code>{float(it['r_result']):+.2f}R</code> ({it['outcome']})"
                )
            tg_send("\n".join(lines), chat_id)
        elif cmd == "/positions":
            pos_list = get_active_positions()
            if not pos_list:
                tg_send("📭 لا توجد صفقات نشطة حالياً.", chat_id)
            else:
                lines = ["🛡️ الصفقات المتابعة حاليًا:\n"]
                for p in pos_list:
                    d = decimals_for(p["entry_price"])
                    tp4_v = float(p.get("tp4") or p.get("tp3") or 0.0)
                    lines.append(
                        f"• {p['resolved']} ({p['direction']}) | حد: {format_num(p['entry_price'], d)} | "
                        f"وقف: {format_num(p['stop_loss'], d)} | "
                        f"+1R: {format_num(p['tp1'], d)} | 2R: {format_num(p['tp2'], d)} | "
                        f"3R: {format_num(tp4_v, d)} | حالة: {p['last_action']}"
                    )
                tg_send("\n".join(lines), chat_id)
        elif cmd == "/clearpos":
            clear_tracked_positions()
            tg_send("🧹 تم مسح قائمة الصفقات المتابعة.", chat_id)
        else:
            analyze_symbol(
                parts[0], chat_id=chat_id, manual=True, send_wait_report=True
            )
    except Exception:
        logger.exception("handle_update error")


@app.route("/")
def index():
    with stats_lock:
        stats_snap = dict(scan_stats)
    return jsonify(
        {
            "status": "running",
            "strategy": "MY_EXPERT_SWEEP_BOS_CHOCH_ATR",
            "min_score": AUTO_MIN_SCORE,
            "default_risk_pct": round(BOT_RISK_PER_TRADE * 100.0, 2),
            "max_stop_pct": MAX_STOP_PCT,
            "scan_interval_seconds": SCAN_INTERVAL_SECONDS,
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
    logger.info("Bot bootstrapped with MY_EXPERT_SWEEP_BOS_CHOCH_ATR.")
    threading.Thread(target=configure_webhook, daemon=True).start()
    threading.Thread(target=background_auto_scheduler, daemon=True).start()


bootstrap()

if __name__ == "__main__":
    app.run(
        host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), threaded=True
    )
