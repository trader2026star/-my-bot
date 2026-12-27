import logging, os, sqlite3, threading, time, uuid, warnings
from collections import deque
import ccxt, requests
from flask import Flask, jsonify, request
from analysis import StrategyEngine

warnings.filterwarnings('ignore', category=FutureWarning)
logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
log = logging.getLogger('MY_EXPERT_MTF')
app = Flask(__name__)

STRATEGY_NAME = 'MY_EXPERT_ICT_OTE_SWING'
STRATEGY_TITLE = 'MY EXPERT ICT OTE (0.618–0.786 | 1D/4H/1H/15M)'
TELEGRAM_BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN', '').strip()
TELEGRAM_CHAT_ID = os.getenv('TELEGRAM_CHAT_ID', '').strip()
ALLOWED_CHAT_IDS = {x.strip() for x in os.getenv('ALLOWED_CHAT_IDS', '').split(',') if x.strip()}
if TELEGRAM_CHAT_ID:
    ALLOWED_CHAT_IDS.add(TELEGRAM_CHAT_ID)

DB_PATH = os.getenv('DB_PATH', '/tmp/my_expert_fibonacci.db')
WEBHOOK_URL = (os.getenv('WEBHOOK_URL') or os.getenv('RENDER_EXTERNAL_URL') or '').strip().rstrip('/')
SET_WEBHOOK_ON_BOOT = os.getenv('SET_WEBHOOK_ON_BOOT', '1') == '1'

bingx = ccxt.bingx({'enableRateLimit': True, 'timeout': 20000, 'options': {'defaultType': 'swap'}})
sess = requests.Session()

BASE_MIN_SCORE = int(os.getenv('MIN_SIGNAL_SCORE', '70'))
AUTO_MIN_SCORE = int(os.getenv('AUTO_MIN_SCORE', '70'))
AUTO_PENDING_ALERTS = os.getenv('AUTO_PENDING_ALERTS', '1') == '1'
MAX_STOP_PCT = float(os.getenv('MAX_STOP_PCT', '6.5'))
MIN_LIQUIDITY_USD = float(os.getenv('MIN_LIQUIDITY_USD', '5000000'))
ENTRY_MIN_LIQUIDITY_USD = float(os.getenv('ENTRY_MIN_LIQUIDITY_USD', '10000000'))
PREFERRED_LIQUIDITY_USD = float(os.getenv('PREFERRED_LIQUIDITY_USD', '20000000'))

engine = StrategyEngine(
    capital=float(os.getenv('BOT_CAPITAL', '10000')),
    risk_per_trade=float(os.getenv('BOT_RISK_PER_TRADE', '.015')),
    min_score=BASE_MIN_SCORE,
    auto_min_score=AUTO_MIN_SCORE,
    max_stop_pct=MAX_STOP_PCT,
    min_liquidity_usd=MIN_LIQUIDITY_USD,
    entry_min_liquidity_usd=ENTRY_MIN_LIQUIDITY_USD,
    preferred_liquidity_usd=PREFERRED_LIQUIDITY_USD,
)

lock = threading.RLock()
scan_lock = threading.Lock()
ex_lock = threading.RLock()
seen_lock = threading.Lock()
seen = deque(maxlen=1000)
seen_set = set()
cache = {}
ticker_cache = {}
sent_cache = {}
pending_cache = {}

SCAN_INTERVAL = int(os.getenv('SCAN_INTERVAL_SECONDS', '900'))
COOLDOWN = int(os.getenv('SIGNAL_COOLDOWN_SECONDS', '7200'))
PENDING_COOLDOWN = int(os.getenv('PENDING_COOLDOWN_SECONDS', '10800'))
MAX_AUTO = int(os.getenv('MAX_AUTO_SCAN_SYMBOLS', '100'))
MAX_MANUAL = int(os.getenv('MAX_MANUAL_SCAN_SYMBOLS', '140'))
MAX_AUTO_SIGNALS = int(os.getenv('MAX_AUTO_SIGNALS_PER_SCAN', '10'))
MAX_POS = int(os.getenv('MAX_TRACKED_POSITIONS', '10'))
stats = {'scanned_pairs': 0, 'signals_sent': 0, 'watch_sent': 0, 'errors': 0}

PRIORITY = [
    'BTC', 'ETH', 'SOL', 'BNB', 'XRP', 'SUI', 'LINK', 'AAVE', 'ADA', 'LTC',
    'NEAR', 'RENDER', 'TAO', 'DOGE', 'PEPE', 'WLD', 'ONDO', 'PENDLE', 'INJ',
    'TIA', 'AVAX', 'TRX', 'TON', 'ARB', 'OP', 'SEI', 'KAS'
]


def base_symbol(s):
    sym = str(s or '').upper().strip().split(':')[0].split('/')[0]
    return sym[:-4] if sym.endswith('USDT') and len(sym) > 4 else sym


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
    q('''CREATE TABLE IF NOT EXISTS positions(
        signal_id TEXT PRIMARY KEY, symbol TEXT UNIQUE, direction TEXT,
        entry REAL, sl REAL, tp1 REAL, tp2 REAL, tp3 REAL, stage TEXT, created REAL)''')
    q('''CREATE TABLE IF NOT EXISTS history(
        id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, direction TEXT,
        outcome TEXT, pnl REAL, ts REAL)''')
    q('''CREATE TABLE IF NOT EXISTS report_state(
        id INTEGER PRIMARY KEY CHECK(id=1), last_reported_id INTEGER NOT NULL DEFAULT 0)''')
    q('INSERT OR IGNORE INTO report_state(id,last_reported_id) VALUES(1,0)')
    q('''CREATE TABLE IF NOT EXISTS report_outbox(
        id INTEGER PRIMARY KEY AUTOINCREMENT, first_id INTEGER NOT NULL,
        last_id INTEGER NOT NULL UNIQUE, message TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'PENDING', created REAL NOT NULL)''')


def prepare_performance_report():
    with lock:
        c = db()
        try:
            c.execute('BEGIN IMMEDIATE')
            last = int(c.execute('SELECT last_reported_id FROM report_state WHERE id=1').fetchone()[0])
            rows = c.execute('SELECT id,symbol,direction,outcome,pnl FROM history WHERE id>? ORDER BY id LIMIT 10', (last,)).fetchall()
            if len(rows) < 10:
                c.commit()
                return
            first_id, last_id = int(rows[0]['id']), int(rows[-1]['id'])
            wins = sum(x['outcome'] == 'WIN' for x in rows)
            losses = sum(x['outcome'] == 'LOSS' for x in rows)
            draws = sum(x['outcome'] == 'DRAW' for x in rows)
            net = sum(float(x['pnl'] or 0) for x in rows)
            rate = (wins / len(rows)) * 100
            msg = (
                f'📊 <b>تقرير MY EXPERT — آخر 10 صفقات مغلقة</b>\n'
                f'✅ رابحة: <b>{wins}</b> | ❌ خاسرة: <b>{losses}</b> | ⚪ تعادل: <b>{draws}</b>\n'
                f'🎯 نسبة النجاح: <b>{rate:.1f}%</b>\n'
                f'💰 صافي النتائج: <b>{net:+.2f}%</b>'
            )
            c.execute(
                "INSERT OR IGNORE INTO report_outbox(first_id,last_id,message,status,created) VALUES(?,?,?,'PENDING',?)",
                (first_id, last_id, msg, time.time())
            )
            c.execute('UPDATE report_state SET last_reported_id=? WHERE id=1', (last_id,))
            c.commit()
        except Exception:
            c.rollback()
            log.exception('Performance report preparation failed')
        finally:
            c.close()
    deliver_pending_reports()


def deliver_pending_reports(chat=None):
    if not TELEGRAM_BOT_TOKEN:
        return 0
    target = chat or TELEGRAM_CHAT_ID
    if not target:
        return 0
    sent = 0
    for r in q("SELECT * FROM report_outbox WHERE status='PENDING' ORDER BY id"):
        if tg(r['message'], target):
            q("UPDATE report_outbox SET status='SENT' WHERE id=? AND status='PENDING'", (r['id'],))
            sent += 1
    return sent


def record_closed_trade(symbol, direction, outcome, pnl):
    q('INSERT INTO history(symbol,direction,outcome,pnl,ts) VALUES(?,?,?,?,?)', (symbol, direction, outcome, float(pnl), time.time()))
    prepare_performance_report()


def tg(msg, chat=None):
    target = chat or TELEGRAM_CHAT_ID
    if not TELEGRAM_BOT_TOKEN or not target:
        return False
    msg = str(msg).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
    for tag in ('b', 'code'):
        msg = msg.replace('&lt;' + tag + '&gt;', '<' + tag + '>').replace('&lt;/' + tag + '&gt;', '</' + tag + '>')
    try:
        return sess.post(
            f'https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage',
            json={'chat_id': target, 'text': msg, 'parse_mode': 'HTML', 'disable_web_page_preview': True},
            timeout=15
        ).ok
    except Exception as e:
        log.warning('Telegram: %s', e)
        return False


def ex(fn, *a, **kw):
    with ex_lock:
        return fn(*a, **kw)


def ticker(sym, force=False):
    b = base_symbol(sym)
    now = time.time()
    if not force and b in ticker_cache and now - ticker_cache[b][0] < 25:
        return ticker_cache[b][1]
    for s in (f'{b}/USDT:USDT', f'{b}/USDT'):
        try:
            t = ex(bingx.fetch_ticker, s)
            p = float(t.get('last') or t.get('close') or 0)
            v = t.get('quoteVolume')
            data = {'price': p, 'volume': float(v) if v is not None else None}
            ticker_cache[b] = (now, data)
            return data
        except Exception:
            pass
    return {'price': 0, 'volume': None}


def candles(sym, tf, limit=260):
    b = base_symbol(sym)
    key = (b, tf, limit)
    now = time.time()
    if key in cache and now - cache[key][0] < 45:
        return cache[key][1]
    for s in (f'{b}/USDT:USDT', f'{b}/USDT'):
        try:
            bars = ex(bingx.fetch_ohlcv, s, timeframe=tf, limit=limit)
            if bars and len(bars) >= 20:
                cache[key] = (now, bars)
                return bars
        except Exception as e:
            log.debug('OHLCV %s %s %s', b, tf, e)
    return None


def orderbook(sym):
    b = base_symbol(sym)
    for s in (f'{b}/USDT:USDT', f'{b}/USDT'):
        try:
            ob = ex(bingx.fetch_order_book, s, limit=15)
            if ob.get('bids') and ob.get('asks'):
                return ob
        except Exception:
            pass
    return None


def markets():
    try:
        ms = ex(bingx.load_markets)
        out = []
        for s, m in ms.items():
            if m.get('swap') and m.get('active', True) and m.get('quote') == 'USDT' and m.get('settle') == 'USDT':
                out.append(s)
        return out
    except Exception:
        return [f'{x}/USDT:USDT' for x in PRIORITY]


def btc_context():
    bars = candles('BTC', '4h')
    if not bars:
        return True, None
    d = engine._closed_df(engine.prepare_dataframe(bars))
    bias = engine._htf_bias_4h(d)
    return bias != 'SHORT', [float(x) for x in d.close.tolist()]


def analyze(sym, chat=None, manual=False, verbose=True, counts=None, btc=None, shortlist=None):
    try:
        b = base_symbol(sym)
        t = ticker(b)
        vol = t['volume']
        if vol is None:
            if manual and verbose:
                tg(f'{b}: حجم التداول 24h غير متاح؛ تم إيقاف التوصية احتياطياً.', chat)
            return False
        if vol < MIN_LIQUIDITY_USD:
            if manual and verbose:
                tg(f'{b}: مستبعد، السيولة أقل من 5M USD.', chat)
            return False

        d1 = candles(b, '1d', 120)
        h4 = candles(b, '4h', 180)
        h1 = candles(b, '1h', 180)
        m15 = candles(b, '15m', 120)
        if not all((d1, h4, h1, m15)):
            if manual and verbose:
                tg(f'{b}: بيانات فريمات MTF غير مكتملة.', chat)
            return False

        ob = orderbook(b) if vol >= ENTRY_MIN_LIQUIDITY_USD else None
        bullish, closes = btc if btc is not None else btc_context()
        direction, closed_px, sig = engine.analyze_multi_timeframe(
            ohlcv_daily=d1, ohlcv_4h=h4, ohlcv_1h=h1, ohlcv_15m=m15,
            asset_type='crypto', btc_bullish=bullish, btc_closes=closes,
            order_book=ob, volume_24h_usd=vol
        )
        stats['scanned_pairs'] += 1
        details = (sig or {}).get('details') or {}
        score = int((sig or {}).get('score') or 0)
        live = t['price'] or closed_px
        d_fmt = 10 if live < .0001 else 8 if live < .01 else 6 if live < 1 else 4 if live < 100 else 2
        fmt = lambda x: f'{float(x):.{d_fmt}f}'
        cand_dir = (sig or {}).get('candidate_direction') or (sig or {}).get('direction') or ''
        tp_list = list((sig or {}).get('take_profits') or [])

        if shortlist is not None and score >= 45 and direction in ('PENDING_ZONE', 'WAIT'):
            shortlist.append((
                score, b, direction, cand_dir, live,
                (sig or {}).get('entry_low'), (sig or {}).get('entry_high'),
                (sig or {}).get('stop_loss'), tp_list[0] if len(tp_list) > 0 else None,
                tp_list[1] if len(tp_list) > 1 else None, tp_list[2] if len(tp_list) > 2 else None,
            ))

        now = time.time()
        if direction == 'PENDING_ZONE' and sig:
            pkey = f'{b}:{cand_dir}'
            should_send_pending = (manual and verbose) or (
                not manual and AUTO_PENDING_ALERTS and vol >= ENTRY_MIN_LIQUIDITY_USD
                and now - pending_cache.get(pkey, 0) >= PENDING_COOLDOWN
            )
            if should_send_pending:
                msg = (
                    f'👀 <b>مراقبة ICT OTE (0.618–0.786) — {cand_dir}</b>\n━━━━━━━━━━━━━━━━━━\n'
                    f'💎 <b>{b}/USDT</b> | السعر: <code>{fmt(live)}</code>\n⭐ التقييم: <code>{score}/100</code>\n'
                    f'📍 منطقة OTE: <code>{fmt(sig["entry_low"])} - {fmt(sig["entry_high"])}</code>\n'
                    f'🎯 نقطة 0.705: <code>{fmt(sig["entry_price"])}</code>\n'
                    f'🛑 الوقف المقترح: <code>{fmt(sig["stop_loss"])}</code>\n'
                    f'🥇 TP1: <code>{fmt(tp_list[0])}</code> | 🥈 TP2: <code>{fmt(tp_list[1])}</code> | 🏆 TP3: <code>{fmt(tp_list[2])}</code>\n'
                    f'🧠 {sig.get("reason", "")}'
                )
                if tg(msg, chat):
                    pending_cache[pkey] = now
                    stats['watch_sent'] += 1
            return False

        min_req = BASE_MIN_SCORE if manual else AUTO_MIN_SCORE
        if direction not in ('LONG', 'SHORT') or score < min_req or not sig:
            if manual and verbose:
                tg(f'{b}: لا توجد إشارة مكتملة ({direction} | {cand_dir} | {score}/100)\n{(sig or {}).get("reason", "")}', chat)
            return False

        risk = float(details.get('risk_pct') or 0)
        if risk <= 0 or risk > MAX_STOP_PCT or len(tp_list) < 3:
            return False

        sl = float(sig['stop_loss'])
        entry = float(sig['entry_price'])
        if (direction == 'LONG' and (live <= sl or live >= entry + (tp_list[0] - entry) * .85)) or (
            direction == 'SHORT' and (live >= sl or live <= entry - (entry - tp_list[0]) * .85)
        ):
            return False

        if not manual:
            if len(q('SELECT signal_id FROM positions')) >= MAX_POS:
                return False
            if q('SELECT signal_id FROM positions WHERE symbol=?', (b,), one=True):
                return False

        key = f'{b}:{direction}'
        if not manual and now - sent_cache.get(key, 0) < COOLDOWN:
            return False

        msg = (
            f'⚡ <b>{STRATEGY_TITLE} — {direction}</b>\n━━━━━━━━━━━━━━━━━━\n'
            f'💎 <b>{b}/USDT</b> | السعر: <code>{fmt(live)}</code>\n⭐ التقييم: <code>{score}/100</code>\n'
            f'🧭 <code>{details.get("regime", "MTF")}</code>\n'
            f'📍 OTE (0.618–0.786): <code>{fmt(sig["entry_low"])} - {fmt(sig["entry_high"])}</code>\n'
            f'🎯 Sweet Spot (0.705): <code>{fmt(entry)}</code>\n'
            f'🛑 الوقف: <code>{fmt(sl)}</code> ({risk:.2f}%)\n'
            f'🥇 TP1 (1.272): <code>{fmt(tp_list[0])}</code>\n'
            f'🥈 TP2 (1.618): <code>{fmt(tp_list[1])}</code>\n'
            f'🏆 TP3 (2.000): <code>{fmt(tp_list[2])}</code>\n'
            f'⚖️ R:R: <code>{sig.get("rr_ratio")}</code>\n🧠 {sig.get("reason", "")}'
        )
        if tg(msg, chat):
            stats['signals_sent'] += 1
            sent_cache[key] = now
            q(
                'INSERT OR REPLACE INTO positions(signal_id,symbol,direction,entry,sl,tp1,tp2,tp3,stage,created) VALUES(?,?,?,?,?,?,?,?,?,?)',
                (sig.get('signal_id') or uuid.uuid4().hex[:16], b, direction, entry, sl, *tp_list[:3], 'NEW', now)
            )
            if counts is not None:
                counts['TOTAL'] += 1
                counts[direction] += 1
            return True
        return False
    except Exception as e:
        stats['errors'] += 1
        log.exception('Analyze %s: %s', sym, e)
        return False


def monitor():
    for p in q('SELECT * FROM positions'):
        try:
            px = ticker(p['symbol'], True)['price']
            side = p['direction']
            entry = float(p['entry'])
            sl = float(p['sl'])
            stage = p['stage']
            action = None
            newsl = sl
            if not px or entry <= 0:
                continue
            long = side == 'LONG'
            if (px <= sl if long else px >= sl):
                action = 'STOP'
            elif (px >= p['tp3'] if long else px <= p['tp3']):
                action = 'TP3'
            elif (px >= p['tp2'] if long else px <= p['tp2']) and stage in ('NEW', 'TP1'):
                action = 'TP2'
            elif (px >= p['tp1'] if long else px <= p['tp1']) and stage == 'NEW':
                action = 'TP1'
            if not action:
                continue

            def ret(target):
                return ((float(target) - entry) / entry * 100) if long else ((entry - float(target)) / entry * 100)

            if action == 'TP1':
                newsl = entry
                q('UPDATE positions SET sl=?,stage=? WHERE signal_id=?', (newsl, 'TP1', p['signal_id']))
                if abs(newsl - sl) > 1e-12:
                    tg(f'🛡️ {p["symbol"]} {side}: TP1 (1.272) تحقق — تم نقل الوقف الافتراضي للتعادل.')
            elif action == 'TP2':
                newsl = float(p['tp1'])
                q('UPDATE positions SET sl=?,stage=? WHERE signal_id=?', (newsl, 'TP2', p['signal_id']))
                if abs(newsl - sl) > 1e-12:
                    tg(f'🛡️ {p["symbol"]} {side}: TP2 (1.618) تحقق — تم تأمين ربح TP1 افتراضياً.')
            else:
                if action == 'TP3':
                    pnl = .25 * ret(p['tp1']) + .35 * ret(p['tp2']) + .40 * ret(p['tp3'])
                    outcome = 'WIN'
                elif stage == 'NEW':
                    pnl = ret(px)
                    outcome = 'LOSS' if pnl < 0 else 'DRAW'
                elif stage == 'TP1':
                    pnl = .25 * ret(p['tp1']) + .75 * ret(entry)
                    outcome = 'WIN' if pnl > 0 else 'DRAW'
                else:
                    pnl = .25 * ret(p['tp1']) + .35 * ret(p['tp2']) + .40 * ret(px)
                    outcome = 'WIN' if pnl > 0 else 'DRAW' if abs(pnl) < 1e-9 else 'LOSS'
                tg(f'🛡️ {p["symbol"]} {side}: {action} | النتيجة {outcome} | صافي افتراضي {pnl:+.2f}%')
                record_closed_trade(p['symbol'], side, outcome, pnl)
                q('DELETE FROM positions WHERE signal_id=?', (p['signal_id'],))
        except Exception:
            log.exception('Monitor position')


def run_scan(chat=None):
    if not scan_lock.acquire(False):
        if chat:
            tg('يوجد فحص آخر قيد التشغيل.', chat)
        return
    try:
        monitor()
        btc = btc_context()
        syms = markets()
        syms.sort(key=lambda s: (0 if base_symbol(s) in PRIORITY else 1, s))
        syms = syms[:MAX_MANUAL if chat else MAX_AUTO]
        counts = {'TOTAL': 0, 'LONG': 0, 'SHORT': 0}
        shortlist = [] if chat else None
        if chat:
            tg(f'⏳ بدأ فحص {len(syms)} عقد Futures — {STRATEGY_TITLE}', chat)
        for s in syms:
            if not chat and counts['TOTAL'] >= MAX_AUTO_SIGNALS:
                break
            analyze(s, chat, chat is not None, verbose=False, counts=counts, btc=btc, shortlist=shortlist)
            time.sleep(.04)
        if chat:
            summary = f'✅ انتهى الفحص. المفحوص: {stats["scanned_pairs"]} | الإشارات: {counts["TOTAL"]} (LONG {counts["LONG"]}/SHORT {counts["SHORT"]})'
            if shortlist:
                shortlist.sort(key=lambda x: x[0], reverse=True)
                lines = []
                for sc, b, st, d, live, elo, ehi, sl, tp1, tp2, tp3 in shortlist[:10]:
                    badge = '🟢 LONG' if d == 'LONG' else '🔴 SHORT' if d == 'SHORT' else d
                    lvls = (
                        f'\n   E: <code>{elo:.4g}-{ehi:.4g}</code> | SL: <code>{sl:.4g}</code>'
                        f' | TP: <code>{tp1:.4g}/{tp2:.4g}/{tp3:.4g}</code>'
                        if all(v is not None for v in (elo, ehi, sl, tp1, tp2, tp3)) else ''
                    )
                    lines.append(f'• <b>{b}</b> {badge} ({st} | <code>{sc}/100</code>){lvls}')
                summary += '\n\n👀 <b>أقرب 10 عملات للتفعيل (مسودة مراقبة):</b>\n' + '\n'.join(lines)
            tg(summary, chat)
    finally:
        scan_lock.release()


def scheduler():
    time.sleep(15)
    deliver_pending_reports()
    while True:
        try:
            deliver_pending_reports()
            if TELEGRAM_CHAT_ID:
                run_scan()
        except Exception:
            log.exception('Scheduler')
        time.sleep(max(60, SCAN_INTERVAL))


HELP = (
    f'{STRATEGY_TITLE}\n'
    'أرسل رمز العملة للفحص التفصيلي.\n'
    '/scan فحص السوق (ملخص 10 عملات + إشارات)\n'
    '/positions الصفقات المتابعة\n'
    '/stats سجل النتائج\n'
    '/report إرسال التقارير المعلقة\n'
    '/health حالة البوت'
)


def handle(data):
    m = data.get('message') or data.get('edited_message') or {}
    chat = m.get('chat', {}).get('id')
    txt = (m.get('text') or '').strip()
    if not chat or not txt or (ALLOWED_CHAT_IDS and str(chat) not in ALLOWED_CHAT_IDS):
        return
    cmd = txt.split()[0].split('@')[0].lower()
    if cmd in ('/start', '/help'):
        tg(HELP, chat)
    elif cmd == '/health':
        tg('🟢 BOT ONLINE — ' + STRATEGY_TITLE, chat)
    elif cmd in ('/scan', '/gainers'):
        threading.Thread(target=run_scan, args=(chat,), daemon=True).start()
    elif cmd == '/positions':
        ps = q('SELECT * FROM positions')
        tg('\n'.join([f'{p["symbol"]} {p["direction"]} entry {p["entry"]} SL {p["sl"]} TP {p["tp1"]}/{p["tp2"]}/{p["tp3"]} [{p["stage"]}]' for p in ps]) or 'لا توجد صفقات متابعة.', chat)
    elif cmd == '/stats':
        hs = q('SELECT outcome,pnl FROM history ORDER BY id DESC LIMIT 100')
        wins = sum(x['outcome'] == 'WIN' for x in hs)
        losses = sum(x['outcome'] == 'LOSS' for x in hs)
        draws = sum(x['outcome'] == 'DRAW' for x in hs)
        tg(f'آخر {len(hs)} صفقة | رابحة {wins} | خاسرة {losses} | تعادل {draws} | صافي {sum(x["pnl"] for x in hs):+.2f}%', chat)
    elif cmd == '/report':
        sent = deliver_pending_reports(chat)
        tg(f'تم إرسال {sent} تقرير معلق.' if sent else 'لا توجد تقارير معلقة.', chat)
    elif cmd == '/clearpos':
        q('DELETE FROM positions')
        tg('تم مسح الصفقات المتابعة.', chat)
    else:
        analyze(txt.split()[0], chat, manual=True, verbose=True)


@app.route('/')
def index():
    return jsonify({'status': 'running', 'strategy': STRATEGY_NAME, 'min_score': AUTO_MIN_SCORE, 'stats': stats})


@app.route('/health')
def health():
    return 'OK', 200


@app.route('/tg-webhook', methods=['POST'])
def webhook():
    data = request.get_json(silent=True) or {}
    uid = data.get('update_id')
    if uid is not None:
        with seen_lock:
            if uid in seen_set:
                return 'OK', 200
            if len(seen) == seen.maxlen:
                oldest = seen.popleft()
                seen_set.discard(oldest)
            seen.append(uid)
            seen_set.add(uid)
    threading.Thread(target=handle, args=(data,), daemon=True).start()
    return 'OK', 200


def bootstrap():
    init_db()
    if TELEGRAM_BOT_TOKEN and WEBHOOK_URL and SET_WEBHOOK_ON_BOOT:
        threading.Thread(
            target=lambda: sess.post(
                f'https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/setWebhook',
                json={'url': WEBHOOK_URL + '/tg-webhook', 'drop_pending_updates': False},
                timeout=15
            ),
            daemon=True
        ).start()
    if os.getenv('DISABLE_SCHEDULER', '0') != '1':
        threading.Thread(target=scheduler, daemon=True).start()


bootstrap()
if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.getenv('PORT', '5000')), threaded=True)
