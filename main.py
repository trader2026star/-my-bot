import html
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

warnings.filterwarnings('ignore', category=FutureWarning)
logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
log = logging.getLogger('MY_EXPERT_MTF')
app = Flask(__name__)

STRATEGY_NAME = 'MY_EXPERT_MTF_PIVOT_FIB'
STRATEGY_TITLE = 'MY EXPERT PIVOT+FIB (1D/4H/1H/15M)'

# =====================================================================
# متغيرات البيئة (Environment Variables) مع قيم افتراضية مضبوطة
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

BASE_MIN_SCORE = int(os.getenv('MIN_SIGNAL_SCORE', '70'))
AUTO_MIN_SCORE = int(os.getenv('AUTO_MIN_SCORE', '70'))
COUNTER_TREND_MIN_SCORE = int(os.getenv('COUNTER_TREND_MIN_SCORE', '72'))
SWEEP_LOOKBACK_4H = int(os.getenv('SWEEP_LOOKBACK_4H', '18'))
BOS_LOOKBACK_1H = int(os.getenv('BOS_LOOKBACK_1H', '9'))
MIN_RVOL = float(os.getenv('MIN_RVOL', '0.50'))
MAX_STOP_PCT = float(os.getenv('MAX_STOP_PCT', '6.5'))
MIN_LIQUIDITY_USD = float(os.getenv('MIN_LIQUIDITY_USD', '3000000'))
ENTRY_MIN_LIQUIDITY_USD = float(os.getenv('ENTRY_MIN_LIQUIDITY_USD', '3000000'))
PREFERRED_LIQUIDITY_USD = float(os.getenv('PREFERRED_LIQUIDITY_USD', '15000000'))

WATCHLIST_ALERTS = os.getenv('WATCHLIST_ALERTS', '0') == '1'
WATCH_COOLDOWN_SECONDS = int(os.getenv('WATCH_COOLDOWN_SECONDS', '14400'))
WATCH_PRICE_DELTA_PCT = float(os.getenv('WATCH_PRICE_DELTA_PCT', '1.5'))
EXCLUDE_NON_CRYPTO = os.getenv('EXCLUDE_NON_CRYPTO', '1') == '1'
BYPASS_LIQUIDITY_FOR_PRIORITY = os.getenv('BYPASS_LIQUIDITY_FOR_PRIORITY', '0') == '1'
PRIORITY_ONLY_MODE = os.getenv('PRIORITY_ONLY_MODE', '0') == '1'
SCAN_ALL_USDT_MARKETS = os.getenv('SCAN_ALL_USDT_MARKETS', '1') == '1'

# ماسح ما قبل البامب يُستخدم كإشارة داعمة داخل التحليل فقط (بدون رسائل مستقلة)
PRE_PUMP_SCANNER = os.getenv('PRE_PUMP_SCANNER', '1') == '1'
PRE_PUMP_ALERTS = os.getenv('PRE_PUMP_ALERTS', '0') == '1'
PUMP_VOL_MULT = float(os.getenv('PUMP_VOL_MULT', '2.5'))
PUMP_SQUEEZE_MAX_PCT = float(os.getenv('PUMP_SQUEEZE_MAX_PCT', '3.2'))
PUMP_MAX_EXT_PCT = float(os.getenv('PUMP_MAX_EXT_PCT', '12.0'))
PUMP_COOLDOWN_SECONDS = int(os.getenv('PUMP_COOLDOWN_SECONDS', '7200'))
PUMP_REQUIRE_FULL_SIGNAL = os.getenv('PUMP_REQUIRE_FULL_SIGNAL', '0') == '1'

TP_ALERTS = os.getenv('TP_ALERTS', '1') == '1'
MILESTONE_REPORT_EVERY = int(os.getenv('MILESTONE_REPORT_EVERY', '10'))
MAX_PRICE_DRIFT_PCT = float(os.getenv('MAX_PRICE_DRIFT_PCT', '25.0'))

SCAN_INTERVAL = int(os.getenv('SCAN_INTERVAL_SECONDS', '900'))
COOLDOWN = int(os.getenv('SIGNAL_COOLDOWN_SECONDS', '7200'))
MAX_AUTO = int(os.getenv('MAX_AUTO_SCAN_SYMBOLS', '100'))
MAX_MANUAL = int(os.getenv('MAX_MANUAL_SCAN_SYMBOLS', '140'))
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
    'SCAN_ALL_USDT_MARKETS': int(SCAN_ALL_USDT_MARKETS),
    'PRE_PUMP_SCANNER': int(PRE_PUMP_SCANNER),
    'PRE_PUMP_ALERTS': int(PRE_PUMP_ALERTS),
    'TP_ALERTS': int(TP_ALERTS),
    'MILESTONE_REPORT_EVERY': MILESTONE_REPORT_EVERY,
    'MAX_PRICE_DRIFT_PCT': MAX_PRICE_DRIFT_PCT,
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
cache, ticker_cache, sent_cache, watch_cache, pump_cache = {}, {}, {}, {}, {}
stats = {'scanned_pairs': 0, 'signals_sent': 0, 'pre_pump_hits': 0, 'errors': 0}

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
    q('CREATE TABLE IF NOT EXISTS positions(signal_id TEXT PRIMARY KEY,symbol TEXT,direction TEXT,entry REAL,sl REAL,tp1 REAL,tp2 REAL,tp3 REAL,stage TEXT,created REAL)')
    q('CREATE TABLE IF NOT EXISTS history(id INTEGER PRIMARY KEY AUTOINCREMENT,symbol TEXT,direction TEXT,outcome TEXT,pnl REAL,ts REAL)')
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


def _extract_quote_volume(t, price):
    info = t.get('info') or {}
    for src, raw in (
        ('quoteVolume', t.get('quoteVolume')),
        ('info.quoteVolume', info.get('quoteVolume')),
        ('info.turnover', info.get('turnover')),
        ('info.volume24h', info.get('volume24h')),
        ('info.amount', info.get('amount')),
    ):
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
    return None, 'none'


def ticker(sym, force=False):
    b = base_symbol(sym)
    now = time.time()
    with lock:
        cached = ticker_cache.get(b)
    if not force and cached and now - cached[0] < 25 and cached[1].get('from_single'):
        return cached[1]
    for s in (f'{b}/USDT:USDT', f'{b}/USDT'):
        try:
            t = ex(bingx.fetch_ticker, s)
            p = float(t.get('last') or t.get('close') or 0)
            v, source = _extract_quote_volume(t, p)
            data = {'price': p, 'volume': v, 'volume_source': source, 'from_single': True}
            with lock:
                ticker_cache[b] = (now, data)
            return data
        except Exception:
            pass
    return cached[1] if cached else {'price': 0, 'volume': None, 'volume_source': 'none', 'from_single': False}


def candles(sym, tf, limit=260):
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
                with lock:
                    if b not in ticker_cache or not ticker_cache[b][1].get('from_single'):
                        ticker_cache[b] = (now, {'price': p, 'volume': v, 'volume_source': source, 'from_single': False})
        except Exception:
            pass
        out = [
            s for s, m in ms.items()
            if m.get('swap') and m.get('active', True) and m.get('quote') == 'USDT' and m.get('settle') == 'USDT'
            and not is_non_crypto_contract(s)
            and (not PRIORITY_ONLY_MODE or base_symbol(s) in PRIORITY)
        ]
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
    if not PRE_PUMP_SCANNER or not m15 or len(m15) < 28:
        return None
    closed = m15[:-1]
    last = closed[-1]
    vols = [float(b[5] or 0) for b in closed[-21:-1] if float(b[5] or 0) > 0]
    if not vols:
        return None
    avg_vol = sum(vols) / len(vols)
    last_vol = float(last[5] or 0)
    vol_mult = (last_vol / avg_vol) if avg_vol > 0 else 0.0
    last_open, last_high, last_low, last_close = map(lambda i: float(last[i] or 0), (1, 2, 3, 4))
    if last_open <= 0 or last_close <= last_open:
        return None
    sq_slice = closed[-9:-1]
    sq_high = max(float(b[2] or 0) for b in sq_slice)
    sq_low = min(float(b[3] or 0) for b in sq_slice)
    squeeze_pct = ((sq_high - sq_low) / sq_low * 100.0) if sq_low > 0 else 999.0
    base_24 = float(closed[-24][4] or last_open)
    ext_pct = ((last_close - base_24) / base_24 * 100.0) if base_24 > 0 else 0.0
    close_pos = (last_close - last_low) / max(last_high - last_low, 1e-12)
    if vol_mult >= PUMP_VOL_MULT and squeeze_pct <= PUMP_SQUEEZE_MAX_PCT and ext_pct <= PUMP_MAX_EXT_PCT and close_pos >= 0.72:
        return {
            'vol_mult': vol_mult,
            'squeeze_pct': squeeze_pct,
            'ext_pct': ext_pct,
            'breakout_sq': last_close > sq_high,
            'sl': last_low * 0.995,
        }
    return None


def _reject(counts, reason, stage=None):
    if counts is not None:
        counts['rejected'] = counts.get('rejected', 0) + 1
        counts.setdefault('reasons', {})[reason] = counts.get('reasons', {}).get(reason, 0) + 1
        if stage:
            counts.setdefault('stages', {})[stage] = counts.get('stages', {}).get(stage, 0) + 1
    return False


def _fmt_price(val):
    try:
        x = float(val)
    except Exception:
        return '-'
    prec = 10 if x < 0.0001 else 8 if x < 0.01 else 6 if x < 1 else 4 if x < 100 else 2
    return f'{x:.{prec}f}'


def build_batch_report(n=10):
    rows = q('SELECT id,symbol,direction,outcome,pnl,ts FROM history ORDER BY id ASC LIMIT ?', (n,))
    if not rows:
        return 'لا توجد صفقات مغلقة بعد للتحليل.'
    wins = [r for r in rows if r['outcome'] == 'WIN']
    losses = [r for r in rows if r['outcome'] != 'WIN']
    total_pnl = sum(float(r['pnl'] or 0) for r in rows)
    win_rate = len(wins) / len(rows) * 100.0
    lines = [
        f'📊 <b>تقرير أول {len(rows)} صفقات مغلقة</b> | ✅ {len(wins)} | ❌ {len(losses)} | 🎯 {win_rate:.1f}% | 📈 <code>{total_pnl:+.2f}%</code>',
    ]
    for r in rows:
        icon = '✅' if r['outcome'] == 'WIN' else '❌'
        lines.append(f'{icon} <code>#{r["id"]} {r["symbol"]} {r["direction"]} {float(r["pnl"] or 0):+.2f}%</code>')
    return '\n'.join(lines)


def maybe_send_milestone_report():
    target_n = MILESTONE_REPORT_EVERY if MILESTONE_REPORT_EVERY > 0 else 10
    already = q("SELECT v FROM meta WHERE k='first_10_sent'", one=True)
    if already and str(already['v']) == '1':
        return
    row = q('SELECT COUNT(*) AS cnt FROM history', one=True)
    cnt = int(row['cnt'] or 0)
    if cnt >= target_n and tg(build_batch_report(target_n)):
        q("INSERT OR REPLACE INTO meta(k,v) VALUES('first_10_sent','1')")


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
                tg(f'<b>{b}/USDT</b>\nحجم تداول 24h غير متاح.', chat)
            return _reject(counts, 'حجم التداول غير متاح', 'ticker')
        if counts is not None:
            counts['ticker_ok'] = counts.get('ticker_ok', 0) + 1
        if vol < MIN_LIQUIDITY_USD and not bypass_liq:
            if notify_reject:
                tg(f'<b>{b}/USDT</b>\nسيولة {vol/1e6:.2f}M أقل من الحد الأدنى.', chat)
            return _reject(counts, f'سيولة أقل من {MIN_LIQUIDITY_USD/1e6:.1f}M', 'liquidity')

        watchlist_only = (vol < ENTRY_MIN_LIQUIDITY_USD) and not bypass_liq
        if watchlist_only:
            _reject(counts, f'سيولة {MIN_LIQUIDITY_USD/1e6:.0f}M-{ENTRY_MIN_LIQUIDITY_USD/1e6:.0f}M: مراقبة فقط', 'liquidity')
            if not WATCHLIST_ALERTS:
                return False
        elif counts is not None:
            counts['liquidity_pass'] = counts.get('liquidity_pass', 0) + 1
            counts.setdefault('liq_syms', []).append(f'{b}({vol/1e6:.1f}M)')

        d1, h4, h1, m15 = candles(b, '1d', 120), candles(b, '4h', 180), candles(b, '1h', 180), candles(b, '15m', 120)
        if not all((d1, h4, h1, m15)):
            if notify_reject:
                tg(f'<b>{b}/USDT</b>\nبيانات MTF غير مكتملة.', chat)
            return _reject(counts, 'بيانات فريمات MTF غير مكتملة', 'ohlcv')
        if counts is not None and not watchlist_only:
            counts['mtf_ready'] = counts.get('mtf_ready', 0) + 1
            counts.setdefault('mtf_syms', []).append(b)

        pump_hit = detect_pre_pump(m15, h1)
        if pump_hit:
            with lock:
                stats['pre_pump_hits'] += 1
                pump_cache[f'P:{b}'] = time.time()
            if counts is not None:
                counts['pre_pump_hits'] = counts.get('pre_pump_hits', 0) + 1

        ob = orderbook(b)
        bullish, closes = btc if btc is not None else btc_context()
        eval_engine = engine if not watchlist_only else StrategyEngine(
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
            is_btc=(b == 'BTC'),
        )
        diag = (sig or {}).get('diag') or {}
        if counts is not None and not watchlist_only:
            if diag.get('retest_15m_pass'):
                counts['retest_15m_pass'] = counts.get('retest_15m_pass', 0) + 1
            if diag.get('rvol_4h_pass'):
                counts['rvol_4h_pass'] = counts.get('rvol_4h_pass', 0) + 1

        if not sig or direction not in ('LONG', 'SHORT'):
            why = (sig or {}).get('reason', 'لم تتكون إشارة')
            if notify_reject:
                pump_note = f'\nPre-Pump داعم: حجم {pump_hit["vol_mult"]:.2f}x | ضغط {pump_hit["squeeze_pct"]:.2f}%' if pump_hit else ''
                tg(f'<b>{b}/USDT</b> — WAIT\n{why}{pump_note}', chat)
            return _reject(counts, why, 'strategy') if not watchlist_only else False

        if watchlist_only:
            if PUMP_REQUIRE_FULL_SIGNAL and not pump_hit:
                return False
            entry_val = float(sig.get('entry_price') or t['price'] or closed_px or 0)
            wkey = f'W:{b}:{direction}'
            now = time.time()
            with lock:
                prev = watch_cache.get(wkey)
            if not manual and prev and (now - prev[0] < WATCH_COOLDOWN_SECONDS) and (abs(entry_val - prev[1]) / max(prev[1], 1e-12) * 100 < WATCH_PRICE_DELTA_PCT):
                return False
            with lock:
                watch_cache[wkey] = (now, entry_val)
            tps = sig.get('take_profits') or []
            tg(
                f'👀 <b>WATCHLIST — {direction}</b> | <b>{b}/USDT</b> | تقييم <code>{sig.get("score")}/100</code>\n'
                f'📍 <code>{_fmt_price(entry_val)}</code> | 🛑 <code>{_fmt_price(sig.get("stop_loss"))}</code> | TP1 <code>{_fmt_price(tps[0] if tps else 0)}</code>',
                chat,
            )
            return False

        if PUMP_REQUIRE_FULL_SIGNAL and not pump_hit:
            return _reject(counts, 'بانتظار تأكيد ما قبل البامب', 'pre_pump')
        if counts is not None:
            counts['strategy_signal'] = counts.get('strategy_signal', 0) + 1

        details = sig.get('details') or {}
        score = int(sig.get('score') or 0)
        if pump_hit and direction == 'LONG':
            score = min(100, score + 5)
        if score < (BASE_MIN_SCORE if manual else AUTO_MIN_SCORE):
            return _reject(counts, f'الدرجة {score} أقل من المطلوب', 'score')

        risk = float(details.get('risk_pct') or 0)
        tp = list(sig.get('take_profits') or [])
        if risk <= 0 or risk > MAX_STOP_PCT or len(tp) < 3:
            return _reject(counts, 'وقف/أهداف غير صالحة', 'risk')

        live = float(t['price'] or closed_px or 0)
        if live <= 0 or (closed_px and abs(live - float(closed_px)) / float(closed_px) * 100.0 > MAX_PRICE_DRIFT_PCT):
            return _reject(counts, 'سعر التيكر غير متطابق مع الشارت (كاش قديم)', 'price_sanity')

        sl = float(sig['stop_loss'])
        entry = float(sig['entry_price'])
        if (direction == 'LONG' and (live <= sl or live >= entry + (tp[0] - entry) * 0.85)) or (
            direction == 'SHORT' and (live >= sl or live <= entry - (entry - tp[0]) * 0.85)
        ):
            return _reject(counts, 'السعر خرج من منطقة الدخول', 'entry')

        if not manual:
            if MAX_POS > 0 and len(q('SELECT signal_id FROM positions')) >= MAX_POS:
                return _reject(counts, 'بلغ الحد الأقصى للصفقات', 'position_limit')
            if q('SELECT signal_id FROM positions WHERE symbol=?', (b,), one=True):
                return _reject(counts, 'صفقة متابعة موجودة', 'duplicate')
            key = f'{b}:{direction}'
            now = time.time()
            with lock:
                last_sent = sent_cache.get(key, 0)
            if now - last_sent < COOLDOWN:
                return _reject(counts, 'فترة تهدئة الإشارة', 'cooldown')

        rm = engine.calculate_risk_management(entry, sl)
        pump_tag = f'\nPre-Pump: <code>{pump_hit["vol_mult"]:.2f}x</code> vol / <code>{pump_hit["squeeze_pct"]:.2f}%</code> sq (+5)' if (pump_hit and direction == 'LONG') else ''
        msg = (
            f'⚡ <b>{STRATEGY_TITLE} — {direction}</b>\n━━━━━━━━━━━━━━━━━━\n'
            f'💎 <b>{b}/USDT</b> | السعر: <code>{_fmt_price(live)}</code> | ⭐ <code>{score}/100</code>\n'
            f'🧭 <code>{details.get("regime","PIVOT_FIB")}</code>\n'
            f'📍 الدخول: <code>{_fmt_price(sig["entry_low"])} - {_fmt_price(sig["entry_high"])}</code>\n'
            f'🛑 الوقف: <code>{_fmt_price(sl)}</code> ({risk:.2f}%) | مخاطرة: <code>${rm.get("risk_amount_usd", 0)}</code>\n'
            f'🥇 TP1: <code>{_fmt_price(tp[0])}</code> | 🥈 TP2: <code>{_fmt_price(tp[1])}</code> | 🏆 TP3: <code>{_fmt_price(tp[2])}</code>\n'
            f'⚖️ R:R: <code>{sig.get("rr_ratio")}</code>{pump_tag}\n🧠 {sig.get("reason","")}'
        )
        if tg(msg, chat):
            now = time.time()
            with lock:
                stats['signals_sent'] += 1
                sent_cache[f'{b}:{direction}'] = now
            q('INSERT OR REPLACE INTO positions VALUES(?,?,?,?,?,?,?,?,?,?)', (sig.get('signal_id') or uuid.uuid4().hex[:16], b, direction, entry, sl, *tp[:3], 'NEW', now))
            if counts is not None:
                counts['TOTAL'] += 1
                counts[direction] += 1
            return True
        return _reject(counts, 'تعذر إرسال Telegram', 'telegram')
    except Exception as e:
        with lock:
            stats['errors'] += 1
        log.exception('Analyze %s: %s', sym, e)
        return _reject(counts, 'خطأ أثناء التحليل: ' + type(e).__name__, 'error')


def monitor():
    closed_any = False
    for p in q('SELECT * FROM positions'):
        try:
            px = ticker(p['symbol'], True)['price']
            side, entry, sl, a = p['direction'], p['entry'], p['sl'], p['stage']
            if not px or not entry:
                continue
            action, newsl, pnl = None, sl, 0.0
            if side == 'LONG':
                pnl = (px - entry) / entry * 100
                if px <= sl:
                    action = 'STOP'
                    if a in ('TP1', 'TP2'):
                        pnl = (sl - entry) / entry * 100
                elif px >= p['tp3']:
                    action, pnl = 'TP3', (p['tp3'] - entry) / entry * 100
                elif px >= p['tp2'] and a in ('NEW', 'TP1'):
                    action, newsl = 'TP2', max(sl, p['tp1'])
                elif px >= p['tp1'] and a == 'NEW':
                    action, newsl = 'TP1', max(sl, entry)
            else:
                pnl = (entry - px) / entry * 100
                if px >= sl:
                    action = 'STOP'
                    if a in ('TP1', 'TP2'):
                        pnl = (entry - sl) / entry * 100
                elif px <= p['tp3']:
                    action, pnl = 'TP3', (entry - p['tp3']) / entry * 100
                elif px <= p['tp2'] and a in ('NEW', 'TP1'):
                    action, newsl = 'TP2', min(sl, p['tp1'])
                elif px <= p['tp1'] and a == 'NEW':
                    action, newsl = 'TP1', min(sl, entry)
            if not action:
                continue
            if TP_ALERTS or action == 'STOP':
                badge = '🏆' if action == 'TP3' else '🥇' if action == 'TP1' else '🥈' if action == 'TP2' else '🛑'
                tg(f'{badge} <b>{p["symbol"]}/USDT — {side} ({action})</b> | PnL <code>{pnl:+.2f}%</code> | SL <code>{_fmt_price(newsl)}</code>')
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
        counts = {'TOTAL': 0, 'LONG': 0, 'SHORT': 0, 'seen': 0, 'ticker_ok': 0, 'liquidity_pass': 0, 'mtf_ready': 0, 'retest_15m_pass': 0, 'rvol_4h_pass': 0, 'strategy_signal': 0, 'pre_pump_hits': 0, 'rejected': 0, 'reasons': {}, 'stages': {}, 'liq_syms': [], 'mtf_syms': []}
        is_manual_scan = chat is not None
        if is_manual_scan:
            tg(f'بدأ فحص {len(syms)} عقد USDT Futures — {STRATEGY_TITLE}', chat)
        for s in syms:
            if not is_manual_scan and AUTO_MAX_SIGNALS > 0 and counts['TOTAL'] >= AUTO_MAX_SIGNALS:
                break
            analyze(s, chat, manual=is_manual_scan, counts=counts, btc=btc, notify_reject=False)
            with lock:
                stats['scanned_pairs'] += 1
            time.sleep(0.04)
        if is_manual_scan:
            top = sorted(counts['reasons'].items(), key=lambda x: x[1], reverse=True)[:8]
            reason_text = '\n'.join(f'• {k}: {v}' for k, v in top) or '• لا توجد حالات رفض'
            tg(
                f'انتهى الفحص — {STRATEGY_TITLE}\n'
                f'المفحوصة: {counts["seen"]} | MTF: {counts["mtf_ready"]} | إشارات: {counts["TOTAL"]} (LONG {counts["LONG"]}/SHORT {counts["SHORT"]})\n'
                f'أسباب الرفض:\n{reason_text}',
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
    cmd = txt.split()[0].split('@')[0].lower()
    if cmd in ('/start', '/help'):
        tg(f'{STRATEGY_TITLE}\n/scan /positions /stats /batch /first10 /tp /clearpos /health', chat)
    elif cmd == '/health':
        tg('🟢 BOT ONLINE — ' + STRATEGY_TITLE, chat)
    elif cmd in ('/scan', '/gainers'):
        threading.Thread(target=run_scan, args=(chat,), daemon=True).start()
    elif cmd == '/positions':
        ps = q('SELECT * FROM positions')
        tg('\n'.join([f'{p["symbol"]} {p["direction"]} entry {p["entry"]} SL {p["sl"]} [{p["stage"]}]' for p in ps]) or 'لا توجد صفقات متابعة.', chat)
    elif cmd == '/stats':
        hs = q('SELECT outcome,pnl FROM history ORDER BY id DESC LIMIT 100')
        wins = sum(x['outcome'] == 'WIN' for x in hs)
        tg(f'آخر {len(hs)} | نجاح {wins} | خسارة {len(hs)-wins} | صافي {sum(x["pnl"] for x in hs):.2f}%', chat)
    elif cmd in ('/batch', '/first10'):
        tg(build_batch_report(max(1, MILESTONE_REPORT_EVERY)), chat)
    elif cmd == '/tp':
        ps = q("SELECT * FROM positions WHERE stage IN ('TP1','TP2','TP3')")
        hs = q("SELECT * FROM history WHERE outcome='WIN' ORDER BY id DESC LIMIT 20")
        lines = []
        if ps:
            lines.append('<b>نشطة على الأهداف:</b>')
            lines.extend([f'• {p["symbol"]} {p["direction"]} [{p["stage"]}]' for p in ps])
        if hs:
            lines.append('<b>مغلقة رابحة:</b>')
            lines.extend([f'• #{h["id"]} {h["symbol"]} {h["direction"]} {float(h["pnl"] or 0):+.2f}%' for h in hs])
        tg('\n'.join(lines) or 'لا توجد صفقات حققت أهدافاً بعد.', chat)
    elif cmd == '/clearpos':
        q('DELETE FROM positions')
        tg('تم مسح الصفقات المتابعة.', chat)
    elif cmd.startswith('/'):
        tg(f'أمر غير معروف: {cmd}\nاستخدم /positions /stats /first10 /tp /scan', chat)
    else:
        analyze(txt.split()[0], chat, manual=True, notify_reject=True)


@app.route('/')
def index():
    with lock:
        stats_snap = dict(stats)
    return jsonify({'status': 'running', 'strategy': STRATEGY_NAME, 'config': ENV_CONFIG, 'stats': stats_snap})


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
