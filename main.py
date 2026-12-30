import logging, os, sqlite3, threading, time, uuid, warnings
from collections import deque
import ccxt, requests
from flask import Flask, jsonify, request
from analysis import StrategyEngine

warnings.filterwarnings('ignore', category=FutureWarning)
logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
log = logging.getLogger('MY_EXPERT_MTF')
app = Flask(__name__)

STRATEGY_NAME = 'DAILY_BREAKOUT_MOMENTUM'
STRATEGY_TITLE = 'MY EXPERT DAILY BREAKOUT + EMA/MACD/SAR (1D/4H/1H/15M)'

TELEGRAM_BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN', '').strip()
TELEGRAM_CHAT_ID = os.getenv('TELEGRAM_CHAT_ID', '').strip()
ALLOWED_CHAT_IDS = {x.strip() for x in os.getenv('ALLOWED_CHAT_IDS', '').split(',') if x.strip()}
if TELEGRAM_CHAT_ID:
    ALLOWED_CHAT_IDS.add(TELEGRAM_CHAT_ID)

DB_PATH = os.getenv('DB_PATH', '/tmp/my_expert_fibonacci.db')
WEBHOOK_URL = (os.getenv('WEBHOOK_URL') or os.getenv('RENDER_EXTERNAL_URL') or '').strip().rstrip('/')
ENABLE_BACKGROUND_WORKERS = os.getenv('ENABLE_BACKGROUND_WORKERS', '1').strip().lower() in ('1', 'true', 'yes')

bingx = ccxt.bingx({'enableRateLimit': True, 'timeout': 20000, 'options': {'defaultType': 'swap'}})
sess = requests.Session()

BASE_MIN_SCORE = int(os.getenv('MIN_SIGNAL_SCORE', '65'))
AUTO_MIN_SCORE = int(os.getenv('AUTO_MIN_SCORE', '65'))
MAX_STOP_PCT = float(os.getenv('MAX_STOP_PCT', '25.0'))
ALLOW_COUNTER_TREND = os.getenv('ALLOW_COUNTER_TREND', '0').strip().lower() in ('1', 'true', 'yes')
MAX_AUTO_SIGNALS = max(3, int(os.getenv('MAX_AUTO_SIGNALS', '6')))

MIN_LIQUIDITY_USD = float(os.getenv('MIN_LIQUIDITY_USD', '5000000'))
ENTRY_MIN_LIQUIDITY_USD = float(os.getenv('ENTRY_MIN_LIQUIDITY_USD', '5000000'))
PREFERRED_LIQUIDITY_USD = float(os.getenv('PREFERRED_LIQUIDITY_USD', '10000000'))
MAX_PUMP_EXTENSION_PCT = float(os.getenv('MAX_PUMP_EXTENSION_PCT', '250.0'))

engine = StrategyEngine(
    capital=float(os.getenv('BOT_CAPITAL', '10000')),
    risk_per_trade=float(os.getenv('BOT_RISK_PER_TRADE', '.015')),
    min_score=BASE_MIN_SCORE,
    auto_min_score=AUTO_MIN_SCORE,
    max_stop_pct=MAX_STOP_PCT,
    allow_counter_trend=ALLOW_COUNTER_TREND,
    min_liquidity_usd=MIN_LIQUIDITY_USD,
    entry_min_liquidity_usd=ENTRY_MIN_LIQUIDITY_USD,
    preferred_liquidity_usd=PREFERRED_LIQUIDITY_USD,
    max_pump_extension_pct=MAX_PUMP_EXTENSION_PCT,
)

lock = threading.RLock()
scan_lock = threading.Lock()
ex_lock = threading.RLock()
bootstrap_lock = threading.Lock()
bootstrapped = False

seen = deque(maxlen=500)
cache = {}
ticker_cache = {}
sent_cache = {}
scan_offset = 0

SCAN_INTERVAL = int(os.getenv('SCAN_INTERVAL_SECONDS', '900'))
COOLDOWN = int(os.getenv('SIGNAL_COOLDOWN_SECONDS', '7200'))
MAX_AUTO = int(os.getenv('MAX_AUTO_SCAN_SYMBOLS', '100'))
MAX_MANUAL = int(os.getenv('MAX_MANUAL_SCAN_SYMBOLS', '140'))

DISCOVERY_MIN_LIQUIDITY_USD = float(os.getenv('DISCOVERY_MIN_LIQUIDITY_USD', '5000000'))
DISCOVERY_RVOL = float(os.getenv('DISCOVERY_MIN_RVOL', '1.20'))
BREAKOUT_RVOL = float(os.getenv('BREAKOUT_MIN_RVOL', '1.50'))
DISCOVERY_NEAR_HIGH_PCT = float(os.getenv('DISCOVERY_NEAR_HIGH_PCT', '4.0'))
ENTRY_BAND_TOL_PCT = float(os.getenv('ENTRY_BAND_TOL_PCT', '0.03'))
SORT_BY_LIQUIDITY = os.getenv('SORT_BY_LIQUIDITY', '1').strip().lower() in ('1', 'true', 'yes')
EXCLUDED_PREFIXES = ('NCSK', 'NCCOX', 'NCCO', 'NCFX', 'NCSI', 'NC', 'MARAON')
EXCLUDED_AUTO_BASES = {'XAU', 'XAG'}

discovery_cache = {}
MAX_POS = int(os.getenv('MAX_TRACKED_POSITIONS', '5'))
stats = {'scanned_pairs': 0, 'signals_sent': 0, 'errors': 0, 'auto_scans': 0, 'last_auto_scan_ts': 0}
STAGE_NAMES = ('d1', 'h4', 'impulse', 'zone', 'structure', 'trigger15m', 'adx', 'momentum')

ALPHA_PRIORITY = [
    'MAGMA', 'VVV', 'ZEST', 'DGAI', 'COLLECT', 'ACU', 'AGT', 'BTW', 'BASED', 'RIVER',
    'PLAY', 'POWER', 'STRN', 'APR', 'XNY', 'QUQ', 'TRUST', 'CLO', 'SKYAI', 'FIGHT',
    'ARTX', 'ARIA', 'PONS', 'KGEN', 'DNA', 'ICNT', 'ON', 'IDOL', 'GWEI', 'XDP',
    'EVAA', 'B', 'UB', 'TRADOOR', 'COAI', 'AIOT', 'SHARE', 'FHE', 'B2',
    'DOS', 'ARX', 'PIEVERSE', 'DRV', 'LIGHT', 'ELSA', 'LAB', 'PRL', 'BLESS', 'BIRB',
    'ROAM', 'AKE', 'BEAT', 'BAS', 'HANA', 'BEE', 'CASHCAT', 'FOLKS', 'CYS'
]
PRIORITY = ALPHA_PRIORITY + [
    'BTC', 'ETH', 'SOL', 'BNB', 'XRP', 'SUI', 'LINK', 'AAVE', 'ADA', 'LTC', 'NEAR',
    'RENDER', 'TAO', 'DOGE', 'PEPE', 'WLD', 'ONDO', 'PENDLE', 'INJ', 'TIA', 'AVAX',
    'TRX', 'TON', 'ARB', 'OP', 'SEI', 'KAS'
]


def base_symbol(s):
    return str(s or '').upper().strip().split(':')[0].split('/')[0].replace('USDT', '')


def is_excluded_symbol(s, allow_metals_manual=False):
    u = str(s or '').upper().strip()
    b = base_symbol(u)
    if u.startswith(EXCLUDED_PREFIXES) or b.startswith(EXCLUDED_PREFIXES):
        return True
    if not allow_metals_manual and b in EXCLUDED_AUTO_BASES:
        return True
    return False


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
        signal_id TEXT PRIMARY KEY, symbol TEXT, direction TEXT,
        entry REAL, sl REAL, tp1 REAL, tp2 REAL, tp3 REAL, stage TEXT, created REAL
    )''')
    q('''CREATE TABLE IF NOT EXISTS history(
        id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, direction TEXT,
        outcome TEXT, pnl REAL, ts REAL
    )''')
    q('''CREATE TABLE IF NOT EXISTS report_state(
        id INTEGER PRIMARY KEY CHECK(id=1), last_reported_id INTEGER NOT NULL DEFAULT 0
    )''')
    q('INSERT OR IGNORE INTO report_state(id,last_reported_id) VALUES(1,0)')
    q('''CREATE TABLE IF NOT EXISTS report_outbox(
        id INTEGER PRIMARY KEY AUTOINCREMENT, first_id INTEGER NOT NULL,
        last_id INTEGER NOT NULL UNIQUE, message TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'PENDING', created REAL NOT NULL
    )''')


def prepare_performance_report():
    """Create durable, non-duplicating batches of exactly 10 newly closed trades."""
    with lock:
        c = db()
        try:
            c.execute('BEGIN IMMEDIATE')
            last = int(c.execute('SELECT last_reported_id FROM report_state WHERE id=1').fetchone()[0])
            rows = c.execute(
                'SELECT id,symbol,direction,outcome,pnl FROM history WHERE id>? ORDER BY id LIMIT 10',
                (last,)
            ).fetchall()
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
                f'🎯 نسبة النجاح: <b>{rate:.1f}%</b>\n💰 صافي النتائج: <b>{net:+.2f}%</b>'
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


def deliver_pending_reports():
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    for r in q("SELECT * FROM report_outbox WHERE status='PENDING' ORDER BY id"):
        if tg(r['message'], TELEGRAM_CHAT_ID):
            q("UPDATE report_outbox SET status='SENT' WHERE id=? AND status='PENDING'", (r['id'],))


def record_closed_trade(symbol, direction, outcome, pnl):
    q(
        'INSERT INTO history(symbol,direction,outcome,pnl,ts) VALUES(?,?,?,?,?)',
        (symbol, direction, outcome, float(pnl), time.time())
    )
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
            if v is None and t.get('baseVolume') is not None and p > 0:
                v = float(t.get('baseVolume') or 0) * p
            data = {'price': p, 'volume': max(0.0, float(v)) if v is not None else None}
            ticker_cache[b] = (now, data)
            return data
        except Exception:
            pass
    return {'price': 0, 'volume': None}


def prefetch_tickers(syms):
    if not SORT_BY_LIQUIDITY or not syms:
        return {}
    now = time.time()
    vols = {}
    try:
        tickers = ex(bingx.fetch_tickers)
        if isinstance(tickers, dict):
            for s, t in tickers.items():
                if is_excluded_symbol(s):
                    continue
                b = base_symbol(s)
                p = float((t or {}).get('last') or (t or {}).get('close') or 0)
                v = (t or {}).get('quoteVolume')
                if v is None and (t or {}).get('baseVolume') is not None and p > 0:
                    v = float((t or {}).get('baseVolume') or 0) * p
                vol_val = max(0.0, float(v)) if v is not None else 0.0
                ticker_cache[b] = (now, {'price': p, 'volume': vol_val if v is not None else None})
                vols[b] = max(vols.get(b, 0.0), vol_val)
    except Exception as e:
        log.debug('fetch_tickers fallback: %s', e)
    return vols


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
            if is_excluded_symbol(s):
                continue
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


def discover_setup(sym, volume_24h_usd, h4_bars):
    """Identify watch-only pre-breakout and confirmed early-breakout conditions."""
    try:
        df = engine._closed_df(engine.prepare_dataframe(h4_bars))
        if len(df) < 55 or volume_24h_usd is None or volume_24h_usd < DISCOVERY_MIN_LIQUIDITY_USD:
            return None
        last = df.iloc[-1]
        prev = df.iloc[-21:-1]
        resistance = float(prev.high.max())
        support = float(prev.low.min())
        close = float(last.close)
        avg = float(prev.volume.mean())
        rvol = float(last.volume / max(avg, 1e-12))
        dist = (resistance - close) / max(resistance, 1e-12) * 100
        ema20 = float(engine.calculate_ema(df.close, 20).iloc[-1])
        recent_low = float(df.low.iloc[-6:].min())
        prior_low = float(df.low.iloc[-20:-6].min())
        higher_lows = recent_low > prior_low
        recent_range = float(df.high.iloc[-6:].max() - df.low.iloc[-6:].min())
        prior_range = float(df.high.iloc[-20:-6].max() - df.low.iloc[-20:-6].min())
        compressed = recent_range < prior_range * .75 if prior_range > 0 else False
        breakout = close > resistance and rvol >= BREAKOUT_RVOL
        prebreak = (
            0 <= dist <= DISCOVERY_NEAR_HIGH_PCT
            and rvol >= DISCOVERY_RVOL
            and (higher_lows or compressed)
            and close >= ema20
        )
        if not (breakout or prebreak):
            return None
        return {
            'symbol': base_symbol(sym),
            'stage': 'EARLY_BREAKOUT' if breakout else 'PRE_BREAKOUT',
            'price': close,
            'volume_24h': float(volume_24h_usd),
            'rvol': rvol,
            'distance_pct': dist,
            'resistance': resistance,
            'support': support,
            'reason': (
                'إغلاق 4H فوق قمة آخر 20 شمعة مع حجم قوي'
                if breakout else 'قرب مقاومة 20 شمعة مع تحسن الحجم وبنية/انكماش داعم'
            )
        }
    except Exception as e:
        log.debug('Discovery %s: %s', sym, e)
        return None


def format_discovery(items, title='قائمة العملات تحت المراقبة'):
    if not items:
        return 'لا توجد حالياً عملات اجتازت شروط المراقبة.'
    lines = [f'🔎 <b>{title}</b> — ليست توصيات دخول مؤكدة']
    for x in sorted(items, key=lambda z: (z['stage'] != 'EARLY_BREAKOUT', -z['rvol']))[:15]:
        lines.append(
            f"• <b>{x['symbol']}</b> | {x['stage']} | RVOL {x['rvol']:.2f}x | "
            f"24h {x['volume_24h']/1e6:.1f}M$ | بُعد المقاومة {x['distance_pct']:.2f}% | {x['reason']}"
        )
    return '\n'.join(lines)


def analyze(sym, chat=None, manual=False, counts=None, btc=None):
    try:
        is_single_manual = manual and counts is None
        if is_excluded_symbol(sym, allow_metals_manual=is_single_manual):
            if is_single_manual:
                tg(f'{base_symbol(sym)}: مستبعد تلقائياً (عقد غير قياسي/اصطناعي).', chat)
            return False
        b = base_symbol(sym)
        t = ticker(b)
        vol = t['volume']
        if vol is None:
            if manual:
                tg(f'{b}: حجم التداول 24h غير متاح من BingX؛ لم يتم اختراع قيمة للسيولة.', chat)
            return False
        h4 = candles(b, '4h', 180)
        candidate = discover_setup(b, vol, h4) if h4 else None
        if candidate:
            discovery_cache[b] = candidate
            if counts is not None:
                counts.setdefault('DISCOVERY', {})[b] = candidate
        if vol < MIN_LIQUIDITY_USD:
            if manual:
                if candidate:
                    tg(
                        f"{b}: <b>{candidate['stage']}</b> للمراقبة فقط. تداول 24h {vol/1e6:.2f}M$، "
                        f"RVOL {candidate['rvol']:.2f}x، بُعد المقاومة {candidate['distance_pct']:.2f}%. "
                        f"لا توجد توصية دخول؛ السيولة أقل من حد الصفقات {MIN_LIQUIDITY_USD/1e6:.1f}M$.",
                        chat
                    )
                else:
                    tg(f'{b}: مستبعد، تداول 24 ساعة أقل من الحد الأدنى {MIN_LIQUIDITY_USD/1_000_000:.1f}M USD.', chat)
            return False
        d1 = candles(b, '1d', 120)
        h1 = candles(b, '1h', 180)
        m15 = candles(b, '15m', 120)
        if not all((d1, h4, h1, m15)):
            if manual:
                tg(f'{b}: بيانات فريمات MTF غير مكتملة.', chat)
            return False
        ob = orderbook(b) if vol >= ENTRY_MIN_LIQUIDITY_USD else None
        bullish, closes = btc if btc is not None else btc_context()
        req_score = BASE_MIN_SCORE if manual else AUTO_MIN_SCORE
        direction, closed_px, sig = engine.analyze_multi_timeframe(
            ohlcv_daily=d1, ohlcv_4h=h4, ohlcv_1h=h1, ohlcv_15m=m15,
            asset_type='crypto', btc_bullish=bullish, btc_closes=closes,
            order_book=ob, volume_24h_usd=vol, required_score=req_score
        )
        stats['scanned_pairs'] += 1
        details = (sig or {}).get('details') or {}
        score = int((sig or {}).get('score') or 0)
        if counts is not None:
            diag = details.get('diagnostics') or {}
            counts['EVALUATED'] += 1
            for stage in STAGE_NAMES:
                if diag.get(stage):
                    counts[stage] += 1
        if direction not in ('LONG', 'SHORT') or score < req_score or not sig:
            if is_single_manual:
                why = (sig or {}).get('reason', 'لا يوجد إعداد مكتمل')
                tg(f'{b}: لا توجد صفقة مؤكدة حالياً. التقييم {score}/100. السبب: {why}', chat)
            return False
        risk = float(details.get('risk_pct') or 0)
        if risk <= 0 or risk > MAX_STOP_PCT or len(sig.get('take_profits') or []) < 3:
            return False
        rr = float(sig.get('rr_ratio_num') or 1.5)
        if rr < 1.5:
            return False
        live = t['price'] or closed_px
        sl = float(sig['stop_loss'])
        entry = float(sig['entry_price'])
        tp = list(sig['take_profits'])
        band_low = float(sig['entry_low'])
        band_high = float(sig['entry_high'])
        band_tol = max(live * ENTRY_BAND_TOL_PCT, 1e-12)
        if live < band_low - band_tol or live > band_high + band_tol:
            if is_single_manual:
                tg(
                    f'{b}: الإعداد مؤكد فنياً لكن السعر الحالي خارج نطاق الدخول؛ لم يتم إرسال توصية متأخرة. '
                    f'السعر {live:.8g} / النطاق {band_low:.8g}–{band_high:.8g}.',
                    chat
                )
            return False
        if not manual:
            if len(q('SELECT signal_id FROM positions')) >= MAX_POS:
                return False
            if q('SELECT signal_id FROM positions WHERE symbol=?', (b,), one=True):
                return False
        key = f'{b}:{direction}'
        now = time.time()
        if not manual and now - sent_cache.get(key, 0) < COOLDOWN:
            return False
        d = 10 if live < .0001 else 8 if live < .01 else 6 if live < 1 else 4 if live < 100 else 2
        fmt = lambda x: f'{float(x):.{d}f}'
        msg = (
            f'⚡ <b>{STRATEGY_TITLE} — {direction}</b>\n━━━━━━━━━━━━━━━━━━\n'
            f'💎 <b>{b}/USDT</b> | السعر: <code>{fmt(live)}</code>\n⭐ التقييم: <code>{score}/100</code>\n'
            f'🧭 <code>{details.get("regime","MTF")}</code>\n📍 الدخول: <code>{fmt(band_low)} - {fmt(band_high)}</code>\n'
            f'🛑 الوقف: <code>{fmt(sl)}</code> ({risk:.2f}%)\n'
            f'🥇 TP1: <code>{fmt(tp[0])}</code>\n🥈 TP2: <code>{fmt(tp[1])}</code>\n🏆 TP3: <code>{fmt(tp[2])}</code>\n'
            f'⚖️ TP2 R:R: <code>{sig.get("rr_ratio","1 : 1.75")}</code>\n'
            f'🧩 نموذج الدخول: <code>{details.get("entry_model", sig.get("setup_type", "DAILY_BREAKOUT_MOMENTUM"))}</code>\n'
            f'🧠 {sig.get("reason","")}'
        )
        if tg(msg, chat):
            stats['signals_sent'] += 1
            sent_cache[key] = now
            q(
                'INSERT OR REPLACE INTO positions VALUES(?,?,?,?,?,?,?,?,?,?)',
                (sig.get('signal_id') or uuid.uuid4().hex[:16], b, direction, entry, sl, *tp[:3], 'NEW', now)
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
                q('UPDATE positions SET sl=?,stage=? WHERE signal_id=?', (entry, 'TP1', p['signal_id']))
                tg(f'🛡️ {p["symbol"]} {side}: TP1 تحقق — تم نقل الوقف الافتراضي للتعادل.')
            elif action == 'TP2':
                q('UPDATE positions SET sl=?,stage=? WHERE signal_id=?', (float(p['tp1']), 'TP2', p['signal_id']))
                tg(f'🛡️ {p["symbol"]} {side}: TP2 تحقق — تم تأمين ربح TP1 افتراضياً.')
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
    global scan_offset
    if not scan_lock.acquire(False):
        if chat:
            tg('يوجد فحص آخر قيد التشغيل.', chat)
        return
    is_auto = chat is None
    t0 = time.time()
    try:
        monitor()
        btc = btc_context()
        all_syms = markets()
        vols = prefetch_tickers(all_syms)
        btc_syms = [s for s in all_syms if base_symbol(s) == 'BTC']
        rest = [s for s in all_syms if base_symbol(s) != 'BTC']
        alpha_rank = {sym: i for i, sym in enumerate(ALPHA_PRIORITY)}
        if SORT_BY_LIQUIDITY and vols:
            rest.sort(
                key=lambda s: (
                    0 if (base_symbol(s) in alpha_rank and vols.get(base_symbol(s), 0.0) >= MIN_LIQUIDITY_USD) else 1,
                    alpha_rank.get(base_symbol(s), 9999),
                    -vols.get(base_symbol(s), 0.0)
                )
            )
        else:
            rest.sort(key=lambda s: (0 if base_symbol(s) in alpha_rank else 1, alpha_rank.get(base_symbol(s), 9999)))
            if rest:
                off = scan_offset % len(rest)
                rest = rest[off:] + rest[:off]
                limit = MAX_MANUAL if chat else MAX_AUTO
                step = max(1, min(len(rest), max(limit - len(btc_syms), 1)))
                scan_offset = (scan_offset + step) % len(rest)
        syms = (btc_syms + rest)[:MAX_MANUAL if chat else MAX_AUTO]
        counts = {'TOTAL': 0, 'LONG': 0, 'SHORT': 0, 'EVALUATED': 0, 'DISCOVERY': {}, **{k: 0 for k in STAGE_NAMES}}
        if chat:
            tg(
                f'بدأ فحص {len(syms)} عقد Futures — {STRATEGY_TITLE}\n'
                f'حد السيولة: {MIN_LIQUIDITY_USD/1_000_000:.1f}M$ | مراقبة من: {DISCOVERY_MIN_LIQUIDITY_USD/1e6:.2f}M$ | المفضل: {PREFERRED_LIQUIDITY_USD/1_000_000:.1f}M$',
                chat
            )
        for s in syms:
            if is_auto and counts['TOTAL'] >= MAX_AUTO_SIGNALS:
                break
            analyze(s, chat, chat is not None, counts, btc)
            time.sleep(.04)
        if is_auto:
            stats['auto_scans'] += 1
            stats['last_auto_scan_ts'] = int(time.time())
            log.info(
                'AUTO_SCAN DONE elapsed=%.1fs evaluated=%d signals=%d discovery=%d',
                time.time() - t0, counts['EVALUATED'], counts['TOTAL'], len(counts['DISCOVERY'])
            )
        else:
            stages = ' | '.join(f'{k}:{counts[k]}' for k in STAGE_NAMES)
            tg(
                f'انتهى الفحص. المفحوص فعلياً: {counts["EVALUATED"]} | الإشارات: {counts["TOTAL"]} (LONG {counts["LONG"]}/SHORT {counts["SHORT"]})\nمراحل التأكيد: {stages}',
                chat
            )
            tg(format_discovery(list(counts['DISCOVERY'].values())), chat)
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
    f'{STRATEGY_TITLE}\nأرسل رمز العملة للفحص.\n/scan فحص السوق\n'
    f'/leaders العملات قبل/بداية الاختراق\n/positions الصفقات المتابعة\n/stats سجل النتائج\n/health حالة البوت'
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
    elif cmd == '/leaders':
        tg(format_discovery(list(discovery_cache.values())), chat)
    elif cmd in ('/scan', '/gainers'):
        threading.Thread(target=run_scan, args=(chat,), daemon=True).start()
    elif cmd == '/positions':
        ps = q('SELECT * FROM positions')
        tg(
            '\n'.join([
                f'{p["symbol"]} {p["direction"]} entry {p["entry"]} SL {p["sl"]} TP {p["tp1"]}/{p["tp2"]}/{p["tp3"]} [{p["stage"]}]'
                for p in ps
            ]) or 'لا توجد صفقات متابعة.',
            chat
        )
    elif cmd == '/stats':
        hs = q('SELECT outcome,pnl FROM history ORDER BY id DESC LIMIT 100')
        wins = sum(x['outcome'] == 'WIN' for x in hs)
        losses = sum(x['outcome'] == 'LOSS' for x in hs)
        draws = sum(x['outcome'] == 'DRAW' for x in hs)
        tg(
            f'آخر {len(hs)} صفقة | رابحة {wins} | خاسرة {losses} | تعادل {draws} | صافي {sum(x["pnl"] for x in hs):+.2f}%',
            chat
        )
    elif cmd == '/clearpos':
        q('DELETE FROM positions')
        tg('تم مسح الصفقات المتابعة.', chat)
    else:
        analyze(txt.split()[0], chat, True)


@app.route('/')
def index():
    return jsonify({
        'status': 'running',
        'strategy': STRATEGY_NAME,
        'min_score': AUTO_MIN_SCORE,
        'liquidity_usd': {
            'exclude_below': MIN_LIQUIDITY_USD,
            'discovery_from': DISCOVERY_MIN_LIQUIDITY_USD,
            'orderbook_from': ENTRY_MIN_LIQUIDITY_USD,
            'preferred_from': PREFERRED_LIQUIDITY_USD
        },
        'stats': stats
    })


@app.route('/health')
def health():
    return 'OK', 200


@app.route('/tg-webhook', methods=['POST'])
def webhook():
    data = request.get_json(silent=True) or {}
    uid = data.get('update_id')
    if uid is not None:
        if uid in seen:
            return 'OK', 200
        seen.append(uid)
    threading.Thread(target=handle, args=(data,), daemon=True).start()
    return 'OK', 200


def bootstrap():
    global bootstrapped
    with bootstrap_lock:
        if bootstrapped:
            return
        bootstrapped = True
    try:
        init_db()
    except Exception:
        log.exception('init_db failed during bootstrap')
    if not ENABLE_BACKGROUND_WORKERS:
        return
    if TELEGRAM_BOT_TOKEN and WEBHOOK_URL:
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
