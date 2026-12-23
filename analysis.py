import math, uuid
from typing import Any, Dict, List, Optional, Tuple
import pandas as pd

class StrategyEngine:
    """MY EXPERT MTF swing signal engine. Signal-only; never submits orders."""
    def __init__(self, capital=10000.0, risk_per_trade=.015, min_score=80,
                 max_stop_pct=6.5, auto_min_score=80, max_auto_risk_pct=6.5,
                 allow_counter_trend=False, min_adx=18, min_rvol=1.0,
                 max_24h_chase_pct=80, min_liquidity_usd=5e6,
                 entry_min_liquidity_usd=10e6, preferred_liquidity_usd=20e6,
                 max_spread_pct=.25):
        self.capital=max(float(capital or 10000),100)
        r=float(risk_per_trade or .015); self.default_risk_pct=r/100 if r>1 else r
        self.max_stop_pct=float(max_stop_pct or 6.5); self.max_auto_risk_pct=float(max_auto_risk_pct or 6.5)
        self.min_score=int(min_score or 80); self.auto_min_score=int(auto_min_score or 80)
        self.allow_counter_trend=bool(allow_counter_trend); self.min_adx=float(min_adx or 18)
        self.min_rvol=float(min_rvol or 1); self.max_24h_chase_pct=float(max_24h_chase_pct or 80)
        self.min_liquidity_usd=float(min_liquidity_usd or 5e6)
        self.entry_min_liquidity_usd=float(entry_min_liquidity_usd or 10e6)
        self.preferred_liquidity_usd=float(preferred_liquidity_usd or 20e6)
        self.max_spread_pct=float(max_spread_pct or .25)

    def prepare_dataframe(self, bars):
        cols=['ts','open','high','low','close','volume']
        if isinstance(bars,pd.DataFrame):
            d=bars.copy()
            if not set(cols).issubset(d.columns): return pd.DataFrame(columns=cols)
            return d[cols].apply(pd.to_numeric,errors='coerce').dropna().sort_values('ts').drop_duplicates('ts').reset_index(drop=True)
        rows=[]
        for b in bars or []:
            try:
                if len(b)<6: continue
                x=list(map(float,b[:6]))
                if not all(math.isfinite(z) for z in x) or min(x[1:5])<=0: continue
                rows.append([x[0],x[1],max(x[2],x[1],x[4]),min(x[3],x[1],x[4]),x[4],max(0,x[5])])
            except Exception: continue
        return pd.DataFrame(rows,columns=cols).sort_values('ts').drop_duplicates('ts').reset_index(drop=True) if rows else pd.DataFrame(columns=cols)

    def _closed_df(self, df):
        return df.iloc[:-1].copy().reset_index(drop=True) if df is not None and len(df)>1 else (df.copy() if df is not None else pd.DataFrame())
    def _ema(self,s,n): return s.ewm(span=n,adjust=False).mean()
    def _htf_bias_4h(self,df):
        if df is None or len(df)<55:return 'UNKNOWN'
        c=df.close.astype(float); e=self._ema(c,50).iloc[-1]
        return 'LONG' if c.iloc[-1]>e*1.003 else 'SHORT' if c.iloc[-1]<e*.997 else 'NEUTRAL'
    def _rolling_vwap(self,df,window=30):
        q=df.tail(window); v=q.volume.astype(float); tp=(q.high+q.low+q.close)/3
        return float((tp*v).sum()/v.sum()) if v.sum()>0 else float(tp.iloc[-1])
    def _orderbook(self,ob,side):
        try:
            bids=ob['bids'][:10]; asks=ob['asks'][:10]
            bd=sum(float(p)*float(q) for p,q,*_ in bids); ad=sum(float(p)*float(q) for p,q,*_ in asks)
            if not bids or not asks or bd+ad<50000:return False,'دفتر أوامر ضعيف'
            bb=float(bids[0][0]); ba=float(asks[0][0]); spread=(ba-bb)/bb*100
            if spread<0 or spread>self.max_spread_pct:return False,f'Spread {spread:.2f}% مرتفع'
            ratio=bd/max(ad,1e-9) if side=='LONG' else ad/max(bd,1e-9)
            return ratio>=.95,f'OB ratio {ratio:.2f}'
        except Exception:return False,'بيانات دفتر الأوامر غير متاحة'
    def _wait(self,px,why,regime='MTF'):
        return 'WAIT',float(px or 0),{'direction':'WAIT','score':0,'reason':why,'reasons':[why],'details':{'quality':'WEAK','regime':regime,'risk_pct':0,'reasons':[why]}}

    def analyze_multi_timeframe(self, ohlcv_daily=None, ohlcv_4h=None, ohlcv_1h=None,
        ohlcv_15m=None, ohlcv_5m=None, asset_type='crypto', btc_bullish=None,
        btc_closes=None, funding_rate=None, oi_change_pct=None, order_book=None,
        change_24h_pct=None, volume_24h_usd=None):
        if str(asset_type).lower()!='crypto': return self._wait(0,'الأصل ليس عقد كريبتو USDT مؤهل')
        if volume_24h_usd is None: return self._wait(0,'حجم تداول 24 ساعة غير متاح؛ لا يمكن إثبات السيولة')
        try: vol=float(volume_24h_usd)
        except Exception:return self._wait(0,'بيانات السيولة غير صالحة')
        if not math.isfinite(vol) or vol<self.min_liquidity_usd:return self._wait(0,f'مستبعد: سيولة أقل من {self.min_liquidity_usd/1e6:.0f}M USD')
        if vol<self.entry_min_liquidity_usd:
            return self._wait(0,'سيولة 5M-10M: مراقبة فقط؛ لا تدخل قبل بلوغ 10M USD')
        frames={k:self._closed_df(self.prepare_dataframe(v)) for k,v in [('1D',ohlcv_daily),('4H',ohlcv_4h),('1H',ohlcv_1h),('15M',ohlcv_15m)]}
        need={'1D':60,'4H':60,'1H':50,'15M':35}
        for k,n in need.items():
            if len(frames[k])<n:return self._wait(float(frames['4H'].close.iloc[-1]) if len(frames['4H']) else 0,f'بيانات {k} غير كافية ({len(frames[k])}/{n})')
        d,h4,h1,m15=[frames[k] for k in ('1D','4H','1H','15M')]
        px=float(h4.close.iloc[-1]); reasons=[]; score=0
        # 1D directional bias: preserve the higher-timeframe trend filter.
        dc=d.close.astype(float); de20=float(self._ema(dc,20).iloc[-1]); de50=float(self._ema(dc,50).iloc[-1])
        daily='LONG' if dc.iloc[-1]>de20 and de20>de50 else 'SHORT' if dc.iloc[-1]<de20 and de20<de50 else 'NEUTRAL'
        if daily=='NEUTRAL':return self._wait(px,'اتجاه 1D غير واضح؛ لا يوجد انحياز رئيسي')
        side=daily; score+=20; reasons.append(f'1D bias {daily} (+20)')
        # 4H alignment has a small tolerance to avoid rejecting ordinary pullbacks.
        c=h4.close.astype(float); o=h4.open.astype(float); hi=h4.high.astype(float); lo=h4.low.astype(float)
        ema=float(self._ema(c,50).iloc[-1]); vwap=self._rolling_vwap(h4,30)
        aligned=(px>ema*.985 and px>vwap*.985) if side=='LONG' else (px<ema*1.015 and px<vwap*1.015)
        if not aligned:return self._wait(px,f'4H لا يؤكد اتجاه {side} بالنسبة إلى EMA50/VWAP',f'1D:{daily} EMA50:{ema:.6g} VWAP:{vwap:.6g}')
        score+=15; reasons.append('4H EMA50/VWAP alignment (+15)')
        # A valid sweep may occur in any of the latest 6 CLOSED 4H candles.
        sweep_found=False; sweep_low=None; sweep_high=None
        for i in range(max(20,len(h4)-6),len(h4)):
            prev_lo=float(lo.iloc[max(0,i-20):i].min()); prev_hi=float(hi.iloc[max(0,i-20):i].max())
            cl=float(c.iloc[i]); low_i=float(lo.iloc[i]); high_i=float(hi.iloc[i])
            if side=='LONG' and low_i<prev_lo and cl>prev_lo:
                sweep_found=True; sweep_low=low_i; sweep_high=high_i
            elif side=='SHORT' and high_i>prev_hi and cl<prev_hi:
                sweep_found=True; sweep_low=low_i; sweep_high=high_i
        if not sweep_found:return self._wait(px,'لم يظهر سحب سيولة 4H مؤكد خلال آخر 6 شمعات مغلقة')
        score+=20; reasons.append('4H liquidity sweep + reclaim (+20)')
        # BOS can be confirmed in any of the latest 4 CLOSED 1H candles.
        x=h1; hc=x.close.astype(float); hh=x.high.astype(float); hl=x.low.astype(float); bos_found=False
        for i in range(max(12,len(x)-4),len(x)):
            ref_hi=float(hh.iloc[max(0,i-12):i].max()); ref_lo=float(hl.iloc[max(0,i-12):i].min())
            if (side=='LONG' and float(hc.iloc[i])>ref_hi) or (side=='SHORT' and float(hc.iloc[i])<ref_lo):
                bos_found=True
        if not bos_found:return self._wait(px,'لم يتأكد BOS/CHoCH على 1H خلال آخر 4 شمعات مغلقة')
        score+=20; reasons.append('1H BOS confirmation (+20)')
        # 15m pullback: permit a retest of EMA20 or recent broken micro-structure.
        mc=m15.close.astype(float); mo=m15.open.astype(float); mh=m15.high.astype(float); ml=m15.low.astype(float)
        ema15=float(self._ema(mc,20).iloc[-1]); recent_range=max(float(mh.iloc[-8:].max()-ml.iloc[-8:].min()),px*.001)
        candle_ok=(mc.iloc[-1]>mo.iloc[-1] and mc.iloc[-1]>=ema15) if side=='LONG' else (mc.iloc[-1]<mo.iloc[-1] and mc.iloc[-1]<=ema15)
        if side=='LONG': retest=float(ml.iloc[-4:].min())<=ema15+recent_range*.35 and float(mc.iloc[-1])>ema15
        else: retest=float(mh.iloc[-4:].max())>=ema15-recent_range*.35 and float(mc.iloc[-1])<ema15
        if not (candle_ok and retest):return self._wait(px,'انتظار إعادة اختبار وتأكيد شمعة 15M؛ لا مطاردة للسعر')
        score+=15; reasons.append('15M retest + directional close (+15)')
        # RVOL is a confirmation, not an independent hard blocker unless extremely weak.
        avg=float(h4.volume.iloc[-21:-1].mean()); rv=float(h4.volume.iloc[-1])/max(avg,1e-12)
        if rv<0.65:return self._wait(px,f'حجم 4H ضعيف جدًا: RVOL {rv:.2f} أقل من 0.65')
        if rv>=0.85: score+=5; reasons.append(f'4H RVOL {rv:.2f} (+5)')
        else: reasons.append(f'4H RVOL {rv:.2f} (بدون نقاط إضافية)')
        ob_ok,ob_note=self._orderbook(order_book,side)
        if not ob_ok:return self._wait(px,ob_note)
        score+=5; reasons.append(f'{ob_note} (+5)')
        if vol>=self.preferred_liquidity_usd:score+=5; reasons.append('Liquidity >=20M (+5)')
        else: reasons.append(f'Liquidity {vol/1e6:.1f}M (eligible >=10M)')
        if btc_bullish is not None and ((side=='LONG' and not btc_bullish) or (side=='SHORT' and btc_bullish)):
            score-=5; reasons.append('BTC context counter-direction (-5)')
        score=min(100,max(0,score))
        if score<self.min_score:return self._wait(px,f'الدرجة {score} أقل من الحد المطلوب {self.min_score}/100')
        # Structural invalidation anchored beyond the recent sweep; reject wide stops.
        if side=='LONG':
            structure=min(float(sweep_low),float(hl.iloc[-8:].min())); sl=structure-px*.002
            risk=(px-sl)/px*100
            if sl>=px or risk<=0 or risk>self.max_stop_pct:return self._wait(px,f'وقف هيكلي غير صالح أو واسع ({risk:.2f}%)')
            r=px-sl; tp1=px+r; tp2=px+2*r; tp3=px+3*r; rr=(tp2-px)/r
        else:
            structure=max(float(sweep_high),float(hh.iloc[-8:].max())); sl=structure+px*.002
            risk=(sl-px)/px*100
            if sl<=px or risk<=0 or risk>self.max_stop_pct:return self._wait(px,f'وقف هيكلي غير صالح أو واسع ({risk:.2f}%)')
            r=sl-px; tp1=px-r; tp2=px-2*r; tp3=px-3*r; rr=(px-tp2)/r
        if rr<2:return self._wait(px,'العائد إلى المخاطرة عند TP2 أقل من 1:2')
        if min(tp1,tp2,tp3)<=0:return self._wait(px,'حساب الأهداف غير صالح')
        zone_pad=px*.0025; entry_low=px-zone_pad; entry_high=px+zone_pad
        summary=f'MTF {side} | 1D trend + recent 4H sweep + recent 1H BOS + 15M retest | {ob_note}'
        payload={'signal_id':uuid.uuid4().hex[:16],'direction':side,'score':score,'setup_type':'MTF_SWING_SWEEP_BOS_RETEST','timeframe':'1D/4H/1H/15M','entry_low':round(entry_low,10),'entry_high':round(entry_high,10),'entry_price':round(px,10),'stop_loss':round(sl,10),'take_profits':[round(tp1,10),round(tp2,10),round(tp3,10)],'rr_ratio':f'1 : {rr:.2f}','reason':summary,'reasons':reasons,'details':{'quality':'STRONG' if score>=90 else 'GOOD','regime':f'1D:{daily} | 4H:EMA50/VWAP aligned | {vol/1e6:.1f}M','risk_pct':round(risk,2),'reasons':reasons,'rvol':round(rv,2),'liquidity_usd':vol}}
        return side,px,payload

    def calculate_risk_management(self, *args, **kwargs):
        # Compatibility shim for integrations that call the legacy method.
        return {'capital':self.capital,'risk_pct':self.default_risk_pct*100,'max_stop_pct':self.max_stop_pct}
