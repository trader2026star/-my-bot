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
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("GanaasHcBot")
app = Flask(__name__)

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
ALLOWED_CHAT_IDS = {c.strip() for c in os.environ.get("ALLOWED_CHAT_IDS", "").split(",") if c.strip()}
if TELEGRAM_CHAT_ID:
    ALLOWED_CHAT_IDS.add(TELEGRAM_CHAT_ID)

DB_PATH = os.environ.get("DB_PATH", "/tmp/bot_state.db")
WEBHOOK_URL = (os.environ.get("WEBHOOK_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")

bingx = ccxt.bingx({"enableRateLimit": True, "timeout": 15000, "options": {"defaultType": "swap"}})
_http_session = requests.Session()
_http_session.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"})

BASE_MIN_SCORE = min(max(int(os.environ.get("MIN_SIGNAL_SCORE", "70")), 50), 95)
AUTO_MIN_SCORE = min(max(int(os.environ.get("AUTO_MIN_SCORE", "70")), 50), 95)
MAX_STOP_PCT = min(max(float(os.environ.get("MAX_STOP_PCT", "9.5")), 0.3), 35.0)
BOT_CAPITAL = float(os.environ.get("BOT_CAPITAL", "10000.0"))
BOT_RISK_PER_TRADE = min(max(float(os.environ.get("BOT_RISK_PER_TRADE", "0.015")), 0.01), 0.02)
MAX_FUNDING_RATE_8H = float(os.environ.get("MAX_FUNDING_RATE_8H", "0.0015"))
ALLOW_COUNTER_TREND = os.environ.get("ALLOW_COUNTER_TREND", "false").strip().lower() in ("1", "true", "yes")
MIN_ADX = float(os.environ.get("MIN_ADX", "16.0"))
MIN_RVOL = float(os.environ.get("MIN_RVOL", "1.15"))
MAX_24H_CHASE_PCT = float(os.environ.get("MAX_24H_CHASE_PCT", "80.0"))
REQUIRE_4H_CLOSE_CONFIRM = os.environ.get("REQUIRE_4H_CLOSE_CONFIRM", "true").strip().lower() in ("1", "true", "yes")
REQUIRE_RETEST_AND_STRUCTURE = os.environ.get("REQUIRE_RETEST_AND_STRUCTURE", "true").strip().lower() in ("1", "true", "yes")
MAX_EXTENSION_FROM_CLOSE_PCT = float(os.environ.get("MAX_EXTENSION_FROM_CLOSE_PCT", "10.0"))
MIN_LIQUIDITY_USD = float(os.environ.get("MIN_LIQUIDITY_USD", "50000.0"))

DAILY_REPORT_SECONDS = int(os.environ.get("DAILY_REPORT_SECONDS", str(86400)))
FIVE_DAY_REPORT_SECONDS = int(os.environ.get("FIVE_DAY_REPORT_SECONDS", str(86400 * 5)))

engine = StrategyEngine(
    capital=BOT_CAPITAL, risk_per_trade=BOT_RISK_PER_TRADE, min_score=BASE_MIN_SCORE,
    max_stop_pct=MAX_STOP_PCT, auto_min_score=AUTO_MIN_SCORE, max_auto_risk_pct=2.0,
    allow_counter_trend=ALLOW_COUNTER_TREND, min_adx=MIN_ADX, min_rvol=MIN_RVOL,
    max_24h_chase_pct=MAX_24H_CHASE_PCT, require_4h_close_confirm=REQUIRE_4H_CLOSE_CONFIRM,
    require_retest_and_structure=REQUIRE_RETEST_AND_STRUCTURE,
    max_extension_from_close_pct=MAX_EXTENSION_FROM_CLOSE_PCT, min_liquidity_usd=MIN_LIQUIDITY_USD,
)

db_lock, exchange_lock, scan_lock, cache_lock, stats_lock, _seen_lock = (
    threading.RLock(), threading.RLock(), threading.Lock(), threading.Lock(), threading.Lock(), threading.Lock()
)
scan_stats = {"scanned_pairs": 0, "signals_sent": 0, "guard_alerts_sent": 0, "errors": 0}
_seen_updates = deque(maxlen=500)
_all_markets_cache, _markets_cache_time = [], 0.0
_sent_signals_cache, _symbol_cooldown_cache, _last_symbol_direction_cache = {}, {}, {}
_active_pos_cache = {"items": [], "ts": 0.0}
_ohlcv_cache, _ticker_cache, _funding_cache, _ob_cache = {}, {}, {}, {}
OHLCV_CACHE_TTL_SECONDS = int(os.environ.get("OHLCV_CACHE_TTL_SECONDS", "30"))
SIGNAL_COOLDOWN_SECONDS = int(os.environ.get("SIGNAL_COOLDOWN_SECONDS", "5400"))
SYMBOL_COOLDOWN_SECONDS = int(os.environ.get("SYMBOL_COOLDOWN_SECONDS", "7200"))
OPPOSITE_FLIP_COOLDOWN_SECONDS = int(os.environ.get("OPPOSITE_FLIP_COOLDOWN_SECONDS", "7200"))
MAX_TOTAL_SIGNALS_PER_SCAN = int(os.environ.get("MAX_TOTAL_SIGNALS_PER_SCAN", "6"))
MAX_PER_DIRECTION_PER_SCAN = int(os.environ.get("MAX_PER_DIRECTION_PER_SCAN", "4"))
MAX_AUTO_SCAN_SYMBOLS = int(os.environ.get("MAX_AUTO_SCAN_SYMBOLS", "0"))
MAX_MANUAL_SCAN_SYMBOLS = int(os.environ.get("MAX_MANUAL_SCAN_SYMBOLS", "0"))
MAX_POSITIONS_PER_SYMBOL = 2
POSITION_TTL_SECONDS = 86400
SCAN_INTERVAL_SECONDS = int(os.environ.get("SCAN_INTERVAL_SECONDS", "600"))
EXCLUDED_CRYPTO_PREFIXES = ("NCSK",)
EXCLUDED_CRYPTO_SUFFIXES = ("2USD", "2CHF", "2EUR", "2GBP", "2JPY")
PRIORITY_SYMBOLS = ["BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT", "BNB/USDT:USDT", "XRP/USDT:USDT", "SUI/USDT:USDT", "LINK/USDT:USDT", "AAVE/USDT:USDT", "ADA/USDT:USDT", "DOGE/USDT:USDT"]


def _extract_base_symbol(symbol):
    up = str(symbol or "").strip().upper()
    base = up.split(":")[0].split("/")[0]
    return base[:-4] if base.endswith("USDT") and len(base) > 4 else base


def _is_excluded_crypto(symbol):
    base = _extract_base_symbol(symbol)
    return any(base.startswith(p) for p in EXCLUDED_CRYPTO_PREFIXES) or (base.startswith("NC") and any(base.endswith(s) for s in EXCLUDED_CRYPTO_SUFFIXES))


def _passes_strategy_filters(direction, signal, details, manual=False):
    if direction not in ("LONG", "SHORT") or not signal or not details:
        return False
    score = int(signal.get("score") or 0)
    if score < (BASE_MIN_SCORE if manual else AUTO_MIN_SCORE):
        return False
    stop_pct = float(details.get("risk_pct") or 999.0)
    raw_stop_pct = float((details.get("score_breakdown") or {}).get("Raw_Risk_Pct") or stop_pct)
    return 0 < stop_pct <= MAX_STOP_PCT and raw_stop_pct <= (MAX_STOP_PCT + 1e-4)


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
    db_query("INSERT OR REPLACE INTO bot_state (key, value) VALUES (?, ?)", (key, json.dumps(value, ensure_ascii=False)))


def _get_state_kv(key, default=None):
    row = db_query("SELECT value FROM bot_state WHERE key = ?", (key,), one=True)
    return json.loads(row["value"]) if row and row["value"] is not None else default


def db_init():
    db_query("CREATE TABLE IF NOT EXISTS bot_state (key TEXT PRIMARY KEY, value TEXT)")
    db_query("CREATE TABLE IF NOT EXISTS tracked_positions (signal_id TEXT PRIMARY KEY, symbol_raw TEXT NOT NULL, resolved TEXT NOT NULL, direction TEXT NOT NULL, entry_price REAL NOT NULL, stop_loss REAL NOT NULL, tp1 REAL NOT NULL, tp2 REAL NOT NULL, tp3 REAL NOT NULL, tp4 REAL DEFAULT 0.0, filter_path TEXT DEFAULT '', r_result REAL DEFAULT 0.0, last_action TEXT DEFAULT 'NEW', created_ts REAL NOT NULL, updated_ts REAL NOT NULL)")
    db_query("CREATE TABLE IF NOT EXISTS trade_journal (id INTEGER PRIMARY KEY AUTOINCREMENT, signal_id TEXT NOT NULL, symbol TEXT NOT NULL, direction TEXT NOT NULL, filter_path TEXT NOT NULL, r_result REAL NOT NULL, outcome TEXT NOT NULL, closed_ts REAL NOT NULL)")


def record_trade_outcome(signal_id, symbol, direction, filter_path, r_result, outcome):
    db_query("INSERT INTO trade_journal (signal_id, symbol, direction, filter_path, r_result, outcome, closed_ts) VALUES (?, ?, ?, ?, ?, ?, ?)", (str(signal_id or ""), str(symbol or ""), str(direction or ""), str(filter_path or "GANAAS_HC_SWING"), round(float(r_result or 0.0), 2), str(outcome or ""), time.time()))


def get_period_stats(days=1):
    cutoff = time.time() - (max(float(days), 0.1) * 86400.0)
    items = [dict(r) for r in db_query("SELECT * FROM trade_journal WHERE closed_ts >= ? ORDER BY id DESC", (cutoff,))]
    total = len(items)
    wins = sum(1 for x in items if float(x.get("r_result") or 0.0) > 0)
    total_r = sum(float(x.get("r_result") or 0.0) for x in items)
    return {"days": days, "total": total, "wins": wins, "losses": total - wins, "win_rate": round((wins / total) * 100.0, 1) if total else 0.0, "total_r": round(total_r, 2), "avg_r": round(total_r / total, 2) if total else 0.0, "items": items}


def build_periodic_report_text(days=1, title_prefix="إحصائية يومية"):
    st = get_period_stats(days=days)
    lines = [f"📊 <b>{title_prefix} ({days} {'يوم' if days == 1 else 'أيام'})</b>", "━━━━━━━━━━━━━━━━━━", f"• الإجمالي: <code>{st['total']}</code> | فوز: <code>{st['wins']}</code> | خسارة: <code>{st['losses']}</code>", f"• معدل الفوز: <code>{st['win_rate']}%</code> | العائد: <code>{st['total_r']:+.2f}R</code>"]
    for it in st["items"][:10]:
        r_val = float(it.get("r_result") or 0.0)
        lines.append(f"{'🟢' if r_val > 0 else '🔴'} {it['symbol']} ({it['direction']}) | <code>{r_val:+.2f}R</code> | {it['outcome']}")
    return "\n".join(lines)


def save_tracked_position(signal, symbol_raw, resolved):
    tps = list(signal.get("take_profits") or [])
    while len(tps) < 4:
        tps.append(0.0)
    now_ts = time.time()
    db_query(
        "INSERT OR REPLACE INTO tracked_positions (signal_id, symbol_raw, resolved, direction, entry_price, stop_loss, tp1, tp2, tp3, tp4, filter_path, r_result, last_action, created_ts, updated_ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, 'ACTIVE', ?, ?)",
        (str(signal.get("signal_id") or uuid.uuid4().hex[:16]), symbol_raw, resolved, str(signal.get("direction") or "LONG").upper(), float(signal.get("entry_price") or 0.0), float(signal.get("stop_loss") or 0.0), float(tps[0] or 0.0), float(tps[1] or 0.0), float(tps[2] or 0.0), float(signal.get("tp4") or tps[3] or 0.0), str(signal.get("filter_path") or "GANAAS_HC_SWING"), now_ts, now_ts),
    )
    with cache_lock:
        _active_pos_cache["ts"] = 0.0


def get_active_positions(force_refresh=False):
    now_ts = time.time()
    with cache_lock:
        if not force_refresh and (now_ts - _active_pos_cache["ts"]) < 5.0:
            return list(_active_pos_cache["items"])
    db_query("DELETE FROM tracked_positions WHERE (? - created_ts) > ?", (now_ts, POSITION_TTL_SECONDS))
    items = [dict(r) for r in db_query("SELECT * FROM tracked_positions ORDER BY created_ts DESC")]
    with cache_lock:
        _active_pos_cache["items"], _active_pos_cache["ts"] = items, now_ts
    return items


def ex_call(fn, *args, **kwargs):
    with exchange_lock:
        return fn(*args, **kwargs)


def fetch_ticker_snapshot(symbol_raw, use_cache=True):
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
                px = float(t.get("last") or t.get("close") or 0.0)
                pct = t.get("percentage")
                chg = float(pct) if pct is not None and math.isfinite(float(pct)) else None
                if px > 0 or chg is not None:
                    out = {"last": px if px > 0 else 0.0, "chg_24h": round(chg, 2) if chg is not None else None}
                    break
        except Exception:
            continue
    with cache_lock:
        _ticker_cache[base] = {"data": out, "ts": now_ts}
    return dict(out)


def fetch_ohlcv(symbol_raw, timeframe="15m", limit=80, use_cache=True):
    sym = str(symbol_raw or "").strip().upper().replace(" ", "")
    if len(sym) < 2:
        return None, None, "unknown"
    cache_key = f"{sym}:{timeframe}:{limit}"
    if use_cache:
        with cache_lock:
            entry = _ohlcv_cache.get(cache_key)
            if entry and (time.time() - entry["ts"]) <= OHLCV_CACHE_TTL_SECONDS:
                return entry["data"]
    base = _extract_base_symbol(sym)
    for c_sym in (f"{base}/USDT:USDT", f"{base}/USDT"):
        try:
            bars = ex_call(bingx.fetch_ohlcv, c_sym, timeframe=timeframe, limit=limit)
            if bars and len(bars) >= 6:
                res = (c_sym, bars, "crypto")
                with cache_lock:
                    _ohlcv_cache[cache_key] = {"data": res, "ts": time.time()}
                return res
        except Exception:
            continue
    return None, None, "unknown"


def _sanitize_for_telegram(text):
    s = str(text or "").replace("\x00", "")
    tokens = re.split(r"(</?(?:b|code)>)", s)
    return "".join(tok if tok in {"<b>", "</b>", "<code>", "</code>"} else tok.replace("<", "&lt;").replace(">", "&gt;") for tok in tokens)


def tg_send(message, chat_id=None):
    target = chat_id or TELEGRAM_CHAT_ID
    if not TELEGRAM_BOT_TOKEN or not target:
        return False
    clean_msg = _sanitize_for_telegram(message)
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        r = _http_session.post(url, json={"chat_id": target, "text": clean_msg, "parse_mode": "HTML", "disable_web_page_preview": True}, timeout=15)
        if r.ok:
            return True
        plain = clean_msg.replace("<b>", "").replace("</b>", "").replace("<code>", "").replace("</code>", "").replace("&lt;", "<").replace("&gt;", ">")
        fb = _http_session.post(url, json={"chat_id": target, "text": plain, "disable_web_page_preview": True}, timeout=15)
        return fb.ok
    except Exception as exc:
        logger.error("Telegram error: %s", exc)
        return False


def configure_webhook():
    if not TELEGRAM_BOT_TOKEN or not WEBHOOK_URL:
        return
    try:
        r = _http_session.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/setWebhook", json={"url": f"{WEBHOOK_URL}/tg-webhook", "drop_pending_updates": False}, timeout=15)
        logger.info("Webhook setup: %s", r.text[:300])
    except Exception as exc:
        logger.error("Webhook error: %s", exc)


def decimals_for(price):
    p = float(price or 0)
    if p <= 0:
        return 4
    return 10 if p < 0.0001 else (8 if p < 0.01 else (7 if p < 0.1 else (6 if p < 1 else (4 if p < 100 else 2))))


def format_num(value, decimals):
    v = float(value or 0)
    return "N/A" if v <= 0 else f"{v:.{decimals}f}"


def analyze_symbol(symbol_raw, chat_id=None, manual=False, direction_counts=None, btc_bullish=None, send_wait_report=True):
    use_cache = not manual
    resolved, m15_bars, asset_type = fetch_ohlcv(symbol_raw, "15m", 80, use_cache=use_cache)
    if not resolved or not m15_bars:
        if manual and send_wait_report:
            tg_send(f"❌ تعذر جلب بيانات <code>{symbol_raw}</code>.", chat_id)
        return False, None
    _, h1_bars, _ = fetch_ohlcv(symbol_raw, "1h", 60, use_cache=use_cache)
    _, h4_bars, _ = fetch_ohlcv(symbol_raw, "4h", 60, use_cache=use_cache)
    _, d1_bars, _ = fetch_ohlcv(symbol_raw, "1d", 60, use_cache=use_cache)
    snap = fetch_ticker_snapshot(resolved, use_cache=use_cache)
    chg_24h, live_price = snap.get("chg_24h"), float(snap.get("last") or 0.0)
    _inc_stat("scanned_pairs", 1)

    direction, eval_price, signal = engine.analyze_multi_timeframe(
        ohlcv_daily=d1_bars, ohlcv_4h=h4_bars, ohlcv_1h=h1_bars, ohlcv_15m=m15_bars,
        asset_type=asset_type, btc_bullish=btc_bullish, change_24h_pct=chg_24h,
    )
    display_price = live_price if live_price > 0 else eval_price
    details = (signal or {}).get("details") or {}
    sig_score = int((signal or {}).get("score") or 0)

    if direction in ("LONG", "SHORT") and _passes_strategy_filters(direction, signal, details, manual=manual):
        d = decimals_for(display_price)
        tps = list(signal.get("take_profits") or [])
        while len(tps) < 3:
            tps.append(0)
        reasons_txt = "\n".join(f"• {r}" for r in (signal.get("reasons") or [])[:6])
        msg = (
            f"💎 <code>{resolved}</code> — <b>{signal.get('signal_label')}</b> ({direction})\n"
            f"⭐ القوة: <code>{sig_score}%</code> | R:R: <code>{signal.get('rr_ratio')}</code>\n"
            f"🎯 الدخول: <code>{format_num(signal.get('entry_low'), d)} - {format_num(signal.get('entry_high'), d)}</code>\n"
            f"🏆 TP1: <code>{format_num(tps[0], d)}</code> | 🥇 TP2: <code>{format_num(tps[1], d)}</code> | 🚀 TP3: <code>{format_num(tps[2], d)}</code>\n"
            f"🛑 SL: <code>{format_num(signal.get('stop_loss'), d)}</code>\n{reasons_txt}"
        )
        if tg_send(msg, chat_id):
            _inc_stat("signals_sent", 1)
            save_tracked_position(signal, symbol_raw, resolved)
            if not manual and direction_counts is not None:
                direction_counts["TOTAL"] = direction_counts.get("TOTAL", 0) + 1
                direction_counts[direction] = direction_counts.get(direction, 0) + 1
            return True, signal

    if manual and send_wait_report:
        d = decimals_for(display_price)
        reasons_txt = "\n".join(f"• {r}" for r in (signal.get("reasons") or [])[:6])
        tg_send(
            f"⚪ <code>{resolved}</code> — قوة: <b>{sig_score}%</b>\n"
            f"<code>{(signal or {}).get('reason', 'WAIT — NO TRADE')}</code>\n"
            f"السعر: {format_num(display_price, d)} | SL: {format_num((signal or {}).get('stop_loss'), d)}\n{reasons_txt}",
            chat_id,
        )
    return False, signal


def run_full_scan(chat_id=None):
    is_manual = chat_id is not None
    if not scan_lock.acquire(blocking=False):
        if is_manual:
            tg_send("⏳ يوجد فحص قيد التشغيل.", chat_id)
        return
    try:
        symbols = PRIORITY_SYMBOLS if not is_manual else PRIORITY_SYMBOLS
        direction_counts = {"TOTAL": 0, "LONG": 0, "SHORT": 0}
        found = 0
        for sym in symbols:
            ok, _ = analyze_symbol(sym, chat_id=chat_id, manual=is_manual, direction_counts=direction_counts, send_wait_report=False)
            if ok:
                found += 1
            time.sleep(0.05)
        if is_manual:
            tg_send(f"✅ انتهى الفحص. فرص: {found}", chat_id)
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


def handle_update(data):
    msg = data.get("message") or data.get("edited_message") or {}
    chat_id = msg.get("chat", {}).get("id")
    text = (msg.get("text") or "").strip()
    if not chat_id or not text:
        return
    if ALLOWED_CHAT_IDS and str(chat_id) not in ALLOWED_CHAT_IDS:
        return
    cmd = text.split()[0].split("@")[0].lower()
    if cmd == "/health":
        tg_send(f"🟢 BOT ONLINE — Min {BASE_MIN_SCORE}% | Max Stop {MAX_STOP_PCT}%", chat_id)
    elif cmd == "/daily":
        tg_send(build_periodic_report_text(1, "إحصائية يومية"), chat_id)
    elif cmd == "/scan":
        threading.Thread(target=run_full_scan, args=(chat_id,), daemon=True).start()
    else:
        analyze_symbol(text.split()[0], chat_id=chat_id, manual=True, send_wait_report=True)


@app.route("/")
def index():
    return jsonify({"status": "running", "strategy": "GANAAS_HC_SWING_1D_4H_1H_15M", "stats": dict(scan_stats)})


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
