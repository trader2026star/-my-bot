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
logger = logging.getLogger("TopDownFuturesBot")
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

BASE_MIN_SCORE = min(max(int(os.environ.get("MIN_SIGNAL_SCORE", "68")), 50), 95)
AUTO_MIN_SCORE = min(max(int(os.environ.get("AUTO_MIN_SCORE", "68")), 50), 95)
MAX_STOP_PCT = min(max(float(os.environ.get("MAX_STOP_PCT", "6.0")), 0.3), 15.0)
BOT_CAPITAL = float(os.environ.get("BOT_CAPITAL", "10000.0"))
BOT_RISK_PER_TRADE = min(
    max(float(os.environ.get("BOT_RISK_PER_TRADE", "0.015")), 0.01), 0.02
)
MAX_FUNDING_RATE_8H = float(os.environ.get("MAX_FUNDING_RATE_8H", "0.0015"))
ALLOW_COUNTER_TREND = os.environ.get("ALLOW_COUNTER_TREND", "false").strip().lower() in (
    "1",
    "true",
    "yes",
)
MIN_ADX = float(os.environ.get("MIN_ADX", "16.0"))
MIN_RVOL = float(os.environ.get("MIN_RVOL", "1.15"))

DAILY_REPORT_SECONDS = int(os.environ.get("DAILY_REPORT_SECONDS", str(86400)))
FIVE_DAY_REPORT_SECONDS = int(os.environ.get("FIVE_DAY_REPORT_SECONDS", str(86400 * 5)))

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
_funding_cache = {}
_oi_cache = {}
_ob_cache = {}
OHLCV_CACHE_TTL_SECONDS = int(os.environ.get("OHLCV_CACHE_TTL_SECONDS", "30"))

SIGNAL_COOLDOWN_SECONDS = int(os.environ.get("SIGNAL_COOLDOWN_SECONDS", "5400"))
SYMBOL_COOLDOWN_SECONDS = int(os.environ.get("SYMBOL_COOLDOWN_SECONDS", "7200"))
MAX_TOTAL_SIGNALS_PER_SCAN = int(os.environ.get("MAX_TOTAL_SIGNALS_PER_SCAN", "6"))
MAX_PER_DIRECTION_PER_SCAN = int(os.environ.get("MAX_PER_DIRECTION_PER_SCAN", "4"))
MAX_AUTO_SCAN_SYMBOLS = int(os.environ.get("MAX_AUTO_SCAN_SYMBOLS", "0"))
MAX_MANUAL_SCAN_SYMBOLS = int(os.environ.get("MAX_MANUAL_SCAN_SYMBOLS", "0"))
MAX_POSITIONS_PER_SYMBOL = 2
POSITION_TTL_SECONDS = 86400 * 7
SCAN_INTERVAL_SECONDS = int(os.environ.get("SCAN_INTERVAL_SECONDS", "600"))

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
        tps = [float(x) for x in (signal.get("take_profits") or []) if float(x or 0.0) > 0]
        tp2 = tps[1] if len(tps) >= 2 else 0.0
        tp3 = tps[2] if len(tps) >= 3 else 0.0
        entry_low = float(signal.get("entry_low") or 0.0)
        entry_high = float(signal.get("entry_high") or 0.0)

        if direction == "LONG":
            if sl > 0 and lp <= sl:
                return True
            if tp2 > 0 and lp >= tp2:
                return True
            if tp3 > 0 and lp >= tp3:
                return True
            if entry_high > 0 and lp > entry_high * 1.035:
                return True
        elif direction == "SHORT":
            if sl > 0 and lp >= sl:
                return True
            if tp2 > 0 and lp <= tp2:
                return True
            if tp3 > 0 and lp <= tp3:
                return True
            if entry_low > 0 and lp < entry_low * 0.965:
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
        if not row or row["value"] is None:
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
                str(filter_path or "3L_TOP_DOWN"),
                round(float(r_result or 0.0), 2),
                str(outcome or ""),
                time.time(),
            ),
        )
    except Exception as exc:
        logger.debug("record_trade_outcome error: %s", exc)


def get_period_stats(days=1):
    try:
        cutoff = time.time() - (max(float(days), 0.1) * 86400.0)
        rows = db_query(
            "SELECT * FROM trade_journal WHERE closed_ts >= ? ORDER BY id DESC",
            (cutoff,),
        )
        items = [dict(r) for r in rows]
        total = len(items)
        wins = [x for x in items if float(x.get("r_result") or 0.0) > 0]
        losses = [x for x in items if float(x.get("r_result") or 0.0) <= 0]
        win_count = len(wins)
        loss_count = len(losses)
        total_r = sum(float(x.get("r_result") or 0.0) for x in items)
        avg_r = (total_r / total) if total > 0 else 0.0
        win_rate = ((win_count / total) * 100.0) if total > 0 else 0.0
        return {
            "days": days,
            "total": total,
            "wins": win_count,
            "losses": loss_count,
            "win_rate": round(win_rate, 1),
            "total_r": round(total_r, 2),
            "avg_r": round(avg_r, 2),
            "items": items,
        }
    except Exception:
        return {
            "days": days,
            "total": 0,
            "wins": 0,
            "losses": 0,
            "win_rate": 0.0,
            "total_r": 0.0,
            "avg_r": 0.0,
            "items": [],
        }


def build_periodic_report_text(days=1, title_prefix="إحصائية يومية"):
    st = get_period_stats(days=days)
    lines = [
        f"📊 <b>{title_prefix} ({days} {'يوم' if days == 1 else 'أيام'})</b>",
        "━━━━━━━━━━━━━━━━━━",
        f"• إجمالي الصفقات المغلقة: <code>{st['total']}</code>",
        f"• الصفقات الكسبانة: <code>{st['wins']}</code> 🟢",
        f"• الصفقات الخسرانة: <code>{st['losses']}</code> 🔴",
        f"• معدل الفوز: <code>{st['win_rate']}%</code>",
        f"• إجمالي العائد: <code>{st['total_r']:+.2f}R</code> | المتوسط: <code>{st['avg_r']:+.2f}R</code>",
    ]
    if st["items"]:
        lines.append("━━━━━━━━━━━━━━━━━━")
        lines.append("<b>آخر الصفقات المسجلة:</b>")
        for it in st["items"][:10]:
            r_val = float(it.get("r_result") or 0.0)
            badge = "🟢" if r_val > 0 else "🔴"
            lines.append(
                f"{badge} {it['symbol']} ({it['direction']}) | <code>{r_val:+.2f}R</code> | {it['outcome']}"
            )
    else:
        lines.append("• لا توجد صفقات مغلقة مسجلة في هذه الفترة حتى الآن.")
    return "\n".join(lines)


def send_scheduled_reports_if_due(chat_id=None):
    target_chat = chat_id or TELEGRAM_CHAT_ID
    if not TELEGRAM_BOT_TOKEN or not target_chat:
        return
    now_ts = time.time()
    try:
        last_daily = float(_get_state_kv("last_daily_report_ts", 0.0) or 0.0)
        if last_daily <= 0.0:
            _set_state_kv("last_daily_report_ts", now_ts)
        elif (now_ts - last_daily) >= DAILY_REPORT_SECONDS:
            if tg_send(build_periodic_report_text(days=1, title_prefix="إحصائية يومية"), target_chat):
                _set_state_kv("last_daily_report_ts", now_ts)
    except Exception as exc:
        logger.debug("Daily report check error: %s", exc)

    try:
        last_5d = float(_get_state_kv("last_5d_report_ts", 0.0) or 0.0)
        if last_5d <= 0.0:
            _set_state_kv("last_5d_report_ts", now_ts)
        elif (now_ts - last_5d) >= FIVE_DAY_REPORT_SECONDS:
            if tg_send(build_periodic_report_text(days=5, title_prefix="تقرير كل 5 أيام (كسبان وخسران)"), target_chat):
                _set_state_kv("last_5d_report_ts", now_ts)
    except Exception as exc:
        logger.debug("5-day report check error: %s", exc)


def get_journal_summary(limit=30):
    try:
        rows = db_query("SELECT * FROM trade_journal ORDER BY id DESC LIMIT ?", (int(limit),))
        items = [dict(r) for r in rows]
        total = len(items)
        if total == 0:
            return {"count": 0, "win_rate": 0.0, "avg_r": 0.0, "review_needed": False, "items": []}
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
        return {"count": 0, "win_rate": 0.0, "avg_r": 0.0, "review_needed": False, "items": []}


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
        filter_path = str(signal.get("filter_path") or "3L_TOP_DOWN")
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
                db_query("DELETE FROM tracked_positions WHERE signal_id = ?", (r["signal_id"],))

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

        db_query("DELETE FROM tracked_positions WHERE (? - created_ts) > ?", (now_ts, POSITION_TTL_SECONDS))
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
        1 for pos in get_active_positions() if _extract_base_symbol(pos.get("resolved")) == base_sym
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
                    px = float(t.get("last") or t.get("close") or t.get("mark") or 0.0)
                    if px > 0:
                        return px
            except Exception:
                continue
    except Exception:
        pass
    return float(fallback_price or 0.0)


def fetch_funding_only(symbol_raw):
    try:
        base = _extract_base_symbol(symbol_raw)
        if not base:
            return None
        c_sym = f"{base}/USDT:USDT"
        now_ts = time.time()
        with cache_lock:
            cached = _funding_cache.get(c_sym)
            if cached and (now_ts - cached["ts"]) < 300:
                return cached["funding"]
        funding = None
        if hasattr(bingx, "fetch_funding_rate"):
            fr = ex_call(bingx.fetch_funding_rate, c_sym)
            if isinstance(fr, dict) and fr.get("fundingRate") is not None:
                funding = float(fr["fundingRate"])
        with cache_lock:
            _funding_cache[c_sym] = {"funding": funding, "ts": now_ts}
        return funding
    except Exception:
        return None


def fetch_oi_change_if_available(symbol_raw):
    try:
        base = _extract_base_symbol(symbol_raw)
        if not base or not hasattr(bingx, "fetch_open_interest"):
            return None
        c_sym = f"{base}/USDT:USDT"
        now_ts = time.time()
        with cache_lock:
            cached = _oi_cache.get(c_sym)
            if cached and (now_ts - cached["ts"]) < 300:
                return cached["chg_pct"]
        oi_data = ex_call(bingx.fetch_open_interest, c_sym)
        val = None
        if isinstance(oi_data, dict):
            raw_v = oi_data.get("openInterestAmount") or oi_data.get("openInterestValue")
            if raw_v is not None and float(raw_v) > 0:
                cur_v = float(raw_v)
                prev_v = cached["last_v"] if cached and cached.get("last_v") else None
                if prev_v and prev_v > 0:
                    val = round(((cur_v - prev_v) / prev_v) * 100.0, 2)
                with cache_lock:
                    _oi_cache[c_sym] = {"chg_pct": val, "last_v": cur_v, "ts": now_ts}
                return val
        with cache_lock:
            _oi_cache[c_sym] = {"chg_pct": None, "last_v": None, "ts": now_ts}
        return None
    except Exception:
        return None


def fetch_order_book_if_available(symbol_raw):
    try:
        base = _extract_base_symbol(symbol_raw)
        if not base or not hasattr(bingx, "fetch_order_book"):
            return None
        c_sym = f"{base}/USDT:USDT"
        now_ts = time.time()
        with cache_lock:
            cached = _ob_cache.get(c_sym)
            if cached and (now_ts - cached["ts"]) < 60:
                return cached["ob"]
        ob = ex_call(bingx.fetch_order_book, c_sym, 15)
        with cache_lock:
            _ob_cache[c_sym] = {"ob": ob if isinstance(ob, dict) else None, "ts": now_ts}
        return ob if isinstance(ob, dict) else None
    except Exception:
        return None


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

            merged = sorted(set(crypto))
            cached = _prioritize_universe(merged) or [
                s for s in PRIORITY_SYMBOLS if "/USDT:USDT" in s
            ]
            with cache_lock:
                _all_markets_cache = cached
                _markets_cache_time = time.time()

        if auto_scan and MAX_AUTO_SCAN_SYMBOLS > 0 and len(cached) > MAX_AUTO_SCAN_SYMBOLS:
            return cached[:MAX_AUTO_SCAN_SYMBOLS]
        if manual_scan and MAX_MANUAL_SCAN_SYMBOLS > 0 and len(cached) > MAX_MANUAL_SCAN_SYMBOLS:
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
        if len(_ohlcv_cache) > 1000:
            oldest_keys = sorted(_ohlcv_cache.keys(), key=lambda k: _ohlcv_cache[k]["ts"])[:250]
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
        min_bars = 6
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
            time.sleep(0.01)
    except Exception as exc:
        logger.debug("Safe fetch_ohlcv warning for %s: %s", symbol_raw, exc)
    return None, None, "unknown"


def _safe_secondary_tf(symbol_raw, tf, limit, use_cache):
    try:
        _, bars, _ = fetch_ohlcv(symbol_raw, tf, limit, use_cache=use_cache)
        return bars if bars and len(bars) >= 6 else None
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
                retry_after = float((err_json.get("parameters") or {}).get("retry_after") or 0.0)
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
                json={"chat_id": target, "text": plain_msg, "disable_web_page_preview": True},
                timeout=15,
            )
            if fallback.ok:
                return True
            logger.error("Telegram fallback failed: %s %s", fallback.status_code, fallback.text[:300])
            return False

        logger.error("Telegram send failed: %s %s", response.status_code, response.text[:300])
        return False
    except Exception as exc:
        logger.error("Telegram send error: %s", exc)
        return False


def configure_webhook():
    if not TELEGRAM_BOT_TOKEN:
        logger.warning("Telegram token missing; webhook not configured.")
        return
    if not WEBHOOK_URL:
        logger.warning("WEBHOOK_URL/RENDER_EXTERNAL_URL missing; keeping existing Telegram webhook state.")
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

    title = "🧭 3-LAYER MTF ENGINE (D1 -> H4 -> H1 -> M15 -> M5)"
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
            m5 = _safe_secondary_tf(sym, "5m", 100, True)
            funding = fetch_funding_only(resolved)
            _, _, sig = engine.analyze_multi_timeframe(
                ohlcv_daily=daily,
                ohlcv_4h=h4,
                ohlcv_1h=h1,
                ohlcv_15m=m15,
                ohlcv_5m=m5,
                asset_type=asset_type,
                btc_bullish=btc_bullish,
                btc_closes=btc_closes,
                funding_rate=funding,
            )
            det = (sig or {}).get("details") or {}
            rvol = det.get("rvol", "N/A")
            cand = det.get("best_candidate", "3L-MTF")
            lines.append(f"• {_extract_base_symbol(resolved)}: {cand} | {rvol}x")
        except Exception:
            continue
    return "\n".join(lines) if lines else "• لا تتوفر قراءة إضافية للعملات القيادية حالياً."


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


def monitor_tracked_positions(chat_id=None):
    positions = get_active_positions(force_refresh=True)
    if not positions:
        return
    for pos in positions:
        try:
            m15 = _safe_secondary_tf(pos["symbol_raw"], "15m", 60, False)
            _, h4, _ = fetch_ohlcv(pos["symbol_raw"], "4h", 60, use_cache=False)
            fallback_p = float(m15[-1][4]) if m15 else (float(h4[-1][4]) if h4 else 0.0)
            current_price = fetch_live_price(pos["symbol_raw"], fallback_price=fallback_p)
            if current_price <= 0:
                continue

            side = str(pos.get("direction") or "LONG").upper()
            entry_px = float(pos.get("entry_price") or 0.0)
            last_act = str(pos.get("last_action") or "ACTIVE")

            tps = [pos["tp1"], pos["tp2"], pos["tp3"]]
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
                "🛡️ <b>متابعة صفقة — 3L MTF</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"💎 <b>الأصل:</b> <code>{pos['resolved']}</code> ({side})\n"
                f"💵 <b>السعر اللحظي:</b> <code>{format_num(current_price, d)}</code>\n"
                f"🎯 <b>نقطة الدخول المرجعية:</b> <code>{format_num(entry_px, d)}</code>\n"
                f"🛑 <b>وقف الخسارة المحدّث:</b> <code>{format_num(new_sl, d)}</code>\n"
                f"🏆 <b>TP1:</b> <code>{format_num(pos['tp1'], d)}</code> | 🥇 <b>TP2:</b> <code>{format_num(pos['tp2'], d)}</code> | 🚀 <b>TP3:</b> <code>{format_num(pos['tp3'], d)}</code>\n\n"
                f"{res.get('message', '')}"
            )
            target_chat = chat_id or TELEGRAM_CHAT_ID
            if tg_send(msg, target_chat):
                _inc_stat("guard_alerts_sent", 1)

            if action in ("STOP_HIT", "TP3_REACHED"):
                record_trade_outcome(
                    pos["signal_id"],
                    pos["resolved"],
                    side,
                    pos.get("filter_path") or "3L_TOP_DOWN",
                    r_val,
                    action,
                )
                db_query("DELETE FROM tracked_positions WHERE signal_id = ?", (pos["signal_id"],))
            else:
                db_query(
                    "UPDATE tracked_positions SET stop_loss = ?, last_action = ?, r_result = ?, updated_ts = ? WHERE signal_id = ?",
                    (new_sl, action, r_val, time.time(), pos["signal_id"]),
                )
            _invalidate_positions_cache()
            time.sleep(0.1)
        except Exception as exc:
            logger.debug("Monitor position error for %s: %s", pos.get("resolved"), exc)


def _format_reasons_block(reasons):
    if not reasons:
        return "• لا توجد إشارات قوية مكتملة بعد"
    return "\n".join(f"• {r}" for r in reasons[:6])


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
        resolved, h4, asset_type = fetch_ohlcv(symbol_raw, "4h", 220, use_cache=use_cache)
        if not resolved or not h4 or len(h4) < 6:
            if manual and send_wait_report:
                tg_send(
                    f"❌ الأصل <code>{sym_label}</code> غير متوفر حالياً على BingX Futures أو بياناته غير كافية.",
                    chat_id,
                )
            return False, None

        daily = _safe_secondary_tf(symbol_raw, "1d", 100, use_cache)
        h1 = _safe_secondary_tf(symbol_raw, "1h", 150, use_cache)
        m15 = _safe_secondary_tf(symbol_raw, "15m", 120, use_cache)
        m5 = _safe_secondary_tf(symbol_raw, "5m", 100, use_cache)

        funding = fetch_funding_only(resolved)
        if not manual and funding is not None and funding > MAX_FUNDING_RATE_8H:
            return False, None

        oi_chg = fetch_oi_change_if_available(resolved) if manual else None
        ob_data = fetch_order_book_if_available(resolved) if manual else None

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
            ohlcv_5m=m5,
            asset_type=asset_type,
            btc_bullish=btc_bullish,
            btc_closes=btc_closes,
            funding_rate=funding,
            oi_change_pct=oi_chg,
            order_book=ob_data,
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
            if _is_signal_stale_by_live_price(direction, live_price, signal):
                return False, signal

            base_sym_key = _extract_base_symbol(resolved)
            key = f"{base_sym_key}:{direction}"
            now_ts = time.time()
            with cache_lock:
                last_sym_ts = _symbol_cooldown_cache.get(base_sym_key, 0)
                if not manual and (now_ts - last_sym_ts) < SYMBOL_COOLDOWN_SECONDS:
                    return False, signal
                last_sent = _sent_signals_cache.get(key, 0)
                if not manual and (now_ts - last_sent) < SIGNAL_COOLDOWN_SECONDS:
                    return False, signal

            if not manual:
                if sym_open_count >= MAX_POSITIONS_PER_SYMBOL:
                    return False, signal
                if direction_counts is not None:
                    if direction_counts.get("TOTAL", 0) >= MAX_TOTAL_SIGNALS_PER_SCAN:
                        return False, signal
                    if direction_counts.get(direction, 0) >= MAX_PER_DIRECTION_PER_SCAN:
                        return False, signal

            d = decimals_for(display_price)
            tps = list(signal.get("take_profits") or [])
            while len(tps) < 3:
                tps.append(0)

            dir_badge = "شراء صاعد 🟢 (LONG)" if direction == "LONG" else "بيع هابط 🔴 (SHORT)"
            sig_label = signal.get("signal_label") or details.get("signal_label") or "إشارة قوية"
            tf_txt = signal.get("timeframe") or "D1->H4->H1->M15->M5"
            mtf_sum = signal.get("mtf_summary") or details.get("mtf_summary") or ""
            layer_intel = details.get("layer_intel") or ""
            entry_low = signal.get("entry_low")
            entry_high = signal.get("entry_high")
            rr_text = signal.get("rr_ratio") or details.get("rr_ratio") or "N/A"
            window_txt = signal.get("signal_expiry") or details.get("time_window") or ""
            lev_txt = signal.get("leverage_range") or details.get("suggested_leverage") or "3x - 5x"
            reasons_block = _format_reasons_block(signal.get("reasons") or details.get("reasons"))

            msg = (
                "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"💎 <code>{resolved}</code> — <b>{sig_label}</b>\n"
                f"⏱ <b>المسار:</b> <code>{tf_txt}</code> | <b>الاتجاه:</b> <b>{dir_badge}</b>\n"
                f"🧭 <b>الفريمات:</b> <code>{mtf_sum}</code>\n"
                f"🌐 <b>الذكاء السوقي:</b> <code>{layer_intel}</code>\n"
                f"⭐ <b>قوة القرار:</b> <code>{sig_score}%</code>\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"🎯 <b>نطاق الدخول:</b> <code>{format_num(entry_low, d)}</code> - <code>{format_num(entry_high, d)}</code>\n"
                f"🏆 <b>الهدف الأول (TP1):</b> <code>{format_num(tps[0], d)}</code>\n"
                f"🥇 <b>الهدف الثاني (TP2):</b> <code>{format_num(tps[1], d)}</code>\n"
                f"🚀 <b>الهدف الثالث (TP3):</b> <code>{format_num(tps[2], d)}</code>\n"
                f"🛑 <b>وقف الخسارة (SL):</b> <code>{format_num(signal.get('stop_loss'), d)}</code>\n"
                f"⚖️ <b>العائد للمخاطرة (R:R):</b> <code>{rr_text}</code>\n"
                f"⏳ <b>النافذة الزمنية:</b> <code>{window_txt}</code>\n"
                f"⚙️ <b>الرافعة المقترحة:</b> <code>{lev_txt}</code>\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"📊 <b>عناصر التأكيد المكتشفة:</b>\n<code>{reasons_block}</code>"
            )
            sent = tg_send(msg, chat_id)
            if sent:
                _inc_stat("signals_sent", 1)
                with cache_lock:
                    _sent_signals_cache[key] = now_ts
                    _symbol_cooldown_cache[base_sym_key] = now_ts
                save_tracked_position(signal, symbol_raw, resolved)
                if not manual and direction_counts is not None:
                    direction_counts["TOTAL"] = direction_counts.get("TOTAL", 0) + 1
                    direction_counts[direction] = direction_counts.get(direction, 0) + 1
            return sent, signal

        if manual and send_wait_report:
            reason = (signal or {}).get("reason") or "WAIT — NO TRADE"
            d_live = decimals_for(display_price)
            tps = list((signal or {}).get("take_profits") or [])
            while len(tps) < 3:
                tps.append(0)
            reasons_block = _format_reasons_block((signal or {}).get("reasons") or details.get("reasons"))
            diag_text = (
                f"• السعر اللحظي (Live): {format_num(live_price, d_live)} | إغلاق التحليل: {format_num(closed_price, d_live)}\n"
                f"• قوة القرار: {sig_score}% | الحالة: {details.get('regime', 'N/A')}\n"
                f"• الفريمات: {details.get('mtf_summary', 'N/A')}\n"
                f"• الذكاء السوقي: {details.get('layer_intel', 'N/A')}\n"
                f"• نطاق الدخول: {format_num((signal or {}).get('entry_low'), d_live)} - {format_num((signal or {}).get('entry_high'), d_live)}\n"
                f"• TP1: {format_num(tps[0], d_live)} | TP2: {format_num(tps[1], d_live)} | TP3: {format_num(tps[2], d_live)}\n"
                f"• وقف الخسارة (SL): {format_num((signal or {}).get('stop_loss'), d_live)} | R:R: {(signal or {}).get('rr_ratio', 'N/A')}\n"
                f"• النافذة الزمنية: {details.get('time_window', 'N/A')}"
            )
            tg_send(
                f"⚪ <code>{resolved}</code> — <b>قوة القرار: {sig_score}%</b>\n"
                f"<code>{reason}</code>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"📌 3-LAYER MTF ENGINE (Min {BASE_MIN_SCORE}% | Max Stop {MAX_STOP_PCT}%)\n\n"
                f"📋 <b>مستويات وخطة الصفقة المحتملة:</b>\n<code>{diag_text}</code>\n\n"
                f"📊 <b>عناصر التأكيد المكتشفة:</b>\n<code>{reasons_block}</code>",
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

        if not is_manual_scan:
            try:
                send_scheduled_reports_if_due(chat_id=None)
            except Exception as exc:
                logger.debug("Scheduled report error: %s", exc)

        btc_bullish = get_btc_bullish_status(force=True)
        macro_info = get_macro_long_regime(force=True)
        if is_manual_scan:
            tg_send(
                f"🧭 جارٍ فحص أزواج BingX Futures وفق 3-LAYER MTF ENGINE (Min {BASE_MIN_SCORE}%)...\n"
                f"{macro_info.get('summary', '')}",
                chat_id,
            )
        symbols = get_full_market_universe(auto_scan=(not is_manual_scan), manual_scan=is_manual_scan)
        found = 0
        direction_counts = {"TOTAL": 0, "LONG": 0, "SHORT": 0}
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
            time.sleep(0.015)

        leaders_diag = _build_leaders_diagnostics(btc_bullish=btc_bullish)
        logger.info("3L-MTF Leaders check:\n%s", leaders_diag)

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
        logger.info("3L-MTF Market scan complete: total=%s, found=%s, stats=%s", len(symbols), found, stats_snap)
        if is_manual_scan:
            tg_send(
                f"✅ انتهى فحص BingX Futures (3-LAYER MTF ENGINE).\n\n"
                f"🔎 الأزواج المفحوصة: {len(symbols)}\n"
                f"🔥 فرص مؤهلة ({BASE_MIN_SCORE}%+): {found} (LONG: {direction_counts['LONG']} | SHORT: {direction_counts['SHORT']})\n\n"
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
                    "Auto scheduler starting cycle (every %ss, chat_id=%s)",
                    SCAN_INTERVAL_SECONDS,
                    TELEGRAM_CHAT_ID,
                )
                run_full_scan()
                logger.info("Auto scheduler finished cycle")
            else:
                logger.warning("Scheduler skipped: TELEGRAM_CHAT_ID is empty")
        except Exception as exc:
            logger.exception("Scheduler error: %s", exc)
        time.sleep(SCAN_INTERVAL_SECONDS)


HELP_TEXT = (
    "🧭 3-LAYER MTF ENGINE (D1 -> H4 -> H1 -> M15 -> M5)\n━━━━━━━━━━━━━━━━━━\n\n"
    "📌 أرسل أي رمز عملة (مثل BTC أو ETH أو SOL) للفحص الفوري.\n"
    "🔍 أرسل /scan لفحص أزواج BingX Futures ومتابعة الصفقات.\n"
    "🌐 أرسل /regime لعرض اتجاه EMA50/EMA200 على 4H.\n"
    "🛡️ أرسل /positions لعرض الصفقات المتابعة، أو /clearpos لمسحها.\n"
    "📅 أرسل /daily لعرض إحصائية اليوم، أو /report5 لعرض تقرير 5 أيام.\n"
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
                f"🟢 <b>BOT ONLINE</b> — 3-LAYER MTF ENGINE (Min {BASE_MIN_SCORE}% | Max Stop {MAX_STOP_PCT}%)",
                chat_id,
            )
        elif cmd == "/daily":
            tg_send(build_periodic_report_text(days=1, title_prefix="إحصائية يومية"), chat_id)
        elif cmd == "/report5":
            tg_send(build_periodic_report_text(days=5, title_prefix="تقرير كل 5 أيام (كسبان وخسران)"), chat_id)
        elif cmd == "/regime":
            info = get_macro_long_regime(force=True)
            tg_send(f"🌐 حالة الاتجاه العام (4H EMA50 / EMA200)\n━━━━━━━━━━━━━━━━━━\n{info['summary']}", chat_id)
        elif cmd in ("/scan", "/gainers"):
            threading.Thread(target=run_full_scan, args=(chat_id,), daemon=True).start()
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
                    lines.append(
                        f"• {p['resolved']} ({p['direction']}) | دخول: {format_num(p['entry_price'], d)} | "
                        f"وقف: {format_num(p['stop_loss'], d)} | "
                        f"TP1: {format_num(p['tp1'], d)} | TP2: {format_num(p['tp2'], d)} | "
                        f"TP3: {format_num(p['tp3'], d)} | حالة: {p['last_action']}"
                    )
                tg_send("\n".join(lines), chat_id)
        elif cmd == "/clearpos":
            clear_tracked_positions()
            tg_send("🧹 تم مسح قائمة الصفقات المتابعة.", chat_id)
        else:
            analyze_symbol(parts[0], chat_id=chat_id, manual=True, send_wait_report=True)
    except Exception:
        logger.exception("handle_update error")


@app.route("/")
def index():
    with stats_lock:
        stats_snap = dict(scan_stats)
    return jsonify(
        {
            "status": "running",
            "strategy": "THREE_LAYER_TOP_DOWN_MTF",
            "timeframes": ["1d", "4h", "1h", "15m", "5m"],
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
    logger.info("Bot bootstrapped with THREE_LAYER_TOP_DOWN_MTF.")
    threading.Thread(target=configure_webhook, daemon=True).start()
    threading.Thread(target=background_auto_scheduler, daemon=True).start()


bootstrap()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), threaded=True)
