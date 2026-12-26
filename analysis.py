"""MY EXPERT Fibonacci Swing signal engine. Signal-only; never submits orders."""
import logging, math, uuid
from typing import Any, Dict, List, Optional, Tuple
import numpy as np
import pandas as pd

log = logging.getLogger('MtfProEngine')


class StrategyEngine:
    def __init__(self, capital=10000.0, risk_per_trade=0.015, min_score=80,
                 max_stop_pct=6.5, auto_min_score=80, max_auto_risk_pct=2.0,
                 allow_counter_trend=False, min_adx=16.0, min_rvol=1.0,
                 min_liquidity_usd=5_000_000, entry_min_liquidity_usd=10_000_000,
                 preferred_liquidity_usd=20_000_000, **kwargs):
        self.capital = max(float(capital or 10000), 100)
        r = float(risk_per_trade or .015)
        self.default_risk_pct = min(max(r / 100 if r > 1 else r, .001), .02)
        cap = float(max_auto_risk_pct or 2)
        self.max_risk_cap_pct = min(max(cap / 100 if cap > 1 else cap, .001), .02)
        self.risk_per_trade = self.default_risk_pct
        self.min_score = max(60, min(100, int(min_score or 80)))
        self.auto_min_score = max(60, min(100, int(auto_min_score or 80)))
        self.max_stop_pct = min(max(float(max_stop_pct or 6.5), .3), 12)
        self.allow_counter_trend = bool(allow_counter_trend)
        self.min_adx = float(min_adx)
        self.min_rvol = float(min_rvol)
        self.min_volume_24h_usd = float(min_liquidity_usd)
        self.entry_min_liquidity_usd = float(entry_min_liquidity_usd)
        self.preferred_liquidity_usd = float(preferred_liquidity_usd)
        self.min_tp2_rr = 2.0
        self.fee_rate = .0006
        self.slippage_rate = .0005
        self.funding_buffer_rate = .0004
        self.news_filter_status = 'UNAVAILABLE'
        self.oi_status = 'UNAVAILABLE'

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
        if not rows:
            return pd.DataFrame(columns=cols)
        return pd.DataFrame(rows, columns=cols).sort_values('ts').drop_duplicates('ts').reset_index(drop=True)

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
        up = df.high.diff()
        dn = -df.low.diff()
        atr = self._calculate_atr(df, period).replace(0, np.nan)
        plus = pd.Series(np.where((up > dn) & (up > 0), up, 0), index=df.index).ewm(alpha=1 / period, adjust=False).mean()
        minus = pd.Series(np.where((dn > up) & (dn > 0), dn, 0), index=df.index).ewm(alpha=1 / period, adjust=False).mean()
        pdi = 100 * plus / atr
        mdi = 100 * minus / atr
        dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
        z = float(dx.ewm(alpha=1 / period, adjust=False).mean().iloc[-1])
        return round(z, 2) if math.isfinite(z) else 0.0

    def _tf_bias(self, df):
        if df is None or len(df) < 20:
            return 'NEUTRAL'
        c = df.close
        e20 = self.calculate_ema(c, 20).iloc[-1]
        e50 = self.calculate_ema(c, min(50, len(c))).iloc[-1]
        if c.iloc[-1] > e20 > e50:
            return 'BULLISH'
        if c.iloc[-1] < e20 < e50:
            return 'BEARISH'
        return 'NEUTRAL'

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

    def _find_swing_range(self, df, lookback=80, left=3, right=3):
        sub = df.iloc[-lookback:].reset_index(drop=True)
        highs = sub.high.to_numpy(dtype=float)
        lows = sub.low.to_numpy(dtype=float)
        swing_highs, swing_lows = [], []
        for i in range(left, len(sub) - right):
            h_val = highs[i]
            l_val = lows[i]
            if h_val >= max(highs[i - left:i + right + 1]):
                swing_highs.append((i, h_val))
            if l_val <= min(lows[i - left:i + right + 1]):
                swing_lows.append((i, l_val))
        hi = swing_highs[-1][1] if swing_highs else float(sub.high.max())
        lo = swing_lows[-1][1] if swing_lows else float(sub.low.min())
        hi_idx = swing_highs[-1][0] if swing_highs else int(sub.high.idxmax())
        lo_idx = swing_lows[-1][0] if swing_lows else int(sub.low.idxmin())
        if hi <= lo:
            hi, lo = float(sub.high.max()), float(sub.low.min())
        return hi, lo, hi_idx, lo_idx

    def _evaluate_direction(self, direction, price, atr, adx, mtf, d1, h4, h1, m15, btc_bullish, volume_24h_usd):
        long = direction == 'LONG'
        same = 'BULLISH' if long else 'BEARISH'
        opposite = 'BEARISH' if long else 'BULLISH'

        hi, lo, hi_idx, lo_idx = self._find_swing_range(h4, lookback=80, left=3, right=2)
        span = hi - lo
        if span <= 0:
            return None

        if long:
            fib50 = hi - span * .50
            fib618 = hi - span * .618
            zlo, zhi = sorted((fib618, fib50))
            impulse_ok = (lo_idx < hi_idx) and (self._tf_bias(h4) != 'BEARISH')
        else:
            fib50 = lo + span * .50
            fib618 = lo + span * .618
            zlo, zhi = sorted((fib50, fib618))
            impulse_ok = (hi_idx < lo_idx) and (self._tf_bias(h4) != 'BULLISH')

        last = float(m15.close.iloc[-1])
        zone_mid = (zlo + zhi) / 2
        in_zone = (zlo * .997 <= last <= zhi * 1.003)
        near_zone = (zlo * .985 <= last <= zhi * 1.015)

        h1h = float(h1.high.iloc[-9:-1].max())
        h1l = float(h1.low.iloc[-9:-1].min())
        bos = float(h1.close.iloc[-1]) > h1h if long else float(h1.close.iloc[-1]) < h1l

        m15h = float(m15.high.iloc[-7:-1].max())
        m15l = float(m15.low.iloc[-7:-1].min())
        trig = (
            (last > float(m15.open.iloc[-1]) and last > float(m15.close.iloc[-2]) and last >= m15h * .998)
            if long else
            (last < float(m15.open.iloc[-1]) and last < float(m15.close.iloc[-2]) and last <= m15l * 1.002)
        )

        d_bias = self._tf_bias(d1)
        h4_bias = self._tf_bias(h4)
        aligned = sum(x == same for x in (d_bias, h4_bias, self._tf_bias(h1)))
        mom = self._momentum_metrics(h1)
        mom_ok = mom['bull_momentum'] or mom['ema_stack_bull'] if long else mom['bear_momentum'] or mom['ema_stack_bear']

        score = 0
        reasons = []
        rejects = []
        checks = [
            (d_bias == same, 15, 'اتجاه 1D'),
            (h4_bias == same, 20, 'اتجاه 4H'),
            (impulse_ok, 10, 'اندفاع سوينغ'),
            (in_zone, 20, 'Golden Pocket 0.50–0.618'),
            (bos, 15, 'BOS/CHoCH على 1H'),
            (trig, 10, 'تفعيل 15M'),
            (adx >= self.min_adx, 4, 'ADX'),
            (mom_ok, 3, 'الزخم'),
        ]
        for ok, pts, label in checks:
            if ok:
                score += pts
                reasons.append(label)
            else:
                rejects.append('غياب ' + label)

        if btc_bullish is not None and ((long and not btc_bullish) or (not long and btc_bullish)):
            score -= 4
            reasons.append('تعارض محدود مع سياق BTC')

        if volume_24h_usd is not None and volume_24h_usd < self.min_volume_24h_usd:
            rejects.append('السيولة أقل من الحد')

        pad = max(atr * .22, price * .001)
        if long:
            struct = float(min(h4.low.iloc[-12:].min(), m15.low.iloc[-8:].min(), zlo))
            sl = struct - pad
            if sl >= zone_mid:
                sl = zone_mid - max(atr * .8, zone_mid * .003)
            if sl >= last:
                rejects.append('وقف الخسارة أعلى من السعر الحالي أو يساويه')
            risk = zone_mid - sl
            tps = [zone_mid + risk, zone_mid + 2 * risk, zone_mid + 3 * risk]
        else:
            struct = float(max(h4.high.iloc[-12:].max(), m15.high.iloc[-8:].max(), zhi))
            sl = struct + pad
            if sl <= zone_mid:
                sl = zone_mid + max(atr * .8, zone_mid * .003)
            if sl <= last:
                rejects.append('وقف الخسارة أقل من السعر الحالي أو يساويه')
            risk = sl - zone_mid
            tps = [zone_mid - risk, zone_mid - 2 * risk, zone_mid - 3 * risk]

        risk_pct = risk / max(zone_mid, 1e-12) * 100
        rr = abs(tps[1] - zone_mid) / max(risk, 1e-12)

        if risk_pct > 0 and risk_pct > self.max_stop_pct:
            rejects.append('وقف الخسارة يتجاوز الحد المسموح')
        if risk_pct < .15:
            rejects.append('وقف ضيق وغير واقعي')
        if not self.allow_counter_trend and h4_bias == opposite:
            rejects.append('اتجاه 4H معاكس')
        if score < self.min_score:
            rejects.append(f'التقييم أقل من {self.min_score}')

        hard_rejects = [r for r in rejects if r != 'السعر خارج Golden Pocket']
        status = 'SIGNAL'
        if not in_zone:
            rejects.append('السعر خارج Golden Pocket')
            if not hard_rejects and near_zone and score >= max(65, self.min_score - 10):
                status = 'PENDING_ZONE'
            else:
                status = 'WAIT'
        elif hard_rejects:
            status = 'WAIT'

        return {
            'direction': direction, 'status': status,
            'score': max(0, min(100, int(score))),
            'entry_low': zlo, 'entry_high': zhi, 'entry_price': zone_mid,
            'stop_loss': sl, 'take_profits': tps, 'risk_pct': risk_pct,
            'rr_ratio': f'1 : {rr:.2f}', 'rr_ratio_num': rr,
            'reasons': reasons, 'rejects': rejects, 'aligned': aligned,
            'fib50': fib50, 'fib618': fib618,
            'bias': f'1D {d_bias} / 4H {h4_bias}',
            'setup_type': 'FIBONACCI_GOLDEN_POCKET_BOS', 'adx': adx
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
        denom = max(dist + entry * drag, entry * 0.0015)
        units = self.capital * eff / denom
        return {
            'capital': self.capital,
            'effective_risk_budget_pct': round(eff * 100, 2),
            'risk_cash': round(self.capital * eff, 2),
            'risk_pct': round(dist / entry * 100, 2),
            'position_size_units': round(units, 6),
            'suggested_leverage': '2x - 4x',
            'estimated_cost_drag_pct': round(drag * 100, 3)
        }

    def evaluate_open_position(self, direction, entry_price, stop_loss, take_profits, current_price, candles_15m=None, confirm_close=False):
        e, s, p = float(entry_price), float(stop_loss), float(current_price)
        t = list(take_profits or [])
        long = direction == 'LONG'
        if not e or not p:
            return {'action': 'HOLD', 'new_stop_loss': s, 'r_result': 0, 'message': ''}
        ref_px = p
        if confirm_close and candles_15m:
            df_c = self._closed_df(self.prepare_dataframe(candles_15m))
            if not df_c.empty:
                ref_px = float(df_c.close.iloc[-1])
        hit = lambda x: ref_px >= x if long else ref_px <= x
        if (ref_px <= s if long else ref_px >= s):
            return {'action': 'STOP_HIT', 'new_stop_loss': s, 'r_result': -1, 'message': 'وقف الخسارة'}
        for i in range(min(3, len(t)) - 1, -1, -1):
            if hit(float(t[i])):
                return {
                    'action': f'TP{i+1}_REACHED',
                    'new_stop_loss': e if i == 0 else float(t[i - 1]),
                    'r_result': round(abs(ref_px - e) / max(abs(e - s), 1e-12), 2),
                    'message': f'TP{i+1} تحقق'
                }
        return {'action': 'HOLD', 'new_stop_loss': s, 'r_result': 0, 'message': ''}

    def analyze_multi_timeframe(self, ohlcv_daily=None, ohlcv_4h=None, ohlcv_1h=None, ohlcv_15m=None,
                                asset_type='crypto', btc_bullish=True, btc_closes=None,
                                funding_rate=None, volume_24h_usd=None, order_book=None):
        raw = [self.prepare_dataframe(x) for x in (ohlcv_daily, ohlcv_4h, ohlcv_1h, ohlcv_15m)]
        d, h4, h1, m15 = [self._closed_df(x) for x in raw]
        price = float(m15.close.iloc[-1]) if len(m15) else 0
        if min(map(len, (d, h4, h1, m15))) < 20:
            return 'WAIT', price, {'direction': 'WAIT', 'status': 'WAIT', 'score': 0, 'reason': 'بيانات شموع مغلقة غير كافية', 'details': {}}
        atr = float(self._calculate_atr(h4).iloc[-1])
        adx = self._calculate_adx(h4)
        mtf = self._mtf_alignment_summary(d, h4, h1, m15)
        candidates = [self._evaluate_direction(x, price, atr, adx, mtf, d, h4, h1, m15, btc_bullish, volume_24h_usd) for x in ('LONG', 'SHORT')]
        candidates = [x for x in candidates if x]
        best = max(candidates, key=lambda x: x['score'])
        ok = best['status'] == 'SIGNAL' and best['rr_ratio_num'] >= 2 and asset_type == 'crypto'
        detail = {
            'risk_pct': round(best['risk_pct'], 2),
            'regime': best['bias'],
            'setup_type': best['setup_type'],
            'mtf_summary': best['bias'],
            'fib_0_50': best['fib50'],
            'fib_0_618': best['fib618'],
            'confirmation_evidence': '، '.join(best['reasons'])
        }
        payload = {
            'signal_id': uuid.uuid4().hex[:16],
            'direction': best['direction'],
            'status': best['status'],
            'score': best['score'],
            'entry_low': best['entry_low'],
            'entry_high': best['entry_high'],
            'entry_price': best['entry_price'],
            'stop_loss': best['stop_loss'],
            'take_profits': best['take_profits'],
            'rr_ratio': best['rr_ratio'],
            'reason': ' | '.join(best['reasons']),
            'details': detail,
            'setup_type': best['setup_type']
        }
        if ok:
            return best['direction'], price, payload
        out_status = 'PENDING_ZONE' if best['status'] == 'PENDING_ZONE' and asset_type == 'crypto' else 'WAIT'
        return out_status, price, {
            **payload,
            'direction': out_status,
            'reason': f'{out_status} — ' + (' | '.join(best['rejects']) or 'NO TRADE')
        }
