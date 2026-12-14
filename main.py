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
logger = logging.getLogger("HybridVpTrendBot")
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

BASE_MIN_SCORE = max(int(os.environ.get("MIN_SIGNAL_SCORE", "75")), 50)
AUTO_MIN_SCORE = max(int(os.environ.get("AUTO_MIN_SCORE", "75")), 50)
MAX_STOP_PCT = min(max(float(os.environ.get("MAX_STOP_PCT", "3.5")), 0.3), 12.0)
BOT_CAPITAL = float(os.environ.get("BOT_CAPITAL", "10000.0"))
BOT_RISK_PER_TRADE = min(
    max(float(os.environ.get("BOT_RISK_PER_TRADE", "0.015")), 0.01), 0.02
)
MIN_24H_VOLUME_USD = float(os.environ.get("MIN_24H_VOLUME_USD", "25000000"))
MAX_FUNDING_RATE_8H = float(os.environ.get("MAX_FUNDING_RATE_8H", "0.0012"))
ALLOW_COUNTER_TREND = os.environ.get("ALLOW_COUNTER_TREND", "false").strip().lower() in (
    "1",
    "true",
    "yes",
)
MIN_ADX = float(os.environ.get("MIN_ADX", "18.0"))
MIN_RVOL = float(os.environ.get("MIN_RVOL", "1.25"))

engine = StrategyEngine(
    capital=BOT_CAPITAL,
    risk_per_trade=BOT_RISK_PER_TRADE,
    min_score=BASE_MIN_SCORE,
    max_stop_pct=MAX_STOP_PCT,
    auto_min_score=AUTO_MIN_SCORE,
    max_auto_risk_pct=2.0,
    allow_counter_trend=ALLOW_COUNTER_TREND,
    min_adx=MIN_ADX,
    min_rvol=MIN_RVOL,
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
_symbol_cooldown_cache = {}
_active_pos_cache = {"items": [], "ts": 0.0}
_btc_regime_cache = {"bullish": True, "ts": 0.0}
_ohlcv_cache = {}
_volume_24h_cache = {}
OHLCV_CACHE_TTL_SECONDS = int(os.environ.get("OHLCV_CACHE_TTL_SECONDS", "30"))

SIGNAL_COOLDOWN_SECONDS = int(os.environ.get("SIGNAL_COOLDOWN_SECONDS", "14400"))
SYMBOL_COOLDOWN_SECONDS = int(os.environ.get("SYMBOL_COOLDOWN_SECONDS", "21600"))
MAX_TOTAL_SIGNALS_PER_SCAN = 3
MAX_PER_DIRECTION_PER_SCAN = 2
MAX_AUTO_SCAN_SYMBOLS = int(os.environ.get("MAX_AUTO_SCAN_SYMBOLS", "120"))
MAX_MANUAL_SCAN_SYMBOLS = int(os.environ.get("MAX_MANUAL_SCAN_SYMBOLS", "160"))
MAX_POSITIONS_PER_SYMBOL = 2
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
                str(filter_path or "HYBRID_VP_SMC"),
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
        filter_path = str(signal.get("filter_path") or "HYBRID_VP_SMC")
        now_ts = time.time()
        sig_id = str(signal.get("signal_id") or uuid.uuid4().hex[:16])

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
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, 'ACTIVE', ?, ?)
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
