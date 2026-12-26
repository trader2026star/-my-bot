import html
import logging
import os
import re
import sqlite3
import threading
import time
import warnings
from collections import deque

import ccxt
import requests
from flask import Flask, jsonify, request

from analysis import StrategyEngine

warnings.filterwarnings('ignore', category=FutureWarning)
logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
log = logging.getLogger('SMC_FIB_BOT')
app = Flask(__name__)

STRATEGY_NAME = 'SMC_GOLDEN_FIB'
STRATEGY_TITLE = 'SMC FIB (1D/4H/1H/15M)'

TELEGRAM_BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN', '').strip()
TELEGRAM_CHAT_ID = os.getenv('TELEGRAM_CHAT_ID', '').strip()
ALLOWED_CHAT_IDS = {x.strip() for x in os.getenv('ALLOWED_CHAT_IDS', '').split(',') if x.strip()}
if TELEGRAM_CHAT_ID:
    ALLOWED_CHAT_IDS.add(TELEGRAM_CHAT_ID)

DB_PATH = os.getenv('DB_PATH', '/tmp/smc_fib_bot.db')
WEBHOOK_URL = (os.getenv('WEBHOOK_URL') or os.getenv('RENDER_EXTERNAL_URL') or '').strip().rstrip('/')
PORT = int(os.getenv('PORT', '5000'))
DISABLE_SCHEDULER = os.getenv('DISABLE_SCHEDULER', '0') == '1'

BOT_CAPITAL = float(os.getenv('BOT_CAPITAL', '10000'))
BOT_RISK_PER_TRADE = float(os.getenv('BOT_RISK_PER_TRADE', '0.015'))
MIN_SCORE = int(os.getenv('MIN_SIGNAL_SCORE', '70'))
MIN_STOP_PCT = float(os.getenv('MIN_STOP_PCT', '1.0'))
MAX_STOP_PCT = float(os.getenv('MAX_STOP_PCT', '6.5'))
MAX_RR = float(os.getenv('MAX_RR', '6.0'))
MIN_RVOL = float(os.getenv('MIN_RVOL', '0.50'))
MIN_LIQUIDITY_USD = float(os.getenv('MIN_LIQUIDITY_USD', '3000000'))
ENTRY_MIN_LIQUIDITY_USD = float(os.getenv('ENTRY_MIN_LIQUIDITY_USD', '3000000'))
PREFERRED_LIQUIDITY_USD = float(os.getenv('PREFERRED_LIQUIDITY_USD', '15000000'))
MAX_PRICE_DRIFT_PCT = float(os.getenv('MAX_PRICE_DRIFT_PCT', '25.0'))

TP_ALERTS = os.getenv('TP_ALERTS', '1') == '1'
TP_MILESTONE_EVERY = int(os.getenv('TP_MILESTONE_EVERY', '10'))
MILESTONE_REPORT_EVERY = int(os.getenv('MILESTONE_REPORT_EVERY', '10'))

SCAN_INTERVAL = int(os.getenv('SCAN_INTERVAL_SECONDS', '900'))
COOLDOWN = int(os.getenv('SIGNAL_COOLDOWN_SECONDS', '7200'))
MAX_AUTO = int(os.getenv('MAX_AUTO_SCAN_SYMBOLS', '100'))
MAX_MANUAL = int(os.getenv('MAX_MANUAL_SCAN_SYMBOLS', '140'))
MAX_POS = int(os.getenv('MAX_TRACKED_POSITIONS', '0'))

bingx = ccxt.bingx({'enableRateLimit': True, 'timeout': 20000, 'options': {'defaultType': 'swap'}})
sess = requests.Session()

engine = StrategyEngine(
    capital=BOT_CAPITAL,
    risk_per_trade=BOT_RISK_PER_TRADE,
    min_score=MIN_SCORE,
    max_stop_pct=MAX_STOP_PCT,
    min_stop_pct=MIN_STOP_PCT,
    max_rr=MAX_RR,
    min_rvol=MIN_RVOL,
    min_liquidity_usd=MIN_LIQUIDITY_USD,
    entry_min_liquidity_usd=ENTRY_MIN_LIQUIDITY_USD,
    preferred_liquidity_usd=PREFERRED_LIQUIDITY_USD,
)

lock = threading.RLock()
scan_lock = threading.Lock()
ex_lock = threading.RLock()
seen = deque(maxlen=500)
cache, ticker_cache, sent_cache = {}, {}, {}
stats = {'scanned_pairs': 0, 'signals_sent': 0, 'errors': 0}

PRIORITY = ['BTC', 'ETH', 'SOL', 'BNB', 'XRP', 'SUI', 'LINK', 'AAVE', 'DOGE', 'PEPE', 'AVAX']
NON_CRYPTO_PREFIXES = (
    'NCSI', 'NCSK', 'SP500', 'NASDAQ', 'DOW', 'DJI', 'NDX', 'US30',
    'XAU', 'XAG', 'GOLD', 'OIL', 'WTI', 'BRENT', 'STOCK', 'INDEX',
    'ANTHROPIC', 'NVDA', 'AAPL', 'TSLA', 'MSFT', 'GOOGL', 'AMZN', 'META',
)


def base_symbol(s):
    raw = str(s or '').upper().strip().split(':')[0].split('/')[0]
    for suffix in ('USDT', 'USDC', 'USD'):
        if raw.endswith(suffix) and len(raw) > len(suffix):
            raw = raw[: -len(suffix)]
            break
    return raw


def is_non_crypto(sym):
    b = base_symbol(sym)
    u = str(sym or '').upper()
    return any(b.startswith(p) or p in u for p in NON_CRYPTO_PREFIXES)


def db():
    os.makedirs(os.path.dirname(DB_PATH) or '.', exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=20)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA journal_mode=WAL')
    return c


def q(sql, args=(), one=False):
    with lock:
        c = db()
        try:
            cur = c.execute(sql, args)
            rows = cur.fetchall()
            c.commit()
            return (rows[0] if rows else None) if one else rows
        finally:
            c.close()


def init_db():
    q('CREATE TABLE IF NOT EXISTS positions(signal_id TEXT PRIMARY KEY,symbol TEXT,direction TEXT,entry REAL,sl REAL,tp1 REAL,tp2 REAL,tp3 REAL,stage TEXT,created REAL)')
    q('CREATE TABLE IF NOT EXISTS history(id INTEGER PRIMARY KEY AUTOINCREMENT,symbol TEXT,direction TEXT,outcome TEXT,pnl REAL,ts REAL)')
    q('CREATE TABLE IF NOT EXISTS tp_hits(id INTEGER PRIMARY KEY AUTOINCREMENT,signal_id TEXT,symbol TEXT,direction TEXT,stage TEXT,pnl REAL,ts REAL)')
    q('CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY,v TEXT)')


def tg(msg, chat=None):
    target = chat or TELEGRAM_CHAT_ID
    if not TELEGRAM_BOT_TOKEN or not target:
        return False
    escaped = html.escape(str(msg), quote=False)
    safe_msg = re.sub(r'&lt;(/?)(b|code)&gt;', r'<\1\2>', escaped)
    try:
        return sess.post(
            f'https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage',
            json={'chat_id': target, 'text': safe_msg, 'parse_mode': 'HTML', 'disable_web_page_preview': True},
            timeout=15,
        ).ok
    except Exception as e:
        log.warning('Telegram: %s', e)
        return False


def ex(fn, *a, **kw):
    with ex_lock:
        return fn(*a, **kw)


def _quote_volume(t, price):
    info = t.get('info') or {}
    for raw in (
        t.get('quoteVolume'),
        info.get('quoteVolume'),
        info.get('turnover'),
        info.get('volume24h'),
        info.get('amount'),
    ):
        try:
            if raw is not None and float(raw) > 0:
                return float(raw)
        except Exception:
            continue
    bv = t.get('baseVolume')
    try:
        if bv is not None and float(bv) > 0 and price > 0:
            return float(bv) * price
    except Exception:
        pass
    return None


def ticker(sym, force=False):
    b = base_symbol(sym)
    now = time.time()
    with lock:
        cached = ticker_cache.get(b)
    if not force and cached and now - cached[0] < 25:
        return cached[1]
    for s in (f'{b}/USDT:USDT', f'{b}/USDT'):
        try:
            t = ex(bingx.fetch_ticker, s)
            p = float(t.get('last') or t.get('close') or 0)
            v = _quote_volume(t, p)
            data = {'price': p, 'volume': v}
            with lock:
                ticker_cache[b] = (now, data)
            return data
        except Exception:
            pass
    return cached[1] if cached else {'price': 0, 'volume': None}


def candles(sym, tf, limit=220):
    b = base_symbol(sym)
    key = (b, tf, limit)
    now = time.time()
    with lock:
        if key in cache and now - cache[key][0] < 45:
            return cache[key][1]
    for s in (f'{b}/USDT:USDT', f'{b}/USDT'):
        try:
            bars = ex(bingx.fetch_ohlcv, s, timeframe=tf, limit=limit)
            if bars and len(bars) >= 20:
                with lock:
                    cache[key] = (now, bars)
                return bars
        except Exception:
            pass
    return None


def markets_ranked():
    try:
        ms = ex(bingx.load_markets)
        vols = {}
        try:
            raw = ex(bingx.fetch_tickers) or {}
            for sym, t in raw.items():
                if not is_non_crypto(sym):
                    b = base_symbol(sym)
                    p = float(t.get('last') or t.get('close') or 0)
                    vols[b] = _quote_volume(t, p) or 0.0
        except Exception:
            pass
        out = [
            s for s, m in ms.items()
            if m.get('swap') and m.get('active', True) and m.get('quote') == 'USDT' and m.get('settle') == 'USDT'
            and not is_non_crypto(s)
        ]
        out.sort(key=lambda s: -vols.get(base_symbol(s), 0.0))
        return out
    except Exception:
        return [f'{x}/USDT:USDT' for x in PRIORITY]


def btc_bullish():
    bars = candles('BTC', '4h', 120)
    if not bars:
        return True
    d = engine._closed(engine.prepare_dataframe(bars))
    if len(d) < 50:
        return True
    sma50 = float(d.close.astype(float).rolling(50).mean().iloc[-1])
    return float(d.close.iloc[-1]) >= sma50


def _fmt_price(val):
    try:
        x = float(val)
    except Exception:
        return '-'
    prec = 10 if x < 0.0001 else 8 if x < 0.01 else 6 if x < 1 else 4 if x < 100 else 2
    return f'{x:.{prec}f}'


def record_tp_hit(signal_id, symbol, direction, stage, pnl):
    q(
        'INSERT INTO tp_hits(signal_id,symbol,direction,stage,pnl,ts) VALUES(?,?,?,?,?,?)',
        (signal_id, symbol, direction, stage, pnl, time.time()),
    )
    every = TP_MILESTONE_EVERY if TP_MILESTONE_EVERY > 0 else 10
    total_hits = int((q('SELECT COUNT(*) AS cnt FROM tp_hits', one=True) or {'cnt': 0})['cnt'] or 0)
    last_sent = int(((q("SELECT v FROM meta WHERE k='tp_milestones_sent'", one=True) or {'v': '0'})['v']) or 0)
    current_bucket = total_hits // every
    if current_bucket > last_sent:
        rows = q('SELECT symbol,direction,stage,pnl FROM tp_hits ORDER BY id DESC LIMIT ?', (every,))
        avg_pnl = sum(float(r['pnl'] or 0) for r in rows) / max(len(rows), 1)
        lines = [
            f'🎯 <b>تنبيه إنجاز: {current_bucket * every} هدف متحقق</b> | متوسط آخر {len(rows)}: <code>{avg_pnl:+.2f}%</code>',
        ]
        for r in rows:
            lines.append(f'• {r["symbol"]} {r["direction"]} [{r["stage"]}] <code>{float(r["pnl"] or 0):+.2f}%</code>')
        if tg('\n'.join(lines)):
            q("INSERT OR REPLACE INTO meta(k,v) VALUES('tp_milestones_sent',?)", (str(current_bucket),))


def build_batch_report(n=10):
    rows = q('SELECT id,symbol,direction,outcome,pnl FROM history ORDER BY id ASC LIMIT ?', (n,))
    if not rows:
        return 'لا توجد صفقات مغلقة بعد.'
    wins = sum(1 for r in rows if r['outcome'] == 'WIN')
    pnl = sum(float(r['pnl'] or 0) for r in rows)
    lines = [f'📊 <b>أول {len(rows)} صفقات مغلقة</b> | ✅ {wins} | ❌ {len(rows) - wins} | <code>{pnl:+.2f}%</code>']
    for r in rows:
        icon = '✅' if r['outcome'] == 'WIN' else '❌'
        lines.append(f'{icon} <code>#{r["id"]} {r["symbol"]} {r["direction"]} {float(r["pnl"] or 0):+.2f}%</code>')
    return '\n'.join(lines)


def maybe_send_first10_report():
    target_n = MILESTONE_REPORT_EVERY if MILESTONE_REPORT_EVERY > 0 else 10
    already = q("SELECT v FROM meta WHERE k='first_10_sent'", one=True)
    if already and str(already['v']) == '1':
        return
    cnt = int((q('SELECT COUNT(*) AS cnt FROM history', one=True) or {'cnt': 0})['cnt'] or 0)
    if cnt >= target_n and tg(build_batch_report(target_n)):
        q("INSERT OR REPLACE INTO meta(k,v) VALUES('first_10_sent','1')")


def analyze(sym, chat=None, manual=False, counts=None, bull=None, notify_reject=False):
    try:
        b = base_symbol(sym)
        if not b:
            return False
        if not manual and is_non_crypto(sym):
            return False
        t = ticker(b, force=manual)
        vol = t['volume']
        if counts is not None:
            counts['seen'] += 1
        if vol is None or vol < MIN_LIQUIDITY_USD:
            if notify_reject:
                tg(f'<b>{b}/USDT</b> — سيولة غير كافية.', chat)
            return False

        d1 = candles(b, '1d', 120)
        h4 = candles(b, '4h', 220)
        h1 = candles(b, '1h', 160)
        m15 = candles(b, '15m', 120)
        if not all((d1, h4, h1, m15)):
            if notify_reject:
                tg(f'<b>{b}/USDT</b> — بيانات غير مكتملة.', chat)
            return False
        if counts is not None:
            counts['mtf_ready'] += 1

        is_bull = btc_bullish() if bull is None else bull
        direction, closed_px, sig = engine.analyze_multi_timeframe(
            ohlcv_daily=d1,
            ohlcv_4h=h4,
            ohlcv_1h=h1,
            ohlcv_15m=m15,
            asset_type='crypto',
            btc_bullish=is_bull,
            volume_24h_usd=vol,
            is_btc=(b == 'BTC'),
        )
        if not sig or direction not in ('LONG', 'SHORT'):
            if notify_reject:
                tg(f'<b>{b}/USDT</b> — WAIT: {(sig or {}).get("reason", "")}', chat)
            return False

        live = float(t['price'] or closed_px or 0.0)
        if live <= 0 or (closed_px and abs(live - float(closed_px)) / float(closed_px) * 100.0 > MAX_PRICE_DRIFT_PCT):
            return False

        entry = float(sig['entry_price'])
        sl = float(sig['stop_loss'])
        tp = list(sig['take_profits'])
        risk = float((sig.get('details') or {}).get('risk_pct') or 0.0)
        score = int(sig.get('score') or 0)

        if not manual:
            if MAX_POS > 0 and len(q('SELECT signal_id FROM positions')) >= MAX_POS:
                return False
            if q('SELECT signal_id FROM positions WHERE symbol=?', (b,), one=True):
                return False
            now = time.time()
            with lock:
                if now - sent_cache.get(f'{b}:{direction}', 0) < COOLDOWN:
                    return False

        rm = engine.calculate_risk_management(entry, sl)
        regime = (sig.get('details') or {}).get('regime', '')
        msg = (
            f'⚡ <b>{STRATEGY_TITLE} — {direction}</b>\n━━━━━━━━━━━━━━━━━━\n'
            f'💎 <b>{b}/USDT</b> | السعر: <code>{_fmt_price(live)}</code> | ⭐ <code>{score}/100</code>\n'
            f'📍 الدخول: <code>{_fmt_price(sig["entry_low"])} - {_fmt_price(sig["entry_high"])}</code>\n'
            f'🛑 الوقف: <code>{_fmt_price(sl)}</code> ({risk:.2f}%) | مخاطرة: <code>${rm.get("risk_amount_usd", 0)}</code>\n'
            f'🥇 TP1: <code>{_fmt_price(tp[0])}</code> | 🥈 TP2: <code>{_fmt_price(tp[1])}</code> | 🏆 TP3: <code>{_fmt_price(tp[2])}</code>\n'
            f'⚖️ R:R: <code>{sig.get("rr_ratio")}</code> | 🧭 <code>{regime}</code>\n🧠 {sig.get("reason", "")}'
        )
        if tg(msg, chat):
            now = time.time()
            with lock:
                stats['signals_sent'] += 1
                sent_cache[f'{b}:{direction}'] = now
            q(
                'INSERT OR REPLACE INTO positions VALUES(?,?,?,?,?,?,?,?,?,?)',
                (sig['signal_id'], b, direction, entry, sl, tp[0], tp[1], tp[2], 'NEW', now),
            )
            if counts is not None:
                counts['TOTAL'] += 1
                counts[direction] += 1
            return True
        return False
    except Exception as e:
        with lock:
            stats['errors'] += 1
        log.exception('Analyze %s: %s', sym, e)
        return False


def monitor():
    closed_any = False
    for p in q('SELECT * FROM positions'):
        try:
            px = ticker(p['symbol'], True)['price']
            side, entry, sl, stage = p['direction'], p['entry'], p['sl'], p['stage']
            if not px or not entry:
                continue
            action, newsl, pnl = None, sl, 0.0
            if side == 'LONG':
                pnl = (px - entry) / entry * 100.0
                if px <= sl:
                    action = 'STOP'
                    pnl = (sl - entry) / entry * 100.0 if stage in ('TP1', 'TP2') else max((sl - entry) / entry * 100.0, -MAX_STOP_PCT)
                elif px >= p['tp3']:
                    action, pnl = 'TP3', (p['tp3'] - entry) / entry * 100.0
                elif px >= p['tp2'] and stage in ('NEW', 'TP1'):
                    action, newsl = 'TP2', max(sl, p['tp1'])
                elif px >= p['tp1'] and stage == 'NEW':
                    action, newsl = 'TP1', max(sl, entry)
            else:
                pnl = (entry - px) / entry * 100.0
                if px >= sl:
                    action = 'STOP'
                    pnl = (entry - sl) / entry * 100.0 if stage in ('TP1', 'TP2') else max((entry - sl) / entry * 100.0, -MAX_STOP_PCT)
                elif px <= p['tp3']:
                    action, pnl = 'TP3', (entry - p['tp3']) / entry * 100.0
                elif px <= p['tp2'] and stage in ('NEW', 'TP1'):
                    action, newsl = 'TP2', min(sl, p['tp1'])
                elif px <= p['tp1'] and stage == 'NEW':
                    action, newsl = 'TP1', min(sl, entry)
            if not action:
                continue
            if TP_ALERTS or action == 'STOP':
                badge = '🏆' if action == 'TP3' else '🥇' if action == 'TP1' else '🥈' if action == 'TP2' else '🛑'
                tg(f'{badge} <b>{p["symbol"]}/USDT — {side} ({action})</b> | PnL <code>{pnl:+.2f}%</code> | SL <code>{_fmt_price(newsl)}</code>')
            if action in ('TP1', 'TP2', 'TP3'):
                record_tp_hit(p['signal_id'], p['symbol'], side, action, pnl)
            if action in ('STOP', 'TP3'):
                outcome = 'WIN' if action == 'TP3' or stage in ('TP1', 'TP2') else 'LOSS'
                q('INSERT INTO history(symbol,direction,outcome,pnl,ts) VALUES(?,?,?,?,?)', (p['symbol'], side, outcome, pnl, time.time()))
                q('DELETE FROM positions WHERE signal_id=?', (p['signal_id'],))
                closed_any = True
            else:
                q('UPDATE positions SET sl=?,stage=? WHERE signal_id=?', (newsl, action, p['signal_id']))
        except Exception:
            log.exception('Monitor position')
    if closed_any:
        maybe_send_first10_report()


def run_scan(chat=None):
    if not scan_lock.acquire(False):
        if chat:
            tg('يوجد فحص آخر قيد التشغيل.', chat)
        return
    try:
        monitor()
        bull = btc_bullish()
        syms = markets_ranked()[: (MAX_MANUAL if chat else MAX_AUTO)]
        counts = {'TOTAL': 0, 'LONG': 0, 'SHORT': 0, 'seen': 0, 'mtf_ready': 0}
        if chat:
            tg(f'بدأ فحص {len(syms)} عقد — {STRATEGY_TITLE}', chat)
        for s in syms:
            analyze(s, chat, manual=(chat is not None), counts=counts, bull=bull)
            with lock:
                stats['scanned_pairs'] += 1
            time.sleep(0.04)
        if chat:
            tg(
                f'انتهى الفحص — {STRATEGY_TITLE}\n'
                f'المفحوصة: {counts["seen"]} | MTF: {counts["mtf_ready"]} | إشارات: {counts["TOTAL"]} (LONG {counts["LONG"]}/SHORT {counts["SHORT"]})',
                chat,
            )
    finally:
        scan_lock.release()


def scheduler():
    time.sleep(15)
    while True:
        try:
            if TELEGRAM_CHAT_ID:
                run_scan()
        except Exception:
            log.exception('Scheduler')
        time.sleep(max(60, SCAN_INTERVAL))


def handle(data):
    m = data.get('message') or data.get('edited_message') or {}
    chat = m.get('chat', {}).get('id')
    txt = (m.get('text') or '').strip()
    if not chat or not txt or (ALLOWED_CHAT_IDS and str(chat) not in ALLOWED_CHAT_IDS):
        return
    raw_cmd = txt.split()[0].split('@')[0].lower()
    if raw_cmd.startswith('/'):
        cmd = raw_cmd
        if cmd in ('/start', '/help'):
            tg(f'{STRATEGY_TITLE}\n/scan /positions /stats /first10 /batch /tp /clearpos /health', chat)
        elif cmd == '/health':
            tg('🟢 BOT ONLINE — ' + STRATEGY_TITLE, chat)
        elif cmd in ('/scan', '/gainers'):
            threading.Thread(target=run_scan, args=(chat,), daemon=True).start()
        elif cmd == '/positions':
            ps = q('SELECT * FROM positions')
            tg('\n'.join([f'{p["symbol"]} {p["direction"]} entry {_fmt_price(p["entry"])} SL {_fmt_price(p["sl"])} [{p["stage"]}]' for p in ps]) or 'لا توجد صفقات متابعة.', chat)
        elif cmd == '/stats':
            hs = q('SELECT outcome,pnl FROM history ORDER BY id DESC LIMIT 100')
            wins = sum(x['outcome'] == 'WIN' for x in hs)
            tg(f'آخر {len(hs)} | نجاح {wins} | خسارة {len(hs) - wins} | صافي {sum(x["pnl"] for x in hs):+.2f}%', chat)
        elif cmd in ('/batch', '/first10'):
            tg(build_batch_report(max(1, MILESTONE_REPORT_EVERY)), chat)
        elif cmd == '/tp':
            hits = q('SELECT symbol,direction,stage,pnl FROM tp_hits ORDER BY id DESC LIMIT 20')
            total = int((q('SELECT COUNT(*) AS cnt FROM tp_hits', one=True) or {'cnt': 0})['cnt'] or 0)
            lines = [f'🎯 <b>الأهداف المتحققة ({total})</b>']
            lines.extend([f'• {h["symbol"]} {h["direction"]} [{h["stage"]}] <code>{float(h["pnl"] or 0):+.2f}%</code>' for h in hits])
            tg('\n'.join(lines) if hits else 'لا توجد أهداف متحققة بعد.', chat)
        elif cmd == '/clearpos':
            q('DELETE FROM positions')
            tg('تم مسح الصفقات المتابعة.', chat)
        else:
            tg(f'أمر غير معروف: {cmd}', chat)
        return
    analyze(txt.split()[0], chat, manual=True, notify_reject=True)


@app.route('/')
def index():
    with lock:
        stats_snap = dict(stats)
    return jsonify({'status': 'running', 'strategy': STRATEGY_NAME, 'stats': stats_snap})


@app.route('/health')
def health():
    return 'OK', 200


@app.route('/tg-webhook', methods=['POST'])
def webhook():
    data = request.get_json(silent=True) or {}
    uid = data.get('update_id')
    with lock:
        if uid is not None:
            if uid in seen:
                return 'OK', 200
            seen.append(uid)
    threading.Thread(target=handle, args=(data,), daemon=True).start()
    return 'OK', 200


def bootstrap():
    init_db()
    if TELEGRAM_BOT_TOKEN and WEBHOOK_URL:
        threading.Thread(
            target=lambda: sess.post(
                f'https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/setWebhook',
                json={'url': WEBHOOK_URL + '/tg-webhook', 'drop_pending_updates': False},
                timeout=15,
            ),
            daemon=True,
        ).start()
    if not DISABLE_SCHEDULER:
        threading.Thread(target=scheduler, daemon=True).start()


bootstrap()
if __name__ == '__main__':
    app.run(host='0.0.0.0', port=PORT, threaded=True)
