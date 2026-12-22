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
logger = logging.getLogger("Confluence4HBot")
app = Flask(__name__)

STRATEGY_NAME = "CONFLUENCE_4H_FIB_EMA50_VWAP"
STRATEGY_TITLE = "4H CONFLUENCE (Fib 0.618 + EMA50 + VWAP)"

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

DB_PATH = os.environ.get("DB_PATH", "/tmp/bot_state_confluence_4h.db")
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
# 4H Confluence Config (Tiered Liquidity: 5M / 10M / 20M)
# ------------------------------------------------------------------
BASE_MIN_SCORE = min(max(int(os.environ.get("MIN_SIGNAL_SCORE", "85")), 60), 100)
AUTO_MIN_SCORE = min(max(int(os.environ.get("AUTO_MIN_SCORE", "85")), 60), 100)
MAX_STOP_PCT = min(max(float(os.environ.get("MAX_STOP_PCT", "6.5")), 1.0), 12.0)
MAX_AUTO_RISK_PCT = min(
    max(float(os.environ.get("MAX_AUTO_RISK_PCT", "6.5")), 1.0), 12.0
)
BOT_CAPITAL = max(float(os.environ.get("BOT_CAPITAL", "10000.0")), 100.0)
BOT_RISK_PER_TRADE = min(
    max(float(os.environ.get("BOT_RISK_PER_TRADE", "0.015")), 0.001), 0.03
)
MIN_LIQUIDITY_USD = max(
    float(os.environ.get("MIN_LIQUIDITY_USD", "5000000")), 5_000_000.0
)
ENTRY_MIN_LIQUIDITY_USD = max(
    float(os.environ.get("ENTRY_MIN_LIQUIDITY_USD", "10000000")), MIN_LIQUIDITY_USD
)
PREFERRED_LIQUIDITY_USD = max(
    float(os.environ.get("PREFERRED_LIQUIDITY_USD", "20000000")),
    ENTRY_MIN_LIQUIDITY_USD,
)

engine = StrategyEngine(
    capital=BOT_CAPITAL,
    risk_per_trade=BOT_RISK_PER_TRADE,
    min_score=BASE_MIN_SCORE,
    max_stop_pct=MAX_STOP_PCT,
    auto_min_score=AUTO_MIN_SCORE,
    max_auto_risk_pct=MAX_AUTO_RISK_PCT,
    min_liquidity_usd=MIN_LIQUIDITY_USD,
    entry_min_liquidity_usd=ENTRY_MIN_LIQUIDITY_USD,
    preferred_liquidity_usd=PREFERRED_LIQUIDITY_USD,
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
_btc_context_cache = {"bullish": True, "closes": None, "ts": 0.0}
_ohlcv_cache = {}
_ticker_cache = {}
OHLCV_CACHE_TTL_SECONDS = int(os.environ.get("OHLCV_CACHE_TTL_SECONDS", "45"))
TICKER_CACHE_TTL_SECONDS = int(os.environ.get("TICKER_CACHE_TTL_SECONDS", "30"))

SIGNAL_COOLDOWN_SECONDS = int(os.environ.get("SIGNAL_COOLDOWN_SECONDS", "7200"))
MAX_TOTAL_SIGNALS_PER_SCAN = 3
MAX_PER_DIRECTION_PER_SCAN = 2
MAX_AUTO_SCAN_SYMBOLS = int(os.environ.get("MAX_AUTO_SCAN_SYMBOLS", "120"))
MAX_MANUAL_SCAN_SYMBOLS = int(os.environ.get("MAX_MANUAL_SCAN_SYMBOLS", "160"))
MAX_TRACKED_POSITIONS = 3
POSITION_TTL_SECONDS = 86400 * 7
SCAN_INTERVAL_SECONDS = int(os.environ.get("SCAN_INTERVAL_SECONDS", "900"))
BATCH_REPORT_SIZE = 10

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
    tps = list(signal.get("take_profits") or [])
    return len(tps) >= 2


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
        tps = list(signal.get("take_profits") or [])
        tp1 = float(tps[0]) if len(tps) > 0 and tps[0] is not None else 0.0
        entry = float(signal.get("entry_price") or signal.get("entry_high") or 0.0)
        if entry > 0 and tp1 > 0:
            if direction == "LONG" and lp >= entry + (tp1 - entry) * 0.85:
                return True
            if direction == "SHORT" and lp <= entry - (entry - tp1) * 0.85:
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
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
    except Exception:
        pass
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
                tp3 REAL DEFAULT 0.0,
                last_action TEXT DEFAULT 'NEW',
                created_ts REAL NOT NULL,
                updated_ts REAL NOT NULL
            )
            """
        )
        cols = [r["name"] for r in db_query("PRAGMA table_info(tracked_positions)")]
        if "tp3" not in cols:
            db_query("ALTER TABLE tracked_positions ADD COLUMN tp3 REAL DEFAULT 0.0")
        db_query(
            """
            CREATE TABLE IF NOT EXISTS trade_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                signal_id TEXT NOT NULL,
                resolved TEXT NOT NULL,
                direction TEXT NOT NULL,
                outcome TEXT NOT NULL,
                pnl_pct REAL NOT NULL,
                closed_ts REAL NOT NULL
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
        tp1 = float(tps[0] or 0.0) if len(tps) > 0 else 0.0
        tp2 = float(tps[1] or 0.0) if len(tps) > 1 else tp1
        tp3 = float(tps[2] or 0.0) if len(tps) > 2 else tp2
        entry_price = float(signal.get("entry_price") or 0.0)
        direction = str(signal.get("direction") or "LONG").upper()
        now_ts = time.time()
        sig_id = str(signal.get("signal_id") or uuid.uuid4().hex[:16])
        db_query(
            """
            INSERT OR REPLACE INTO tracked_positions
            (signal_id, symbol_raw, resolved, direction, entry_price, stop_loss, tp1, tp2, tp3, last_action, created_ts, updated_ts)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'NEW', ?, ?)
            """,
            (
                sig_id,
                symbol_raw,
                resolved,
                direction,
                entry_price,
                float(signal.get("stop_loss") or 0.0),
                tp1,
                tp2,
                tp3,
                now_ts,
                now_ts,
            ),
        )
        rows = db_query("SELECT signal_id FROM tracked_positions ORDER BY created_ts DESC")
        if len(rows) > MAX_TRACKED_POSITIONS:
            for r in rows[MAX_TRACKED_POSITIONS:]:
                db_query(
                    "DELETE FROM tracked_positions WHERE signal_id = ?",
                    (r["signal_id"],),
                )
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
    base_sym = _extract_base_symbol(resolved)
    for pos in get_active_positions():
        if _extract_base_symbol(pos.get("resolved")) == base_sym:
            return pos
    return None


def _is_duplicate_active_position(resolved):
    return _find_active_position(resolved) is not None


def _has_max_open_positions():
    return len(get_active_positions()) >= MAX_TRACKED_POSITIONS


def _record_closed_trade_and_maybe_report(pos, outcome, pnl_pct, chat_id=None):
    try:
        db_query(
            """
            INSERT INTO trade_history (signal_id, resolved, direction, outcome, pnl_pct, closed_ts)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                pos["signal_id"],
                pos["resolved"],
                pos["direction"],
                outcome,
                float(pnl_pct),
                time.time(),
            ),
        )
        total_row = db_query("SELECT COUNT(*) AS cnt FROM trade_history", one=True)
        total_cnt = int(total_row["cnt"] or 0) if total_row else 0
        if total_cnt > 0 and total_cnt % BATCH_REPORT_SIZE == 0:
            rows = db_query(
                "SELECT * FROM trade_history ORDER BY id DESC LIMIT ?",
                (BATCH_REPORT_SIZE,),
            )
            batch = [dict(r) for r in rows]
            wins = sum(1 for r in batch if r["outcome"] == "WIN")
            losses = len(batch) - wins
            win_rate = (wins / len(batch)) * 100.0 if batch else 0.0
            net_pnl = sum(float(r["pnl_pct"] or 0.0) for r in batch)
            batch_num = total_cnt // BATCH_REPORT_SIZE

            summary = (
                f"📊 <b>تقرير كل {BATCH_REPORT_SIZE} صفقات — {STRATEGY_TITLE} (الدفعة #{batch_num})</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"✅ <b>الناجحة:</b> <code>{wins}</code> | ❌ <b>الخسرانة:</b> <code>{losses}</code>\n"
                f"🎯 <b>نسبة النجاح:</b> <code>{win_rate:.1f}%</code>\n"
                f"📈 <b>صافي النقاط المئوية:</b> <code>{net_pnl:+.2f}%</code>"
            )
            tg_send(summary, chat_id or TELEGRAM_CHAT_ID)
    except Exception as exc:
        logger.debug("record_closed_trade error: %s", exc)


def _build_stats_summary():
    rows = db_query("SELECT * FROM trade_history ORDER BY id DESC LIMIT 100")
    items = [dict(r) for r in rows]
    if not items:
        return "📭 لا توجد صفقات مقفولة مسجلة بعد."
    wins = sum(1 for r in items if r["outcome"] == "WIN")
    losses = len(items) - wins
    win_rate = (wins / len(items)) * 100.0
    net_pnl = sum(float(r["pnl_pct"] or 0.0) for r in items)
    return (
        f"📊 <b>سجل الصفقات — {STRATEGY_TITLE} (آخر {len(items)})</b>\n"
        f"✅ ناجحة: <code>{wins}</code> | ❌ خسرانة: <code>{losses}</code>\n"
        f"🎯 Win Rate: <code>{win_rate:.1f}%</code> | 📈 الصافي: <code>{net_pnl:+.2f}%</code>"
    )


def ex_call(fn, *args, **kwargs):
    with exchange_lock:
        return fn(*args, **kwargs)


def fetch_ticker_info(symbol_raw, use_cache=True):
    base = _extract_base_symbol(symbol_raw)
    if not base:
        return {"price": 0.0, "volume_24h_usd": None}
    now_ts = time.time()
    if use_cache:
        with cache_lock:
            cached = _ticker_cache.get(base)
            if cached and (now_ts - cached["ts"]) <= TICKER_CACHE_TTL_SECONDS:
                return dict(cached["data"])
    for c_sym in (f"{base}/USDT:USDT", f"{base}/USDT"):
        try:
            t = ex_call(bingx.fetch_ticker, c_sym)
            if isinstance(t, dict):
                px = float(t.get("last") or t.get("close") or t.get("mark") or 0.0)
                q_vol = t.get("quoteVolume")
                vol_usd = float(q_vol) if q_vol is not None else None
                if px > 0:
                    data = {"price": px, "volume_24h_usd": vol_usd}
                    with cache_lock:
                        _ticker_cache[base] = {"data": data, "ts": now_ts}
                    return dict(data)
        except Exception:
            continue
    return {"price": 0.0, "volume_24h_usd": None}


def fetch_order_book_info(symbol_raw, limit=15):
    base = _extract_base_symbol(symbol_raw)
    if not base:
        return None
    for c_sym in (f"{base}/USDT:USDT", f"{base}/USDT"):
        try:
            ob = ex_call(bingx.fetch_order_book, c_sym, limit=limit)
            if isinstance(ob, dict) and ob.get("bids") and ob.get("asks"):
                return ob
        except Exception:
            continue
    return None


def fetch_live_price(symbol_raw, fallback_price=0.0):
    info = fetch_ticker_info(symbol_raw, use_cache=False)
    px = float(info.get("price") or 0.0)
    return px if px > 0 else float(fallback_price or 0.0)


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
                if q_vol < MIN_LIQUIDITY_USD:
                    continue
                chg = abs(float(t.get("percentage") or 0.0))
                if chg > 45.0:
                    continue
                scored.append((min(q_vol / 1e7, 60.0) + chg * 5.0, sym))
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


def fetch_ohlcv(symbol_raw, timeframe, limit=260, use_cache=True):
    try:
        sym = clean_symbol_input(symbol_raw)
        if not sym:
            return None, None, "unknown"
        base = _extract_base_symbol(sym)
        cache_key = f"{base}:{timeframe}:{limit}"
        if use_cache:
            cached = _get_cached_ohlcv(cache_key)
            if cached is not None:
                return cached
        for c_sym in (f"{base}/USDT:USDT", f"{base}/USDT"):
            try:
                bars = ex_call(bingx.fetch_ohlcv, c_sym, timeframe=timeframe, limit=limit)
                if bars and len(bars) >= 20:
                    res = (c_sym, bars, "crypto")
                    _set_cached_ohlcv(cache_key, res)
                    return res
            except Exception as exc:
                logger.debug("BingX OHLCV %s %s: %s", c_sym, timeframe, exc)
            time.sleep(0.015)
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
        payload = {
            "chat_id": target,
            "text": clean_msg,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        response = _http_session.post(url, json=payload, timeout=15)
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
            return fallback.ok
        return False
    except Exception as exc:
        logger.error("Telegram send error: %s", exc)
        return False


def configure_webhook():
    if not TELEGRAM_BOT_TOKEN or not WEBHOOK_URL:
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


def _simple_bias_4h(bars):
    df = engine._closed_df(engine.prepare_dataframe(bars))
    bias = engine._htf_bias_4h(df)
    if bias == "LONG":
        return "4H: BULLISH"
    if bias == "SHORT":
        return "4H: BEARISH"
    return f"4H: {bias}"


def get_btc_context(force=False):
    now_ts = time.time()
    with cache_lock:
        if not force and (now_ts - _btc_context_cache["ts"]) < 300:
            return bool(_btc_context_cache["bullish"]), _btc_context_cache["closes"]
    try:
        _, h4_bars, _ = fetch_ohlcv("BTC/USDT:USDT", "4h", 260, use_cache=not force)
        if not h4_bars:
            return True, None
        df_b = engine._closed_df(engine.prepare_dataframe(h4_bars))
        bias = engine._htf_bias_4h(df_b)
        is_bull = bias != "SHORT"
        closes = (
            [float(x) for x in df_b["close"].tolist() if float(x) > 0]
            if not df_b.empty
            else None
        )
        with cache_lock:
            _btc_context_cache["bullish"] = is_bull
            _btc_context_cache["closes"] = closes
            _btc_context_cache["ts"] = now_ts
        return is_bull, closes
    except Exception:
        return True, None


def get_macro_long_regime(force=False):
    ready_count = 0
    lines = []
    for sym in LEAD_CRYPTO_SYMBOLS:
        try:
            resolved, h4_bars, _ = fetch_ohlcv(sym, "4h", 260, use_cache=not force)
            if not resolved or not h4_bars:
                continue
            lbl = _simple_bias_4h(h4_bars)
            short_name = _extract_base_symbol(resolved)
            if "BULLISH" in lbl:
                icon = "🟢"
                ready_count += 1
            elif "BEARISH" in lbl:
                icon = "🔴"
            else:
                icon = "🟡"
            lines.append(f"{icon} {short_name}: {lbl}")
        except Exception:
            continue
    title = f"⚡ {STRATEGY_TITLE} — 4H REGIME"
    summary = (
        f"{title}\n" + "\n".join(lines) if lines else f"{title}\nبيانات غير كافية"
    )
    return {"summary": summary, "ready_count": ready_count}


def _build_debug_report(symbols=None):
    targets = symbols or LEAD_CRYPTO_SYMBOLS
    lines = [f"🧪 <b>DEBUG — {STRATEGY_TITLE}</b>\n"]
    for sym in targets:
        try:
            resolved, h4, asset_type = fetch_ohlcv(sym, "4h", 260, use_cache=True)
            if not resolved or not h4:
                lines.append(f"• {_extract_base_symbol(sym)}: بيانات غير كافية")
                continue
            ticker = fetch_ticker_info(resolved, use_cache=True)
            vol_usd = ticker.get("volume_24h_usd")
            ob = (
                fetch_order_book_info(resolved)
                if (vol_usd is None or float(vol_usd) >= ENTRY_MIN_LIQUIDITY_USD)
                else None
            )
            direction, _, sig = engine.analyze_multi_timeframe(
                ohlcv_4h=h4,
                asset_type=asset_type,
                order_book=ob,
                volume_24h_usd=vol_usd,
            )
            det = (sig or {}).get("details") or {}
            reasons = det.get("reasons") or (sig or {}).get("reasons") or []
            short_reason = reasons[0] if reasons else (sig or {}).get("reason", "WAIT")
            vol_txt = f"{float(vol_usd)/1e6:.1f}M" if vol_usd is not None else "N/A"
            lines.append(
                f"• <b>{_extract_base_symbol(resolved)}</b>: {direction} | Vol={vol_txt} | "
                f"{det.get('regime', '')} | {short_reason}"
            )
        except Exception as exc:
            lines.append(f"• {_extract_base_symbol(sym)}: خطأ ({exc})")
    return "\n".join(lines)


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
            current_price = fetch_live_price(
                pos["symbol_raw"], fallback_price=pos["entry_price"]
            )
            if current_price <= 0:
                continue
            side = str(pos.get("direction") or "LONG").upper()
            entry = float(pos["entry_price"])
            sl = float(pos["stop_loss"])
            tp1 = float(pos["tp1"])
            tp2 = float(pos["tp2"])
            tp3 = float(pos.get("tp3") or tp2)
            last_action = str(pos.get("last_action") or "NEW")

            action = "HOLD"
            new_sl = sl
            msg_note = ""
            pnl_pct = 0.0

            if side == "LONG":
                if current_price <= sl:
                    action = "STOP_HIT"
                    pnl_pct = ((current_price - entry) / max(entry, 1e-12)) * 100.0
                    msg_note = "🛑 تم ضرب وقف الخسارة."
                elif tp3 > 0 and current_price >= tp3 and last_action != "TP3_REACHED":
                    action = "TP3_REACHED"
                    pnl_pct = ((tp3 - entry) / max(entry, 1e-12)) * 100.0
                    msg_note = "🏆 تم الوصول للهدف الثالث TP3 (Fib 1.272)."
                elif tp2 > 0 and current_price >= tp2 and last_action in ("NEW", "TP1_BE"):
                    action = "TP2_REACHED"
                    new_sl = max(sl, tp1) if tp1 > 0 else sl
                    pnl_pct = ((tp2 - entry) / max(entry, 1e-12)) * 100.0
                    msg_note = "🥈 تم الوصول للهدف الثاني TP2 (Swing) — رفع الوقف إلى TP1."
                elif tp1 > 0 and current_price >= tp1 and last_action == "NEW":
                    action = "TP1_BE"
                    new_sl = max(sl, entry)
                    msg_note = "🥇 تم الوصول لـ TP1 (Fib 0.382) — تأمين الوقف على الدخول (Break-Even)."
            else:
                if current_price >= sl:
                    action = "STOP_HIT"
                    pnl_pct = ((entry - current_price) / max(entry, 1e-12)) * 100.0
                    msg_note = "🛑 تم ضرب وقف الخسارة."
                elif tp3 > 0 and current_price <= tp3 and last_action != "TP3_REACHED":
                    action = "TP3_REACHED"
                    pnl_pct = ((entry - tp3) / max(entry, 1e-12)) * 100.0
                    msg_note = "🏆 تم الوصول للهدف الثالث TP3 (Fib 1.272)."
                elif tp2 > 0 and current_price <= tp2 and last_action in ("NEW", "TP1_BE"):
                    action = "TP2_REACHED"
                    new_sl = min(sl, tp1) if tp1 > 0 else sl
                    pnl_pct = ((entry - tp2) / max(entry, 1e-12)) * 100.0
                    msg_note = "🥈 تم الوصول للهدف الثاني TP2 (Swing) — خفض الوقف إلى TP1."
                elif tp1 > 0 and current_price <= tp1 and last_action == "NEW":
                    action = "TP1_BE"
                    new_sl = min(sl, entry) if sl > 0 else entry
                    msg_note = "🥇 تم الوصول لـ TP1 (Fib 0.382) — تأمين الوقف على الدخول (Break-Even)."

            if action == "HOLD":
                continue

            d = decimals_for(current_price)
            msg = (
                f"🛡️ <b>متابعة صفقة — {STRATEGY_TITLE}</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"💎 <b>الأصل:</b> <code>{pos['resolved']}</code> ({side})\n"
                f"💵 <b>السعر اللحظي:</b> <code>{format_num(current_price, d)}</code>\n"
                f"📍 <b>الدخول:</b> <code>{format_num(entry, d)}</code>\n"
                f"🛑 <b>الوقف المحدّث:</b> <code>{format_num(new_sl, d)}</code>\n"
                f"🎯 <b>الأهداف:</b> TP1 <code>{format_num(tp1, d)}</code> | "
                f"TP2 <code>{format_num(tp2, d)}</code> | TP3 <code>{format_num(tp3, d)}</code>\n\n"
                f"{msg_note}"
            )
            if tg_send(msg, chat_id or TELEGRAM_CHAT_ID):
                _inc_stat("guard_alerts_sent", 1)

            if action == "STOP_HIT":
                outcome = (
                    "WIN"
                    if (last_action in ("TP1_BE", "TP2_REACHED") or pnl_pct >= 0)
                    else "LOSS"
                )
                _record_closed_trade_and_maybe_report(pos, outcome, pnl_pct, chat_id)
                db_query(
                    "DELETE FROM tracked_positions WHERE signal_id = ?",
                    (pos["signal_id"],),
                )
            elif action == "TP3_REACHED":
                _record_closed_trade_and_maybe_report(pos, "WIN", pnl_pct, chat_id)
                db_query(
                    "DELETE FROM tracked_positions WHERE signal_id = ?",
                    (pos["signal_id"],),
                )
            else:
                db_query(
                    "UPDATE tracked_positions SET stop_loss = ?, last_action = ?, updated_ts = ? WHERE signal_id = ?",
                    (new_sl, action, time.time(), pos["signal_id"]),
                )
            _invalidate_positions_cache()
        except Exception as exc:
            logger.debug("Monitor position error for %s: %s", pos.get("resolved"), exc)


def analyze_symbol(
    symbol_raw,
    chat_id=None,
    manual=False,
    direction_counts=None,
    btc_bullish=None,
    btc_closes=None,
    send_wait_report=True,
):
    sym_label = str(symbol_raw or "").strip() or "UNKNOWN"
    try:
        if not manual and _is_excluded_crypto(symbol_raw):
            return False, None

        resolved, h4, asset_type = fetch_ohlcv(symbol_raw, "4h", 260, use_cache=True)
        if not resolved or not h4:
            if manual and send_wait_report:
                tg_send(
                    f"❌ الأصل <code>{sym_label}</code> غير متوفر على BingX Futures.",
                    chat_id,
                )
            return False, None

        ticker = fetch_ticker_info(resolved, use_cache=True)
        vol_24h_usd = ticker.get("volume_24h_usd")

        if vol_24h_usd is not None and float(vol_24h_usd) < MIN_LIQUIDITY_USD:
            if manual and send_wait_report:
                tg_send(
                    f"⚪ <code>{resolved}</code>\n<code>مستبعد — سيولة 24h أقل من 5M USD ({float(vol_24h_usd):,.0f})</code>",
                    chat_id,
                )
            return False, None

        ob = (
            fetch_order_book_info(resolved)
            if (vol_24h_usd is None or float(vol_24h_usd) >= ENTRY_MIN_LIQUIDITY_USD)
            else None
        )

        _inc_stat("scanned_pairs", 1)
        direction, closed_price, signal = engine.analyze_multi_timeframe(
            ohlcv_4h=h4,
            asset_type=asset_type,
            btc_bullish=btc_bullish,
            btc_closes=btc_closes,
            order_book=ob,
            volume_24h_usd=vol_24h_usd,
        )

        details = (signal or {}).get("details") or {}
        live_price = float(ticker.get("price") or 0.0) or closed_price

        if direction in ("LONG", "SHORT") and _passes_strategy_filters(
            direction, signal, details, manual=manual
        ):
            if not manual:
                if _is_signal_stale_by_live_price(direction, live_price, signal):
                    return False, signal
                if _has_max_open_positions() or _is_duplicate_active_position(resolved):
                    return False, signal
                if direction_counts is not None:
                    if direction_counts.get("TOTAL", 0) >= MAX_TOTAL_SIGNALS_PER_SCAN:
                        return False, signal
                    if direction_counts.get(direction, 0) >= MAX_PER_DIRECTION_PER_SCAN:
                        return False, signal

            key = f"{STRATEGY_NAME}:{_extract_base_symbol(resolved)}:{direction}"
            now_ts = time.time()
            with cache_lock:
                last_sent = _sent_signals_cache.get(key, 0)
                if not manual and (now_ts - last_sent) < SIGNAL_COOLDOWN_SECONDS:
                    return False, signal

            d = decimals_for(live_price)
            tps = list(signal.get("take_profits") or [])
            tp1 = tps[0] if len(tps) > 0 else 0.0
            tp2 = tps[1] if len(tps) > 1 else tp1
            tp3 = tps[2] if len(tps) > 2 else tp2
            dir_badge = "🟢 LONG (شراء)" if direction == "LONG" else "🔴 SHORT (بيع)"

            msg = (
                "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"⚡ <b>{STRATEGY_TITLE} — {dir_badge}</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"📊 <b>الأصل:</b> <code>{resolved}</code>\n"
                f"💵 <b>السعر اللحظي:</b> <code>{format_num(live_price, d)}</code> | "
                f"<b>إغلاق 4H:</b> <code>{format_num(closed_price, d)}</code>\n"
                f"⭐ <b>التقييم:</b> <code>{signal.get('score', 85)}/100</code>\n"
                f"🧭 <b>الحالة:</b> <code>{details.get('regime', 'N/A')}</code>\n"
                f"📍 <b>المنطقة:</b> <code>{format_num(signal.get('entry_low'), d)} - {format_num(signal.get('entry_high'), d)}</code>\n"
                f"🛑 <b>وقف الخسارة:</b> <code>{format_num(signal.get('stop_loss'), d)}</code> "
                f"(<code>{details.get('risk_pct', 0)}%</code>)\n"
                f"🥇 <b>TP1 (Fib 0.382):</b> <code>{format_num(tp1, d)}</code>\n"
                f"🥈 <b>TP2 (Swing):</b> <code>{format_num(tp2, d)}</code>\n"
                f"🏆 <b>TP3 (Fib 1.272):</b> <code>{format_num(tp3, d)}</code>\n"
                f"⚖️ <b>R:R:</b> <code>{signal.get('rr_ratio', 'N/A')}</code>\n\n"
                f"🧠 <b>السبب:</b>\n<code>{signal.get('reason', '')}</code>"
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
            reasons = (
                details.get("reasons")
                or signal.get("reasons")
                or [signal.get("reason", "WAIT")]
            )
            vol_note = (
                f"\n💧 <b>سيولة BingX 24h:</b> <code>{float(vol_24h_usd):,.0f} USD</code>"
                if vol_24h_usd is not None
                else ""
            )
            tg_send(
                f"⚪ <code>{resolved}</code>\n"
                f"<code>{signal.get('reason', 'WAIT')}</code>{vol_note}\n"
                f"📋 <b>الأسباب:</b>\n<code>"
                + "\n".join(f"• {r}" for r in reasons[:6])
                + "</code>",
                chat_id,
            )
        return False, signal
    except Exception as exc:
        _inc_stat("errors", 1)
        logger.exception("Analyze %s error: %s", symbol_raw, exc)
        if manual and send_wait_report:
            tg_send(
                f"⚪ <code>{sym_label}</code>\n<code>تعذر إتمام الفحص حالياً.</code>",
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
        monitor_tracked_positions(chat_id=chat_id)
        btc_bullish, btc_closes = get_btc_context(force=True)
        macro_info = get_macro_long_regime(force=True)
        if is_manual_scan:
            tg_send(
                f"⚡ جارٍ فحص أزواج BingX Futures ({STRATEGY_TITLE})...\n{macro_info.get('summary', '')}",
                chat_id,
            )
        symbols = get_full_market_universe(
            auto_scan=(not is_manual_scan), manual_scan=is_manual_scan
        )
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
                    btc_closes=btc_closes,
                    send_wait_report=False,
                )
                if ok:
                    found += 1
            except Exception as exc:
                _inc_stat("errors", 1)
                logger.debug("Scan skip %s: %s", sym, exc)
            time.sleep(0.03)

        if is_manual_scan:
            tg_send(
                f"✅ انتهى الفحص ({STRATEGY_TITLE}).\n🔎 المفحوصة: {len(symbols)}\n🔥 المؤهلة: {found} "
                f"(LONG: {direction_counts['LONG']} | SHORT: {direction_counts['SHORT']})",
                chat_id,
            )
    finally:
        scan_lock.release()


def background_auto_scheduler():
    time.sleep(12)
    while True:
        try:
            if TELEGRAM_CHAT_ID:
                run_full_scan()
        except Exception as exc:
            logger.exception("Scheduler error: %s", exc)
        time.sleep(SCAN_INTERVAL_SECONDS)


HELP_TEXT = (
    f"⚡ {STRATEGY_TITLE} BOT\n━━━━━━━━━━━━━━━━━━\n"
    "• أرسل رمز عملة (مثل BTC أو ETH) للفحص الفوري.\n"
    "• /scan لفحص السوق ومتابعة الصفقات.\n"
    "• /debug [BTC ETH...] لعرض أسباب الرفض.\n"
    "• /stats لعرض سجل الناجحة والخسرانة.\n"
    "• /regime لعرض حالة 4H.\n"
    "• /positions لعرض الصفقات، /clearpos لمسحها.\n"
    "• /health للتحقق من الحالة."
)


def handle_update(data):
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
        tg_send(f"🟢 <b>BOT ONLINE</b> — {STRATEGY_TITLE}", chat_id)
    elif cmd == "/regime":
        info = get_macro_long_regime(force=True)
        tg_send(info["summary"], chat_id)
    elif cmd == "/stats":
        tg_send(_build_stats_summary(), chat_id)
    elif cmd == "/debug":
        extra_syms = [f"{_extract_base_symbol(s)}/USDT:USDT" for s in parts[1:5]]
        tg_send(_build_debug_report(extra_syms or LEAD_CRYPTO_SYMBOLS), chat_id)
    elif cmd in ("/scan", "/gainers"):
        threading.Thread(target=run_full_scan, args=(chat_id,), daemon=True).start()
    elif cmd == "/positions":
        pos_list = get_active_positions()
        if not pos_list:
            tg_send("📭 لا توجد صفقات نشطة حالياً.", chat_id)
        else:
            lines = ["🛡️ الصفقات المتابعة:\n"]
            for p in pos_list:
                d = decimals_for(p["entry_price"])
                lines.append(
                    f"• {p['resolved']} ({p['direction']}) | دخول: {format_num(p['entry_price'], d)} | "
                    f"وقف: {format_num(p['stop_loss'], d)} | TP1: {format_num(p['tp1'], d)} | "
                    f"TP2: {format_num(p['tp2'], d)} | TP3: {format_num(p.get('tp3') or p['tp2'], d)} | {p['last_action']}"
                )
            tg_send("\n".join(lines), chat_id)
    elif cmd == "/clearpos":
        clear_tracked_positions()
        tg_send("🧹 تم مسح قائمة الصفقات المتابعة.", chat_id)
    else:
        analyze_symbol(parts[0], chat_id=chat_id, manual=True, send_wait_report=True)


@app.route("/")
def index():
    with stats_lock:
        stats_snap = dict(scan_stats)
    return jsonify(
        {
            "status": "running",
            "strategy": STRATEGY_NAME,
            "min_score": AUTO_MIN_SCORE,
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
    threading.Thread(target=configure_webhook, daemon=True).start()
    threading.Thread(target=background_auto_scheduler, daemon=True).start()


bootstrap()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), threaded=True)
