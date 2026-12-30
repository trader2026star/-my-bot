"""Pullback / Retest + Anti-Chase signal engine (compatible with main.py)."""
import logging, math, uuid
import numpy as np
import pandas as pd

log = logging.getLogger('PullbackEngine')


class StrategyEngine:
    def __init__(self, capital=10000.0, risk_per_trade=0.015, min_score=70,
                 max_stop_pct=25.0, auto_min_score=65, max_auto_risk_pct=2.0,
                 allow_counter_trend=False, min_adx=14.0, min_rvol=0.75,
                 min_liquidity_usd=5_000_000, entry_min_liquidity_usd=5_000_000,
                 preferred_liquidity_usd=10_000_000,
                 range_extreme_low=0.25, range_extreme_high=0.75,
                 rsi_short_min=55.0, rsi_long_max=45.0,
                 require_deviation=True, chase_max_ext_pct=4.0, **kwargs):
        self.capital = max(float(capital or 10000), 100)
        r = float(risk_per_trade or .015)
        self.default_risk_pct = min(max(r / 100 if r > 1 else r, .001), .02)
        cap = float(max_auto_risk_pct or 2)
        self.max_risk_cap_pct = min(max(cap / 100 if cap > 1 else cap, .001), .02)
        self.risk_per_trade = self.default_risk_pct
        self.min_score = max(50, min(100, int(min_score or 70)))
        self.auto_min_score = max(50, min(100, int(auto_min_score or 65)))
        self.max_stop_pct = min(max(float(max_stop_pct or 25.0), .3), 60.0)
        self.allow_counter_trend = bool(allow_counter_trend)
        self.min_adx = float(min_adx)
        self.min_rvol = float(min_rvol)
        self.min_volume_24h_usd = float(min_liquidity_usd)
        self.entry_min_liquidity_usd = float(entry_min_liquidity_usd)
        self.preferred_liquidity_usd = float(preferred_liquidity_usd)
        self.range_extreme_low = float(range_extreme_low)
        self.range_extreme_high = float(range_extreme_high)
        self.rsi_short_min = float(rsi_short_min)
        self.rsi_long_max = float(rsi_long_max)
        self.require_deviation = bool(require_deviation)
        self.chase_max_ext_pct = max(0.5, float(kwargs.get('chase_max_ext_pct', chase_max_ext_pct)))
        self.min_tp2_rr = 1.5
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

    def _calculate_rsi(self, s, period=14):
        c = pd.to_numeric(s, errors='coerce')
        delta = c.diff()
        gain = delta.clip(lower=0).ewm(alpha=1 / period, adjust=False).mean()
        loss = (-delta.clip(upper=0)).ewm(alpha=1 / period, adjust=False).mean()
        rs = gain / loss.replace(0, np.nan)
        rsi = 100 - (100 / (1 + rs))
        val = float(rsi.iloc[-1]) if len(rsi) else 50.0
        return val if math.isfinite(val) else 50.0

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
        return 'BULLISH' if c.iloc[-1] > e20 > e50 else 'BEARISH' if c.iloc[-1] < e20 < e50 else 'NEUTRAL'

    def _htf_bias_4h(self, df):
        b = self._tf_bias(df)
        return 'LONG' if b == 'BULLISH' else 'SHORT' if b == 'BEARISH' else 'NEUTRAL'

    def _rvol(self, df, lookback=20):
        if df is None or len(df) < lookback + 2:
            return 1.0
        avg = float(df.volume.iloc[-(lookback + 1):-1].mean())
        last = float(df.volume.iloc[-1])
        return last / max(avg, 1e-12)

    def _range_pos(self, df, lookback=30):
        if df is None or len(df) < lookback:
            return 0.5
        hi = float(df.high.iloc[-lookback:].max())
        lo = float(df.low.iloc[-lookback:].min())
        px = float(df.close.iloc[-1])
        if hi <= lo:
            return 0.5
        return max(0.0, min(1.0, (px - lo) / (hi - lo)))

    def _evaluate_pullback(self, direction, d, h4, h1, m15, atr, adx, btc_bullish, volume_24h_usd, threshold):
        long = direction == 'LONG'
        same = 'BULLISH' if long else 'BEARISH'
        opposite = 'BEARISH' if long else 'BULLISH'

        c15 = float(m15.close.iloc[-1])
        o15 = float(m15.open.iloc[-1])
        ema20_1h = float(self.calculate_ema(h1.close, 20).iloc[-1])
        ema50_4h = float(self.calculate_ema(h4.close, min(50, len(h4))).iloc[-1])
        rsi15 = self._calculate_rsi(m15.close, 14)
        rvol15 = self._rvol(m15, 20)
        rpos = self._range_pos(h4, 30)
        max_sl_dist = c15 * (self.max_stop_pct / 100.0)
        atr_buf = float(atr or 0.0) * 0.6

        if long:
            swing_low = float(h4.low.iloc[-12:].min())
            anchor = max(ema20_1h, swing_low) if ema20_1h < c15 * 1.03 else swing_low
            band_low, band_high = anchor * 0.985, anchor * 1.015
            entry = (band_low + band_high) / 2
            ext_pct = max(0.0, (c15 - band_high) / max(band_high, 1e-12) * 100)
            chasing = ext_pct > self.chase_max_ext_pct
            raw_sl = min(swing_low - atr_buf, entry * 0.96)
            sl = max(raw_sl, entry - max_sl_dist)
            if sl >= entry:
                sl = entry - max(max_sl_dist * 0.5, entry * 0.005)
            risk = max(entry - sl, entry * 0.005)
            tps = [entry + risk * 1.5, entry + risk * 2.7, entry + risk * 4.0]
            trigger_ok = c15 >= o15 and c15 >= ema50_4h * 0.97
            zone_ok = (not self.require_deviation) or (rpos <= self.range_extreme_high)
            momentum_ok = (35.0 <= rsi15 <= 72.0) and (rsi15 <= max(self.rsi_long_max + 27.0, 72.0))
        else:
            swing_high = float(h4.high.iloc[-12:].max())
            anchor = min(ema20_1h, swing_high) if ema20_1h > c15 * 0.97 else swing_high
            band_low, band_high = anchor * 0.985, anchor * 1.015
            entry = (band_low + band_high) / 2
            ext_pct = max(0.0, (band_low - c15) / max(band_low, 1e-12) * 100)
            chasing = ext_pct > self.chase_max_ext_pct
            raw_sl = max(swing_high + atr_buf, entry * 1.04)
            sl = min(raw_sl, entry + max_sl_dist)
            if sl <= entry:
                sl = entry + max(max_sl_dist * 0.5, entry * 0.005)
            risk = max(sl - entry, entry * 0.005)
            tps = [entry - risk * 1.5, entry - risk * 2.7, entry - risk * 4.0]
            trigger_ok = c15 <= o15 and c15 <= ema50_4h * 1.03
            zone_ok = (not self.require_deviation) or (rpos >= self.range_extreme_low)
            momentum_ok = (28.0 <= rsi15 <= 65.0) and (rsi15 >= min(self.rsi_short_min - 27.0, 28.0))

        d_bias = self._tf_bias(d)
        h4_bias = self._tf_bias(h4)
        h1_bias = self._tf_bias(h1)

        score = 0
        reasons = []
        checks = [
            (not chasing, 25, 'ليس مطاردة (داخل منطقة التراجع)'),
            (zone_ok, 10, f'موقع النطاق {rpos:.2f}'),
            (trigger_ok, 20, 'تأكيد 15M مع بنية 4H'),
            (momentum_ok, 15, f'RSI15 {rsi15:.1f}'),
            (rvol15 >= self.min_rvol, 10, f'RVOL {rvol15:.2f}x'),
            (h4_bias == same, 10, 'توافق 4H'),
            (d_bias == same, 10, 'توافق 1D'),
        ]
        for ok, pts, label in checks:
            if ok:
                score += pts
                reasons.append(label)

        if chasing:
            score -= 20
        if btc_bullish is not None and ((long and btc_bullish is False) or (not long and btc_bullish is True)):
            score -= 5
        if h4_bias == opposite and not self.allow_counter_trend:
            score -= 15
        score = max(0, min(100, int(score)))

        risk_pct = risk / max(entry, 1e-12) * 100
        rr = abs(tps[1] - entry) / max(risk, 1e-12)

        rejects = []
        if volume_24h_usd is None or volume_24h_usd < self.min_volume_24h_usd:
            rejects.append('السيولة أقل من الحد أو غير متاحة')
        if chasing:
            rejects.append(f'مطاردة — السعر متمدد {ext_pct:.1f}% عن منطقة الدخول')
        if not self.allow_counter_trend and d_bias == opposite and h4_bias == opposite and h1_bias == opposite:
            rejects.append('عكس الاتجاه العام على كل الفريمات')
        if risk_pct > self.max_stop_pct:
            rejects.append('وقف الخسارة يتجاوز الحد المسموح')
        if risk_pct < 0.20:
            rejects.append('وقف ضيق وغير واقعي')
        if rr < self.min_tp2_rr:
            rejects.append('العائد إلى المخاطرة أقل من المطلوب')
        if score < threshold:
            rejects.append(f'التقييم أقل من {threshold}')

        return {
            'direction': direction, 'score': score,
            'entry_low': band_low, 'entry_high': band_high, 'entry_price': entry,
            'stop_loss': sl, 'take_profits': tps,
            'risk_pct': risk_pct, 'rr_ratio': f'1 : {rr:.2f}', 'rr_ratio_num': rr,
            'reasons': reasons, 'rejects': rejects,
            'bias': f'1D {d_bias} / 4H {h4_bias} / 1H {h1_bias}',
            'setup_type': 'PULLBACK_ANTI_CHASE',
            'adx': adx,
            'diagnostics': {
                'd1': d_bias == same, 'h4': h4_bias == same, 'impulse': trigger_ok,
                'zone': (not chasing) and zone_ok, 'structure': h1_bias != opposite,
                'trigger15m': trigger_ok, 'adx': adx >= self.min_adx,
                'momentum': momentum_ok, 'structure_source': 'PULLBACK_RETEST'
            }
        }

    def analyze_multi_timeframe(self, ohlcv_daily=None, ohlcv_4h=None, ohlcv_1h=None, ohlcv_15m=None,
                                asset_type='crypto', btc_bullish=None, btc_closes=None,
                                funding_rate=None, volume_24h_usd=None, order_book=None, required_score=None):
        raw = [self.prepare_dataframe(x) for x in (ohlcv_daily, ohlcv_4h, ohlcv_1h, ohlcv_15m)]
        d, h4, h1, m15 = [self._closed_df(x) for x in raw]
        price = float(m15.close.iloc[-1]) if len(m15) else 0
        if min(map(len, (d, h4, h1, m15))) < 20:
            return 'WAIT', price, {'direction': 'WAIT', 'score': 0, 'reason': 'بيانات شموع مغلقة غير كافية', 'details': {}}

        atr_s = self._calculate_atr(h4)
        atr = float(atr_s.iloc[-1]) if len(atr_s) else 0.0
        adx = self._calculate_adx(h4)
        threshold = self.min_score if required_score is None else max(50, min(100, int(required_score)))

        candidates = [
            x for x in (
                self._evaluate_pullback('LONG', d, h4, h1, m15, atr, adx, btc_bullish, volume_24h_usd, threshold),
                self._evaluate_pullback('SHORT', d, h4, h1, m15, atr, adx, btc_bullish, volume_24h_usd, threshold),
            ) if x
        ]
        if not candidates:
            return 'WAIT', price, {'direction': 'WAIT', 'score': 0, 'reason': 'WAIT — تعذر تكوين مرشح صالح', 'details': {}}

        valid = [x for x in candidates if not x['rejects'] and x['rr_ratio_num'] >= self.min_tp2_rr]
        best = max(valid, key=lambda x: x['score']) if valid else min(candidates, key=lambda x: (len(x['rejects']), -x['score']))
        ok = bool(valid) and asset_type == 'crypto'

        detail = {
            'risk_pct': round(best['risk_pct'], 2), 'regime': best['bias'],
            'setup_type': best['setup_type'], 'mtf_summary': best['bias'],
            'confirmation_evidence': '، '.join(best['reasons']),
            'structure_source': best['diagnostics']['structure_source'],
            'entry_model': best['setup_type']
        }
        payload = {
            'signal_id': uuid.uuid4().hex[:16], 'direction': best['direction'], 'score': best['score'],
            'entry_low': best['entry_low'], 'entry_high': best['entry_high'], 'entry_price': best['entry_price'],
            'stop_loss': best['stop_loss'], 'take_profits': best['take_profits'], 'rr_ratio': best['rr_ratio'],
            'reason': ' | '.join(best['reasons']), 'details': {**detail, 'diagnostics': best['diagnostics']},
            'setup_type': best['setup_type']
        }
        if ok:
            return best['direction'], price, payload
        return 'WAIT', price, {'direction': 'WAIT', 'score': best['score'], 'reason': 'WAIT — ' + (' | '.join(best['rejects']) or 'NO TRADE'), 'details': {**detail, 'diagnostics': best['diagnostics']}}

    def calculate_risk_management(self, entry_price, stop_loss, risk_pct=None, regime='4H', halve_size=False):
        entry = max(float(entry_price or 0), 1e-12)
        sl = float(stop_loss or entry * 0.99)
        dist = abs(entry - sl)
        req = self.default_risk_pct if risk_pct is None else float(risk_pct)
        req = req / 100 if req > 1 else req
        eff = min(max(req, .001), self.max_risk_cap_pct)
        eff *= .5 if halve_size else 1
        drag = self.fee_rate * 2 + self.slippage_rate + self.funding_buffer_rate
        units = self.capital * eff / max(dist + entry * drag, 1e-12)
        return {'capital': self.capital, 'effective_risk_budget_pct': round(eff * 100, 2), 'risk_cash': round(self.capital * eff, 2), 'risk_pct': round(dist / entry * 100, 2), 'position_size_units': round(units, 6)}

    def evaluate_open_position(self, direction, entry_price, stop_loss, take_profits, current_price, candles_15m=None):
        e, s, p = float(entry_price), float(stop_loss), float(current_price)
        t = list(take_profits or [])
        long = direction == 'LONG'
        if not e or not p:
            return {'action': 'HOLD', 'new_stop_loss': s, 'r_result': 0, 'message': ''}
        if (p <= s if long else p >= s):
            return {'action': 'STOP_HIT', 'new_stop_loss': s, 'r_result': -1, 'message': 'وقف الخسارة'}
        for i in range(min(3, len(t)) - 1, -1, -1):
            hit = p >= float(t[i]) if long else p <= float(t[i])
            if hit:
                signed = (p - e) if long else (e - p)
                r_res = round(signed / max(abs(e - s), 1e-12), 2)
                return {'action': f'TP{i+1}_REACHED', 'new_stop_loss': e if i == 0 else float(t[i - 1]), 'r_result': r_res, 'message': f'TP{i+1} تحقق'}
        return {'action': 'HOLD', 'new_stop_loss': s, 'r_result': 0, 'message': ''}
