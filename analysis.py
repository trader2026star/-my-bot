import math, uuid
from typing import Any, Dict, List, Optional, Tuple
import pandas as pd


class StrategyEngine:
    """MY EXPERT MTF swing signal engine. Signal-only; never submits orders."""

    def __init__(
        self,
        capital=10000.0,
        risk_per_trade=0.015,
        min_score=80,
        max_stop_pct=6.5,
        auto_min_score=80,
        max_auto_risk_pct=6.5,
        allow_counter_trend=True,
        counter_trend_min_score=85,
        sweep_lookback_4h=14,
        bos_lookback_1h=7,
        min_adx=18,
        min_rvol=1.0,
        max_24h_chase_pct=80,
        min_liquidity_usd=5e6,
        entry_min_liquidity_usd=10e6,
        preferred_liquidity_usd=20e6,
        max_spread_pct=0.25,
    ):
        self.capital = max(float(capital or 10000), 100)
        r = float(risk_per_trade or 0.015)
        self.default_risk_pct = r / 100 if r > 1 else r
        self.max_stop_pct = float(max_stop_pct or 6.5)
        self.max_auto_risk_pct = float(max_auto_risk_pct or 6.5)
        self.min_score = int(min_score or 80)
        self.auto_min_score = int(auto_min_score or 80)
        self.allow_counter_trend = bool(allow_counter_trend)
        self.counter_trend_min_score = int(counter_trend_min_score or 85)
        self.sweep_lookback_4h = max(8, int(sweep_lookback_4h or 14))
        self.bos_lookback_1h = max(5, int(bos_lookback_1h or 7))
        self.min_adx = float(min_adx or 18)
        self.min_rvol = float(min_rvol or 1)
        self.max_24h_chase_pct = float(max_24h_chase_pct or 80)
        self.min_liquidity_usd = float(min_liquidity_usd or 0)
        self.entry_min_liquidity_usd = float(entry_min_liquidity_usd or 0)
        self.preferred_liquidity_usd = float(preferred_liquidity_usd or 20e6)
        self.max_spread_pct = float(max_spread_pct or 0.25)

    def prepare_dataframe(self, bars):
        cols = ['ts', 'open', 'high', 'low', 'close', 'volume']
        if isinstance(bars, pd.DataFrame):
            d = bars.copy()
            if not set(cols).issubset(d.columns):
                return pd.DataFrame(columns=cols)
            return (
                d[cols]
                .apply(pd.to_numeric, errors='coerce')
                .dropna()
                .sort_values('ts')
                .drop_duplicates('ts')
                .reset_index(drop=True)
            )
        rows = []
        for b in bars or []:
            try:
                if len(b) < 6:
                    continue
                x = list(map(float, b[:6]))
                if not all(math.isfinite(z) for z in x) or min(x[1:5]) <= 0:
                    continue
                rows.append([x[0], x[1], max(x[2], x[1], x[4]), min(x[3], x[1], x[4]), x[4], max(0, x[5])])
            except Exception:
                continue
        return (
            pd.DataFrame(rows, columns=cols)
            .sort_values('ts')
            .drop_duplicates('ts')
            .reset_index(drop=True)
            if rows
            else pd.DataFrame(columns=cols)
        )

    def _closed_df(self, df):
        return (
            df.iloc[:-1].copy().reset_index(drop=True)
            if df is not None and len(df) > 1
            else (df.copy() if df is not None else pd.DataFrame())
        )

    def _ema(self, s, n):
        return s.ewm(span=n, adjust=False).mean()

    def _htf_bias_4h(self, df):
        if df is None or len(df) < 55:
            return 'UNKNOWN'
        c = df.close.astype(float)
        e = self._ema(c, 50).iloc[-1]
        return 'LONG' if c.iloc[-1] > e * 1.003 else 'SHORT' if c.iloc[-1] < e * 0.997 else 'NEUTRAL'

    def _rolling_vwap(self, df, window=30):
        q = df.tail(window)
        v = q.volume.astype(float)
        tp = (q.high + q.low + q.close) / 3
        return float((tp * v).sum() / v.sum()) if v.sum() > 0 else float(tp.iloc[-1])

    def _orderbook(self, ob, side):
        try:
            bids = ob['bids'][:10]
            asks = ob['asks'][:10]
            bd = sum(float(p) * float(q) for p, q, *_ in bids)
            ad = sum(float(p) * float(q) for p, q, *_ in asks)
            if not bids or not asks or bd + ad < 50000:
                return False, 'دفتر أوامر ضعيف'
            bb = float(bids[0][0])
            ba = float(asks[0][0])
            spread = (ba - bb) / bb * 100
            if spread < 0 or spread > self.max_spread_pct:
                return False, f'Spread {spread:.2f}% مرتفع'
            ratio = bd / max(ad, 1e-9) if side == 'LONG' else ad / max(bd, 1e-9)
            return ratio >= 0.95, f'OB ratio {ratio:.2f}'
        except Exception:
            return False, 'بيانات دفتر الأوامر غير متاحة'

    def _wait(self, px, why, regime='MTF', diag=None):
        return (
            'WAIT',
            float(px or 0),
            {
                'direction': 'WAIT',
                'score': 0,
                'reason': why,
                'reasons': [why],
                'diag': diag or {},
                'details': {'quality': 'WEAK', 'regime': regime, 'risk_pct': 0, 'reasons': [why]},
            },
        )

    def analyze_multi_timeframe(
        self,
        ohlcv_daily=None,
        ohlcv_4h=None,
        ohlcv_1h=None,
        ohlcv_15m=None,
        ohlcv_5m=None,
        asset_type='crypto',
        btc_bullish=None,
        btc_closes=None,
        funding_rate=None,
        oi_change_pct=None,
        order_book=None,
        change_24h_pct=None,
        volume_24h_usd=None,
    ):
        diag = {'retest_15m_pass': False, 'rvol_4h_pass': False}
        if str(asset_type).lower() != 'crypto':
            return self._wait(0, 'الأصل ليس عقد كريبتو USDT مؤهل', diag=diag)
        if volume_24h_usd is None:
            return self._wait(0, 'حجم تداول 24 ساعة غير متاح؛ لا يمكن إثبات السيولة', diag=diag)
        try:
            vol = float(volume_24h_usd)
        except Exception:
            return self._wait(0, 'بيانات السيولة غير صالحة', diag=diag)
        if not math.isfinite(vol) or vol < self.min_liquidity_usd:
            return self._wait(0, f'مستبعد: سيولة أقل من {self.min_liquidity_usd/1e6:.1f}M USD', diag=diag)

        frames = {
            k: self._closed_df(self.prepare_dataframe(v))
            for k, v in [('1D', ohlcv_daily), ('4H', ohlcv_4h), ('1H', ohlcv_1h), ('15M', ohlcv_15m)]
        }
        need = {'1D': 60, '4H': 60, '1H': 50, '15M': 35}
        for k, n in need.items():
            if len(frames[k]) < n:
                return self._wait(
                    float(frames['4H'].close.iloc[-1]) if len(frames['4H']) else 0,
                    f'بيانات {k} غير كافية ({len(frames[k])}/{n})',
                    diag=diag,
                )

        d, h4, h1, m15 = [frames[k] for k in ('1D', '4H', '1H', '15M')]
        px = float(h4.close.iloc[-1])
        reasons = []
        score = 0

        dc = d.close.astype(float)
        de20 = float(self._ema(dc, 20).iloc[-1])
        de50 = float(self._ema(dc, 50).iloc[-1])
        daily = 'LONG' if dc.iloc[-1] > de20 and de20 > de50 else 'SHORT' if dc.iloc[-1] < de20 and de20 < de50 else 'NEUTRAL'

        c = h4.close.astype(float)
        hi = h4.high.astype(float)
        lo = h4.low.astype(float)
        ema = float(self._ema(c, 50).iloc[-1])
        vwap = self._rolling_vwap(h4, 30)
        h4_bias = 'LONG' if px > ema and px > vwap else 'SHORT' if px < ema and px < vwap else 'NEUTRAL'
        side = h4_bias if h4_bias in ('LONG', 'SHORT') else daily
        if side not in ('LONG', 'SHORT'):
            return self._wait(px, 'اتجاه 1D و4H محايد؛ لا يوجد انحياز قابل للتداول', diag=diag)

        counter_trend = daily in ('LONG', 'SHORT') and side != daily
        if counter_trend and not self.allow_counter_trend:
            return self._wait(px, 'اتجاه 4H عكس 1D؛ تداول الانعكاس غير مفعّل', diag=diag)
        score += 20 if daily == side else 5 if daily == 'NEUTRAL' else 0
        reasons.append(f'1D bias {daily}; execution side {side}' + (' (COUNTER-TREND)' if counter_trend else ''))

        if side == 'LONG' and not (px > ema and px > vwap):
            return self._wait(px, '4H لا يؤكد اتجاه LONG بالنسبة إلى EMA50/VWAP', f'1D:{daily} EMA50:{ema:.6g} VWAP:{vwap:.6g}', diag=diag)
        if side == 'SHORT' and not (px < ema and px < vwap):
            return self._wait(px, '4H لا يؤكد اتجاه SHORT بالنسبة إلى EMA50/VWAP', f'1D:{daily} EMA50:{ema:.6g} VWAP:{vwap:.6g}', diag=diag)
        score += 15
        reasons.append('4H EMA50/VWAP alignment')

        swept = False
        sweep_idx = None
        start_j = max(19, len(h4) - self.sweep_lookback_4h)
        for j in range(len(h4) - 1, start_j - 1, -1):
            prior_l = float(lo.iloc[max(0, j - 20) : j].min())
            prior_h = float(hi.iloc[max(0, j - 20) : j].max())
            cl = float(c.iloc[j])
            lw = float(lo.iloc[j])
            hhj = float(hi.iloc[j])
            ok = (lw < prior_l and cl > prior_l) if side == 'LONG' else (hhj > prior_h and cl < prior_h)
            if ok:
                swept = True
                sweep_idx = j
                break
        prior_low = float(lo.iloc[-22:-2].min())
        prior_high = float(hi.iloc[-22:-2].max())
        last_low = float(lo.iloc[-1])
        last_high = float(hi.iloc[-1])
        if not swept:
            return self._wait(px, f'لم يظهر سحب سيولة 4H مؤكد خلال آخر {self.sweep_lookback_4h} شمعات مغلقة', diag=diag)
        score += 20
        reasons.append(f'4H liquidity sweep + reclaim (closed candle {len(h4)-1-sweep_idx} bars ago)')

        x = h1
        hc = x.close.astype(float)
        hh = x.high.astype(float)
        hl = x.low.astype(float)
        win_end = -2 if len(hh) > self.bos_lookback_1h + 2 else -1
        win_start = -(self.bos_lookback_1h + 2)
        ref_hi = float(hh.iloc[win_start:win_end].max())
        ref_lo = float(hl.iloc[win_start:win_end].min())
        bos = (float(hc.iloc[-1]) > ref_hi) if side == 'LONG' else (float(hc.iloc[-1]) < ref_lo)
        if not bos:
            return self._wait(px, f'لم يتأكد BOS/CHoCH على 1H خلال آخر {self.bos_lookback_1h} شمعات مغلقة', diag=diag)
        score += 20
        reasons.append(f'1H BOS confirmation ({self.bos_lookback_1h}-bar structure window)')
        bos_strength = (
            (float(hc.iloc[-1]) - ref_hi) / max(px, 1e-12) * 100
            if side == 'LONG'
            else (ref_lo - float(hc.iloc[-1])) / max(px, 1e-12) * 100
        )
        if bos_strength >= 0.15:
            score += 3
            reasons.append(f'Strong 1H BOS displacement {bos_strength:.2f}% (+3)')

        # 15m retest / rejection (relaxed window to catch valid swing pullbacks)
        mc = m15.close.astype(float)
        mo = m15.open.astype(float)
        mh = m15.high.astype(float)
        ml = m15.low.astype(float)
        ema15 = float(self._ema(mc, 20).iloc[-1])
        recent_range = max(float(mh.iloc[-8:-1].max() - ml.iloc[-8:-1].min()), px * 0.001)
        if side == 'LONG':
            candle_ok = float(mc.iloc[-1]) >= ema15 * 0.996
            retest = (
                float(ml.iloc[-5:].min()) <= ema15 + recent_range * 0.40
                and float(mc.iloc[-1]) >= ema15 * 0.996
            )
        else:
            candle_ok = float(mc.iloc[-1]) <= ema15 * 1.004
            retest = (
                float(mh.iloc[-5:].max()) >= ema15 - recent_range * 0.40
                and float(mc.iloc[-1]) <= ema15 * 1.004
            )
        if not (candle_ok and retest):
            return self._wait(px, 'انتظار إعادة اختبار وتأكيد شمعة 15M', diag=diag)
        diag['retest_15m_pass'] = True
        score += 15
        reasons.append('15M retest + directional alignment')

        body_strength = abs(float(mc.iloc[-1]) - float(mo.iloc[-1])) / max(px, 1e-12) * 100
        if body_strength >= 0.20:
            score += 2
            reasons.append(f'Strong 15M candle body {body_strength:.2f}% (+2)')
        if counter_trend:
            score += 10
            reasons.append('Strong counter-trend confirmation bonus (+10)')

        avg = float(h4.volume.iloc[-21:-1].mean())
        rv = float(h4.volume.iloc[-1]) / max(avg, 1e-12)
        if rv < self.min_rvol:
            return self._wait(px, f'حجم 4H ضعيف: RVOL {rv:.2f}', diag=diag)
        diag['rvol_4h_pass'] = True
        score += 5
        reasons.append(f'4H RVOL {rv:.2f}')

        ob_ok, ob_note = self._orderbook(order_book, side)
        if ob_ok:
            score += 5
            reasons.append('Order-book supportive: ' + ob_note)
        else:
            reasons.append('Order-book unavailable/neutral; not used as an entry veto (' + ob_note + ')')

        if vol >= self.preferred_liquidity_usd:
            score += 5
        elif self.entry_min_liquidity_usd > 0 and vol < self.entry_min_liquidity_usd:
            return self._wait(px, f'سيولة أقل من حد الدخول ({self.entry_min_liquidity_usd/1e6:.1f}M): مراقبة فقط', diag=diag)
        reasons.append(f'24h quote volume {vol/1e6:.1f}M USD')

        if btc_bullish is not None and ((side == 'LONG' and not btc_bullish) or (side == 'SHORT' and btc_bullish)):
            score -= 5
            reasons.append('BTC context counter-direction (-5)')

        score = min(100, max(0, score))
        required_score = max(self.min_score, self.counter_trend_min_score) if counter_trend else self.min_score
        if score < required_score:
            return self._wait(
                px,
                f'الدرجة {score} أقل من الحد المطلوب {required_score}' + (' للانعكاس عكس 1D' if counter_trend else ''),
                diag=diag,
            )

        if side == 'LONG':
            structure = min(prior_low, last_low, float(hl.iloc[-8:].min()))
            sl = structure - px * 0.002
            risk = (px - sl) / px * 100
            if sl >= px or risk <= 0 or risk > self.max_stop_pct:
                return self._wait(px, f'وقف هيكلي غير صالح أو واسع ({risk:.2f}%)', diag=diag)
            r = px - sl
            tp1 = px + r * 1.0
            tp2 = px + r * 2.0
            tp3 = max(float(hh.iloc[-30:-1].max()), px + r * 3.0)
            if tp3 <= tp2:
                tp3 = px + r * 3.0
            rr = (tp2 - px) / r
        else:
            structure = max(prior_high, last_high, float(hh.iloc[-8:].max()))
            sl = structure + px * 0.002
            risk = (sl - px) / px * 100
            if sl <= px or risk <= 0 or risk > self.max_stop_pct:
                return self._wait(px, f'وقف هيكلي غير صالح أو واسع ({risk:.2f}%)', diag=diag)
            r = sl - px
            tp1 = px - r
            tp2 = px - r * 2.0
            tp3 = min(float(hl.iloc[-30:-1].min()), px - r * 3.0)
            if tp3 >= tp2:
                tp3 = px - r * 3.0
            rr = (px - tp2) / r

        if rr < 2:
            return self._wait(px, 'العائد إلى المخاطرة عند TP2 أقل من 1:2', diag=diag)
        if min(tp1, tp2, tp3) <= 0:
            return self._wait(px, 'حساب الأهداف غير صالح', diag=diag)

        zone_pad = px * 0.003
        entry_low = px - zone_pad
        entry_high = px + zone_pad
        summary = (
            f'MTF {side} | 1D:{daily} + 4H sweep + 1H BOS + 15M retest'
            + (' | STRONG COUNTER-TREND' if counter_trend else '')
            + f' | {ob_note}'
        )
        payload = {
            'signal_id': uuid.uuid4().hex[:16],
            'direction': side,
            'score': score,
            'setup_type': 'MTF_SWING_SWEEP_BOS_RETEST',
            'timeframe': '1D/4H/1H/15M',
            'entry_low': round(entry_low, 10),
            'entry_high': round(entry_high, 10),
            'entry_price': round(px, 10),
            'stop_loss': round(sl, 10),
            'take_profits': [round(tp1, 10), round(tp2, 10), round(tp3, 10)],
            'rr_ratio': f'1 : {rr:.2f}',
            'reason': summary,
            'reasons': reasons,
            'diag': diag,
            'details': {
                'quality': 'STRONG' if score >= 90 else 'GOOD',
                'regime': f'1D:{daily} | 4H:{side} EMA50/VWAP aligned'
                + (' | COUNTER-TREND' if counter_trend else '')
                + f' | {vol/1e6:.1f}M',
                'risk_pct': round(risk, 2),
                'reasons': reasons,
                'rvol': round(rv, 2),
                'liquidity_usd': vol,
            },
        }
        return side, px, payload

    def calculate_risk_management(self, *args, **kwargs):
        return {
            'capital': self.capital,
            'risk_pct': self.default_risk_pct * 100,
            'max_stop_pct': self.max_stop_pct,
        }
