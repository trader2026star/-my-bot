"""MY EXPERT Daily Breakout + EMA/MACD/SAR Momentum signal engine. Signal-only."""
import logging, math, uuid
import numpy as np
import pandas as pd

log = logging.getLogger('BreakoutMomentumEngine')


class StrategyEngine:
    def __init__(self, capital=10000.0, risk_per_trade=0.015, min_score=65,
                 max_stop_pct=25.0, auto_min_score=65, max_auto_risk_pct=2.0,
                 allow_counter_trend=False, min_adx=14.0, min_rvol=0.85,
                 min_liquidity_usd=5_000_000, entry_min_liquidity_usd=5_000_000,
                 preferred_liquidity_usd=10_000_000,
                 range_extreme_low=0.25, range_extreme_high=0.75,
                 rsi_short_min=55.0, rsi_long_max=45.0,
                 require_deviation=False, max_pump_extension_pct=22.0, **kwargs):
        self.capital = max(float(capital or 10000), 100)
        r = float(risk_per_trade or .015)
        self.default_risk_pct = min(max(r / 100 if r > 1 else r, .001), .02)
        cap = float(max_auto_risk_pct or 2)
        self.max_risk_cap_pct = min(max(cap / 100 if cap > 1 else cap, .001), .02)
        self.risk_per_trade = self.default_risk_pct
        self.min_score = max(55, min(100, int(min_score or 65)))
        self.auto_min_score = max(55, min(100, int(auto_min_score or 65)))
        self.max_stop_pct = min(max(float(max_stop_pct or 25.0), .3), 60.0)
        self.allow_counter_trend = bool(allow_counter_trend)
        self.min_adx = float(min_adx)
        self.min_rvol = float(min_rvol)
        self.min_volume_24h_usd = float(min_liquidity_usd)
        self.entry_min_liquidity_usd = float(entry_min_liquidity_usd)
        self.preferred_liquidity_usd = float(preferred_liquidity_usd)
        self.range_extreme_low = min(max(float(range_extreme_low), 0.05), 0.45)
        self.range_extreme_high = max(min(float(range_extreme_high), 0.95), 0.55)
        self.rsi_short_min = float(rsi_short_min)
        self.rsi_long_max = float(rsi_long_max)
        self.require_deviation = bool(require_deviation)
        self.max_pump_extension_pct = max(5.0, float(kwargs.get('max_pump_extension_pct', max_pump_extension_pct)))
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

    def _calculate_macd(self, s, fast=12, slow=26, signal=9):
        c = pd.to_numeric(s, errors='coerce')
        ema_fast = c.ewm(span=fast, adjust=False).mean()
        ema_slow = c.ewm(span=slow, adjust=False).mean()
        macd_line = ema_fast - ema_slow
        signal_line = macd_line.ewm(span=signal, adjust=False).mean()
        hist = macd_line - signal_line
        return float(macd_line.iloc[-1]), float(signal_line.iloc[-1]), float(hist.iloc[-1])

    def _calculate_sar_bias(self, df, step=0.02, max_step=0.2):
        if df is None or len(df) < 10:
            return 'NEUTRAL'
        highs = df.high.to_numpy(dtype=float)
        lows = df.low.to_numpy(dtype=float)
        closes = df.close.to_numpy(dtype=float)
        bull = closes[-1] >= closes[0]
        af = step
        ep = highs[0] if bull else lows[0]
        sar = lows[0] if bull else highs[0]
        for i in range(1, len(closes)):
            sar = sar + af * (ep - sar)
            if bull:
                sar = min(sar, lows[i - 1], lows[max(0, i - 2)])
                if lows[i] < sar:
                    bull = False
                    sar = ep
                    ep = lows[i]
                    af = step
                else:
                    if highs[i] > ep:
                        ep = highs[i]
                        af = min(af + step, max_step)
            else:
                sar = max(sar, highs[i - 1], highs[max(0, i - 2)])
                if highs[i] > sar:
                    bull = True
                    sar = ep
                    ep = highs[i]
                    af = step
                else:
                    if lows[i] < ep:
                        ep = lows[i]
                        af = min(af + step, max_step)
        return 'BULLISH' if bull else 'BEARISH'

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
        return round(z, 2) if math.isfinite(z) else 0

    def _tf_bias(self, df):
        if df is None or len(df) < 25:
            return 'NEUTRAL'
        c = df.close
        e7 = self.calculate_ema(c, 7).iloc[-1]
        e25 = self.calculate_ema(c, 25).iloc[-1]
        e99 = self.calculate_ema(c, min(99, len(c))).iloc[-1]
        if c.iloc[-1] > e7 > e25 > e99:
            return 'BULLISH'
        if c.iloc[-1] < e7 < e25 < e99:
            return 'BEARISH'
        return 'NEUTRAL'

    def _htf_bias_4h(self, df):
        b = self._tf_bias(df)
        return 'LONG' if b == 'BULLISH' else 'SHORT' if b == 'BEARISH' else 'NEUTRAL'

    def _rvol(self, df, lookback=20):
        if df is None or len(df) < lookback + 2:
            return 1.0
        avg = float(df.volume.iloc[-(lookback + 1):-1].mean())
        last = float(df.volume.iloc[-1])
        return last / max(avg, 1e-12)

    def _evaluate_breakout_momentum(self, direction, d, h4, h1, m15, atr_d, adx, btc_bullish, volume_24h_usd, threshold):
        long = direction == 'LONG'
        same = 'BULLISH' if long else 'BEARISH'
        opposite = 'BEARISH' if long else 'BULLISH'

        cd = float(d.close.iloc[-1])
        ema7_d = float(self.calculate_ema(d.close, 7).iloc[-1])
        ema25_d = float(self.calculate_ema(d.close, 25).iloc[-1])
        macd_d, sig_d, hist_d = self._calculate_macd(d.close)
        sar_d = self._calculate_sar_bias(d.tail(40))
        rvol_d = self._rvol(d, min(20, max(5, len(d) - 2)))
        rvol_1h = self._rvol(h1, 20)
        rsi15 = self._calculate_rsi(m15.close, 14)

        prev_high_d = float(d.high.iloc[-21:-1].max()) if len(d) >= 22 else float(d.high.iloc[:-1].max())
        prev_low_d = float(d.low.iloc[-21:-1].min()) if len(d) >= 22 else float(d.low.iloc[:-1].min())

        d_bias = self._tf_bias(d)
        h4_bias = self._tf_bias(h4)
        h1_bias = self._tf_bias(h1)

        max_sl_dist = cd * (self.max_stop_pct / 100.0)
        atr_buf = max(float(atr_d or 0.0) * 0.5, cd * 0.02)

        if long:
            breakout_ok = cd > prev_high_d * 0.99
            ema_stack_ok = cd >= ema7_d >= ema25_d
            macd_ok = macd_d > sig_d and hist_d >= 0
            sar_ok = sar_d == 'BULLISH'
            ext_pct = ((cd - ema7_d) / max(ema7_d, 1e-12)) * 100
            overextended = ext_pct > self.max_pump_extension_pct
            band_low = min(cd * 0.985, max(ema7_d, prev_high_d * 0.995))
            band_high = max(cd * 1.005, band_low * 1.015)
            entry = (band_low + band_high) / 2
            raw_sl = min(ema25_d - atr_buf * 0.3, entry * 0.90)
            sl = max(raw_sl, entry - max_sl_dist)
            if sl >= entry:
                sl = entry - max(max_sl_dist * 0.5, entry * 0.01)
            risk = max(entry - sl, entry * 0.01)
            tps = [entry + risk * 1.0, entry + risk * 1.75, entry + risk * 2.5]
            rsi_ok = rsi15 >= self.rsi_long_max
        else:
            breakout_ok = cd < prev_low_d * 1.01
            ema_stack_ok = cd <= ema7_d <= ema25_d
            macd_ok = macd_d < sig_d and hist_d <= 0
            sar_ok = sar_d == 'BEARISH'
            ext_pct = ((ema7_d - cd) / max(ema7_d, 1e-12)) * 100
            overextended = ext_pct > self.max_pump_extension_pct
            band_high = max(cd * 1.015, min(ema7_d, prev_low_d * 1.005))
            band_low = min(cd * 0.995, band_high * 0.985)
            entry = (band_low + band_high) / 2
            raw_sl = max(ema25_d + atr_buf * 0.3, entry * 1.10)
            sl = min(raw_sl, entry + max_sl_dist)
            if sl <= entry:
                sl = entry + max(max_sl_dist * 0.5, entry * 0.01)
            risk = max(sl - entry, entry * 0.01)
            tps = [entry - risk * 1.0, entry - risk * 1.75, entry - risk * 2.5]
            rsi_ok = rsi15 <= self.rsi_short_min

        score = 0
        reasons = []
        checks = [
            (breakout_ok, 25, 'اختراق 1D'),
            (ema_stack_ok, 20, 'ترتيب EMA 7/25'),
            (macd_ok, 20, 'تقاطع MACD'),
            (sar_ok, 15, f'SAR {sar_d}'),
            (max(rvol_d, rvol_1h) >= self.min_rvol, 10, f'RVOL {max(rvol_d, rvol_1h):.2f}x'),
            (h4_bias == same or h1_bias == same, 10, 'تأكيد فريم فرعي'),
        ]
        for ok, pts, label in checks:
            if ok:
                score += pts
                reasons.append(label)

        if overextended:
            score -= 20
            reasons.append(f'تمدد مرتفع {ext_pct:.1f}%')
        if btc_bullish is not None and ((long and not btc_bullish) or (not long and btc_bullish)):
            score -= 5
        if d_bias == opposite and not self.allow_counter_trend:
            score -= 18
        if self.require_deviation and not breakout_ok:
            score -= 10

        max_cap = 100 if (breakout_ok and ema_stack_ok and macd_ok and sar_ok) else 92
        score = max(0, min(max_cap, int(score)))

        risk_pct = risk / max(entry, 1e-12) * 100
        rr = abs(tps[1] - entry) / max(risk, 1e-12)

        rejects = []
        if volume_24h_usd is not None and volume_24h_usd < self.min_volume_24h_usd:
            rejects.append('السيولة أقل من الحد')
        if overextended:
            rejects.append(f'تمدد سعري {ext_pct:.1f}% — انتظر تراجع')
        if not self.allow_counter_trend and d_bias == opposite and h4_bias == opposite:
            rejects.append('عكس الاتجاه اليومي والأربع ساعات')
        if risk_pct > self.max_stop_pct:
            rejects.append('وقف الخسارة يتجاوز الحد المسموح')
        if risk_pct < 0.30:
            rejects.append('وقف ضيق جداً')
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
            'setup_type': 'DAILY_BREAKOUT_MOMENTUM',
            'adx': adx,
            'diagnostics': {
                'd1': breakout_ok, 'h4': h4_bias == same, 'impulse': ema_stack_ok,
                'zone': not overextended, 'structure': sar_ok,
                'trigger15m': macd_ok, 'adx': adx >= self.min_adx,
                'momentum': macd_ok and rsi_ok, 'structure_source': 'DAILY_EMA_MACD_SAR'
            }
        }

    def analyze_multi_timeframe(self, ohlcv_daily=None, ohlcv_4h=None, ohlcv_1h=None, ohlcv_15m=None,
                                asset_type='crypto', btc_bullish=True, btc_closes=None,
                                funding_rate=None, volume_24h_usd=None, order_book=None, required_score=None):
        raw = [self.prepare_dataframe(x) for x in (ohlcv_daily, ohlcv_4h, ohlcv_1h, ohlcv_15m)]
        d, h4, h1, m15 = [self._closed_df(x) for x in raw]
        price = float(d.close.iloc[-1]) if len(d) else (float(m15.close.iloc[-1]) if len(m15) else 0)
        if min(map(len, (d, h4, h1, m15))) < 20:
            return 'WAIT', price, {'direction': 'WAIT', 'score': 0, 'reason': 'بيانات شموع مغلقة غير كافية', 'details': {}}

        atr_s = self._calculate_atr(d)
        atr = float(atr_s.iloc[-1]) if len(atr_s) else 0.0
        adx = self._calculate_adx(d)
        threshold = self.min_score if required_score is None else max(55, min(100, int(required_score)))

        candidates = [
            x for x in (
                self._evaluate_breakout_momentum('LONG', d, h4, h1, m15, atr, adx, btc_bullish, volume_24h_usd, threshold),
                self._evaluate_breakout_momentum('SHORT', d, h4, h1, m15, atr, adx, btc_bullish, volume_24h_usd, threshold),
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

    def calculate_risk_management(self, entry_price, stop_loss, risk_pct=None, regime='1D', halve_size=False):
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
