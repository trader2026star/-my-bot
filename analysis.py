"""MY EXPERT Fibonacci Swing signal engine. Signal-only; never submits orders."""
import logging, math, uuid
from typing import Any, Dict, List, Optional, Tuple
import numpy as np
import pandas as pd

log = logging.getLogger('MtfProEngine')

class StrategyEngine:
    def __init__(self, capital=10000.0, risk_per_trade=0.015, min_score=70,
                 max_stop_pct=6.5, auto_min_score=70, max_auto_risk_pct=2.0,
                 allow_counter_trend=False, min_adx=16.0, min_rvol=1.0,
                 min_liquidity_usd=1_000_000, entry_min_liquidity_usd=3_000_000,
                 preferred_liquidity_usd=8_000_000, **kwargs):
        self.capital = max(float(capital or 10000), 100)
        r = float(risk_per_trade or .015)
        self.default_risk_pct = min(max(r / 100 if r > 1 else r, .001), .02)
        cap = float(max_auto_risk_pct or 2)
        self.max_risk_cap_pct = min(max(cap / 100 if cap > 1 else cap, .001), .02)
        self.risk_per_trade = self.default_risk_pct
        self.min_score = max(60, min(100, int(min_score or 70)))
        self.auto_min_score = max(60, min(100, int(auto_min_score or 70)))
        self.max_stop_pct = min(max(float(max_stop_pct or 6.5), .3), 12)
        self.allow_counter_trend = bool(allow_counter_trend)
        self.min_adx = float(min_adx)
        self.min_rvol = float(min_rvol)
        self.min_volume_24h_usd = float(min_liquidity_usd)
        self.entry_min_liquidity_usd = float(entry_min_liquidity_usd)
        self.preferred_liquidity_usd = float(preferred_liquidity_usd)
        self.min_tp2_rr = 2.0
        self.fee_rate = .0006; self.slippage_rate = .0005; self.funding_buffer_rate = .0004
        self.news_filter_status = 'UNAVAILABLE'; self.oi_status = 'UNAVAILABLE'

    def prepare_dataframe(self, bars):
        cols = ['ts', 'open', 'high', 'low', 'close', 'volume']
        if not isinstance(bars, list):
            return pd.DataFrame(columns=cols)
        rows = []
        for b in bars:
            try:
                if len(b) < 5:
                    continue
                ts, o, h, l, c = map(float, b[:5])
                v = float(b[5] or 0) if len(b) > 5 else 0
                if not all(math.isfinite(x) for x in (ts, o, h, l, c, v)) or min(o, h, l, c) <= 0:
                    continue
                rows.append([ts, o, max(h, o, c), min(l, o, c), c, max(v, 0)])
            except Exception:
                continue
        return (
            pd.DataFrame(rows, columns=cols)
            .sort_values('ts')
            .drop_duplicates('ts')
            .reset_index(drop=True)
            if rows else pd.DataFrame(columns=cols)
        )

    def _closed_df(self, df):
        if df is None or df.empty:
            return pd.DataFrame(columns=['ts', 'open', 'high', 'low', 'close', 'volume'])
        return df.iloc[:-1].copy().reset_index(drop=True) if len(df) > 1 else df.copy()

    def calculate_ema(self, s, p):
        return pd.to_numeric(s, errors='coerce').ewm(span=max(1, int(p)), adjust=False).mean()

    def _calculate_atr(self, df, period=14):
        if df is None or len(df) < 2:
            return pd.Series(dtype=float)
        prev = df.close.shift(1).fillna(df.open)
        tr = pd.concat([(df.high - df.low).abs(), (df.high - prev).abs(), (df.low - prev).abs()], axis=1).max(axis=1)
        return tr.ewm(alpha=1 / max(period, 1), adjust=False).mean()

    def _calculate_adx(self, df, period=14):
        if df is None or len(df) < period + 2:
            return 0.0
        up = df.high.diff(); dn = -df.low.diff()
        atr = self._calculate_atr(df, period).replace(0, np.nan)
        plus = pd.Series(np.where((up > dn) & (up > 0), up, 0), index=df.index).ewm(alpha=1 / period, adjust=False).mean()
        minus = pd.Series(np.where((dn > up) & (dn > 0), dn, 0), index=df.index).ewm(alpha=1 / period, adjust=False).mean()
        pdi = 100 * plus / atr; mdi = 100 * minus / atr
        dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
        z = float(dx.ewm(alpha=1 / period, adjust=False).mean().iloc[-1])
        return round(z, 2) if math.isfinite(z) else 0

    def _tf_bias(self, df):
        if df is None or len(df) < 20:
            return 'NEUTRAL'
        c = df.close
        e20 = self.calculate_ema(c, 20).iloc[-1]
        e50 = self.calculate_ema(c, min(50, len(c))).iloc[-1]
        return 'BULLISH' if c.iloc[-1] > e20 > e50 else 'BEARISH' if c.iloc[-1] < e20 < e50 else 'NEUTRAL'

    def _htf_bias_4h(self, df):
        b = self._tf_bias(df)
        return 'LONG' if b == 'BULLISH' else 'SHORT' if b == 'BEARISH' else 'NEUTRAL'

    def _trend_4h_bias(self, df):
        c = df.close
        e20 = self.calculate_ema(c, 20).iloc[-1]
        e50 = self.calculate_ema(c, min(50, len(c))).iloc[-1]
        e200 = self.calculate_ema(c, min(200, len(c))).iloc[-1]
        px = c.iloc[-1]
        bull = e20 > e50 > e200 and px > e20
        bear = e20 < e50 < e200 and px < e20
        return {'bias': 'BULLISH' if bull else 'BEARISH' if bear else self._tf_bias(df), 'strong_bull': bull, 'strong_bear': bear}

    def _mtf_alignment_summary(self, d, h4, h1, m15=None):
        vals = [self._tf_bias(x) for x in (d, h4, h1, m15)]
        return {
            'd1_bias': vals[0], 'h4_bias': vals[1], 'h1_bias': vals[2], 'm15_bias': vals[3],
            'bull_count': sum(x == 'BULLISH' for x in vals[:3]),
            'bear_count': sum(x == 'BEARISH' for x in vals[:3]),
            'summary': ' | '.join(f'{k}:{v}' for k, v in zip(('1D', '4H', '1H', '15M'), vals))
        }

    def _momentum_metrics(self, df):
        c = df.close
        e8 = self.calculate_ema(c, 8).iloc[-1]
        e21 = self.calculate_ema(c, 21).iloc[-1]
        ret = (float(c.iloc[-1]) / float(c.iloc[max(0, len(c) - 5)]) - 1) * 100
        return {
            'bull_momentum': ret > .25 and c.iloc[-1] > e21,
            'bear_momentum': ret < -.25 and c.iloc[-1] < e21,
            'ema_stack_bull': c.iloc[-1] > e8 > e21,
            'ema_stack_bear': c.iloc[-1] < e8 < e21,
            'ret_pct': ret
        }

    def _evaluate_direction(self, direction, price, atr, adx, mtf, d1, h4, h1, m15, btc_bullish, volume_24h_usd, required_score=None):
        long = direction == 'LONG'
        same = 'BULLISH' if long else 'BEARISH'
        opposite = 'BEARISH' if long else 'BULLISH'
        look = h4.iloc[-80:]
        hi = float(look.high.max()); lo = float(look.low.min()); span = hi - lo
        if span <= 0:
            return None
        if long:
            fib50 = hi - span * .50; fib618 = hi - span * .618; fib786 = hi - span * .786
            zlo, zhi = sorted((fib786, fib50))
            impulse_ok = float(h4.close.iloc[-1]) > float(h4.close.iloc[max(0, len(h4) - 20)]) and self._tf_bias(h4) != 'BEARISH'
        else:
            fib50 = lo + span * .50; fib618 = lo + span * .618; fib786 = lo + span * .786
            zlo, zhi = sorted((fib50, fib786))
            impulse_ok = float(h4.close.iloc[-1]) < float(h4.close.iloc[max(0, len(h4) - 20)]) and self._tf_bias(h4) != 'BULLISH'

        last = float(m15.close.iloc[-1])
        zone_mid = (zlo + zhi) / 2
        tol = max(atr * .50, price * .01)
        near_zone = (zlo - tol <= last <= zhi + tol)
        recent = m15.iloc[-12:]
        touched = bool(((recent.low <= zhi + tol) & (recent.high >= zlo - tol)).any())
        zone_setup = near_zone or (touched and abs(last - zone_mid) / max(zone_mid, 1e-12) <= .04)

        h1c = float(h1.close.iloc[-1]); h1lo = float(h1.low.iloc[-1]); h1hi = float(h1.high.iloc[-1])
        prev_h1 = h1.iloc[-9:-1]
        prev_m15 = m15.iloc[-7:-1]
        if long:
            bos = h1c > float(prev_h1.high.max())
            sweep = (h1lo < float(prev_h1.low.min()) and h1c > float(h1.open.iloc[-1]))
            choch = h1c > float(h1.high.iloc[-5:-1].max()) and h1c > float(h1.open.iloc[-1])
            m15_structure = (last > float(prev_m15.high.max()) or last > float(m15.open.iloc[-1]))
            trig = (last > float(m15.open.iloc[-1])) or (last > float(m15.close.iloc[-2]))
        else:
            bos = h1c < float(prev_h1.low.min())
            sweep = (h1hi > float(prev_h1.high.max()) and h1c < float(h1.open.iloc[-1]))
            choch = h1c < float(h1.low.iloc[-5:-1].min()) and h1c < float(h1.open.iloc[-1])
            m15_structure = (last < float(prev_m15.low.min()) or last < float(m15.open.iloc[-1]))
            trig = (last < float(m15.open.iloc[-1])) or (last < float(m15.close.iloc[-2]))

        structure_ok = bos or sweep or choch or (zone_setup and m15_structure)

        base = h4.iloc[-24:-2]
        if long:
            demand_low = float(base.low.nsmallest(3).min())
            demand_high = float(base.loc[base.low <= base.low.quantile(.20), 'high'].max())
            sd_ok = (demand_low - tol <= last <= demand_high + tol) if demand_high >= demand_low else abs(last - demand_low) <= tol
        else:
            supply_high = float(base.high.nlargest(3).max())
            supply_low = float(base.loc[base.high >= base.high.quantile(.80), 'low'].min())
            sd_ok = (supply_low - tol <= last <= supply_high + tol) if supply_high <= supply_low else abs(last - supply_high) <= tol

        d_bias = self._tf_bias(d1); h4_bias = self._tf_bias(h4); h1_bias = self._tf_bias(h1)
        mom = self._momentum_metrics(h1)
        momentum_ok = mom['bull_momentum' if long else 'bear_momentum'] or mom['ema_stack_bull' if long else 'ema_stack_bear']

        score = 0; reasons = []; rejects = []
        checks = [
            (d_bias == same, 8, 'اتجاه 1D'),
            (h4_bias == same, 16, 'اتجاه 4H'),
            (impulse_ok, 8, 'اندفاع سوينغ'),
            (zone_setup, 18, 'Golden Pocket 0.50–0.786'),
            (sd_ok, 8, 'Supply/Demand'),
            (structure_ok, 18, 'BOS/CHoCH أو سحب سيولة 1H'),
            (trig, 12, 'تفعيل 15M'),
            (adx >= self.min_adx, 4, 'ADX'),
            (momentum_ok, 8, 'الزخم'),
        ]
        for ok, pts, label in checks:
            if ok:
                score += pts; reasons.append(label)

        if btc_bullish is not None and ((long and not btc_bullish) or (not long and btc_bullish)):
            score -= 3
        if h4_bias == opposite and not self.allow_counter_trend:
            score -= 8

        if volume_24h_usd is not None and volume_24h_usd < self.min_volume_24h_usd:
            rejects.append('السيولة أقل من الحد')

        pad = max(atr * .22, price * .001)
        if long:
            struct = float(min(h4.low.iloc[-12:].min(), m15.low.iloc[-8:].min(), zlo))
            sl = struct - pad
            if sl >= zone_mid:
                sl = zone_mid - max(atr * .8, zone_mid * .003)
            risk = zone_mid - sl
            tps = [zone_mid + risk, zone_mid + 2 * risk, zone_mid + 3 * risk]
        else:
            struct = float(max(h4.high.iloc[-12:].max(), m15.high.iloc[-8:].max(), zhi))
            sl = struct + pad
            if sl <= zone_mid:
                sl = zone_mid + max(atr * .8, zone_mid * .003)
            risk = sl - zone_mid
            tps = [zone_mid - risk, zone_mid - 2 * risk, zone_mid - 3 * risk]

        risk_pct = risk / max(zone_mid, 1e-12) * 100
        rr = abs(tps[1] - zone_mid) / max(risk, 1e-12)

        if risk_pct > self.max_stop_pct:
            rejects.append('وقف الخسارة يتجاوز الحد المسموح')
        if risk_pct < .15:
            rejects.append('وقف ضيق وغير واقعي')
        if rr < 2:
            rejects.append('العائد إلى المخاطرة أقل من 2R')

        threshold = self.min_score if required_score is None else max(60, min(100, int(required_score)))
        score = max(0, min(100, int(score)))
        if score < threshold:
            rejects.append(f'التقييم أقل من {threshold}')

        return {
            'direction': direction, 'score': score, 'entry_low': zlo, 'entry_high': zhi,
            'entry_price': zone_mid, 'stop_loss': sl, 'take_profits': tps, 'risk_pct': risk_pct,
            'rr_ratio': f'1 : {rr:.2f}', 'rr_ratio_num': rr, 'reasons': reasons, 'rejects': rejects,
            'aligned': sum(x == same for x in (d_bias, h4_bias, h1_bias)),
            'fib50': fib50, 'fib618': fib618, 'fib786': fib786,
            'fib_ext_1618': (lo + span * 1.618 if long else hi - span * .618),
            'fib_ext_2618': (lo + span * 2.618 if long else hi - span * .618),
            'fib_ext_3618': (lo + span * 3.618 if long else hi - span * 2.618),
            'sd_ok': sd_ok, 'choch': choch, 'bias': f'1D {d_bias} / 4H {h4_bias}',
            'setup_type': 'FIBONACCI_GOLDEN_POCKET_SD_BOS_CHOCH_SWEEP', 'adx': adx,
            'diagnostics': {
                'd1': d_bias == same, 'h4': h4_bias == same, 'impulse': impulse_ok,
                'zone': zone_setup, 'structure': structure_ok, 'trigger15m': trig,
                'adx': adx >= self.min_adx, 'momentum': momentum_ok,
                'structure_source': ('1H_BOS' if bos else '1H_SWEEP' if sweep else '1H_CHOCH' if choch else '15M_ZONE_BOS' if m15_structure and zone_setup else 'NONE')
            }
        }

    def calculate_risk_management(self, entry_price, stop_loss, risk_pct=None, regime='4H', halve_size=False):
        entry = max(float(entry_price or 0), 1e-12)
        sl = float(stop_loss or entry * .98)
        dist = abs(entry - sl)
        req = self.default_risk_pct if risk_pct is None else float(risk_pct)
        req = req / 100 if req > 1 else req
        eff = min(max(req, .001), self.max_risk_cap_pct)
        eff *= .5 if halve_size else 1
        drag = self.fee_rate * 2 + self.slippage_rate + self.funding_buffer_rate
        units = self.capital * eff / max(dist + entry * drag, 1e-12)
        return {
            'capital': self.capital, 'effective_risk_budget_pct': round(eff * 100, 2),
            'risk_cash': round(self.capital * eff, 2), 'risk_pct': round(dist / entry * 100, 2),
            'position_size_units': round(units, 6), 'suggested_leverage': '2x - 4x',
            'estimated_cost_drag_pct': round(drag * 100, 3)
        }

    def evaluate_open_position(self, direction, entry_price, stop_loss, take_profits, current_price, candles_15m=None):
        e, s, p = float(entry_price), float(stop_loss), float(current_price)
        t = list(take_profits or []); long = direction == 'LONG'
        if not e or not p:
            return {'action': 'HOLD', 'new_stop_loss': s, 'r_result': 0, 'message': ''}
        hit = lambda x: p >= x if long else p <= x
        if (p <= s if long else p >= s):
            return {'action': 'STOP_HIT', 'new_stop_loss': s, 'r_result': -1, 'message': 'وقف الخسارة'}
        for i in range(min(3, len(t)) - 1, -1, -1):
            if hit(float(t[i])):
                return {'action': f'TP{i+1}_REACHED', 'new_stop_loss': e if i == 0 else float(t[i - 1]),
                        'r_result': round(abs(p - e) / max(abs(e - s), 1e-12), 2), 'message': f'TP{i+1} تحقق'}
        return {'action': 'HOLD', 'new_stop_loss': s, 'r_result': 0, 'message': ''}

    def _evaluate_breakout_retest(self, direction, d, h4, h1, m15, atr, adx, btc_bullish, volume_24h_usd, threshold):
        long = direction == 'LONG'
        if min(len(d), len(h4), len(h1), len(m15)) < 55:
            return None
        prior = h4.iloc[-21:-1]
        level = float(prior.high.max() if long else prior.low.min())
        last4 = h4.iloc[-1]; c4 = float(last4.close)
        rvol = float(last4.volume / max(float(prior.volume.mean()), 1e-12))
        pad = max(atr * 0.18, c4 * 0.0015)
        broke = c4 > level if long else c4 < level
        if not broke or rvol < 1.25:
            return None
        last1 = h1.iloc[-1]; c1, lo1, hi1 = float(last1.close), float(last1.low), float(last1.high)
        retest = (lo1 <= level * 1.015 and c1 >= level * 0.995) if long else (hi1 >= level * 0.985 and c1 <= level * 1.005)
        if not retest:
            return None
        last15 = m15.iloc[-1]; c15, o15 = float(last15.close), float(last15.open)
        prior15 = m15.iloc[-7:-1]
        trigger = (c15 > o15 or c15 > float(prior15.high.max())) if long else (c15 < o15 or c15 < float(prior15.low.min()))
        d_bias, h4_bias, h1_bias = self._tf_bias(d), self._tf_bias(h4), self._tf_bias(h1)
        same = 'BULLISH' if long else 'BEARISH'
        mom = self._momentum_metrics(h1)
        momentum = mom['bull_momentum' if long else 'bear_momentum'] or mom['ema_stack_bull' if long else 'ema_stack_bear']
        score = 0; reasons = []
        checks = [
            (d_bias == same, 8, 'اتجاه 1D'), (h4_bias == same, 16, 'اتجاه 4H'),
            (h1_bias == same, 10, 'اتجاه 1H'), (rvol >= 1.25, 14, 'حجم الاختراق أعلى من المتوسط'),
            (retest, 20, 'إعادة اختبار المستوى المخترق'), (trigger, 14, 'تفعيل هيكلي 15M'),
            (adx >= self.min_adx, 6, 'ADX'), (momentum, 8, 'الزخم')
        ]
        for ok, pts, label in checks:
            if ok:
                score += pts; reasons.append(label)
        if btc_bullish is not None and ((long and not btc_bullish) or (not long and btc_bullish)):
            score -= 3
        entry = c1
        if long:
            sl = min(float(h1.low.iloc[-5:].min()), level - pad) - pad
            risk = entry - sl
            tps = [entry + risk, entry + 2 * risk, entry + 3 * risk]
            band_low, band_high = level * 0.998, max(level * 1.012, entry * 1.002)
        else:
            sl = max(float(h1.high.iloc[-5:].max()), level + pad) + pad
            risk = sl - entry
            tps = [entry - risk, entry - 2 * risk, entry - 3 * risk]
            band_low, band_high = min(level * 0.988, entry * 0.998), level * 1.002
        risk_pct = risk / max(entry, 1e-12) * 100
        rr = abs(tps[1] - entry) / max(risk, 1e-12)
        rejects = []
        if volume_24h_usd is not None and volume_24h_usd < self.min_volume_24h_usd:
            rejects.append('السيولة أقل من الحد')
        if risk_pct > self.max_stop_pct:
            rejects.append('وقف الخسارة يتجاوز الحد المسموح')
        if risk_pct < .15:
            rejects.append('وقف ضيق وغير واقعي')
        if rr < self.min_tp2_rr:
            rejects.append('العائد إلى المخاطرة أقل من 2R')
        score = max(0, min(100, int(score)))
        if score < threshold:
            rejects.append(f'التقييم أقل من {threshold}')
        return {
            'direction': direction, 'score': score, 'entry_low': band_low,
            'entry_high': band_high, 'entry_price': entry, 'stop_loss': sl, 'take_profits': tps,
            'risk_pct': risk_pct, 'rr_ratio': f'1 : {rr:.2f}', 'rr_ratio_num': rr,
            'reasons': reasons, 'rejects': rejects, 'fib50': None, 'fib618': None, 'fib786': None,
            'fib_ext_1618': None, 'fib_ext_2618': None, 'fib_ext_3618': None, 'sd_ok': False,
            'choch': False, 'bias': f'1D {d_bias} / 4H {h4_bias} / 1H {h1_bias}',
            'setup_type': 'BREAKOUT_RETEST_4H_1H_15M', 'adx': adx,
            'diagnostics': {
                'd1': d_bias == same, 'h4': h4_bias == same, 'impulse': True,
                'zone': True, 'structure': retest, 'trigger15m': trigger,
                'adx': adx >= self.min_adx, 'momentum': momentum,
                'structure_source': '4H_BREAKOUT_1H_RETEST'
            }
        }

    def analyze_multi_timeframe(self, ohlcv_daily=None, ohlcv_4h=None, ohlcv_1h=None, ohlcv_15m=None,
                                asset_type='crypto', btc_bullish=True, btc_closes=None,
                                funding_rate=None, volume_24h_usd=None, order_book=None, required_score=None):
        raw = [self.prepare_dataframe(x) for x in (ohlcv_daily, ohlcv_4h, ohlcv_1h, ohlcv_15m)]
        d, h4, h1, m15 = [self._closed_df(x) for x in raw]
        price = float(m15.close.iloc[-1]) if len(m15) else 0
        if min(map(len, (d, h4, h1, m15))) < 20:
            return 'WAIT', price, {'direction': 'WAIT', 'score': 0, 'reason': 'بيانات شموع مغلقة غير كافية', 'details': {}}
        atr = float(self._calculate_atr(h4).iloc[-1])
        adx = self._calculate_adx(h4)
        mtf = self._mtf_alignment_summary(d, h4, h1, m15)
        threshold = self.min_score if required_score is None else max(60, min(100, int(required_score)))
        fib_candidates = [self._evaluate_direction(x, price, atr, adx, mtf, d, h4, h1, m15, btc_bullish, volume_24h_usd, threshold) for x in ('LONG', 'SHORT')]
        breakout_candidates = [self._evaluate_breakout_retest(x, d, h4, h1, m15, atr, adx, btc_bullish, volume_24h_usd, threshold) for x in ('LONG', 'SHORT')]
        candidates = [x for x in (fib_candidates + breakout_candidates) if x]
        if not candidates:
            return 'WAIT', price, {'direction': 'WAIT', 'score': 0, 'reason': 'WAIT — تعذر تكوين مرشح صالح', 'details': {}}
        valid = [x for x in candidates if not x['rejects'] and x['rr_ratio_num'] >= self.min_tp2_rr]
        best = max(valid, key=lambda x: x['score']) if valid else min(candidates, key=lambda x: (len(x['rejects']), -x['score']))
        ok = bool(valid) and asset_type == 'crypto'
        detail = {
            'risk_pct': round(best['risk_pct'], 2), 'regime': best['bias'], 'setup_type': best['setup_type'],
            'mtf_summary': best['bias'], 'fib_0_50': best['fib50'], 'fib_0_618': best['fib618'],
            'fib_0_786': best['fib786'],
            'fib_extensions': {'1.618': best['fib_ext_1618'], '2.618': best['fib_ext_2618'], '3.618': best['fib_ext_3618']},
            'supply_demand_confirmed': best['sd_ok'], 'choch_confirmed': best['choch'],
            'confirmation_evidence': '، '.join(best['reasons']),
            'structure_source': best.get('diagnostics', {}).get('structure_source', 'NONE'),
            'entry_model': best['setup_type']
        }
        payload = {
            'signal_id': uuid.uuid4().hex[:16], 'direction': best['direction'], 'score': best['score'],
            'entry_low': best['entry_low'], 'entry_high': best['entry_high'], 'entry_price': best['entry_price'],
            'stop_loss': best['stop_loss'], 'take_profits': best['take_profits'], 'rr_ratio': best['rr_ratio'],
            'reason': ' | '.join(best['reasons']), 'details': {**detail, 'diagnostics': best.get('diagnostics', {})},
            'setup_type': best['setup_type']
        }
        if ok:
            return best['direction'], price, payload
        return 'WAIT', price, {'direction': 'WAIT', 'score': best['score'], 'reason': 'WAIT — ' + (' | '.join(best['rejects']) or 'NO TRADE'), 'details': {**detail, 'diagnostics': best.get('diagnostics', {})}}
