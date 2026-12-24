import logging, os, sqlite3, threading, time, uuid, warnings
from collections import deque
import ccxt, requests
from flask import Flask, jsonify, request
from analysis import StrategyEngine

warnings.filterwarnings('ignore', category=FutureWarning)
logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
log = logging.getLogger('MY_EXPERT_MTF')
app = Flask(__name__)

STRATEGY_NAME = 'MY_EXPERT_MTF_SWING'
STRATEGY_TITLE = 'MY EXPERT MTF SWING (1D/4H/1H/15M)'

# =====================================================================
# متغيرات البيئة (Environment Variables) مع قيم افتراضية قابلة للتجاوز
# =====================================================================
TELEGRAM_BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN', '').strip()
TELEGRAM_CHAT_ID = os.getenv('TELEGRAM_CHAT_ID', '').strip()
ALLOWED_CHAT_IDS = {x.strip() for x in os.getenv('ALLOWED_CHAT_IDS', '').split(',') if x.strip()}
if TELEGRAM_CHAT_ID:
    ALLOWED_CHAT_IDS.add(TELEGRAM_CHAT_ID)

DB_PATH = os.getenv('DB_PATH', '/tmp/my_expert_mtf.db')
WEBHOOK_URL = (os.getenv('WEBHOOK_URL') or os.getenv('RENDER_EXTERNAL_URL') or '').strip().rstrip('/')
PORT = int(os.getenv('PORT', '5000'))
DISABLE_SCHEDULER = os.getenv('DISABLE_SCHEDULER', '0') == '1'

BOT_CAPITAL = float(os.getenv('BOT_CAPITAL', '10000'))
BOT_RISK_PER_TRADE = float(os.getenv('BOT_RISK_PER_TRADE', '.015'))

BASE_MIN_SCORE = int(os.getenv('MIN_SIGNAL_SCORE', '75'))
AUTO_MIN_SCORE = int(os.getenv('AUTO_MIN_SCORE', '75'))
COUNTER_TREND_MIN_SCORE = int(os.getenv('COUNTER_TREND_MIN_SCORE', '75'))
SWEEP_LOOKBACK_4H = int(os.getenv('SWEEP_LOOKBACK_4H', '18'))
BOS_LOOKBACK_1H = int(os.getenv('BOS_LOOKBACK_1H', '9'))
MIN_RVOL = float(os.getenv('MIN_RVOL', '0.60'))
MAX_STOP_PCT = float(os.getenv('MAX_STOP_PCT', '6.5'))
MIN_LIQUIDITY_USD = float(os.getenv('MIN_LIQUIDITY_USD', '5000000'))
ENTRY_MIN_LIQUIDITY_USD = float(os.getenv('ENTRY_MIN_LIQUIDITY_USD', '10000000'))
PREFERRED_LIQUIDITY_USD = float(os.getenv('PREFERRED_LIQUIDITY_USD', '20000000'))

WATCHLIST_ALERTS = os.getenv('WATCHLIST_ALERTS', '1') == '1'
WATCH_COOLDOWN_SECONDS = int(os.getenv('WATCH_COOLDOWN_SECONDS', '14400'))
WATCH_PRICE_DELTA_PCT = float(os.getenv('WATCH_PRICE_DELTA_PCT', '1.5'))
EXCLUDE_NON_CRYPTO = os.getenv('EXCLUDE_NON_CRYPTO', '1') == '1'
BYPASS_LIQUIDITY_FOR_PRIORITY = os.getenv('BYPASS_LIQUIDITY_FOR_PRIORITY', '0') == '1'
PRIORITY_ONLY_MODE = os.getenv('PRIORITY_ONLY_MODE', '0') == '1'
SCAN_ALL_USDT_MARKETS = os.getenv('SCAN_ALL_USDT_MARKETS', '1') == '1'

# فلتر ماسح ما قبل البامب (Pre-Pump Scanner)
PRE_PUMP_SCANNER = os.getenv('PRE_PUMP_SCANNER', '1') == '1'
PRE_PUMP_ALERTS = os.getenv('PRE_PUMP_ALERTS', '1') == '1'
PUMP_VOL_MULT = float(os.getenv('PUMP_VOL_MULT', '2.5'))
PUMP_SQUEEZE_MAX_PCT = float(os.getenv('PUMP_SQUEEZE_MAX_PCT', '3.2'))
PUMP_MAX_EXT_PCT = float(os.getenv('PUMP_MAX_EXT_PCT', '12.0'))
PUMP_COOLDOWN_SECONDS = int(os.getenv('PUMP_COOLDOWN_SECONDS', '7200'))
PUMP_REQUIRE_FULL_SIGNAL = os.getenv('PUMP_REQUIRE_FULL_SIGNAL', '0') == '1'

TP_ALERTS = os.getenv('TP_ALERTS', '1') == '1'
MILESTONE_REPORT_EVERY = int(os.getenv('MILESTONE_REPORT_EVERY', '10'))

SCAN_INTERVAL = int(os.getenv('SCAN_INTERVAL_SECONDS', '900'))
COOLDOWN = int(os.getenv('SIGNAL_COOLDOWN_SECONDS', '7200'))
MAX_AUTO = int(os.getenv('MAX_AUTO_SCAN_SYMBOLS', '100'))
MAX_MANUAL = int(os.getenv('MAX_MANUAL_SCAN_SYMBOLS', '140'))
# 0 أو قيمة سالبة تعني بدون سقف (مفتوح)
MAX_POS = int(os.getenv('MAX_TRACKED_POSITIONS', '0'))
AUTO_MAX_SIGNALS = int(os.getenv('AUTO_MAX_SIGNALS_PER_SCAN', '0'))

ENV_CONFIG = {
    'MIN_SIGNAL_SCORE': BASE_MIN_SCORE,
    'AUTO_MIN_SCORE': AUTO_MIN_SCORE,
    'COUNTER_TREND_MIN_SCORE': COUNTER_TREND_MIN_SCORE,
    'SWEEP_LOOKBACK_4H': SWEEP_LOOKBACK_4H,
    'BOS_LOOKBACK_1H': BOS_LOOKBACK_1H,
    'MIN_RVOL': MIN_RVOL,
    'MAX_STOP_PCT': MAX_STOP_PCT,
    'MIN_LIQUIDITY_USD': MIN_LIQUIDITY_USD,
    'ENTRY_MIN_LIQUIDITY_USD': ENTRY_MIN_LIQUIDITY_USD,
    'PREFERRED_LIQUIDITY_USD': PREFERRED_LIQUIDITY_USD,
    'WATCHLIST_ALERTS': int(WATCHLIST_ALERTS),
    'WATCH_COOLDOWN_SECONDS': WATCH_COOLDOWN_SECONDS,
    'WATCH_PRICE_DELTA_PCT': WATCH_PRICE_DELTA_PCT,
    'EXCLUDE_NON_CRYPTO': int(EXCLUDE_NON_CRYPTO),
    'BYPASS_LIQUIDITY_FOR_PRIORITY': int(BYPASS_LIQUIDITY_FOR_PRIORITY),
    'PRIORITY_ONLY_MODE': int(PRIORITY_ONLY_MODE),
    'SCAN_ALL_USDT_MARKETS': int(SCAN_ALL_USDT_MARKETS),
    'PRE_PUMP_SCANNER': int(PRE_PUMP_SCANNER),
    'PRE_PUMP_ALERTS': int(PRE_PUMP_ALERTS),
    'PUMP_VOL_MULT': PUMP_VOL_MULT,
    'PUMP_SQUEEZE_MAX_PCT': PUMP_SQUEEZE_MAX_PCT,
    'PUMP_MAX_EXT_PCT': PUMP_MAX_EXT_PCT,
    'PUMP_COOLDOWN_SECONDS': PUMP_COOLDOWN_SECONDS,
    'PUMP_REQUIRE_FULL_SIGNAL': int(PUMP_REQUIRE_FULL_SIGNAL),
    'TP_ALERTS': int(TP_ALERTS),
    'MILESTONE_REPORT_EVERY': MILESTONE_REPORT_EVERY,
    'SCAN_INTERVAL_SECONDS': SCAN_INTERVAL,
    'SIGNAL_COOLDOWN_SECONDS': COOLDOWN,
    'MAX_AUTO_SCAN_SYMBOLS': MAX_AUTO,
    'MAX_MANUAL_SCAN_SYMBOLS': MAX_MANUAL,
    'MAX_TRACKED_POSITIONS': MAX_POS,
    'AUTO_MAX_SIGNALS_PER_SCAN': AUTO_MAX_SIGNALS,
    'DISABLE_SCHEDULER': int(DISABLE_SCHEDULER),
}

bingx = ccxt.bingx({'enableRateLimit': True, 'timeout': 20000, 'options': {'defaultType': 'swap'}})
sess = requests.Session()

engine = StrategyEngine(
    capital=BOT_CAPITAL,
    risk_per_trade=BOT_RISK_PER_TRADE,
    min_score=BASE_MIN_SCORE,
    auto_min_score=AUTO_MIN_SCORE,
    counter_trend_min_score=COUNTER_TREND_MIN_SCORE,
    sweep_lookback_4h=SWEEP_LOOKBACK_4H,
    bos_lookback_1h=BOS_LOOKBACK_1H,
    min_rvol=MIN_RVOL,
    max_stop_pct=MAX_STOP_PCT,
    min_liquidity_usd=MIN_LIQUIDITY_USD,
    entry_min_liquidity_usd=ENTRY_MIN_LIQUIDITY_USD,
    preferred_liquidity_usd=PREFERRED_LIQUIDITY_USD,
)

lock = threading.RLock()
scan_lock = threading.Lock()
ex_lock = threading.RLock()
seen = deque(maxlen=500)
cache = {}
ticker_cache = {}
sent_cache = {}
watch_cache = {}
pump_cache = {}

stats = {'scanned_pairs': 0, 'signals_sent': 0, 'pre_pump_hits': 0, 'errors': 0}

PRIORITY = [
    'BTC', 'ETH', 'SOL', 'BNB', 'XRP', 'SUI', 'LINK', 'AAVE', 'DOGE', 'PEPE', 'AVAX',
]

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


def is_non_crypto_contract(sym):
    if not EXCLUDE_NON_CRYPTO:
        return False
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
    q(
        'CREATE TABLE IF NOT EXISTS positions(signal_id TEXT PRIMARY KEY,symbol TEXT,direction TEXT,entry REAL,sl REAL,tp1 REAL,tp2 REAL,tp3 REAL,stage TEXT,created REAL)'
    )
    q(
        'CREATE TABLE IF NOT EXISTS history(id INTEGER PRIMARY KEY AUTOINCREMENT,symbol TEXT,direction TEXT,outcome TEXT,pnl REAL,ts REAL)'
    )
    q(
        'CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY,v TEXT)'
    )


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
            timeout=15,
        ).ok
    except Exception as e:
        log.warning('Telegram: %s', e)
        return False


def ex(fn, *a, **kw):
    with ex_lock:
        return fn(*a, **kw)


def _extract_quote_volume(t, price):
    info = t.get('info') or {}
    candidates = [
        ('quoteVolume', t.get('quoteVolume')),
        ('info.quoteVolume', info.get('quoteVolume')),
        ('info.turnover', info.get('turnover')),
        ('info.volume24h', info.get('volume24h')),
        ('info.amount', info.get('amount')),
    ]
    for src, raw in candidates:
        try:
            if raw is not None and float(raw) > 0:
                return float(raw), src
        except Exception:
            continue

    bv = t.get('baseVolume')
    try:
        if bv is not None and float(bv) > 0 and price > 0:
            return float(bv) * price, 'baseVolume*last'
    except Exception:
        pass

    for src, raw in (('info.volume', info.get('volume')), ('info.baseVolume', info.get('baseVolume'))):
        try:
            if raw is not None and float(raw) > 0 and price > 0:
                return float(raw) * price, f'{src}*last'
        except Exception:
            continue

    return None, 'none'


def ticker(sym, force=False):
    b = base_symbol(sym)
    now = time.time()
    cached = ticker_cache.get(b)
    if not force and cached and now - cached[0] < 25 and cached[1].get('from_single'):
        return cached[1]

    for s in (f'{b}/USDT:USDT', f'{b}/USDT'):
        try:
            t = ex(bingx.fetch_ticker, s)
            p = float(t.get('last') or t.get('close') or 0)
            v, source = _extract_quote_volume(t, p)
            if (v is None or v < MIN_LIQUIDITY_USD) and b in PRIORITY and BYPASS_LIQUIDITY_FOR_PRIORITY:
                log.warning('Ticker volume anomaly for priority %s: vol=%s source=%s', b, v, source)
            data = {'price': p, 'volume': v, 'volume_source': source, 'from_single': True}
            ticker_cache[b] = (now, data)
            return data
        except Exception:
            pass

    if cached:
        return cached[1]
    return {'price': 0, 'volume': None, 'volume_source': 'none', 'from_single': False}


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


def markets_ranked():
    try:
        ms = ex(bingx.load_markets)
        tickers = {}
        try:
            raw_tickers = ex(bingx.fetch_tickers) or {}
            now = time.time()
            for sym, t in raw_tickers.items():
                if is_non_crypto_contract(sym):
                    continue
                b = base_symbol(sym)
                p = float(t.get('last') or t.get('close') or 0)
                v, source = _extract_quote_volume(t, p)
                tickers[b] = v or 0.0
                if b not in ticker_cache or not ticker_cache[b][1].get('from_single'):
                    ticker_cache[b] = (now, {'price': p, 'volume': v, 'volume_source': source, 'from_single': False})
        except Exception:
            pass

        out = []
        for s, m in ms.items():
            if m.get('swap') and m.get('active', True) and m.get('quote') == 'USDT' and m.get('settle') == 'USDT':
                if is_non_crypto_contract(s):
                    continue
                if PRIORITY_ONLY_MODE and base_symbol(s) not in PRIORITY:
                    continue
                out.append(s)

        if PRIORITY_ONLY_MODE:
            out.sort(key=lambda s: (0 if base_symbol(s) in PRIORITY else 1, -(tickers.get(base_symbol(s), 0.0))))
        else:
            out.sort(key=lambda s: -(tickers.get(base_symbol(s), 0.0)))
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


def detect_pre_pump(m15, h1):
    """يكتشف تجمّع/ضغط سعري مع انفجار حجم مبكر قبل امتداد البامب."""
    if not PRE_PUMP_SCANNER or not m15 or len(m15) < 28:
        return None
    closed = m15[:-1]
    last = closed[-1]
    prev_20 = closed[-21:-1]
    vols = [float(b[5] or 0) for b in prev_20 if float(b[5] or 0) > 0]
    if not vols:
        return None
    avg_vol = sum(vols) / len(vols)
    last_vol = float(last[5] or 0)
    vol_mult = (last_vol / avg_vol) if avg_vol > 0 else 0.0

    last_open = float(last[1] or 0)
    last_high = float(last[2] or 0)
    last_low = float(last[3] or 0)
    last_close = float(last[4] or 0)
    if last_open <= 0 or last_close <= last_open:
        return None

    # ضغط نطاق التجميع قبل الانفجار (آخر 8 شمعات مغلقة باستثناء الأخيرة)
    sq_slice = closed[-9:-1]
    sq_high = max(float(b[2] or 0) for b in sq_slice)
    sq_low = min(float(b[3] or 0) for b in sq_slice)
    squeeze_pct = ((sq_high - sq_low) / sq_low * 100.0) if sq_low > 0 else 999.0

    # حساب امتداد الحركة خلال آخر 6 ساعات (24 شمعة 15m) لتجنب مطاردة بامب منتهٍ
    base_24 = float(closed[-24][4] or last_open)
    ext_pct = ((last_close - base_24) / base_24 * 100.0) if base_24 > 0 else 0.0

    # إغلاق قوي قرب القمة
    rng = max(last_high - last_low, 1e-12)
    close_pos = (last_close - last_low) / rng

    breakout_sq = last_close > sq_high
    if vol_mult >= PUMP_VOL_MULT and squeeze_pct <= PUMP_SQUEEZE_MAX_PCT and ext_pct <= PUMP_MAX_EXT_PCT and close_pos >= 0.72:
        h1_ext = 0.0
        if h1 and len(h1) >= 8:
            h1_base = float(h1[-7][4] or 0)
            h1_last = float(h1[-2][4] or 0)
            if h1_base > 0:
                h1_ext = (h1_last - h1_base) / h1_base * 100.0
        return {
            'vol_mult': vol_mult,
            'squeeze_pct': squeeze_pct,
            'ext_pct': ext_pct,
            'h1_ext': h1_ext,
            'breakout_sq': breakout_sq,
            'price': last_close,
            'sl': last_low * 0.995,
        }
    return None


def _reject(counts, reason, stage=None):
    if counts is not None:
        counts['rejected'] = counts.get('rejected', 0) + 1
        reasons = counts.setdefault('reasons', {})
        reasons[reason] = reasons.get(reason, 0) + 1
        if stage:
            stages = counts.setdefault('stages', {})
            stages[stage] = stages.get(stage, 0) + 1
    return False


def _fmt_price(val):
    try:
        x = float(val)
    except Exception:
        return '-'
    prec = 10 if x < 0.0001 else 8 if x < 0.01 else 6 if x < 1 else 4 if x < 100 else 2
    return f'{x:.{prec}f}'


def build_batch_report(n=10):
    rows = q('SELECT id,symbol,direction,outcome,pnl,ts FROM history ORDER BY id DESC LIMIT ?', (n,))
    rows = list(reversed(rows))
    if not rows:
        return 'لا توجد صفقات مغلقة بعد للتحليل.'
    wins = [r for r in rows if r['outcome'] == 'WIN']
    losses = [r for r in rows if r['outcome'] != 'WIN']
    total_pnl = sum(float(r['pnl'] or 0) for r in rows)
    avg_win = (sum(float(r['pnl'] or 0) for r in wins) / len(wins)) if wins else 0.0
    avg_loss = (sum(float(r['pnl'] or 0) for r in losses) / len(losses)) if losses else 0.0
    win_rate = (len(wins) / len(rows) * 100.0) if rows else 0.0

    best = max(rows, key=lambda r: float(r['pnl'] or 0))
    worst = min(rows, key=lambda r: float(r['pnl'] or 0))

    long_rows = [r for r in rows if r['direction'] == 'LONG']
    short_rows = [r for r in rows if r['direction'] == 'SHORT']
    long_wins = sum(1 for r in long_rows if r['outcome'] == 'WIN')
    short_wins = sum(1 for r in short_rows if r['outcome'] == 'WIN')

    lines = [
        f'📊 <b>تحليل شامل لآخر {len(rows)} صفقات مغلقة</b>',
        '━━━━━━━━━━━━━━━━━━',
        f'✅ الناجحة: <code>{len(wins)}</code> | ❌ الخاسرة: <code>{len(losses)}</code> | 🎯 النسبة: <code>{win_rate:.1f}%</code>',
        f'📈 صافي PnL: <code>{total_pnl:+.2f}%</code>',
        f'💚 متوسط الربح: <code>{avg_win:+.2f}%</code> | ❤️ متوسط الخسارة: <code>{avg_loss:+.2f}%</code>',
        f'🏆 الأفضل: <code>{best["symbol"]} {best["direction"]} ({float(best["pnl"] or 0):+.2f}%)</code>',
        f'⚠️ الأسوأ: <code>{worst["symbol"]} {worst["direction"]} ({float(worst["pnl"] or 0):+.2f}%)</code>',
        f'🧭 LONG: <code>{long_wins}/{len(long_rows)}</code> | SHORT: <code>{short_wins}/{len(short_rows)}</code>',
        '— تفاصيل الصفقات —',
    ]
    for r in rows:
        icon = '✅' if r['outcome'] == 'WIN' else '❌'
        lines.append(f'{icon} <code>#{r["id"]} {r["symbol"]} {r["direction"]} {float(r["pnl"] or 0):+.2f}%</code>')
    return '\n'.join(lines)


def maybe_send_milestone_report():
    if MILESTONE_REPORT_EVERY <= 0:
        return
    total_row = q('SELECT COUNT(*) AS cnt, COALESCE(MAX(id), 0) AS max_id FROM history', one=True)
    cnt = int(total_row['cnt'] or 0)
    max_id = int(total_row['max_id'] or 0)
    if cnt < MILESTONE_REPORT_EVERY or cnt % MILESTONE_REPORT_EVERY != 0:
        return
    last_row = q("SELECT v FROM meta WHERE k='last_milestone_id'", one=True)
    last_id = int(last_row['v']) if last_row and str(last_row['v']).isdigit() else 0
    if max_id <= last_id:
        return
    report = build_batch_report(MILESTONE_REPORT_EVERY)
    if tg(report):
        q("INSERT OR REPLACE INTO meta(k,v) VALUES('last_milestone_id',?)", (str(max_id),))


def analyze(sym, chat=None, manual=False, counts=None, btc=None, notify_reject=False):
    try:
        b = base_symbol(sym)
        if not manual and is_non_crypto_contract(sym):
            return _reject(counts, 'عقد غير كريبتو مستبعد', 'market_filter')
        t = ticker(b, force=manual)
        vol = t['volume']
        bypass_liq = BYPASS_LIQUIDITY_FOR_PRIORITY and (b in PRIORITY)
        if counts is not None:
            counts['seen'] = counts.get('seen', 0) + 1

        if vol is None or vol <= 0:
            if notify_reject:
                tg(f'{b}: حجم تداول 24h غير متاح/غير صالح؛ لم يتم تخمين السيولة.', chat)
            return _reject(counts, 'حجم التداول غير متاح', 'ticker')
        if counts is not None:
            counts['ticker_ok'] = counts.get('ticker_ok', 0) + 1

        if vol < MIN_LIQUIDITY_USD and not bypass_liq:
            if notify_reject:
                tg(f'{b}: مستبعد، السيولة {vol/1e6:.2f}M USD أقل من {MIN_LIQUIDITY_USD/1e6:.1f}M. المصدر: {t.get("volume_source")}.', chat)
            return _reject(counts, f'سيولة أقل من {MIN_LIQUIDITY_USD/1e6:.1f}M', 'liquidity')

        watchlist_only = (vol < ENTRY_MIN_LIQUIDITY_USD) and not bypass_liq
        if watchlist_only:
            if notify_reject:
                tg(f'{b}: السيولة {vol/1e6:.2f}M USD أقل من حد الدخول {ENTRY_MIN_LIQUIDITY_USD/1e6:.1f}M (مراقبة فقط).', chat)
            _reject(counts, f'سيولة {MIN_LIQUIDITY_USD/1e6:.0f}M-{ENTRY_MIN_LIQUIDITY_USD/1e6:.0f}M: مراقبة فقط', 'liquidity')
            if not WATCHLIST_ALERTS:
                return False
        elif counts is not None:
            counts['liquidity_pass'] = counts.get('liquidity_pass', 0) + 1
            counts.setdefault('liq_syms', []).append(f'{b}({vol/1e6:.1f}M)')

        d1 = candles(b, '1d', 120)
        h4 = candles(b, '4h', 180)
        h1 = candles(b, '1h', 180)
        m15 = candles(b, '15m', 120)
        if not all((d1, h4, h1, m15)):
            if notify_reject:
                tg(f'{b}: بيانات فريمات MTF غير مكتملة.', chat)
            return _reject(counts, 'بيانات فريمات MTF غير مكتملة', 'ohlcv')
        if counts is not None and not watchlist_only:
            counts['mtf_ready'] = counts.get('mtf_ready', 0) + 1
            counts.setdefault('mtf_syms', []).append(b)

        pump_hit = detect_pre_pump(m15, h1)
        if pump_hit:
            stats['pre_pump_hits'] += 1
            if counts is not None:
                counts['pre_pump_hits'] = counts.get('pre_pump_hits', 0) + 1
            pkey = f'P:{b}'
            now_p = time.time()
            if PRE_PUMP_ALERTS and (manual or now_p - pump_cache.get(pkey, 0) >= PUMP_COOLDOWN_SECONDS):
                pump_cache[pkey] = now_p
                brk_txt = 'اختراق تجميع ✅' if pump_hit['breakout_sq'] else 'ضغط قبل الاختراق'
                tg(
                    f'🚀 <b>PRE-PUMP RADAR — {b}/USDT</b>\n'
                    f'💧 سيولة: <code>{vol/1e6:.2f}M</code> | {brk_txt}\n'
                    f'📊 حجم 15M: <code>{pump_hit["vol_mult"]:.2f}x</code> | ضغط: <code>{pump_hit["squeeze_pct"]:.2f}%</code>\n'
                    f'📈 امتداد 6H: <code>{pump_hit["ext_pct"]:+.2f}%</code> | وقف مقترح: <code>{_fmt_price(pump_hit["sl"])}</code>',
                    chat,
                )

        ob = orderbook(b)
        bullish, closes = btc if btc is not None else btc_context()
        eval_engine = (
            engine
            if not watchlist_only
            else StrategyEngine(
                capital=engine.capital,
                risk_per_trade=engine.default_risk_pct,
                min_score=engine.min_score,
                counter_trend_min_score=engine.counter_trend_min_score,
                sweep_lookback_4h=engine.sweep_lookback_4h,
                bos_lookback_1h=engine.bos_lookback_1h,
                min_rvol=engine.min_rvol,
                max_stop_pct=engine.max_stop_pct,
                min_liquidity_usd=0 if bypass_liq else MIN_LIQUIDITY_USD,
                entry_min_liquidity_usd=0,
                preferred_liquidity_usd=engine.preferred_liquidity_usd,
            )
        )
        direction, closed_px, sig = eval_engine.analyze_multi_timeframe(
            ohlcv_daily=d1,
            ohlcv_4h=h4,
            ohlcv_1h=h1,
            ohlcv_15m=m15,
            asset_type='crypto',
            btc_bullish=bullish,
            btc_closes=closes,
            order_book=ob,
            volume_24h_usd=vol,
        )
        diag = (sig or {}).get('diag') or {}
        if counts is not None and not watchlist_only:
            if diag.get('retest_15m_pass'):
                counts['retest_15m_pass'] = counts.get('retest_15m_pass', 0) + 1
            if diag.get('rvol_4h_pass'):
                counts['rvol_4h_pass'] = counts.get('rvol_4h_pass', 0) + 1

        if not sig or direction not in ('LONG', 'SHORT'):
            why = (sig or {}).get('reason', 'لم تتكون إشارة MTF')
            if counts is not None and not watchlist_only and diag.get('rvol_4h_pass'):
                counts.setdefault('near_misses', []).append(f'{b}: {why}')
            if notify_reject:
                tg(f'{b}: WAIT — {why}', chat)
            if not watchlist_only:
                return _reject(counts, why, 'strategy')
            return False

        if watchlist_only:
            if PUMP_REQUIRE_FULL_SIGNAL and not pump_hit:
                return False
            entry_val = float(sig.get('entry_price') or t['price'] or closed_px or 0)
            sl_val = sig.get('stop_loss')
            tps = list(sig.get('take_profits') or [])
            wkey = f'W:{b}:{direction}'
            now = time.time()
            prev = watch_cache.get(wkey)
            if not manual and prev:
                prev_ts, prev_entry = prev
                delta_pct = abs(entry_val - prev_entry) / prev_entry * 100 if prev_entry > 0 else 999.0
                if (now - prev_ts < WATCH_COOLDOWN_SECONDS) and (delta_pct < WATCH_PRICE_DELTA_PCT):
                    return False
            watch_cache[wkey] = (now, entry_val)
            tp1_txt = _fmt_price(tps[0]) if len(tps) > 0 else '-'
            tp2_txt = _fmt_price(tps[1]) if len(tps) > 1 else '-'
            tp3_txt = _fmt_price(tps[2]) if len(tps) > 2 else '-'
            tg(
                f'👀 <b>WATCHLIST (5M-10M) — {direction}</b>\n'
                f'💎 <b>{b}/USDT</b> | سيولة: <code>{vol/1e6:.2f}M</code> | تقييم: <code>{sig.get("score")}/100</code>\n'
                f'📍 الدخول: <code>{_fmt_price(entry_val)}</code> | 🛑 الوقف: <code>{_fmt_price(sl_val)}</code>\n'
                f'🥇 TP1: <code>{tp1_txt}</code> | 🥈 TP2: <code>{tp2_txt}</code> | 🏆 TP3: <code>{tp3_txt}</code>\n'
                f'⚖️ R:R: <code>{sig.get("rr_ratio")}</code>',
                chat,
            )
            return False

        if PUMP_REQUIRE_FULL_SIGNAL and not pump_hit:
            return _reject(counts, 'بانتظار تأكيد ماسح ما قبل البامب', 'pre_pump')

        if counts is not None:
            counts['strategy_signal'] = counts.get('strategy_signal', 0) + 1

        details = sig.get('details') or {}
        score = int(sig.get('score') or 0)
        if score < (BASE_MIN_SCORE if manual else AUTO_MIN_SCORE):
            why = f'الدرجة {score} أقل من المطلوب'
            if counts is not None and not watchlist_only:
                counts.setdefault('near_misses', []).append(f'{b}: {why}')
            return _reject(counts, why, 'score')

        risk = float(details.get('risk_pct') or 0)
        if risk <= 0 or risk > MAX_STOP_PCT or len(sig.get('take_profits') or []) < 3:
            why = 'وقف/مخاطرة أو أهداف غير صالحة'
            if counts is not None and not watchlist_only:
                counts.setdefault('near_misses', []).append(f'{b}: {why}')
            return _reject(counts, why, 'risk')

        live = t['price'] or closed_px
        sl = float(sig['stop_loss'])
        entry = float(sig['entry_price'])
        tp = list(sig['take_profits'])
        if (direction == 'LONG' and (live <= sl or live >= entry + (tp[0] - entry) * 0.85)) or (
            direction == 'SHORT' and (live >= sl or live <= entry - (entry - tp[0]) * 0.85)
        ):
            why = 'السعر خرج من منطقة الدخول/مطاردة'
            if counts is not None and not watchlist_only:
                counts.setdefault('near_misses', []).append(f'{b}: {why}')
            return _reject(counts, why, 'entry')

        if not manual:
            if MAX_POS > 0 and len(q('SELECT signal_id FROM positions')) >= MAX_POS:
                return _reject(counts, 'بلغ الحد الأقصى للصفقات المتابعة', 'position_limit')
            if q('SELECT signal_id FROM positions WHERE symbol=?', (b,), one=True):
                return _reject(counts, 'هناك صفقة متابعة على العملة', 'duplicate')

        key = f'{b}:{direction}'
        now = time.time()
        if not manual and now - sent_cache.get(key, 0) < COOLDOWN:
            return _reject(counts, 'فترة تهدئة الإشارة', 'cooldown')

        pump_tag = f'\n🚀 Pre-Pump: <code>{pump_hit["vol_mult"]:.2f}x</code> vol / <code>{pump_hit["squeeze_pct"]:.2f}%</code> sq' if pump_hit else ''
        msg = (
            f'⚡ <b>{STRATEGY_TITLE} — {direction}</b>\n━━━━━━━━━━━━━━━━━━\n'
            f'💎 <b>{b}/USDT</b> | السعر: <code>{_fmt_price(live)}</code>\n⭐ التقييم: <code>{score}/100</code>\n'
            f'🧭 <code>{details.get("regime","MTF")}</code>\n📍 الدخول: <code>{_fmt_price(sig["entry_low"])} - {_fmt_price(sig["entry_high"])}</code>\n'
            f'🛑 الوقف: <code>{_fmt_price(sl)}</code> ({risk:.2f}%)\n'
            f'🥇 TP1: <code>{_fmt_price(tp[0])}</code>\n🥈 TP2: <code>{_fmt_price(tp[1])}</code>\n🏆 TP3: <code>{_fmt_price(tp[2])}</code>\n'
            f'⚖️ R:R: <code>{sig.get("rr_ratio")}</code>{pump_tag}\n🧠 {sig.get("reason","")}'
        )
        if tg(msg, chat):
            stats['signals_sent'] += 1
            sent_cache[key] = now
            q(
                'INSERT OR REPLACE INTO positions VALUES(?,?,?,?,?,?,?,?,?,?)',
                (sig.get('signal_id') or uuid.uuid4().hex[:16], b, direction, entry, sl, *tp[:3], 'NEW', now),
            )
            if counts is not None:
                counts['TOTAL'] += 1
                counts[direction] += 1
            return True
        return _reject(counts, 'تعذر إرسال رسالة Telegram', 'telegram')
    except Exception as e:
        stats['errors'] += 1
        log.exception('Analyze %s: %s', sym, e)
        return _reject(counts, 'خطأ أثناء التحليل: ' + type(e).__name__, 'error')


def monitor():
    closed_any = False
    for p in q('SELECT * FROM positions'):
        try:
            px = ticker(p['symbol'], True)['price']
            side = p['direction']
            entry = p['entry']
            sl = p['sl']
            a = p['stage']
            action = None
            newsl = sl
            pnl = 0.0
            if not px or not entry:
                continue
            if side == 'LONG':
                pnl = (px - entry) / entry * 100
                if px <= sl:
                    action = 'STOP'
                elif px >= p['tp3']:
                    action = 'TP3'
                    pnl = (p['tp3'] - entry) / entry * 100
                elif px >= p['tp2'] and a in ('NEW', 'TP1'):
                    action = 'TP2'
                    newsl = max(sl, p['tp1'])
                elif px >= p['tp1'] and a == 'NEW':
                    action = 'TP1'
                    newsl = max(sl, entry)
            else:
                pnl = (entry - px) / entry * 100
                if px >= sl:
                    action = 'STOP'
                elif px <= p['tp3']:
                    action = 'TP3'
                    pnl = (entry - p['tp3']) / entry * 100
                elif px <= p['tp2'] and a in ('NEW', 'TP1'):
                    action = 'TP2'
                    newsl = min(sl, p['tp1'])
                elif px <= p['tp1'] and a == 'NEW':
                    action = 'TP1'
                    newsl = min(sl, entry)
            if not action:
                continue
            if TP_ALERTS or action == 'STOP':
                badge = '🏆' if action == 'TP3' else '🥇' if action == 'TP1' else '🥈' if action == 'TP2' else '🛑'
                tg(
                    f'{badge} <b>{p["symbol"]}/USDT — {side} ({action})</b>\n'
                    f'💰 السعر: <code>{_fmt_price(px)}</code> | PnL: <code>{pnl:+.2f}%</code>\n'
                    f'🛡️ الوقف الجديد: <code>{_fmt_price(newsl)}</code>'
                )
            if action in ('STOP', 'TP3'):
                result = 'WIN' if action == 'TP3' or a in ('TP1', 'TP2') else 'LOSS'
                q('INSERT INTO history(symbol,direction,outcome,pnl,ts) VALUES(?,?,?,?,?)', (p['symbol'], side, result, pnl, time.time()))
                q('DELETE FROM positions WHERE signal_id=?', (p['signal_id'],))
                closed_any = True
            else:
                q('UPDATE positions SET sl=?,stage=? WHERE signal_id=?', (newsl, action, p['signal_id']))
        except Exception:
            log.exception('Monitor position')
    if closed_any:
        maybe_send_milestone_report()


def run_scan(chat=None):
    if not scan_lock.acquire(False):
        if chat:
            tg('يوجد فحص آخر قيد التشغيل.', chat)
        return
    try:
        monitor()
        btc = btc_context()
        syms = markets_ranked()
        cap = MAX_MANUAL if chat else MAX_AUTO
        if not SCAN_ALL_USDT_MARKETS or cap > 0:
            syms = syms[: (cap if cap > 0 else 140)]

        counts = {
            'TOTAL': 0, 'LONG': 0, 'SHORT': 0, 'seen': 0, 'ticker_ok': 0,
            'liquidity_pass': 0, 'mtf_ready': 0, 'retest_15m_pass': 0,
            'rvol_4h_pass': 0, 'strategy_signal': 0, 'pre_pump_hits': 0,
            'rejected': 0, 'reasons': {}, 'stages': {}, 'near_misses': [],
            'liq_syms': [], 'mtf_syms': [],
        }
        is_manual_scan = chat is not None
        if is_manual_scan:
            tg(f'بدأ فحص {len(syms)} عقد USDT Futures (مرتبة بالسيولة) — {STRATEGY_TITLE}', chat)

        for s in syms:
            if not is_manual_scan and AUTO_MAX_SIGNALS > 0 and counts['TOTAL'] >= AUTO_MAX_SIGNALS:
                break
            analyze(s, chat, manual=False, counts=counts, btc=btc, notify_reject=False)
            stats['scanned_pairs'] += 1
            time.sleep(0.04)

        if is_manual_scan:
            top = sorted(counts['reasons'].items(), key=lambda x: x[1], reverse=True)[:8]
            reason_text = '\n'.join(f'• {k}: {v}' for k, v in top) or '• لا توجد حالات رفض مسجلة'
            liq_text = ', '.join(counts.get('liq_syms', [])[:12]) or 'لا يوجد'
            mtf_text = ', '.join(counts.get('mtf_syms', [])[:12]) or 'لا يوجد'
            near_text = ''
            if counts.get('near_misses'):
                near_items = '\n'.join(f'• {x}' for x in counts['near_misses'][:8])
                near_text = f'\nقريبة من الإشارة (بعد RVOL):\n{near_items}'
            tg(
                f'انتهى الفحص — {STRATEGY_TITLE}\n'
                f'العقود المفحوصة: {counts["seen"]}\n'
                f'بيانات ticker: {counts["ticker_ok"]}\n'
                f'اجتازت السيولة والدخول: {counts["liquidity_pass"]}\n'
                f'عينة السيولة المقبولة: {liq_text}\n'
                f'وصلت لتحليل MTF: {counts["mtf_ready"]}\n'
                f'عينة MTF: {mtf_text}\n'
                f'اجتازت إعادة اختبار 15M: {counts["retest_15m_pass"]}\n'
                f'اجتازت RVOL على 4H: {counts["rvol_4h_pass"]}\n'
                f'رصدات ما قبل البامب: {counts["pre_pump_hits"]}\n'
                f'تكوّنت إشارة قبل فلاتر الإرسال: {counts["strategy_signal"]}\n'
                f'الإشارات المرسلة: {counts["TOTAL"]} (LONG {counts["LONG"]}/SHORT {counts["SHORT"]})\n'
                f'أكثر أسباب الرفض:\n{reason_text}{near_text}',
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


HELP = (
    f'{STRATEGY_TITLE}\n'
    'أرسل رمز العملة للفحص.\n'
    '/scan فحص السوق\n'
    '/positions الصفقات المتابعة\n'
    '/stats سجل النتائج\n'
    '/batch تحليل آخر 10 صفقات\n'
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
        tg(
            '\n'.join([f'{p["symbol"]} {p["direction"]} entry {p["entry"]} SL {p["sl"]} TP {p["tp1"]}/{p["tp2"]}/{p["tp3"]} [{p["stage"]}]' for p in ps])
            or 'لا توجد صفقات متابعة.',
            chat,
        )
    elif cmd == '/stats':
        hs = q('SELECT outcome,pnl FROM history ORDER BY id DESC LIMIT 100')
        wins = sum(x['outcome'] == 'WIN' for x in hs)
        tg(f'آخر {len(hs)} صفقة | نجاح {wins} | خسارة {len(hs)-wins} | صافي {sum(x["pnl"] for x in hs):.2f}%', chat)
    elif cmd == '/batch':
        tg(build_batch_report(max(1, MILESTONE_REPORT_EVERY)), chat)
    elif cmd == '/clearpos':
        q('DELETE FROM positions')
        tg('تم مسح الصفقات المتابعة.', chat)
    else:
        analyze(txt.split()[0], chat, manual=True, notify_reject=True)


@app.route('/')
def index():
    return jsonify({
        'status': 'running',
        'strategy': STRATEGY_NAME,
        'min_score': AUTO_MIN_SCORE,
        'config': ENV_CONFIG,
        'stats': stats,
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
