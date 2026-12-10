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
logger = logging.getLogger("MainBotV139")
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

# ------------------------------------------------------------------
# Binance Futures Configuration (Cross Margin, 15x, 30% Balance, 40/35/25 TP)
# ------------------------------------------------------------------
BINANCE_API_KEY = os.environ.get("BINANCE_API_KEY", "").strip()
BINANCE_SECRET_KEY = (
    os.environ.get("BINANCE_SECRET_KEY", "").strip()
    or os.environ.get("BINANCE_API_SECRET", "").strip()
)
BINANCE_AUTO_TRADE = (
    os.environ.get("BINANCE_AUTO_TRADE", "false").strip().lower() in ("1", "true", "yes", "on")
)
BINANCE_MARGIN_MODE = os.environ.get("BINANCE_MARGIN_MODE", "cross").strip().lower()
BINANCE_LEVERAGE = int(float(os.environ.get("BINANCE_LEVERAGE", "15")))
BINANCE_MARGIN_PCT = float(os.environ.get("BINANCE_MARGIN_PCT", "0.30"))
TP1_CLOSE_PCT = float(os.environ.get("TP1_CLOSE_PCT", "0.40"))
TP2_CLOSE_PCT = float(os.environ.get("TP2_CLOSE_PCT", "0.35"))
TP3_CLOSE_PCT = float(os.environ.get("TP3_CLOSE_PCT", "0.25"))

binance_futures = ccxt.binance(
    {
        "apiKey": BINANCE_API_KEY,
        "secret": BINANCE_SECRET_KEY,
        "enableRateLimit": True,
        "timeout": 20000,
        "options": {
            "defaultType": "future",
            "adjustForTimeDifference": True,
        },
    }
)
binance_lock = threading.RLock()
_binance_markets_loaded = False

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
# MY EXPERT V139 Configuration Defaults
# ------------------------------------------------------------------
BASE_MIN_SCORE = max(int(os.environ.get("MIN_SIGNAL_SCORE", "80")), 80)
AUTO_MIN_SCORE = max(int(os.environ.get("AUTO_MIN_SCORE", "80")), 80)
AUTO_MIN_RVOL = float(os.environ.get("AUTO_MIN_RVOL", "1.0"))
MAX_ALLOWED_RISK_PCT = float(os.environ.get("MAX_RISK_PCT", "6.5"))
MAX_AUTO_RISK_PCT = min(float(os.environ.get("MAX_AUTO_RISK_PCT", "1.0")), 1.0)
MAX_STOP_PCT = float(os.environ.get("MAX_STOP_PCT", "6.5"))
BOT_CAPITAL = float(os.environ.get("BOT_CAPITAL", "10000.0"))
BOT_RISK_PER_TRADE = min(
    max(float(os.environ.get("BOT_RISK_PER_TRADE", "0.005")), 0.001), 0.01
)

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
    "binance_orders_sent": 0,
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
OHLCV_CACHE_TTL_SECONDS = int(os.environ.get("OHLCV_CACHE_TTL_SECONDS", "30"))

SIGNAL_COOLDOWN_SECONDS = int(os.environ.get("SIGNAL_COOLDOWN_SECONDS", "7200"))
MAX_TOTAL_SIGNALS_PER_SCAN = 3
MAX_PER_DIRECTION_PER_SCAN = 2
MAX_AUTO_SCAN_SYMBOLS = int(os.environ.get("MAX_AUTO_SCAN_SYMBOLS", "120"))
MAX_MANUAL_SCAN_SYMBOLS = int(os.environ.get("MAX_MANUAL_SCAN_SYMBOLS", "160"))
MAX_TRACKED_POSITIONS = 3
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


def _passes_v139_filters(direction, signal, details, manual=False):
    if direction not in ("LONG", "SHORT") or not signal or not details:
        return False
    try:
        score = int(signal.get("score") or 0)
    except Exception:
        score = 0
    if score < max(80, AUTO_MIN_SCORE):
        return False

    try:
        stop_pct = float(details.get("risk_pct") or 0.0)
    except Exception:
        stop_pct = 999.0
    if stop_pct <= 0 or stop_pct > MAX_STOP_PCT:
        return False

    if manual:
        return True

    try:
        rvol = float(details.get("rvol") or 0.0)
    except Exception:
        rvol = 0.0

    regime = str(details.get("regime") or "")
    obv_ok = bool(details.get("obv_aligned"))
    ignition = bool(details.get("ignition_ready"))

    if regime == "High Volatility" and not (score >= 88 and obv_ok and rvol >= 1.5):
        return False
    if regime == "Sideways Market" and score < 85:
        return False
    if rvol < AUTO_MIN_RVOL and not ignition:
        return False
    return True


def _is_signal_stale_by_live_price(direction, live_price, signal):
    try:
        lp = float(live_price or 0.0)
        if lp <= 0:
            return False
        tps = list(signal.get("take_profits") or [])
        tp1 = float(tps[0]) if len(tps) > 0 and tps[0] is not None else 0.0
        entry_high = float(signal.get("entry_high") or 0.0)
        entry_low = float(signal.get("entry_low") or 0.0)
        if direction == "LONG":
            if tp1 > entry_high > 0 and lp >= entry_high + (tp1 - entry_high) * 0.85:
                return True
        elif direction == "SHORT":
            if 0 < tp1 < entry_low and lp <= entry_low - (entry_low - tp1) * 0.85:
                return True
        return False
    except Exception:
        return False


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
                last_action TEXT DEFAULT 'NEW',
                created_ts REAL NOT NULL,
                updated_ts REAL NOT NULL
            )
            """
        )
        existing = db_query("SELECT COUNT(*) AS cnt FROM tracked_positions", one=True)
        if existing and int(existing["cnt"] or 0) == 0:
            snap = _get_state_kv("positions_snapshot", [])
            if isinstance(snap, list) and snap:
                for p in snap[:MAX_TRACKED_POSITIONS]:
                    db_query(
                        """
                        INSERT OR IGNORE INTO tracked_positions
                        (signal_id, symbol_raw, resolved, direction, entry_price, stop_loss, tp1, tp2, tp3, last_action, created_ts, updated_ts)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            p.get("signal_id") or uuid.uuid4().hex[:16],
                            p.get("symbol_raw", ""),
                            p.get("resolved", ""),
                            p.get("direction", "LONG"),
                            float(p.get("entry_price") or 0.0),
                            float(p.get("stop_loss") or 0.0),
                            float(p.get("tp1") or 0.0),
                            float(p.get("tp2") or 0.0),
                            float(p.get("tp3") or 0.0),
                            p.get("last_action", "NEW"),
                            float(p.get("created_ts") or time.time()),
                            float(p.get("updated_ts") or time.time()),
                        ),
                    )
    except Exception as exc:
        logger.error("DB init error: %s", exc)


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
        while len(tps) < 3:
            tps.append(0.0)
        e_low = float(signal.get("entry_low") or 0.0)
        e_high = float(signal.get("entry_high") or 0.0)
        entry_price = float(signal.get("entry_price") or 0.0)
        if entry_price <= 0:
            entry_price = (
                (e_low + e_high) / 2.0
                if (e_low > 0 and e_high > 0)
                else max(e_low, e_high)
            )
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


def _find_active_position(resolved):
    try:
        base_sym = _extract_base_symbol(resolved)
        for pos in get_active_positions():
            pos_base = _extract_base_symbol(pos.get("resolved"))
            if pos_base == base_sym:
                return pos
        return None
    except Exception:
        return None


def _is_duplicate_active_position(resolved):
    return _find_active_position(resolved) is not None


def _has_max_open_positions():
    return len(get_active_positions()) >= MAX_TRACKED_POSITIONS


def ex_call(fn, *args, **kwargs):
    with exchange_lock:
        return fn(*args, **kwargs)


# ------------------------------------------------------------------
# Binance Futures Execution & Management Helpers
# ------------------------------------------------------------------
def _binance_call(fn, *args, **kwargs):
    with binance_lock:
        return fn(*args, **kwargs)


def _ensure_binance_markets():
    global _binance_markets_loaded
    if not BINANCE_API_KEY or not BINANCE_SECRET_KEY:
        raise RuntimeError("BINANCE_API_KEY or BINANCE_SECRET_KEY is not set.")
    with binance_lock:
        if not _binance_markets_loaded:
            binance_futures.load_markets()
            _binance_markets_loaded = True


def _resolve_binance_futures_symbol(symbol_raw):
    _ensure_binance_markets()
    base = _extract_base_symbol(symbol_raw)
    if not base:
        return None
    candidates = [
        f"{base}/USDT:USDT",
        f"{base}/USDT",
    ]
    for sym in candidates:
        if sym in binance_futures.markets:
            return sym
    return f"{base}/USDT:USDT"


def _configure_binance_cross_and_leverage(bn_symbol, leverage=BINANCE_LEVERAGE):
    try:
        _binance_call(binance_futures.set_margin_mode, BINANCE_MARGIN_MODE, bn_symbol)
    except Exception as exc:
        logger.debug("Binance set_margin_mode (%s): %s", bn_symbol, exc)
    try:
        _binance_call(binance_futures.set_leverage, int(leverage), bn_symbol)
    except Exception as exc:
        logger.warning("Binance set_leverage (%s, %sx): %s", bn_symbol, leverage, exc)


def _get_binance_usdt_available():
    _ensure_binance_markets()
    bal = _binance_call(binance_futures.fetch_balance)
    usdt_info = bal.get("USDT") or {}
    free_amt = float(usdt_info.get("free") or 0.0)
    if free_amt <= 0:
        free_amt = float(usdt_info.get("available") or 0.0)
    return free_amt


def _place_binance_reduce_only_limit(bn_symbol, close_side, amount, price):
    if amount <= 0 or price <= 0:
        return None
    amt_str = binance_futures.amount_to_precision(bn_symbol, amount)
    px_str = binance_futures.price_to_precision(bn_symbol, price)
    amt_val = float(amt_str)
    px_val = float(px_str)
    if amt_val <= 0 or px_val <= 0:
        return None
    return _binance_call(
        binance_futures.create_order,
        bn_symbol,
        "limit",
        close_side,
        amt_val,
        px_val,
        {"reduceOnly": True, "timeInForce": "GTC"},
    )


def _place_binance_stop_market(bn_symbol, close_side, amount, stop_price):
    if amount <= 0 or stop_price <= 0:
        return None
    amt_str = binance_futures.amount_to_precision(bn_symbol, amount)
    stop_str = binance_futures.price_to_precision(bn_symbol, stop_price)
    amt_val = float(amt_str)
    stop_val = float(stop_str)
    if amt_val <= 0 or stop_val <= 0:
        return None
    return _binance_call(
        binance_futures.create_order,
        bn_symbol,
        "STOP_MARKET",
        close_side,
        amt_val,
        None,
        {"stopPrice": stop_val, "reduceOnly": True},
    )


def execute_binance_futures_trade(direction, signal, fallback_price=0.0):
    if not BINANCE_AUTO_TRADE:
        return {"executed": False, "reason": "BINANCE_AUTO_TRADE is disabled"}
    if not BINANCE_API_KEY or not BINANCE_SECRET_KEY:
        return {"executed": False, "reason": "Missing Binance API keys"}

    side = str(direction or "").upper()
    if side not in ("LONG", "SHORT"):
        return {"executed": False, "reason": "Invalid direction"}

    bn_symbol = _resolve_binance_futures_symbol(
        signal.get("symbol") or signal.get("resolved") or ""
    )
    if not bn_symbol:
        return {"executed": False, "reason": "Could not resolve Binance symbol"}

    try:
        _configure_binance_cross_and_leverage(bn_symbol, leverage=BINANCE_LEVERAGE)
        avail_usdt = _get_binance_usdt_available()
        if avail_usdt <= 0:
            return {"executed": False, "reason": "Zero USDT available in Binance Futures"}

        margin_to_use = avail_usdt * max(min(BINANCE_MARGIN_PCT, 0.95), 0.01)
        notional_usdt = margin_to_use * max(BINANCE_LEVERAGE, 1)

        entry_price = float(signal.get("entry_price") or 0.0)
        if entry_price <= 0:
            e_low = float(signal.get("entry_low") or 0.0)
            e_high = float(signal.get("entry_high") or 0.0)
            if e_low > 0 and e_high > 0:
                entry_price = (e_low + e_high) / 2.0
            else:
                entry_price = max(e_low, e_high, float(fallback_price or 0.0))

        if entry_price <= 0:
            ticker = _binance_call(binance_futures.fetch_ticker, bn_symbol)
            entry_price = float(ticker.get("last") or ticker.get("close") or 0.0)

        if entry_price <= 0:
            return {"executed": False, "reason": "Invalid entry/market price"}

        raw_qty = notional_usdt / entry_price
        qty = float(binance_futures.amount_to_precision(bn_symbol, raw_qty))
        if qty <= 0:
            return {"executed": False, "reason": "Calculated quantity is zero"}

        order_side = "buy" if side == "LONG" else "sell"
        close_side = "sell" if side == "LONG" else "buy"

        entry_order = _binance_call(
            binance_futures.create_order,
            bn_symbol,
            "market",
            order_side,
            qty,
        )
        _inc_stat("binance_orders_sent", 1)

        filled_qty = float(entry_order.get("filled") or qty)
        if filled_qty <= 0:
            filled_qty = qty

        tps = list(signal.get("take_profits") or [])
        tp1 = float(tps[0]) if len(tps) > 0 and tps[0] is not None else 0.0
        tp2 = float(tps[1]) if len(tps) > 1 and tps[1] is not None else 0.0
        tp3 = float(tps[2]) if len(tps) > 2 and tps[2] is not None else 0.0
        sl = float(signal.get("stop_loss") or 0.0)

        qty_tp1 = float(binance_futures.amount_to_precision(bn_symbol, filled_qty * TP1_CLOSE_PCT))
        qty_tp2 = float(binance_futures.amount_to_precision(bn_symbol, filled_qty * TP2_CLOSE_PCT))
        qty_tp3 = float(binance_futures.amount_to_precision(bn_symbol, max(filled_qty - qty_tp1 - qty_tp2, 0.0)))

        if tp1 > 0 and qty_tp1 > 0:
            _place_binance_reduce_only_limit(bn_symbol, close_side, qty_tp1, tp1)
            _inc_stat("binance_orders_sent", 1)
        if tp2 > 0 and qty_tp2 > 0:
            _place_binance_reduce_only_limit(bn_symbol, close_side, qty_tp2, tp2)
            _inc_stat("binance_orders_sent", 1)
        if tp3 > 0 and qty_tp3 > 0:
            _place_binance_reduce_only_limit(bn_symbol, close_side, qty_tp3, tp3)
            _inc_stat("binance_orders_sent", 1)

        if sl > 0:
            _place_binance_stop_market(bn_symbol, close_side, filled_qty, sl)
            _inc_stat("binance_orders_sent", 1)

        return {
            "executed": True,
            "symbol": bn_symbol,
            "side": side,
            "qty": filled_qty,
            "margin_usdt": round(margin_to_use, 4),
            "leverage": BINANCE_LEVERAGE,
            "margin_mode": BINANCE_MARGIN_MODE,
        }
    except Exception as exc:
        _inc_stat("errors", 1)
        logger.exception("Binance Futures trade execution error (%s): %s", bn_symbol, exc)
        return {"executed": False, "reason": str(exc)}


def sync_binance_breakeven_on_tp1(pos, new_sl_price):
    if not BINANCE_AUTO_TRADE:
        return False
    if not BINANCE_API_KEY or not BINANCE_SECRET_KEY:
        return False
    bn_symbol = _resolve_binance_futures_symbol(pos.get("resolved") or pos.get("symbol_raw") or "")
    if not bn_symbol or float(new_sl_price or 0.0) <= 0:
        return False
    try:
        _ensure_binance_markets()
        open_orders = _binance_call(binance_futures.fetch_open_orders, bn_symbol)
        for o in open_orders or []:
            o_type = str(o.get("type") or "").upper()
            if "STOP" in o_type:
                try:
                    _binance_call(binance_futures.cancel_order, o["id"], bn_symbol)
                except Exception:
                    pass

        positions = _binance_call(binance_futures.fetch_positions, [bn_symbol])
        rem_qty = 0.0
        for p in positions or []:
            amt = abs(float(p.get("contracts") or p.get("positionAmt") or 0.0))
            if amt > 0:
                rem_qty = amt
                break
        if rem_qty <= 0:
            total_entry = float(pos.get("entry_price") or 0.0)
            rem_qty = max(total_entry * 0.0, 0.0)
            # احتياطي إذا لم تُعد fetch_positions كمية واضحة: إغلاق النسبة المتبقية بعد TP1 (60%)
            # يُفضّل الاعتماد على positionAmt الفعلي من المنصة أعلاه
            return False

        side = str(pos.get("direction") or "LONG").upper()
        close_side = "sell" if side == "LONG" else "buy"
        _place_binance_stop_market(bn_symbol, close_side, rem_qty, float(new_sl_price))
        _inc_stat("binance_orders_sent", 1)
        return True
    except Exception as exc:
        logger.warning("Binance breakeven SL sync error (%s): %s", bn_symbol, exc)
        return False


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
                bid = float(t.get("bid") or 0.0)
                ask = float(t.get("ask") or 0.0)
                last = float(t.get("last") or t.get("close") or 0.0)
                if q_vol < 1_500_000.0:
                    continue
                if bid > 0 and ask > 0 and last > 0:
                    spread_pct = ((ask - bid) / last) * 100.0
                    if spread_pct > 0.35:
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


def _simple_trend_label(bars, tf_name):
    try:
        df = engine._closed_df(engine.prepare_dataframe(bars))
        if df is None or len(df) < 5:
            return f"{tf_name}: NEUTRAL"
        c = float(df["close"].iloc[-1])
        ema50 = float(engine.calculate_ema(df["close"], min(50, len(df))).iloc[-1])
        if c > ema50 * 1.003:
            return f"{tf_name}: BULLISH"
        if c < ema50 * 0.997:
            return f"{tf_name}: BEARISH"
        return f"{tf_name}: NEUTRAL"
    except Exception:
        return f"{tf_name}: NEUTRAL"


def get_btc_bullish_status(force=False):
    now_ts = time.time()
    with cache_lock:
        if not force and (now_ts - _btc_regime_cache["ts"]) < 900:
            return bool(_btc_regime_cache["bullish"])
    try:
        _, h4_bars, _ = fetch_ohlcv("BTC/USDT:USDT", "4h", 160, use_cache=not force)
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
        _, h4_bars, _ = fetch_ohlcv("BTC/USDT:USDT", "4h", 160, use_cache=not force)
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
            resolved, h4_bars, _ = fetch_ohlcv(sym, "4h", 160, use_cache=not force)
            h1_bars = _safe_secondary_tf(sym, "1h", 160, not force)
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

    title = "🏛️ MY EXPERT V139 — SWING MARKET REGIME"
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
            daily = _safe_secondary_tf(sym, "1d", 120, True)
            h1 = _safe_secondary_tf(sym, "1h", 220, True)
            m15 = _safe_secondary_tf(sym, "15m", 160, True)
            _, _, sig = engine.analyze_multi_timeframe(
                ohlcv_daily=daily,
                ohlcv_4h=h4,
                ohlcv_1h=h1,
                ohlcv_15m=m15,
                asset_type=asset_type,
                btc_bullish=btc_bullish,
                btc_closes=btc_closes,
            )
            det = (sig or {}).get("details") or {}
            rvol = det.get("rvol", "N/A")
            cand = det.get("best_candidate", "V139")
            reason = str((sig or {}).get("reason") or "")
            short_reason = (
                reason.split("(")[-1].split(")")[0]
                if "(" in reason and ")" in reason
                else reason[:50]
            )
            lines.append(
                f"• {_extract_base_symbol(resolved)}: {cand} | RVOL {rvol}x | {short_reason} (Min 80)"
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
            tps = [pos["tp1"], pos["tp2"], pos["tp3"]]
            res = engine.evaluate_open_position(
                direction=side,
                entry_price=pos["entry_price"],
                stop_loss=pos["stop_loss"],
                take_profits=tps,
                current_price=current_price,
                candles_15m=m15,
            )
            action = res.get("action", "HOLD")
            if action == "HOLD" or action == pos.get("last_action"):
                continue

            new_sl = float(pos["stop_loss"])
            if float(res.get("new_stop_loss") or 0.0) > 0:
                new_sl = float(res["new_stop_loss"])
            elif action == "TP1_REACHED" and float(pos.get("entry_price") or 0.0) > 0:
                new_sl = float(pos["entry_price"])

            be_note = ""
            if action == "TP1_REACHED" and float(pos.get("entry_price") or 0.0) > 0:
                new_sl = float(pos["entry_price"])
                be_note = "\n🔒 تم تحريك وقف الخسارة إلى نقطة الدخول (Breakeven) بعد TP1."
                sync_binance_breakeven_on_tp1(pos, new_sl)

            d = decimals_for(current_price)
            msg = (
                "🛡️ <b>متابعة صفقة — MY EXPERT V139</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"💎 <b>الأصل:</b> <code>{pos['resolved']}</code> ({side})\n"
                f"💵 <b>السعر اللحظي:</b> <code>{format_num(current_price, d)}</code>\n"
                f"📍 <b>الدخول المرجعي:</b> <code>{format_num(pos['entry_price'], d)}</code>\n"
                f"🛑 <b>الوقف المحدّث:</b> <code>{format_num(new_sl, d)}</code>\n"
                f"🎯 <b>الأهداف:</b> TP1 <code>{format_num(pos['tp1'], d)}</code> | TP2 <code>{format_num(pos['tp2'], d)}</code> | TP3 <code>{format_num(pos['tp3'], d)}</code>\n\n"
                f"{res.get('message', '')}{be_note}"
            )
            target_chat = chat_id or TELEGRAM_CHAT_ID
            if tg_send(msg, target_chat):
                _inc_stat("guard_alerts_sent", 1)
            if action in ("STOP_HIT", "TP3_REACHED"):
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
            time.sleep(0.1)
        except Exception as exc:
            logger.debug(
                "Monitor position error for %s: %s", pos.get("resolved"), exc
            )


def analyze_symbol(
    symbol_raw, chat_id=None, manual=False, direction_counts=None, btc_bullish=None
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
            if manual:
                tg_send(
                    f"❌ الأصل <code>{sym_label}</code> غير متوفر حالياً على BingX Futures أو بياناته غير كافية.",
                    chat_id,
                )
            return False, None

        daily = _safe_secondary_tf(symbol_raw, "1d", 120, use_cache)
        h1 = _safe_secondary_tf(symbol_raw, "1h", 220, use_cache)
        m15 = _safe_secondary_tf(symbol_raw, "15m", 160, use_cache)

        active_pos = None
        if manual:
            try:
                active_pos = _find_active_position(resolved)
            except Exception:
                active_pos = None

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
        )

        live_price = fetch_live_price(resolved, fallback_price=closed_price)
        display_price = live_price if live_price > 0 else closed_price

        details = (signal or {}).get("details") or {}
        try:
            sig_score = int((signal or {}).get("score") or 0)
        except Exception:
            sig_score = 0

        if direction in ("LONG", "SHORT") and _passes_v139_filters(
            direction, signal, details, manual=manual
        ):
            if not manual:
                if _is_signal_stale_by_live_price(direction, live_price, signal):
                    return False, signal
                if _has_max_open_positions():
                    return False, signal
                if _is_duplicate_active_position(resolved):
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

            exec_note = ""
            if not manual and BINANCE_AUTO_TRADE:
                sig_payload = dict(signal or {})
                sig_payload["symbol"] = symbol_raw
                sig_payload["resolved"] = resolved
                exec_res = execute_binance_futures_trade(
                    direction, sig_payload, fallback_price=display_price
                )
                if exec_res.get("executed"):
                    exec_note = (
                        f"\n⚡ <b>تنفيذ Binance Futures:</b> <code>{exec_res.get('symbol')}</code> "
                        f"({exec_res.get('margin_mode')} {exec_res.get('leverage')}x | "
                        f"Margin: <code>{exec_res.get('margin_usdt')}</code> USDT | "
                        f"Qty: <code>{exec_res.get('qty')}</code> | TP: 40%/35%/25%)"
                    )
                else:
                    exec_note = f"\n⚠️ <b>لم يُنفّذ على Binance:</b> <code>{exec_res.get('reason')}</code>"

            d = decimals_for(display_price)
            tps = list(signal.get("take_profits") or [])
            while len(tps) < 3:
                tps.append(0)
            final_target = (
                signal.get("final_target") or details.get("final_target") or tps[2]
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
                or "حد أقصى 7 أيام (أو إلغاء فوري عند تغير الهيكل)"
            )
            news_status = details.get(
                "news_filter", "UNAVAILABLE (No verified live news feed configured)"
            )

            dir_badge = "🟢 LONG (شراء)" if direction == "LONG" else "🔴 SHORT (بيع)"
            invalidation_txt = (
                f"إغلاق شمعة أسفل مستوى الإبطال/الوقف <code>{format_num(invalidation_val, d)}</code> أو تغير هيكل 4H/1H."
                if direction == "LONG"
                else f"إغلاق شمعة أعلى مستوى الإبطال/الوقف <code>{format_num(invalidation_val, d)}</code> أو تغير هيكل 4H/1H."
            )

            pos_note = ""
            if manual and active_pos:
                pos_note = (
                    f"\n📌 <b>تنبيه: توجد صفقة نشطة بالفعل</b> (<code>{active_pos.get('direction')}</code> | "
                    f"دخول: <code>{format_num(active_pos.get('entry_price'), d)}</code> | "
                    f"وقف: <code>{format_num(active_pos.get('stop_loss'), d)}</code>)\n"
                )
            else:
                pos_note = "\n"

            msg = (
                "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"🏛️ <b>MY EXPERT V139 — {dir_badge}</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"📊 <b>اسم الأصل:</b> <code>{resolved}</code>\n"
                f"🏷️ <b>السوق:</b> 🪙 Crypto Swing | 🏦 <b>التنفيذ:</b> Binance Futures ({BINANCE_MARGIN_MODE.upper()} {BINANCE_LEVERAGE}x | {int(BINANCE_MARGIN_PCT*100)}%)\n"
                f"💵 <b>السعر اللحظي (Live):</b> <code>{format_num(live_price, d)}</code> | <b>إغلاق التحليل:</b> <code>{format_num(closed_price, d)}</code>\n"
                f"⭐ <b>التقييم من 100:</b> <code>{sig_score}/100</code> ({details.get('quality', 'GOOD')})\n"
                f"🧭 <b>الاتجاه على الفريمات:</b> <code>{details.get('tf_alignment', 'N/A')}</code>\n"
                f"🌊 <b>حالة السوق:</b> <code>{details.get('regime', 'Trend')}</code> | <code>{details.get('volume_label', 'N/A')}</code>\n"
                f"💧 <b>منطقة السيولة:</b> <code>{details.get('liquidity_zone_desc', 'Liquidity Pool')}</code>\n"
                f"📍 <b>منطقة الدخول:</b> <code>{format_num(signal.get('entry_low'), d)} - {format_num(signal.get('entry_high'), d)}</code> ({signal.get('zone_source', 'ZONE')})"
                f"{pos_note}"
                f"🛑 <b>وقف الخسارة:</b> <code>{format_num(signal.get('stop_loss'), d)}</code>\n"
                f"🥇 <b>TP1 (40%):</b> <code>{format_num(tps[0], d)}</code>\n"
                f"🥈 <b>TP2 (35%):</b> <code>{format_num(tps[1], d)}</code>\n"
                f"🥉 <b>TP3 (25%):</b> <code>{format_num(tps[2], d)}</code>\n"
                f"🏁 <b>الهدف النهائي:</b> <code>{format_num(final_target, d)}</code>\n"
                f"⚖️ <b>نسبة العائد إلى المخاطرة (TP2):</b> <code>{rr_text}</code>\n"
                f"⚙️ <b>إعدادات التنفيذ:</b> <code>{BINANCE_MARGIN_MODE.upper()} | {BINANCE_LEVERAGE}x | {int(BINANCE_MARGIN_PCT*100)}% رصيد</code>\n"
                f"⏳ <b>صلاحية الإشارة:</b> <code>{expiry_text}</code>\n"
                f"📐 <b>Size ({details.get('effective_risk_budget_pct', 0.5)}% Risk):</b> <code>{details.get('position_size_units', 'N/A')}</code> units\n"
                f"📰 <b>فلتر الأخبار:</b> <code>{news_status}</code>{exec_note}\n\n"
                f"✅ <b>أدلة التأكيد:</b> <code>{details.get('confirmation_evidence', 'Structure + Liquidity')}</code>\n"
                f"🧠 <b>تفصيل التقييم:</b>\n<code>{signal.get('reason', '')}</code>\n"
                f"⚠️ <b>مستوى إبطال الفكرة:</b> <code>{format_num(invalidation_val, d)}</code> — {invalidation_txt}"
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

        if manual:
            reason = (signal or {}).get("reason") or "WAIT — NO TRADE"
            l_d = (details.get("diagnostics") or {}).get("LONG") or {}
            d_live = decimals_for(display_price)
            diag_text = (
                f"• السعر اللحظي (Live): {format_num(live_price, d_live)} | إغلاق التحليل: {format_num(closed_price, d_live)}\n"
                f"• المرشح: {details.get('best_candidate', 'V139')}\n"
                f"• الحالة: {l_d.get('1m', 'N/A')}\n"
                f"• الفريمات: {l_d.get('1w', 'N/A')}\n"
                f"• السيولة/القوة النسبية: {l_d.get('1d', 'N/A')}\n"
                f"• تأكيد 15M: {l_d.get('15m', 'N/A')}"
            )
            pos_block = ""
            if active_pos:
                d_pos = decimals_for(display_price or active_pos.get("entry_price"))
                pos_block = (
                    f"\n📌 <b>صفقة نشطة:</b> <code>{active_pos.get('direction')}</code> | "
                    f"دخول: <code>{format_num(active_pos.get('entry_price'), d_pos)}</code> | "
                    f"وقف: <code>{format_num(active_pos.get('stop_loss'), d_pos)}</code> | "
                    f"حالة: <code>{active_pos.get('last_action', 'NEW')}</code>\n"
                )
            tg_send(
                f"⚪ <code>{resolved}</code>\n"
                f"<code>{reason}</code>\n"
                f"{pos_block}"
                "━━━━━━━━━━━━━━━━━━\n"
                f"📌 MY EXPERT V139 — Institutional Swing Engine (AutoTrade: {BINANCE_AUTO_TRADE} | Min 80/100)\n\n"
                f"📋 <b>تفاصيل الفحص:</b>\n<code>{diag_text}</code>",
                chat_id,
            )
        return False, signal
    except Exception as exc:
        _inc_stat("errors", 1)
        logger.exception("Analyze %s error: %s", symbol_raw, exc)
        if manual:
            tg_send(
                f"⚪ <code>{sym_label}</code>\n"
                "<code>WAIT — NO TRADE (تعذر إتمام الفحص المؤقت لبعض الفريمات، جرّب مجدداً بعد قليل)</code>",
                chat_id,
            )
        return False, None


def run_full_scan(chat_id=None):
    if not scan_lock.acquire(blocking=False):
        if chat_id:
            tg_send("⏳ يوجد فحص قيد التشغيل حاليًا.", chat_id)
        return
    try:
        try:
            monitor_tracked_positions(chat_id=chat_id)
        except Exception as exc:
            logger.debug("Monitor step error: %s", exc)

        btc_bullish = get_btc_bullish_status(force=True)
        macro_info = get_macro_long_regime(force=True)
        if chat_id:
            tg_send(
                "🏛️ جارٍ فحص أزواج Futures وفق محرك MY EXPERT V139 (Min 80/100)...\n"
                f"{macro_info.get('summary', '')}",
                chat_id,
            )
        symbols = get_full_market_universe(
            auto_scan=(chat_id is None), manual_scan=(chat_id is not None)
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
                    manual=False,
                    direction_counts=direction_counts,
                    btc_bullish=btc_bullish,
                )
                if ok:
                    found += 1
            except Exception as exc:
                _inc_stat("errors", 1)
                logger.debug("Scan skip %s: %s", sym, exc)
            time.sleep(0.03)

        leaders_diag = _build_leaders_diagnostics(btc_bullish=btc_bullish)
        logger.info("V139 Leaders check:\n%s", leaders_diag)

        with stats_lock:
            stats_snap = dict(scan_stats)
        logger.info(
            "V139 Market scan complete: total=%s, found=%s, stats=%s",
            len(symbols),
            found,
            stats_snap,
        )
        if chat_id:
            tg_send(
                f"✅ انتهى فحص V139.\n\n"
                f"🔎 الأزواج المفحوصة: {len(symbols)}\n"
                f"🔥 فرص مؤهلة (80+): {found} (LONG: {direction_counts['LONG']} | SHORT: {direction_counts['SHORT']})\n\n"
                f"🧭 <b>حالة العملات القيادية:</b>\n<code>{leaders_diag}</code>",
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
    "🏛️ MY EXPERT V139 — INSTITUTIONAL SWING ENGINE\n━━━━━━━━━━━━━━━━━━\n\n"
    "📌 أرسل أي رمز عملة رقمية (مثل BTC أو ETH أو SOL) للفحص الفوري.\n"
    "🔍 أرسل /scan لفحص الأزواج ومتابعة الصفقات.\n"
    "🌐 أرسل /regime لملخص حالة السوق والاتجاه على 4H و 1H.\n"
    "🛡️ أرسل /positions لعرض الصفقات المتابعة، أو /clearpos لمسحها.\n"
    "💚 أرسل /health للتحقق من حالة البوت.\n"
    "⚡ التنفيذ التلقائي على Binance Futures يُتحكم فيه عبر BINANCE_AUTO_TRADE."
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
                f"🟢 <b>BOT ONLINE</b> — MY EXPERT V139 | Binance AutoTrade: <code>{BINANCE_AUTO_TRADE}</code> ({BINANCE_MARGIN_MODE.upper()} {BINANCE_LEVERAGE}x)",
                chat_id,
            )
        elif cmd == "/regime":
            info = get_macro_long_regime(force=True)
            tg_send(
                f"🌐 حالة السوق والسيولة (4H / 1H)\n━━━━━━━━━━━━━━━━━━\n{info['summary']}",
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
                lines = ["🛡️ الصفقات المتابعة حاليًا:\n"]
                for p in pos_list:
                    d = decimals_for(p["entry_price"])
                    lines.append(
                        f"• {p['resolved']} ({p['direction']}) | دخول: {format_num(p['entry_price'], d)} | "
                        f"وقف: {format_num(p['stop_loss'], d)} | "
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
            "strategy": "MY_EXPERT_V139_SWING",
            "min_score": AUTO_MIN_SCORE,
            "binance_auto_trade": BINANCE_AUTO_TRADE,
            "binance_margin_mode": BINANCE_MARGIN_MODE,
            "binance_leverage": BINANCE_LEVERAGE,
            "binance_margin_pct": BINANCE_MARGIN_PCT,
            "default_risk_pct": round(BOT_RISK_PER_TRADE * 100.0, 2),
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
    logger.info("Bot bootstrapped with MY_EXPERT_V139_SWING.")
    threading.Thread(target=configure_webhook, daemon=True).start()
    threading.Thread(target=background_auto_scheduler, daemon=True).start()


bootstrap()

if __name__ == "__main__":
    app.run(
        host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), threaded=True
    )
