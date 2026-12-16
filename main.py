import json
import logging
import math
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
logger = logging.getLogger("GanaasHcBot")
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

BASE_MIN_SCORE = min(max(int(os.environ.get("MIN_SIGNAL_SCORE", "70")), 50), 95)
AUTO_MIN_SCORE = min(max(int(os.environ.get("AUTO_MIN_SCORE", "70")), 50), 95)
MAX_STOP_PCT = min(max(float(os.environ.get("MAX_STOP_PCT", "9.5")), 0.3), 35.0)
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
MAX_24H_CHASE_PCT = float(os.environ.get("MAX_24H_CHASE_PCT", "80.0"))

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
    max_24h_chase_pct=MAX_24H_CHASE_PCT,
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
_last_symbol_direction_cache = {}
_active_pos_cache = {"items": [], "ts": 0.0}
_ohlcv_cache = {}
_ticker_cache = {}
_funding_cache = {}
_ob_cache = {}
OHLCV_CACHE_TTL_SECONDS = int(os.environ.get("OHLCV_CACHE_TTL_SECONDS", "30"))

SIGNAL_COOLDOWN_SECONDS = int(os.environ.get("SIGNAL_COOLDOWN_SECONDS", "5400"))
SYMBOL_COOLDOWN_SECONDS = int(os.environ.get("SYMBOL_COOLDOWN_SECONDS", "7200"))
OPPOSITE_FLIP_COOLDOWN_SECONDS = int(
    os.environ.get("OPPOSITE_FLIP_COOLDOWN_SECONDS", "7200")
)
MAX_TOTAL_SIGNALS_PER_SCAN = int(os.environ.get("MAX_TOTAL_SIGNALS_PER_SCAN", "6"))
MAX_PER_DIRECTION_PER_SCAN = int(os.environ.get("MAX_PER_DIRECTION_PER_SCAN", "4"))
MAX_AUTO_SCAN_SYMBOLS = int(os.environ.get("MAX_AUTO_SCAN_SYMBOLS", "0"))
MAX_MANUAL_SCAN_SYMBOLS = int(os.environ.get("MAX_MANUAL_SCAN_SYMBOLS", "0"))
MAX_POSITIONS_PER_SYMBOL = 2
POSITION_TTL_SECONDS = 86400
SCAN_INTERVAL_SECONDS = int(os.environ.get("SCAN_INTERVAL_SECONDS", "600"))

EXCLUDED_CRYPTO_PREFIXES = ("NCSK",)
EXCLUDED_CRYPTO_SUFFIXES = ("2USD", "2CHF", "2EUR", "2GBP", "2JPY")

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
        entry_high = float(signal.get("entry_high") or 0.0)
        entry_low = float(signal.get("entry_low") or 0.0)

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
                str(filter_path or "GANAAS_HC"),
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
            if tg_send(
                build_periodic_report_text(days=1, title_prefix="إحصائية يومية"),
                target_chat,
            ):
                _set_state_kv("last_daily_report_ts", now_ts)
    except Exception as exc:
        logger.debug("Daily report check error: %s", exc)

    try:
        last_5d = float(_get_state_kv("last_5d_report_ts", 0.0) or 0.0)
        if last_5d <= 0.0:
            _set_state_kv("last_5d_report_ts", now_ts)
        elif (now_ts - last_5d) >= FIVE_DAY_REPORT_SECONDS:
            if tg_send(
                build_periodic_report_text(
                    days=5, title_prefix="تقرير كل 5 أيام (كسبان وخسران)"
                ),
                target_chat,
            ):
                _set_state_kv("last_5d_report_ts", now_ts)
    except Exception as exc:
        logger.debug("5-day report check error: %s", exc)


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
        filter_path = str(signal.get("filter_path") or "GANAAS_HC")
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


def fetch_ticker_snapshot(symbol_raw, use_cache=True):
    try:
        base = _extract_base_symbol(symbol_raw)
        if not base:
            return {"last": 0.0, "chg_24h": None}
        now_ts = time.time()
        if use_cache:
            with cache_lock:
                cached = _ticker_cache.get(base)
                if cached and (now_ts - cached["ts"]) < 25:
                    return dict(cached["data"])

        out = {"last": 0.0, "chg_24h": None}
        for c_sym in (f"{base}/USDT:USDT", f"{base}/USDT"):
            try:
                t = ex_call(bingx.fetch_ticker, c_sym)
                if isinstance(t, dict):
                    px = float(t.get("last") or t.get("close") or t.get("mark") or 0.0)
                    pct = t.get("percentage")
                    chg = (
                        float(pct)
                        if pct is not None and math.isfinite(float(pct))
                        else None
                    )
                    if px > 0 or chg is not None:
                        out = {
                            "last": px if px > 0 else 0.0,
                            "chg_24h": round(chg, 2) if chg is not None else None,
                        }
                        break
            except Exception:
                continue

        with cache_lock:
            _ticker_cache[base] = {"data": out, "ts": now_ts}
        return dict(out)
    except Exception:
        return {"last": 0.0, "chg_24h": None}


def fetch_live_price(symbol_raw, fallback_price=0.0):
    snap = fetch_ticker_snapshot(symbol_raw, use_cache=True)
    px = float(snap.get("last") or 0.0)
    return px if px > 0 else float(fallback_price or 0.0)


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


def fetch_order_book_if_available(symbol_raw):
    try:
        base = _extract_base_symbol(
