"""MY EXPERT ICT OTE / Fibonacci Swing signal engine. Signal-only; never submits orders."""
import logging, math, uuid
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
        self.min_tp2_rr = 1.8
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

    def _mtf_alignment_summary(self, d, h4, h1, m15=None):
        vals = [self._tf_bias(x) for x in (d, h4, h1, m15)]
        return {
            'd1_bias': vals[0], 'h4_bias': vals[1], 'h1_bias': vals[2], 'm15_bias': vals[3],
            'bull_count': sum(x == 'BULLISH' for x in vals[:3]),
            'bear_count': sum(x == 'BEARISH' for x in vals[:3]),
            'summary': ' | '.join(f'{k}:{v}' for k, v in zip(('1D', '4H', '1H', '15M'), vals))
        }

    def _find_swing_range(self, df, lookback=80, left=3, right=2):
        sub = df.iloc[-lookback:].reset_index(drop=True)
        highs = sub.high.to_numpy(dtype=float)
        lows = sub.low.to_numpy(dtype=float)
        swing_highs, swing_lows = [], []
        for i in range(left, len(sub) - right):
            if highs[i] >= max(highs[i - left:i + right + 1]):
                swing_highs.append((i, highs[i]))
            if lows[i] <= min(lows[i - left:i + right + 1]):
                swing_lows.append((i, lows[i]))
        hi, hi_idx = (swing_highs[-1][1], swing_highs[-1][0]) if swing_highs else (float(sub.high.max()), int(sub.high.idxmax()))
        lo, lo_idx = (swing_lows[-1][1], swing_lows[-1][0]) if swing_lows else (float(sub.low.min()), int(sub.low.idxmin()))
        if hi <= lo:
            hi, lo = float(sub.high.max()), float(sub.low.min())
        return hi, lo, hi_idx, lo_idx

    def _detect_liquidity_sweep(self, df, long=True, lookback=30):
        if len(df) < 10:
            return False
        sub = df.iloc[-lookback:]
        recent = sub.iloc[-6:]
        prior = sub.iloc[:-6]
        if prior.empty:
            return False
        if long:
            prev_low = float(prior.low.min())
            return float(recent.low.min()) < prev_low and float(recent.close.iloc[-1]) > prev_low
        prev_high = float(prior.high.max())
        return float(recent.high.max()) > prev_high and float(recent.close.iloc[-1]) < prev_high

    def _detect_displacement(self, df, atr, long=True, lookback=12):
        if len(df) < 5 or atr <= 0:
            return False
        sub = df.iloc[-lookback:]
        for _, row in sub.iterrows():
            body = abs(float(row.close) - float(row.open))
            if body >= atr * 1.15:
                if long and float(row.close) > float(row.open):
                    return True
                if (not long) and float(row.close) < float(row.open):
                    return True
        return False

    def _detect_fvg_overlap(self, df, zlo, zhi, long=True, lookback=40):
        if len(df) < 5:
            return False
        sub = df.iloc[-lookback:].reset_index(drop=True)
        for i in range(2, len(sub)):
            if long:
                # Bullish FVG: Low[i] > High[i-2]
                g_lo, g_hi = float(sub.high.iloc[i - 2]), float(sub.low.iloc[i])
            else:
                # Bearish FVG: High[i] < Low[i-2]
                g_lo, g_hi = float(sub.high.iloc[i]), float(sub.low.iloc[i - 2])
            if g_hi > g_lo and max(g_lo, zlo) <= min(g_hi, zhi):
                return True
        return False

    def _detect_ob_overlap(self, df, zlo, zhi, long=True, lookback=40):
        if len(df) < 6:
            return False
        sub = df.iloc[-lookback:].reset_index(drop=True)
        for i in range(1, len(sub) - 2):
            c_prev = sub.iloc[i]
            c_next = sub.iloc[i + 1]
            if long and c_prev.close < c_prev.open and c_next.close > c_prev.high:
                ob_lo, ob_hi = float(c_prev.low), float(c_prev.high)
                if max(ob_lo, zlo) <= min(ob_hi, zhi):
                    return True
            if (not long) and c_prev.close > c_prev.open and c_next.close < c_prev.low:
                ob_lo, ob_hi = float(c_prev.low), float(c_prev.high)
                if max(ob_lo, zlo) <= min(ob_hi, zhi):
                    return True
        return False

    def _detect_rejection_confirmation(self, m15, zlo, zhi, long=True):
        if len(m15) < 2:
            return False
        c = m15.iloc[-1]
        o, h, l, cl = float(c.open), float(c.high), float(c.low), float(c.close)
        rng = max(h - l, 1e-12)
        if long:
            wick = min(o, cl) - l
            touched = (l <= zhi * 1.002 and l >= zlo * .995)
            closed_away = cl > o and cl >= zhi * .999
            return touched and (wick / rng >= .30) and closed_away
        wick = h - max(o, cl)
        touched = (h >= zlo * .998 and h <= zhi * 1.005)
        closed_away = cl < o and cl <= zlo * 1.001
        return touched and (wick / rng >= .30) and closed_away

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
            fib705 = hi - span * .705
            fib786 = hi - span * .786
            zlo, zhi = sorted((fib786, fib618))
            sweet = fib705
            impulse_ok = (lo_idx < hi_idx) and (self._tf_bias(h4) != 'BEARISH')
            tps = [hi + span * .272, hi + span * .618, hi + span * 1.0]  # 1.272, 1.618, 2.0 Extensions
        else:
            fib50 = lo + span * .50
            fib618 = lo + span * .618
            fib705 = lo + span * .705
            fib786 = lo + span * .786
            zlo, zhi = sorted((fib618, fib786))
            sweet = fib705
            impulse_ok = (hi_idx < lo_idx) and (self._tf_bias(h4) != 'BULLISH')
            tps = [lo - span * .272, lo - span * .618, lo - span * 1.0]  # 1.272, 1.618, 2.0 Extensions

        last = float(m15.close.iloc[-1])
        in_ote = (zlo * .997 <= last <= zhi * 1.003)
        near_ote = (zlo * .985 <= last <= zhi * 1.015)

        h1h = float(h1.high.iloc[-10:-1].max())
        h1l = float(h1.low.iloc[-10:-1].min())
        bos = float(h1.close.iloc[-1]) > h1h if long else float(h1.close.iloc[-1]) < h1l
        sweep = self._detect_liquidity_sweep(h1, long=long) or self._detect_liquidity_sweep(h4, long=long)
        disp = self._detect_displacement(h1, float(self._calculate_atr(h1).iloc[-1] or atr * .5), long=long)
        fvg_ok = self._detect_fvg_overlap(h1, zlo, zhi, long=long) or self._detect_fvg_overlap(h4, zlo, zhi, long=long)
        ob_ok = self._detect_ob_overlap(h1, zlo, zhi, long=long) or self._detect_ob_overlap(h4, zlo, zhi, long=long)
        rej_ok = self._detect_rejection_confirmation(m15, zlo, zhi, long=long)

        d_bias = self._tf_bias(d1)
        h4_bias = self._tf_bias(h4)
        aligned = sum(x == same for x in (d_bias, h4_bias, self._tf_bias(h1)))

        score = 0
        reasons = []
        rejects = []
        checks = [
            (d_bias == same, 10, 'اتجاه 1D'),
            (h4_bias == same, 15, 'اتجاه 4H'),
            (sweep, 10, 'Liquidity Sweep'),
            (bos, 15, 'BOS/MSS على 1H'),
            (disp, 10, 'Displacement'),
            (in_ote, 15, 'OTE 0.618–0.786'),
            (fvg_ok or ob_ok, 10, 'FVG/OB متداخل'),
            (rej_ok, 10, 'شمعة رفض + إغلاق 15M'),
            (adx >= self.min_adx, 5, 'ADX'),
        ]
        for ok, pts, label in checks:
            if ok:
                score += pts
                reasons.append(label)
            else:
                rejects.append('غياب ' + label)

        if btc_bullish is not None and ((long and not btc_bullish) or (not long and btc_bullish)):
            score -= 5
            reasons.append('تعارض مع سياق BTC')

        if volume_24h_usd is not None and volume_24h_usd < self.min_volume_24h_usd:
            rejects.append('السيولة أقل من الحد')

        pad = max(atr * .18, price * .001)
        entry_mid = sweet
        if long:
            sl = lo - pad
            if sl >= entry_mid:
                sl = entry_mid - max(atr * .8, entry_mid * .004)
            if sl >= last:
                rejects.append('وقف الخسارة أعلى من السعر الحالي أو يساويه')
            risk = entry_mid - sl
        else:
            sl = hi + pad
            if sl <= entry_mid:
                sl = entry_mid + max(atr * .8, entry_mid * .004)
            if sl <= last:
                rejects.append('وقف الخسارة أقل من السعر الحالي أو يساويه')
            risk = sl - entry_mid

        risk_pct = risk / max(entry_mid, 1e-12) * 100
        rr = abs(tps[1] - entry_mid) / max(risk, 1e-12)

        if risk_pct > 0 and risk_pct > self.max_stop_pct:
            rejects.append('وقف الخسارة يتجاوز الحد المسموح')
        if risk_pct < .15:
            rejects.append('وقف ضيق وغير واقعي')
        if not self.allow_counter_trend and h4_bias == opposite:
            rejects.append('اتجاه 4H معاكس')
        if score < self.min_score:
            rejects.append(f'التقييم أقل من {self.min_score}')

        hard_rejects = [r for r in rejects if 'OTE 0.618–0.786' not in r and 'شمعة رفض' not in r]
        status = 'SIGNAL'
        if not in_ote:
            rejects.append('السعر خارج OTE 0.618–0.786')
            if not hard_rejects and near_ote and score >= max(60, self.min_score - 15):
                status = 'PENDING_ZONE'
            else:
                status = 'WAIT'
        elif not rej_ok or hard_rejects:
            status = 'PENDING_ZONE' if (not hard_rejects and score >= max(65, self.min_score - 10)) else 'WAIT'

        return {
            'direction': direction, 'status': status,
            'score': max(0, min(100, int(score))),
            'entry_low': zlo, 'entry_high': zhi, 'entry_price': entry_mid,
            'stop_loss': sl, 'take_profits': tps, 'risk_pct': risk_pct,
            'rr_ratio': f'1 : {rr:.2f}', 'rr_ratio_num': rr,
            'reasons': reasons, 'rejects': rejects, 'aligned': aligned,
            'fib50': fib50, 'fib618': fib618, 'fib705': fib705, 'fib786': fib786,
            'bias': f'1D {d_bias} / 4H {h4_bias}',
            'setup_type': 'ICT_OTE_FVG_OB_EXT', 'adx': adx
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
        ok = best['status'] == 'SIGNAL' and best['rr_ratio_num'] >= self.min_tp2_rr and asset_type == 'crypto'
        detail = {
            'risk_pct': round(best['risk_pct'], 2),
            'regime': best['bias'],
            'setup_type': best['setup_type'],
            'mtf_summary': best['bias'],
            'fib_0_50': best['fib50'],
            'fib_0_618': best['fib618'],
            'fib_0_705': best['fib705'],
            'fib_0_786': best['fib786'],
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
