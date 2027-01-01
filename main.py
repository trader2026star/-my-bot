"""MY EXPERT AI REGIME PRO - BingX/Telegram signal-only bot.
No create_order / no order execution. Deploy with one Gunicorn worker.
"""
import html
import logging
import os
import sqlite3
import threading
import time
import uuid
from collections import deque

import ccxt
import requests
from flask import Flask, jsonify, request
from analysis import StrategyEngine

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("MY_EXPERT_AI_PRO")
app = Flask(__name__)

STRATEGY_NAME = "AI_REGIME_PRO"
STRATEGY_TITLE = "MY EXPERT AI REGIME PRO (1D/4H/1H/15M)"
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", os.getenv("BOT_TOKEN", ""))
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", os.getenv("CHAT_ID", ""))
ALLOWED = {x.strip() for x in os.getenv("ALLOWED_CHAT_IDS", CHAT_ID).split(",") if x.strip()}
DB_PATH = os.getenv("DB_PATH", "/tmp/my_expert_ai_regime_pro.db")
SCAN_INTERVAL = int(os.getenv("SCAN_INTERVAL", "900"))
AUTO_SCAN = os.getenv("AUTO_SCAN", "1") == "1"
ENABLE_BACKGROUND_WORKERS = os.getenv("ENABLE_BACKGROUND_WORKERS", "1") == "1"
DISABLE_SCHEDULER = os.getenv("DISABLE_SCHEDULER", "0") == "1"
BASE_MIN_SCORE = int(os.getenv("BASE_MIN_SCORE", "78"))
AUTO_MIN_SCORE = int(os.getenv("AUTO_MIN_SCORE", "80"))
MAX_STOP_PCT = float(os.getenv("MAX_STOP_PCT", "6.5"))
MIN_ADX = float(os.getenv("MIN_ADX", "16"))
MIN_RVOL = float(os.getenv("MIN_RVOL", "0.85"))
MIN_LIQUIDITY_USD = float(os.getenv("MIN_LIQUIDITY_USD", "0"))
PREFERRED_LIQUIDITY_USD = float(os.getenv("PREFERRED_LIQUIDITY_USD", "0"))
RISK_PER_TRADE = float(os.getenv("RISK_PER_TRADE", "0.01"))
MAX_AUTO_SIGNALS = int(os.getenv("MAX_AUTO_SIGNALS", "4"))
MAX_POSITIONS = int(os.getenv("MAX_POSITIONS", "3"))
MAX_SYMBOLS = int(os.getenv("MAX_SYMBOLS", "120"))
LONG_ONLY = os.getenv("LONG_ONLY", "0") == "1"
ALLOW_COUNTER_TREND = os.getenv("ALLOW_COUNTER_TREND", "0") == "1"
COOLDOWN_SECONDS = int(os.getenv("COOLDOWN_SECONDS", "7200"))
POLL_TELEGRAM = os.getenv("POLL_TELEGRAM", "1") == "1"
WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "")
RETEST_MAX_PCT = float(os.getenv("RETEST_MAX_PCT", "12.0"))

# Hard strategy rules flags
BLOCK_1D_CONFLICT = os.getenv("BLOCK_1D_CONFLICT", "1") == "1"
REQUIRE_1D_ALIGNMENT = os.getenv("REQUIRE_1D_ALIGNMENT", "0") == "1"
REQUIRE_15M_CONFIRMATION = os.getenv("REQUIRE_15M_CONFIRMATION", "1") == "1"
REQUIRE_RVOL_FILTER = os.getenv("REQUIRE_RVOL_FILTER", "1") == "1"
MIN_RR2 = float(os.getenv("MIN_RR2", "2.0"))
SWING_LOOKBACK = int(os.getenv("SWING_LOOKBACK", "24"))
ALLOW_PENDING_RETEST = os.getenv("ALLOW_PENDING_RETEST", "1") == "1"

exchange = ccxt.bingx({
    "apiKey": os.getenv("BINGX_API_KEY", ""),
    "secret": os.getenv("BINGX_API_SECRET", ""),
    "enableRateLimit": True,
    "timeout": 20000,
    "options": {"defaultType": "swap"},
})
engine = StrategyEngine(
    min_score=BASE_MIN_SCORE, auto_min_score=AUTO_MIN_SCORE,
    max_stop_pct=MAX_STOP_PCT, min_adx=MIN_ADX, min_rvol=MIN_RVOL,
    min_liquidity_usd=MIN_LIQUIDITY_USD,
    preferred_liquidity_usd=PREFERRED_LIQUIDITY_USD,
    risk_per_trade=RISK_PER_TRADE, long_only=LONG_ONLY,
    allow_counter_trend=ALLOW_COUNTER_TREND,
    block_1d_conflict=BLOCK_1D_CONFLICT,
    require_1d_alignment=REQUIRE_1D_ALIGNMENT,
    require_15m_confirmation=REQUIRE_15M_CONFIRMATION,
    require_rvol_filter=REQUIRE_RVOL_FILTER,
    min_rr2=MIN_RR2,
    swing_lookback=SWING_LOOKBACK,
    allow_pending_retest=ALLOW_PENDING_RETEST,
    retest_max_pct=RETEST_MAX_PCT,
)

db_lock = threading.RLock()
signal_lock = threading.Lock()
seen_updates = deque(maxlen=1000)
last_signal = {}
boot_lock = threading.Lock()
bootstrapped = False
worker_started = False


def db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    return con


def q(sql, args=(), fetch=False):
    with db_lock:
        con = db()
        try:
            cur = con.execute(sql, args)
            rows = cur.fetchall() if fetch else None
            con.commit()
            return rows
        finally:
            con.close()


def init_db():
    q("""CREATE TABLE IF NOT EXISTS positions(
        id TEXT PRIMARY KEY, symbol TEXT, direction TEXT, entry REAL, stop REAL,
        tp1 REAL, tp2 REAL, tp3 REAL, stage TEXT, opened_at INTEGER,
        score INTEGER, qty REAL DEFAULT 0)""")
    q("""CREATE TABLE IF NOT EXISTS history(
        id TEXT PRIMARY KEY, symbol TEXT, direction TEXT, entry REAL, exit REAL,
        pnl_pct REAL, result TEXT, closed_at INTEGER, score INTEGER)""")
    q("""CREATE TABLE IF NOT EXISTS report_state(
        id INTEGER PRIMARY KEY CHECK(id=1), last_report_count INTEGER DEFAULT 0)""")
    q("""CREATE TABLE IF NOT EXISTS report_outbox(
        id INTEGER PRIMARY KEY AUTOINCREMENT, body TEXT, sent INTEGER DEFAULT 0)""")
    q("INSERT OR IGNORE INTO report_state(id,last_report_count) VALUES(1,0)")


def tg(text, chat_id=None):
    target = str(chat_id or CHAT_ID)
    if not TOKEN or not target:
        log.info("Telegram not configured; message: %s", text[:300])
        return False
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TOKEN}/sendMessage",
            data={
                "chat_id": target,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
        data = r.json()
        return bool(r.ok and data.get("ok"))
    except Exception:
        log.exception("Telegram send failed")
        return False


def safe(s):
    return html.escape(str(s), quote=False)


def price(symbol):
    return float(exchange.fetch_ticker(symbol)["last"])


def candles(symbol, timeframe, limit=240):
    return exchange.fetch_ohlcv(symbol, timeframe=timeframe, limit=limit)


def markets_usdt():
    markets = exchange.load_markets()
    found = []
    for symbol, m in markets.items():
        if m.get("active") is False or not m.get("swap") or m.get("quote") != "USDT":
            continue
        base = str(m.get("base") or "")
        if not base or any(x in base.upper() for x in ("USD", "INDEX", "1000")):
            continue
        found.append(symbol)
    return found


def btc_context():
    try:
        rows = candles("BTC/USDT:USDT", "4h", 80)
        if len(rows) < 55:
            return None, None
        closes = [float(x[4]) for x in rows[:-1]]
        return closes[-1] > sum(closes[-21:]) / 21, closes
    except Exception:
        return None, None


def active_count():
    return len(q("SELECT id FROM positions", fetch=True))


def active_symbol(symbol):
    return bool(q("SELECT id FROM positions WHERE symbol=? LIMIT 1", (symbol,), True))


def fmt_price(x):
    x = float(x)
    if x >= 100:
        return f"{x:.3f}"
    if x >= 1:
        return f"{x:.5f}"
    if x >= 0.01:
        return f"{x:.7f}"
    return f"{x:.10f}"


def rules_summary_text():
    rvol_floor = max(MIN_RVOL, 0.85) if REQUIRE_RVOL_FILTER else MIN_RVOL
    d1_rule = "توافق 1D إجباري" if REQUIRE_1D_ALIGNMENT else ("منع تعارض 1D" if BLOCK_1D_CONFLICT else "1D مرن")
    m15_rule = "تأكيد 15M إجباري" if REQUIRE_15M_CONFIRMATION else "15M اختياري"
    return f"{d1_rule} | {m15_rule} | RVOL>={rvol_floor:.2f}x | TP2 Swing>={MIN_RR2:.1f}R"


def signal_text(symbol, s):
    direction = "🟢 BUY / LONG" if s["direction"] == "LONG" else "🔴 SHORT"
    mode_lbl = "إعادة اختبار منطقة الدخول" if s.get("entry_mode") == "PENDING_RETEST" else "ارتداد/دخول مباشر"
    vol_m = float(s.get("volume_24h_usd") or 0) / 1_000_000.0
    return (
        f"🚨 <b>خطة تداول محكمة — {safe(symbol)}</b>\n"
        f"الاتجاه: <b>{direction}</b> | التقييم: <b>{s['score']}/100</b>\n"
        f"نوع الخطة: <b>{safe(mode_lbl)}</b>\n"
        f"منطقة الدخول: <code>{fmt_price(s['entry_low'])} - {fmt_price(s['entry_high'])}</code>\n"
        f"وقف الخسارة: <code>{fmt_price(s['stop_loss'])}</code> ({s['stop_pct']:.2f}%)\n"
        f"الهدف الأول (TP1): <code>{fmt_price(s['tp1'])}</code>\n"
        f"الهدف الثاني (TP2 Swing): <code>{fmt_price(s['tp2'])}</code>\n"
        f"الهدف الثالث (TP3): <code>{fmt_price(s['tp3'])}</code>\n"
        f"R:R إلى TP2: <b>1:{s['rr_ratio_num']:.2f}</b>\n"
        f"• <b>شرح الخطة:</b>\n"
        f"  - الاتجاه: 1D {safe(s['trend_1d'])} | 4H {safe(s['trend_4h'])} (منع تعارض 1D)\n"
        f"  - التأكيد: 15M {safe(s['structure_15m'])}\n"
        f"  - السيولة: 24س ~{vol_m:.2f}M USDT | RVOL: {s['rvol']:.2f}x\n"
        f"  - الزخم: RSI {s.get('rsi', 0):.1f} | ADX {s.get('adx', 0):.1f}\n"
        f"القيود: <i>{safe(rules_summary_text())}</i>\n"
        f"<i>إشارة تحليلية فقط — البوت لا ينفذ صفقات.</i>"
    )


def analyze_symbol(symbol, chat_id=None, auto=False, btc_bullish=None):
    try:
        tick = exchange.fetch_ticker(symbol)
        live = float(tick.get("last") or tick.get("close") or 0)
        quote_volume = tick.get("quoteVolume")
        if quote_volume is None:
            base_volume = tick.get("baseVolume")
            quote_volume = float(base_volume or 0) * live
        vol_usd = float(quote_volume or 0)
        if MIN_LIQUIDITY_USD > 0 and vol_usd < MIN_LIQUIDITY_USD:
            return None
        d1 = candles(symbol, "1d", 230)
        h4 = candles(symbol, "4h", 230)
        h1 = candles(symbol, "1h", 230)
        m15 = candles(symbol, "15m", 230)
        sig = engine.analyze_multi_timeframe(
            symbol, d1, h4, h1, m15, current_price=live,
            btc_bullish=btc_bullish, volume_24h_usd=vol_usd,
        )
        if not sig.get("valid"):
            return None
        threshold = AUTO_MIN_SCORE if auto else BASE_MIN_SCORE
        if int(sig["score"]) < threshold:
            return None
        entry = float(sig["entry_price"])
        max_dev = RETEST_MAX_PCT if sig.get("entry_mode") == "PENDING_RETEST" else float(os.getenv("ENTRY_MAX_DEVIATION_PCT", "1.0"))
        if abs(live - entry) / max(entry, 1e-12) > max_dev / 100.0:
            return None
        if active_symbol(symbol) or active_count() >= MAX_POSITIONS:
            return None
        now = int(time.time())
        with signal_lock:
            last = last_signal.get(symbol, 0)
            if auto and now - last < COOLDOWN_SECONDS:
                return None
            last_signal[symbol] = now
        risk = engine.calculate_risk_management(entry, sig["stop_loss"])
        if not risk.get("valid"):
            return None
        pos_id = sig.get("signal_id", str(uuid.uuid4())[:8])
        q("""INSERT INTO positions(id,symbol,direction,entry,stop,tp1,tp2,tp3,stage,opened_at,score,qty)
             VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
          (pos_id, symbol, sig["direction"], entry, sig["stop_loss"], sig["tp1"],
           sig["tp2"], sig["tp3"], "NEW", now, sig["score"], risk["position_size"]))
        tg(signal_text(symbol, sig), chat_id)
        return sig
    except Exception as e:
        log.warning("Analyze %s failed: %s", symbol, e)
        return None


def run_scan(chat_id=None, auto=False, requested_symbol=None):
    try:
        tg(f"🔎 بدأ الفحص — {STRATEGY_TITLE}", chat_id)
        btc_bull, _ = btc_context()
        if requested_symbol:
            symbols = [requested_symbol]
        else:
            symbols = markets_usdt()[:MAX_SYMBOLS]
        sent, checked = 0, 0
        for symbol in symbols:
            checked += 1
            result = analyze_symbol(symbol, chat_id, auto, btc_bull)
            if result:
                sent += 1
                if auto and sent >= MAX_AUTO_SIGNALS:
                    break
        if not sent:
            tg(f"انتهى الفحص: {checked} عملة. لا توجد إشارة مستوفية للشروط حالياً.", chat_id)
        else:
            tg(f"انتهى الفحص: {checked} عملة، وتم إصدار {sent} إشارة.", chat_id)
        return {"checked": checked, "signals": sent}
    except Exception as e:
        log.exception("Scan failed")
        tg(f"تعذر إكمال الفحص: {safe(e)}", chat_id)
        return {"error": str(e)}


def close_position(p, exit_price, result):
    entry = float(p["entry"])
    direction = p["direction"]
    ret = ((exit_price - entry) / entry * 100) if direction == "LONG" else ((entry - exit_price) / entry * 100)
    stage = p["stage"]
    if result == "TP3":
        pnl = 0.25 * abs((float(p["tp1"]) - entry) / entry * 100) + 0.35 * abs((float(p["tp2"]) - entry) / entry * 100) + 0.40 * abs((float(p["tp3"]) - entry) / entry * 100)
    elif stage == "TP2":
        pnl = 0.25 * abs((float(p["tp1"]) - entry) / entry * 100) + 0.35 * abs((float(p["tp2"]) - entry) / entry * 100) + 0.40 * ret
    elif stage == "TP1":
        pnl = 0.25 * abs((float(p["tp1"]) - entry) / entry * 100) + 0.75 * ret
    else:
        pnl = ret
    q("INSERT INTO history(id,symbol,direction,entry,exit,pnl_pct,result,closed_at,score) VALUES(?,?,?,?,?,?,?,?,?)",
      (p["id"], p["symbol"], direction, entry, exit_price, pnl, result, int(time.time()), p["score"]))
    q("DELETE FROM positions WHERE id=?", (p["id"],))


def monitor_positions():
    for p in q("SELECT * FROM positions", fetch=True):
        try:
            px = price(p["symbol"])
            direction, stage = p["direction"], p["stage"]
            if direction == "LONG":
                stop_hit = px <= p["stop"]
                t1, t2, t3 = px >= p["tp1"], px >= p["tp2"], px >= p["tp3"]
            else:
                stop_hit = px >= p["stop"]
                t1, t2, t3 = px <= p["tp1"], px <= p["tp2"], px <= p["tp3"]
            if stop_hit:
                close_position(p, px, "STOP")
                tg(f"🛑 إغلاق افتراضي {safe(p['symbol'])} عند الوقف. لا يوجد تنفيذ أوامر.")
            elif t3:
                close_position(p, px, "TP3")
                tg(f"🏁 تحقق TP3 — إغلاق افتراضي كامل لـ {safe(p['symbol'])}.")
            elif t2 and stage != "TP2":
                q("UPDATE positions SET stage='TP2', stop=? WHERE id=?", (p["tp1"], p["id"]))
                tg(f"🎯 تحقق TP2 لـ {safe(p['symbol'])}. تم رفع الوقف الافتراضي إلى TP1.")
            elif t1 and stage == "NEW":
                q("UPDATE positions SET stage='TP1', stop=? WHERE id=?", (p["entry"], p["id"]))
                tg(f"🎯 تحقق TP1 لـ {safe(p['symbol'])}. تم نقل الوقف الافتراضي للتعادل.")
        except Exception as e:
            log.warning("Monitor %s failed: %s", p["symbol"], e)


def performance_report():
    rows = q("SELECT * FROM history ORDER BY closed_at DESC LIMIT 10", fetch=True)
    if len(rows) < 10:
        return
    state = q("SELECT last_report_count FROM report_state WHERE id=1", fetch=True)[0]
    total = q("SELECT COUNT(*) AS n FROM history", fetch=True)[0]["n"]
    if total - int(state["last_report_count"]) < 10:
        return
    wins = sum(1 for x in rows if float(x["pnl_pct"]) > 0)
    avg = sum(float(x["pnl_pct"]) for x in rows) / len(rows)
    body = (
        f"📊 تقرير آخر 10 صفقات الافتراضية\n"
        f"الرابحة: {wins}/10\n"
        f"متوسط العائد: {avg:.2f}%\n"
        f"تنبيه: النتائج افتراضية ولا تشمل الرسوم والانزلاق."
    )
    q("INSERT INTO report_outbox(body,sent) VALUES(?,0)", (body,))
    q("UPDATE report_state SET last_report_count=? WHERE id=1", (total,))
    for item in q("SELECT * FROM report_outbox WHERE sent=0", fetch=True):
        if tg(item["body"]):
            q("UPDATE report_outbox SET sent=1 WHERE id=?", (item["id"],))


def handle_text(text, chat_id):
    if ALLOWED and str(chat_id) not in ALLOWED:
        return
    cmd = text.strip()
    lower = cmd.lower()
    if lower in ("/start", "start", "/help"):
        tg(
            "أهلاً بك في MY EXPERT AI REGIME PRO\n"
            "/scan — فحص السوق\n"
            "/positions — الصفقات الافتراضية المفتوحة\n"
            "/stats — الأداء\n"
            "/health — حالة الخدمة\n"
            "أرسل رمزاً مثل BTC/USDT:USDT لتحليله.",
            chat_id,
        )
    elif lower in ("/scan", "scan", "ابدأ"):
        threading.Thread(target=run_scan, args=(chat_id, False, None), daemon=True).start()
    elif lower in ("/positions", "positions"):
        rows = q("SELECT * FROM positions ORDER BY opened_at DESC", fetch=True)
        if not rows:
            tg("لا توجد صفقات افتراضية مفتوحة.", chat_id)
            return
        lines = ["📌 الصفقات الافتراضية المفتوحة:"]
        for p in rows:
            lines.append(f"{safe(p['symbol'])} {p['direction']} | Entry {fmt_price(p['entry'])} | SL {fmt_price(p['stop'])} | {p['stage']}")
        tg("\n".join(lines), chat_id)
    elif lower in ("/stats", "stats"):
        rows = q("SELECT COUNT(*) n, SUM(CASE WHEN pnl_pct>0 THEN 1 ELSE 0 END) w, AVG(pnl_pct) a FROM history", fetch=True)[0]
        tg(f"📊 الصفقات المغلقة: {rows['n'] or 0}\nالرابحة: {rows['w'] or 0}\nمتوسط العائد: {float(rows['a'] or 0):.2f}%", chat_id)
    elif lower in ("/health", "health"):
        tg(
            f"الخدمة تعمل ✅\n"
            f"الاستراتيجية: {STRATEGY_TITLE}\n"
            f"القيود: {safe(rules_summary_text())}\n"
            f"الصفقات المفتوحة: {active_count()}\n"
            f"Signal-only: نعم",
            chat_id,
        )
    elif cmd.startswith("/"):
        tg("أمر غير معروف. استخدم /scan أو /positions أو /stats أو /health.", chat_id)
    else:
        symbol = cmd.upper()
        try:
            if "/" not in symbol:
                symbol = symbol.replace("USDT", "") + "/USDT:USDT"
            elif ":USDT" not in symbol:
                symbol = symbol + ":USDT"
            if symbol not in exchange.load_markets():
                tg("رمز غير معروف في عقود BingX USDT Futures.", chat_id)
                return
            threading.Thread(target=run_scan, args=(chat_id, False, symbol), daemon=True).start()
        except Exception as e:
            tg(f"تعذر التحقق من الرمز: {safe(e)}", chat_id)


def telegram_polling():
    if not TOKEN or not POLL_TELEGRAM:
        return
    offset = None
    while True:
        try:
            params = {"timeout": 25}
            if offset is not None:
                params["offset"] = offset
            response = requests.get(
                f"https://api.telegram.org/bot{TOKEN}/getUpdates",
                params=params,
                timeout=35,
            )
            data = response.json()
            if not data.get("ok"):
                time.sleep(5)
                continue
            for update in data.get("result", []):
                offset = update["update_id"] + 1
                if update["update_id"] in seen_updates:
                    continue
                seen_updates.append(update["update_id"])
                msg = update.get("message") or update.get("edited_message")
                if msg and msg.get("text"):
                    handle_text(msg["text"], msg["chat"]["id"])
        except Exception as e:
            log.warning("Telegram polling error (possible duplicate getUpdates worker): %s", e)
            time.sleep(5)


def worker_loop():
    while True:
        try:
            if AUTO_SCAN and CHAT_ID:
                run_scan(CHAT_ID, True, None)
            monitor_positions()
            performance_report()
        except Exception:
            log.exception("Worker loop error")
        time.sleep(max(60, SCAN_INTERVAL))


def bootstrap():
    global bootstrapped, worker_started
    with boot_lock:
        if bootstrapped:
            return
        init_db()
        bootstrapped = True
        if ENABLE_BACKGROUND_WORKERS and not worker_started:
            worker_started = True
            if not DISABLE_SCHEDULER:
                threading.Thread(target=worker_loop, daemon=True, name="scan-monitor").start()
            if TOKEN and POLL_TELEGRAM and not os.getenv("WEBHOOK_URL"):
                threading.Thread(target=telegram_polling, daemon=True, name="telegram-poll").start()


@app.route("/", methods=["GET"])
def home():
    return jsonify({"ok": True, "name": STRATEGY_TITLE, "signal_only": True, "rules": rules_summary_text()})


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"ok": True, "strategy": STRATEGY_NAME, "open_positions": active_count(), "rules": rules_summary_text()})


@app.route("/telegram", methods=["POST"])
def telegram_webhook():
    if WEBHOOK_SECRET and request.headers.get("X-Telegram-Bot-Api-Secret-Token") != WEBHOOK_SECRET:
        return jsonify({"ok": False}), 403
    update = request.get_json(silent=True) or {}
    msg = update.get("message") or update.get("edited_message")
    if msg and msg.get("text"):
        chat_id = msg.get("chat", {}).get("id")
        if ALLOWED and str(chat_id) not in ALLOWED:
            return jsonify({"ok": False}), 403
        handle_text(msg["text"], chat_id)
    return jsonify({"ok": True})


bootstrap()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
