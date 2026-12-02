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
logging.getLogger("yfinance").setLevel(logging.ERROR)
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

SIGNAL_COOLDOWN_SECONDS = 86400 * 3
MAX_SAME_DIRECTION_PER_SCAN = 5
MAX_TRACKED_POSITIONS = 15
POSITION_TTL_SECONDS = 86400 * 30
SCAN_INTERVAL_SECONDS = 21600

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
]
FOREX_AND_METALS = ["XAUUSD=X", "EURUSD=X", "GBPUSD=X", "USDJPY=X", "AUDUSD=X"]
PRIORITY_SYMBOLS = [
    "BTC/USDT:USDT",
    "ETH/USDT:USDT",
    "SOL/USDT:USDT",
    "BNB/USDT:USDT",
    "XRP/USDT:USDT",
    "XAUUSD=X",
    "SOXS",
    "SOXL",
    "NVDA",
    "TSLA",
]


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
                crypto.append(symbol)
        merged = sorted(set(crypto + US_STOCKS_AND_ETFS + FOREX_AND_METALS))
        ordered = _prioritize_universe(merged) or [
            "BTC/USDT:USDT",
            "ETH/USDT:USDT",
            "SOXS",
            "XAUUSD=X",
        ]
        with cache_lock:
            _all_markets_cache = ordered
            _markets_cache_time = time.time()
        return ordered
    except Exception as exc:
        logger.error("Market universe error: %s", exc)
        return ["BTC/USDT:USDT", "ETH/USDT:USDT", "SOXS", "XAUUSD=X"]


def clean_symbol_input(raw):
    s = str(raw).strip().upper().replace(" ", "")
    return s if len(s) >= 2 else None


def _yf_interval(timeframe):
    return {
        "1m": ("10y", "1mo"),
        "1w": ("10y", "1wk"),
        "1d": ("1y", "1d"),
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

        if sym in ("XAU", "XAUUSD", "GOLD"):
            for g_ticker in ("XAUUSD=X", "GC=F"):
                bars = _fetch_yfinance_ohlcv(g_ticker, timeframe)
                if bars:
                    res = ("XAUUSD", bars, "forex")
                    if use_cache:
                        _set_cached_ohlcv(cache_key, res)
                    return res
            return None, None, "unknown"

        forex_aliases = {
            "EURUSD": "EURUSD=X",
            "GBPUSD": "GBPUSD=X",
            "USDJPY": "USDJPY=X",
            "AUDUSD": "AUDUSD=X",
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
        min_bars = 4 if timeframe in ("1w", "1m") else 20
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
        _, w1, _ = fetch_ohlcv("BTC/USDT:USDT", "1w", 80, use_cache=not force)
        _, mn1, _ = fetch_ohlcv("BTC/USDT:USDT", "1m", 48, use_cache=not force)
        if not w1 or len(w1) < 6:
            return True
        df_w = engine._closed_slice(engine.prepare_dataframe(w1), keep_min_bars=5)
        df_m = engine._closed_slice(engine.prepare_dataframe(mn1), keep_min_bars=4)
        m_l = engine._macro_long_structure(df_m, "1M")
        w_l = engine._macro_long_structure(
            df_w, "1W", boost_without_monthly=len(df_m) < 5
        )
        is_bull = bool(w_l["ok"] and (m_l["ok"] or len(df_m) < 5))
        with cache_lock:
            _btc_regime_cache["bullish"] = is_bull
            _btc_regime_cache["ts"] = now_ts
        return is_bull
    except Exception:
        return True


def get_macro_long_regime(force=False):
    leaders = ["BTC/USDT:USDT", "ETH/USDT:USDT"]
    ready_count = 0
    lines = []

    for sym in leaders:
        resolved, w1, _ = fetch_ohlcv(sym, "1w", 80, use_cache=not force)
        _, mn1, _ = fetch_ohlcv(sym, "1m", 48, use_cache=not force)
        if not resolved or not w1 or len(w1) < 6:
            continue
        df_w = engine._closed_slice(engine.prepare_dataframe(w1), keep_min_bars=5)
        df_m = engine._closed_slice(engine.prepare_dataframe(mn1), keep_min_bars=4)
        m_l = engine._macro_long_structure(df_m, "1M")
        w_l = engine._macro_long_structure(
            df_w, "1W", boost_without_monthly=len(df_m) < 5
        )
        base_name = resolved.split("/")[0]
        if w_l["ok"] and (m_l["ok"] or len(df_m) < 5):
            ready_count += 1
            lines.append(f"🟢 {base_name} (1W/1M): جاهز للشراء LONG_ZONE_PULLBACK")
        else:
            lines.append(f"⚪ {base_name} (1W/1M): غير مكتمل للشراء حالياً")

    title = "🟢 رادار استراتيجية LONG_ZONE_PULLBACK (LONG ONLY)"
    summary = (
        f"{title}\n" + "\n".join(lines)
        if lines
        else f"{title}\nبيانات القيادات غير كافية"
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
                "🟢 <b>متابعة صفقة شراء — LONG_ZONE_PULLBACK</b>\n"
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
        use_cache = not manual
        resolved, w1, asset_type = fetch_ohlcv(symbol_raw, "1w", 120, use_cache=use_cache)
        if not resolved or not w1 or len(w1) < 6:
            if manual:
                tg_send(
                    f"❌ الأصل {symbol_raw} غير متوفر أو بياناته الأسبوعية (1W) غير كافية.",
                    chat_id,
                )
            return False, None

        _, mn1, _ = fetch_ohlcv(symbol_raw, "1m", 60, use_cache=use_cache)
        _, daily, _ = fetch_ohlcv(symbol_raw, "1d", 60, use_cache=use_cache)
        _, h1, _ = fetch_ohlcv(symbol_raw, "1h", 120, use_cache=use_cache)
        _, m15, _ = fetch_ohlcv(symbol_raw, "15m", 120, use_cache=use_cache)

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
                        else (float(daily[-1][4]) if daily else float(w1[-1][4]))
                    )
                )
                tg_send(
                    f"📌 <b>صفقة شراء نشطة (LONG_ZONE_PULLBACK):</b> <code>{active_pos['resolved']}</code>\n"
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
            ohlcv_4h=None,
            ohlcv_1h=h1,
            asset_type=asset_type,
            ohlcv_15m=m15,
            ohlcv_1w=w1,
            ohlcv_1m=mn1,
            btc_bullish=btc_bullish,
        )

        market_tag = {
            "crypto": "🪙 Crypto",
            "stock": "📈 Stocks / ETFs",
            "forex": "💱 Forex / Metals",
        }.get(asset_type, "📊 Market")
        details = (signal or {}).get("details", {}) or {}
        sig_score = int((signal or {}).get("score", 0))

        if direction == "LONG":
            if not manual:
                if _is_duplicate_active_position(resolved):
                    return False, signal
                if (
                    direction_counts is not None
                    and direction_counts.get("LONG", 0) >= MAX_SAME_DIRECTION_PER_SCAN
                ):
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
            main_sl = details.get("main_stop_loss", signal.get("stop_loss", 0))
            wide_sl = details.get("wide_stop_loss", signal.get("stop_loss", 0))
            poc_val = details.get("poc", price)
            dist_risk = details.get("distance_risk_pct", details.get("risk_pct", 0))
            reason_txt = signal.get(
                "reason",
                "LONG: macro + daily bias + pullback zone + 15M confirmation (liquidity sweep, 1H FVG)",
            )
            anti_chase_txt = "فعال" if details.get("anti_chase", True) else "غير فعال"
            closed_conf_txt = (
                "مؤكد" if details.get("closed_confirmation", True) else "غير مؤكد"
            )
            signal_only_txt = (
                "لا يتم تنفيذ أي أمر تلقائيًا — Signal Only"
                if details.get("signal_only", True)
                else "تنفيذ مفعل"
            )

            msg = (
                "🟢 <b>MY EXPERT CRYPTO BOT (LONG ONLY)</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"💎 <code>{resolved}</code> | <b>LONG_ZONE_PULLBACK</b>\n"
                f"📌 <b>الاتجاه:</b> <code>LONG</code>\n"
                f"⭐ <b>القوة:</b> <code>{sig_score}/100</code> ({details.get('quality', 'A')})\n"
                f"🏷️ <b>السوق:</b> {market_tag} | 💵 <code>{format_num(price, d)}</code>\n\n"
                f"🎯 <b>منطقة الدخول:</b> <code>{format_num(signal.get('entry_low'), d)} - {format_num(signal.get('entry_high'), d)}</code>\n"
                f"🛑 <b>وقف رئيسي:</b> <code>{format_num(main_sl, d)}</code>\n"
                f"🛡️ <b>وقف أوسع:</b> <code>{format_num(wide_sl, d)}</code>\n\n"
                f"🥇 <b>TP1:</b> <code>{format_num(tps[0], d)}</code> (R:R <code>{rr_tp1}</code>)\n"
                f"🥈 <b>TP2:</b> <code>{format_num(tps[1], d)}</code> (R:R <code>{rr_tp2}</code>)\n"
                f"🥉 <b>TP3:</b> <code>{format_num(tps[2], d)}</code>\n\n"
                f"📊 <b>RSI:</b> <code>{float(signal.get('rsi', 50)):.4f}</code>\n"
                f"📏 <b>ATR:</b> <code>{float(signal.get('atr', 0)):.6f}</code>\n"
                f"⚠️ <b>مخاطرة المسافة:</b> <code>{float(dist_risk):.4f}%</code>\n"
                f"🎛️ <b>PoC:</b> <code>{format_num(poc_val, d)}</code>\n\n"
                f"🧠 <b>السبب:</b>\n<code>{reason_txt}</code>\n\n"
                f"🔒 <b>Anti-Chase:</b> <code>{anti_chase_txt}</code>\n"
                f"✅ <b>Closed Confirmation:</b> <code>{closed_conf_txt}</code>\n"
                f"📌 <code>{signal_only_txt}</code>"
            )
            sent = tg_send(msg, chat_id)
            if sent:
                _inc_stat("signals_sent", 1)
                with cache_lock:
                    _sent_signals_cache[key] = now_ts
                save_tracked_position(signal, symbol_raw, resolved)
                if not manual and direction_counts is not None:
                    direction_counts["LONG"] = direction_counts.get("LONG", 0) + 1
            return sent, signal

        if manual:
            reason = (
                signal.get("reason", "NO TRADE → LONG(zone): conditions not met")
                if signal
                else "NO TRADE → LONG(zone): conditions not met"
            )
            l_d = ((details.get("diagnostics") or {}).get("LONG") or {})
            diag_text = (
                f"• المرشح: {details.get('best_candidate', 'LONG(zone)')}\n"
                f"• 1M: {l_d.get('1m', 'N/A')}\n"
                f"• 1W: {l_d.get('1w', 'N/A')}\n"
                f"• 1D: {l_d.get('1d', 'N/A')}\n"
                f"• 15m: {l_d.get('15m', 'N/A')}"
            )
            tg_send(
                f"⚪ <code>{resolved}</code>\n"
                f"<code>{reason}</code>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "🔒 تم تفعيل منع مطاردة السعر.\n"
                "النظام يعمل LONG فقط وينتظر منطقة دخول + تأكيد.\n\n"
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
            tg_send(
                "⏳ يوجد فحص شراء (LONG_ZONE_PULLBACK) قيد التشغيل حاليًا.", chat_id
            )
        return
    try:
        monitor_tracked_positions(chat_id=chat_id)
        btc_bullish = get_btc_bullish_status(force=True)
        macro_info = get_macro_long_regime(force=True)
        if chat_id:
            tg_send(
                "🟢 جارٍ فحص فرص الشراء (LONG ONLY — LONG_ZONE_PULLBACK)...\n"
                f"{macro_info.get('summary', '')}",
                chat_id,
            )
        symbols = get_full_market_universe()
        found = 0
        direction_counts = {"LONG": 0}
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
            "LONG_ZONE_PULLBACK scan complete: total=%s, found=%s, stats=%s",
            len(symbols),
            found,
            stats_snap,
        )
        if chat_id:
            tg_send(
                f"✅ انتهى فحص الشراء (LONG ONLY).\n\n🔎 الأصول المفحوصة: {len(symbols)}\n🟢 فرص LONG: {found}",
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
                logger.info("LONG_ZONE_PULLBACK scheduler starting cycle")
                run_full_scan()
                logger.info("LONG_ZONE_PULLBACK scheduler finished cycle")
            else:
                logger.warning(
                    "LONG_ZONE_PULLBACK scheduler skipped: TELEGRAM_CHAT_ID is empty"
                )
        except Exception as exc:
            logger.exception("Scheduler error: %s", exc)
        time.sleep(SCAN_INTERVAL_SECONDS)


HELP_TEXT = (
    "🟢 MY EXPERT CRYPTO BOT (LONG ONLY — LONG_ZONE_PULLBACK)\n━━━━━━━━━━━━━━━━━━\n\n"
    "📈 الاتجاه: شراء (LONG) فقط مع منطقة تراجع + تأكيد إغلاق\n"
    "🧭 الأسواق: Crypto + Stocks/ETFs + Forex/Metals\n"
    "📌 أرسل BTC أو ETH أو SOXS أو XAUUSD أو أي رمز مدعوم\n"
    "🔍 أرسل /scan لفحص فرص الشراء ومتابعة الصفقات.\n"
    "🌐 أرسل /regime لملخص جاهزية الشراء للقيادات.\n"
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
                f"🟢 جاهزية الشراء (LONG_ZONE_PULLBACK)\n━━━━━━━━━━━━━━━━━━\n{info['summary']}",
                chat_id,
            )
        elif cmd in ("/scan", "/gainers"):
            threading.Thread(
                target=run_full_scan, args=(chat_id,), daemon=True
            ).start()
        elif cmd == "/positions":
            pos_list = get_active_positions()
            if not pos_list:
                tg_send("📭 لا توجد صفقات شراء نشطة حالياً.", chat_id)
            else:
                lines = ["🟢 صفقات الشراء النشطة (LONG_ZONE_PULLBACK):\n"]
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
            "strategy": "LONG_ZONE_PULLBACK",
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
    logger.info("Bot bootstrapped with LONG_ZONE_PULLBACK strategy.")
    threading.Thread(target=configure_webhook, daemon=True).start()
    threading.Thread(target=background_auto_scheduler, daemon=True).start()


bootstrap()

if __name__ == "__main__":
    app.run(
        host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), threaded=True
    )
