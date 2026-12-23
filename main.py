import logging, os, re, sqlite3, threading, time, uuid, warnings
from collections import deque
import ccxt, requests
from flask import Flask, jsonify, request
from analysis import StrategyEngine

warnings.filterwarnings('ignore',category=FutureWarning)
logging.basicConfig(level=logging.INFO,format='%(asctime)s [%(levelname)s] %(message)s')
log=logging.getLogger('MY_EXPERT_MTF')
app=Flask(__name__)
STRATEGY_NAME='MY_EXPERT_MTF_SWING'; STRATEGY_TITLE='MY EXPERT MTF SWING (1D/4H/1H/15M)'
TELEGRAM_BOT_TOKEN=os.getenv('TELEGRAM_BOT_TOKEN','').strip(); TELEGRAM_CHAT_ID=os.getenv('TELEGRAM_CHAT_ID','').strip()
ALLOWED_CHAT_IDS={x.strip() for x in os.getenv('ALLOWED_CHAT_IDS','').split(',') if x.strip()}
if TELEGRAM_CHAT_ID: ALLOWED_CHAT_IDS.add(TELEGRAM_CHAT_ID)
DB_PATH=os.getenv('DB_PATH','/tmp/my_expert_mtf.db')
WEBHOOK_URL=(os.getenv('WEBHOOK_URL') or os.getenv('RENDER_EXTERNAL_URL') or '').strip().rstrip('/')
bingx=ccxt.bingx({'enableRateLimit':True,'timeout':20000,'options':{'defaultType':'swap'}})
sess=requests.Session()
BASE_MIN_SCORE=int(os.getenv('MIN_SIGNAL_SCORE','80')); AUTO_MIN_SCORE=int(os.getenv('AUTO_MIN_SCORE','80'))
MAX_STOP_PCT=float(os.getenv('MAX_STOP_PCT','6.5')); MIN_LIQUIDITY_USD=float(os.getenv('MIN_LIQUIDITY_USD','5000000'))
ENTRY_MIN_LIQUIDITY_USD=float(os.getenv('ENTRY_MIN_LIQUIDITY_USD','10000000')); PREFERRED_LIQUIDITY_USD=float(os.getenv('PREFERRED_LIQUIDITY_USD','20000000'))
engine=StrategyEngine(capital=float(os.getenv('BOT_CAPITAL','10000')),risk_per_trade=float(os.getenv('BOT_RISK_PER_TRADE','.015')),min_score=BASE_MIN_SCORE,auto_min_score=AUTO_MIN_SCORE,max_stop_pct=MAX_STOP_PCT,min_liquidity_usd=MIN_LIQUIDITY_USD,entry_min_liquidity_usd=ENTRY_MIN_LIQUIDITY_USD,preferred_liquidity_usd=PREFERRED_LIQUIDITY_USD)
lock=threading.RLock(); scan_lock=threading.Lock(); ex_lock=threading.RLock(); seen=deque(maxlen=500); cache={}; ticker_cache={}; sent_cache={}
SCAN_INTERVAL=int(os.getenv('SCAN_INTERVAL_SECONDS','900')); COOLDOWN=int(os.getenv('SIGNAL_COOLDOWN_SECONDS','7200'))
MAX_AUTO=int(os.getenv('MAX_AUTO_SCAN_SYMBOLS','120')); MAX_MANUAL=int(os.getenv('MAX_MANUAL_SCAN_SYMBOLS','180'))
MAX_POS=int(os.getenv('MAX_TRACKED_POSITIONS','3')); stats={'scanned_pairs':0,'signals_sent':0,'errors':0,'last_scan':{}}
PRIORITY=['BTC','ETH','SOL','BNB','XRP','SUI','LINK','AAVE','ADA','LTC','NEAR','RENDER','TAO','DOGE','PEPE','WLD','ONDO','PENDLE','INJ','TIA','AVAX','TRX','TON','ARB','OP','SEI','KAS']

def base_symbol(s): return str(s or '').upper().strip().split(':')[0].split('/')[0].replace('USDT','')
def db():
    os.makedirs(os.path.dirname(DB_PATH) or '.',exist_ok=True); c=sqlite3.connect(DB_PATH,timeout=20); c.row_factory=sqlite3.Row; c.execute('PRAGMA journal_mode=WAL'); return c
def q(sql,args=(),one=False):
    with lock:
        c=db()
        try:
            cur=c.execute(sql,args); rows=cur.fetchall(); c.commit(); return (rows[0] if rows else None) if one else rows
        finally:c.close()
def init_db():
    q('''CREATE TABLE IF NOT EXISTS positions(signal_id TEXT PRIMARY KEY,symbol TEXT,direction TEXT,entry REAL,sl REAL,tp1 REAL,tp2 REAL,tp3 REAL,stage TEXT,created REAL)''')
    q('''CREATE TABLE IF NOT EXISTS history(id INTEGER PRIMARY KEY AUTOINCREMENT,symbol TEXT,direction TEXT,outcome TEXT,pnl REAL,ts REAL)''')
def tg(msg,chat=None):
    target=chat or TELEGRAM_CHAT_ID
    if not TELEGRAM_BOT_TOKEN or not target:return False
    msg=str(msg).replace('&','&amp;').replace('<','&lt;').replace('>','&gt;')
    # Restore only the small set of tags authored by this bot.
    for tag in ('b','code'): msg=msg.replace('&lt;'+tag+'&gt;','<'+tag+'>').replace('&lt;/'+tag+'&gt;','</'+tag+'>')
    try:return sess.post(f'https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage',json={'chat_id':target,'text':msg,'parse_mode':'HTML','disable_web_page_preview':True},timeout=15).ok
    except Exception as e:log.warning('Telegram: %s',e); return False
def ex(fn,*a,**kw):
    with ex_lock:return fn(*a,**kw)
def ticker(sym,force=False):
    b=base_symbol(sym); now=time.time()
    if not force and b in ticker_cache and now-ticker_cache[b][0]<25:return ticker_cache[b][1]
    for s in (f'{b}/USDT:USDT',f'{b}/USDT'):
        try:
            t=ex(bingx.fetch_ticker,s); p=float(t.get('last') or t.get('close') or 0)
            info=t.get('info') or {}
            # BingX SWAP quoteVolume is 24h turnover in USDT (not base-coin units).
            v=t.get('quoteVolume')
            if v is None: v=info.get('quoteVolume') or info.get('turnover')
            data={'price':p,'volume':float(v) if v not in (None,'') else None}
            ticker_cache[b]=(now,data); return data
        except Exception:pass
    return {'price':0,'volume':None}
def candles(sym,tf,limit=260):
    b=base_symbol(sym); key=(b,tf,limit); now=time.time()
    if key in cache and now-cache[key][0]<45:return cache[key][1]
    for s in (f'{b}/USDT:USDT',f'{b}/USDT'):
        try:
            bars=ex(bingx.fetch_ohlcv,s,timeframe=tf,limit=limit)
            if bars and len(bars)>=20:cache[key]=(now,bars); return bars
        except Exception as e:log.debug('OHLCV %s %s %s',b,tf,e)
    return None
def orderbook(sym):
    b=base_symbol(sym)
    for s in (f'{b}/USDT:USDT',f'{b}/USDT'):
        try:
            ob=ex(bingx.fetch_order_book,s,limit=15)
            if ob.get('bids') and ob.get('asks'):return ob
        except Exception:pass
    return None
def markets():
    try:
        ms=ex(bingx.load_markets); out=[]
        for symbol,m in ms.items():
            if (m.get('swap') and m.get('active',True) and m.get('quote')=='USDT'
                    and m.get('settle')=='USDT' and m.get('base') and m.get('base') not in ('USDT','USDC')):
                out.append(symbol)
        # Rank using actual BingX 24h USDT turnover; retain priority contracts on top.
        try:
            all_tickers=ex(bingx.fetch_tickers, out)
            def turnover(sym):
                row=all_tickers.get(sym) or {}; info=row.get('info') or {}
                raw=row.get('quoteVolume')
                if raw is None: raw=info.get('quoteVolume') or info.get('turnover')
                try:return max(0.0,float(raw or 0))
                except Exception:return 0.0
            out.sort(key=lambda x:(0 if base_symbol(x) in PRIORITY else 1,-turnover(x),x))
        except Exception:
            out.sort(key=lambda x:(0 if base_symbol(x) in PRIORITY else 1,x))
        return out
    except Exception:
        return [f'{x}/USDT:USDT' for x in PRIORITY]
def btc_context():
    bars=candles('BTC','4h')
    if not bars:return None,None
    d=engine._closed_df(engine.prepare_dataframe(bars)); bias=engine._htf_bias_4h(d)
    bullish = True if bias=='LONG' else False if bias=='SHORT' else None
    return bullish,[float(x) for x in d.close.tolist()]
def fmt_usd(value):
    if value is None: return 'غير متاح'
    value=float(value)
    if value>=1_000_000: return f'{value/1_000_000:.2f}M USD'
    if value>=1_000: return f'{value/1_000:.1f}K USD'
    return f'{value:.0f} USD'

def analyze(sym,chat=None,manual=False,counts=None,btc=None):
    def reject(reason, stage='other', notify=None):
        if counts is not None:
            counts[stage]=counts.get(stage,0)+1
            counts['reasons'][reason]=counts['reasons'].get(reason,0)+1
        if manual and notify: tg(notify,chat)
        return False
    try:
        b=base_symbol(sym)
        if not b or not re.fullmatch(r'[A-Z0-9]{2,20}',b):
            return reject('رمز غير صالح','invalid', 'اكتب رمز عملة صحيح مثل BTC أو SOL أو ETH.')
        t=ticker(b); vol=t.get('volume'); live=float(t.get('price') or 0)
        if vol is None:
            return reject('حجم 24h غير متاح','volume_missing',f'{b}/USDT: حجم تداول 24 ساعة غير متاح من BingX؛ أوقفت التوصية احتياطياً.')
        if vol<MIN_LIQUIDITY_USD:
            return reject('سيولة أقل من 5M','liquidity_below_5m',f'🔎 <b>{b}/USDT — مستبعد</b>\nالسيولة 24h: <code>{fmt_usd(vol)}</code>\nالحد الأدنى: <code>{fmt_usd(MIN_LIQUIDITY_USD)}</code>\nالمصدر: BingX USDT Perpetual.')
        if vol<ENTRY_MIN_LIQUIDITY_USD:
            return reject('سيولة 5M-10M: مراقبة فقط','liquidity_watch',f'🔎 <b>{b}/USDT — مراقبة فقط</b>\nالسيولة 24h: <code>{fmt_usd(vol)}</code>\nلا تدخل قبل بلوغ <code>{fmt_usd(ENTRY_MIN_LIQUIDITY_USD)}</code>.')
        if counts is not None: counts['eligible_liquidity']=counts.get('eligible_liquidity',0)+1
        d1=candles(b,'1d',140); h4=candles(b,'4h',200); h1=candles(b,'1h',200); m15=candles(b,'15m',140)
        if not all((d1,h4,h1,m15)):
            return reject('بيانات فريمات ناقصة','data_missing',f'🔎 <b>{b}/USDT — لا توجد توصية</b>\nبيانات فريمات 1D/4H/1H/15M غير مكتملة.')
        if counts is not None: counts['mtf_analyzed']=counts.get('mtf_analyzed',0)+1
        ob=orderbook(b)
        bullish,closes=btc if btc is not None else btc_context()
        direction,closed_px,sig=engine.analyze_multi_timeframe(
            ohlcv_daily=d1,ohlcv_4h=h4,ohlcv_1h=h1,ohlcv_15m=m15,
            asset_type='crypto',btc_bullish=bullish,btc_closes=closes,
            order_book=ob,volume_24h_usd=vol)
        stats['scanned_pairs']+=1
        details=(sig or {}).get('details') or {}; score=int((sig or {}).get('score') or 0)
        if direction not in ('LONG','SHORT') or not sig:
            reason=(sig or {}).get('reason') or 'لم تكتمل شروط الدخول الفنية.'
            return reject(reason,'technical_rejected',f'🔎 <b>{b}/USDT — WAIT / لا توجد صفقة</b>\nالسعر: <code>{live:.10g}</code>\nالسيولة 24h: <code>{fmt_usd(vol)}</code>\nالسبب: {reason}\nالاستراتيجية: <code>{STRATEGY_NAME}</code>')
        min_score=BASE_MIN_SCORE if manual else AUTO_MIN_SCORE
        if score<min_score:
            return reject(f'الدرجة {score} أقل من {min_score}','score_rejected',f'🔎 <b>{b}/USDT — لا توجد صفقة</b>\nالتقييم: <code>{score}/100</code> والحد المطلوب: <code>{min_score}</code>.')
        risk=float(details.get('risk_pct') or 0)
        if risk<=0 or risk>MAX_STOP_PCT or len(sig.get('take_profits') or [])<3:
            return reject('وقف أو أهداف غير صالحة','risk_rejected',f'{b}: إلغاء الإشارة لأن الوقف أو الأهداف لا تحقق شروط إدارة المخاطر.')
        live=live or float(closed_px or 0); sl=float(sig['stop_loss']); entry=float(sig['entry_price']); tp=list(sig['take_profits'])
        if (direction=='LONG' and (live<=sl or live>=entry+(tp[0]-entry)*.85)) or (direction=='SHORT' and (live>=sl or live<=entry-(entry-tp[0])*.85)):
            return reject('السعر متأخر أو الإشارة أُبطلت','late_rejected',f'{b}: الإشارة أصبحت متأخرة أو تم إبطالها عند السعر الحالي؛ لا تطارد الدخول.')
        if not manual:
            if len(q('SELECT signal_id FROM positions'))>=MAX_POS:return reject('بلغ الحد الأقصى للصفقات المتابعة','positions_limit')
            if q('SELECT signal_id FROM positions WHERE symbol=?',(b,),one=True):return reject('هناك صفقة متابعة على العملة','already_tracked')
        key=f'{b}:{direction}'; now=time.time()
        if not manual and now-sent_cache.get(key,0)<COOLDOWN:return reject('فترة التهدئة لم تنتهِ','cooldown')
        d=10 if live<.0001 else 8 if live<.01 else 6 if live<1 else 4 if live<100 else 2
        fmt=lambda x:f'{float(x):.{d}f}'
        msg=(f'⚡ <b>{STRATEGY_TITLE} — {direction}</b>\n━━━━━━━━━━━━━━━━━━\n'
             f'💎 <b>{b}/USDT</b> | السعر: <code>{fmt(live)}</code>\n⭐ التقييم: <code>{score}/100</code>\n'
             f'💧 السيولة BingX 24h: <code>{fmt_usd(vol)}</code>\n🧭 <code>{details.get("regime","MTF")}</code>\n'
             f'📍 الدخول: <code>{fmt(sig["entry_low"])} - {fmt(sig["entry_high"])}</code>\n'
             f'🛑 الوقف: <code>{fmt(sl)}</code> ({risk:.2f}%)\n'
             f'🥇 TP1: <code>{fmt(tp[0])}</code>\n🥈 TP2: <code>{fmt(tp[1])}</code>\n🏆 TP3: <code>{fmt(tp[2])}</code>\n'
             f'⚖️ R:R: <code>{sig.get("rr_ratio")}</code>\n🧠 {sig.get("reason","")}')
        if tg(msg,chat):
            stats['signals_sent']+=1; sent_cache[key]=now
            q('INSERT OR REPLACE INTO positions VALUES(?,?,?,?,?,?,?,?,?,?)',(sig.get('signal_id') or uuid.uuid4().hex[:16],b,direction,entry,sl,*tp[:3],'NEW',now))
            if counts is not None: counts['TOTAL']+=1; counts[direction]+=1
            return True
        return reject('فشل إرسال رسالة تيليجرام','telegram_failed')
    except Exception as e:
        stats['errors']+=1; log.exception('Analyze %s: %s',sym,e)
        return reject('خطأ أثناء التحليل','exception',f'حدث خطأ أثناء تحليل {base_symbol(sym)}. راجع سجل Render.')

def monitor():
    for p in q('SELECT * FROM positions'):
        try:
            px=ticker(p['symbol'],True)['price']; side=p['direction']; entry=p['entry']; sl=p['sl']; a=p['stage']; action=None; newsl=sl
            if not px:continue
            if side=='LONG':
                if px<=sl:action='STOP'; pnl=(px-entry)/entry*100
                elif px>=p['tp3']:action='TP3'; pnl=(p['tp3']-entry)/entry*100
                elif px>=p['tp2'] and a in ('NEW','TP1'):action='TP2'; newsl=max(sl,p['tp1'])
                elif px>=p['tp1'] and a=='NEW':action='TP1'; newsl=max(sl,entry)
            else:
                if px>=sl:action='STOP'; pnl=(entry-px)/entry*100
                elif px<=p['tp3']:action='TP3'; pnl=(entry-p['tp3'])/entry*100
                elif px<=p['tp2'] and a in ('NEW','TP1'):action='TP2'; newsl=min(sl,p['tp1'])
                elif px<=p['tp1'] and a=='NEW':action='TP1'; newsl=min(sl,entry)
            if not action:continue
            tg(f'🛡️ {p["symbol"]} {side}: {action} | السعر {px:.8g} | الوقف {newsl:.8g}')
            if action in ('STOP','TP3'):
                result='WIN' if action=='TP3' or a in ('TP1','TP2') else 'LOSS'; pnl=locals().get('pnl',0)
                q('INSERT INTO history(symbol,direction,outcome,pnl,ts) VALUES(?,?,?,?,?)',(p['symbol'],side,result,pnl,time.time()))
                q('DELETE FROM positions WHERE signal_id=?',(p['signal_id'],))
            else:q('UPDATE positions SET sl=?,stage=? WHERE signal_id=?',(newsl,action,p['signal_id']))
        except Exception:log.exception('Monitor position')
def run_scan(chat=None):
    if not scan_lock.acquire(False):
        if chat:tg('يوجد فحص آخر قيد التشغيل.',chat)
        return
    try:
        monitor(); btc=btc_context(); all_syms=markets(); syms=all_syms[:MAX_MANUAL if chat else MAX_AUTO]
        counts={'TOTAL':0,'LONG':0,'SHORT':0,'reasons':{}}
        if chat:tg(f'بدأ فحص {len(syms)} عقد BingX USDT Perpetual — {STRATEGY_TITLE}',chat)
        for s in syms:
            if not chat and counts['TOTAL']>=3:break
            analyze(s,chat,chat is not None,counts,btc); time.sleep(.08)
        stats['last_scan']={'time':int(time.time()),'symbols_selected':len(syms),'mtf_analyzed':counts.get('mtf_analyzed',0),
            'eligible_liquidity':counts.get('eligible_liquidity',0),'signals':counts['TOTAL'],
            'rejections':dict(sorted(counts['reasons'].items(),key=lambda x:x[1],reverse=True)[:12])}
        if chat:
            top=sorted(counts['reasons'].items(),key=lambda x:x[1],reverse=True)[:7]
            reason_lines='\n'.join(f'• {k}: {v}' for k,v in top) or '• لا توجد حالات رفض مسجلة'
            tg(f'✅ <b>انتهى الفحص</b>\nالعقود المختارة: <code>{len(syms)}</code>\nاجتازت شرط سيولة الدخول 10M+: <code>{counts.get("eligible_liquidity",0)}</code>\nوصلت لتحليل MTF: <code>{counts.get("mtf_analyzed",0)}</code>\nالإشارات: <code>{counts["TOTAL"]}</code> (LONG {counts["LONG"]}/SHORT {counts["SHORT"]})\n<b>أكثر أسباب الاستبعاد:</b>\n{reason_lines}',chat)
        else:log.info('AUTO SCAN SUMMARY %s',stats['last_scan'])
    finally:scan_lock.release()

def scheduler():
    time.sleep(15)
    while True:
        try:
            if TELEGRAM_CHAT_ID:run_scan()
        except Exception:log.exception('Scheduler')
        time.sleep(max(60,SCAN_INTERVAL))
HELP=f'{STRATEGY_TITLE}\nأرسل رمز العملة للفحص.\n/scan فحص السوق\n/positions الصفقات المتابعة\n/stats سجل النتائج\n/health حالة البوت'
def handle(data):
    m=data.get('message') or data.get('edited_message') or {}; chat=m.get('chat',{}).get('id'); txt=(m.get('text') or '').strip()
    if not chat or not txt or (ALLOWED_CHAT_IDS and str(chat) not in ALLOWED_CHAT_IDS):return
    cmd=txt.split()[0].split('@')[0].lower()
    if cmd in ('/start','/help'):tg(HELP,chat)
    elif cmd=='/health':tg('🟢 BOT ONLINE — '+STRATEGY_TITLE,chat)
    elif cmd in ('/scan','/gainers'):threading.Thread(target=run_scan,args=(chat,),daemon=True).start()
    elif cmd=='/positions':
        ps=q('SELECT * FROM positions'); tg('\n'.join([f'{p["symbol"]} {p["direction"]} entry {p["entry"]} SL {p["sl"]} TP {p["tp1"]}/{p["tp2"]}/{p["tp3"]} [{p["stage"]}]' for p in ps]) or 'لا توجد صفقات متابعة.',chat)
    elif cmd=='/stats':
        hs=q('SELECT outcome,pnl FROM history ORDER BY id DESC LIMIT 100'); wins=sum(x['outcome']=='WIN' for x in hs); tg(f'آخر {len(hs)} صفقة | نجاح {wins} | خسارة {len(hs)-wins} | صافي {sum(x["pnl"] for x in hs):.2f}%',chat)
    elif cmd=='/clearpos':q('DELETE FROM positions'); tg('تم مسح الصفقات المتابعة.',chat)
    else:
        # Accept: BTC, $BTC, BTC/USDT, /analyze BTC, حلل SOL
        parts=txt.split()
        token=parts[-1] if len(parts)>1 and parts[0].lower() in ('حلل','تحليل','analyze','/analyze') else parts[0]
        token=token.replace('$','').strip().upper()
        analyze(token,chat,True)
@app.route('/')
def index():return jsonify({'status':'running','strategy':STRATEGY_NAME,'strategy_title':STRATEGY_TITLE,'timeframes':['1d','4h','1h','15m'],'min_score':AUTO_MIN_SCORE,'scan_interval_seconds':SCAN_INTERVAL,'stats':stats,'liquidity_rules':{'scan_min_usd':MIN_LIQUIDITY_USD,'entry_min_usd':ENTRY_MIN_LIQUIDITY_USD,'preferred_usd':PREFERRED_LIQUIDITY_USD}})
@app.route('/health')
def health():return 'OK',200
@app.route('/tg-webhook',methods=['POST'])
def webhook():
    data=request.get_json(silent=True) or {}; uid=data.get('update_id')
    if uid is not None:
        if uid in seen:return 'OK',200
        seen.append(uid)
    threading.Thread(target=handle,args=(data,),daemon=True).start(); return 'OK',200

def bootstrap():
    init_db()
    if TELEGRAM_BOT_TOKEN and WEBHOOK_URL:
        threading.Thread(target=lambda: sess.post(f'https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/setWebhook',json={'url':WEBHOOK_URL+'/tg-webhook','drop_pending_updates':False},timeout=15),daemon=True).start()
    # Single process recommended: one Gunicorn worker to avoid duplicate schedulers.
    if os.getenv('DISABLE_SCHEDULER','0')!='1':threading.Thread(target=scheduler,daemon=True).start()
bootstrap()
if __name__=='__main__':app.run(host='0.0.0.0',port=int(os.getenv('PORT','5000')),threaded=True)
