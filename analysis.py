"""EMA Ribbon (8/13/21/26/200) + Consistent RSI/Momentum + MACD/SAR anti-chase engine."""
import logging, math, uuid
import numpy as np
import pandas as pd

log = logging.getLogger('EmaRsiRibbonEngine')


class StrategyEngine:
    def __init__(self, capital=10000.0, risk_per_trade=0.015, min_score=75,
                 max_stop_pct=8.0, auto_min_score=75, max_auto_risk_pct=2.0,
                 allow_counter_trend=False, min_adx=14.0, min_rvol=0.85,
                 min_liquidity_usd=0.0, entry_min_liquidity_usd=0.0,
                 preferred_liquidity_usd=0.0, max_pump_extension_pct=250.0, **kwargs):
        self.capital = max(float(capital or 10000), 100)
        r = float(risk_per_trade or .015)
        self.default_risk_pct = min(max(r / 100 if r > 1 else r, .001), .02)
        cap = float(max_auto_risk_pct or 2)
        self.max_risk_cap_pct = min(max(cap / 100 if cap > 1 else cap, .001), .02)
        self.risk_per_trade = self.default_risk_pct
        self.min_score = max(55, min(100, int(min_score or 75)))
        self.auto_min_score = max(55, min(100, int(auto_min_score or 75)))
        self.max_stop_pct = min(max(float(max_stop_pct or 8.0), .3), 60.0)
        self.allow_counter_trend = bool(allow_counter_trend)
        self.min_adx = float(min_adx)
        self.min_rvol = float(min_rvol)
        self.min_volume_24h_usd = float(min_liquidity_usd or 0.0)
        self.entry_min_liquidity_usd = float(entry_min_liquidity_usd or 0.0)
        self.preferred_liquidity_usd = float(preferred_liquidity_usd or 0.0)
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

    def _calculate_rsi(self, s, period=1):
        c = pd.to_numeric(s, errors='coerce')
        if int(period) <= 1:
            diff = c.diff()
            rsi = pd.Series(np.where(diff > 0, 100.0, np.where(diff < 0, 0.0, 50.0)), index=c.index)
            return rsi.fillna(50.0)
        delta = c.diff()
        gain = delta.clip(lower=0).ewm(alpha=1 / period, adjust=False).mean()
        loss = (-delta.clip(upper=0)).ewm(alpha=1 / period, adjust=False).mean()
        rs = gain / loss.replace(0, np.nan)
        return (100 - (100 / (1 + rs))).fillna(50.0)

    def _calculate_atr(self, df, period=14):
        if df is None or len(df) < 2:
            return pd.Series(dtype=float)
        prev = df.close.shift(1).fillna(df.open)
        tr = pd.concat([(df.high - df.low).abs(), (df.high - prev).abs(), (df.low - prev).abs()], axis=1).max(axis=1)
        return tr.ewm(alpha=1 / max(period, 1), adjust=False).mean()

    def _calculate_adx(self, df, period=14):
        if df is None or len(df) < period + 2:
            return 0.0
        up, dn = df.high.diff(), -df.low.diff()
        atr = self._calculate_atr(df, period).replace(0, np.nan)
        plus = pd.Series(np.where((up > dn) & (up > 0), up, 0), index=df.index).ewm(alpha=1 / period, adjust=False).mean()
        minus = pd.Series(np.where((dn > up) & (dn > 0), dn, 0), index=df.index).ewm(alpha=1 / period, adjust=False).mean()
        pdi = 100 * plus / atr
        mdi = 100 * minus / atr
        dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
        z = float(dx.ewm(alpha=1 / period, adjust=False).mean().iloc[-1])
        return round(z, 2) if math.isfinite(z) else 0.0

    def _macd_hist_rising(self, df):
        if df is None or len(df) < 30:
            return False, False
        c = df.close
        macd = self.calculate_ema(c, 12) - self.calculate_ema(c, 26)
        signal = self.calculate_ema(macd, 9)
        hist = macd - signal
        h_now, h_prev = float(hist.iloc[-1]), float(hist.iloc[-2])
        return (h_now > 0 and h_now >= h_prev), (h_now < 0 and h_now <= h_prev)

    def _sar_side_ok(self, df, direction):
        if df is None or len(df) < 5:
            return True
        af_init = 0.02
        af_step = 0.02
        af_max = 0.2
        highs = df.high.to_numpy(dtype=float)
        lows = df.low.to_numpy(dtype=float)
        bull = True
        af = af_init
        ep = lows[0]
        sar = highs[0]
        sar_series = []
        for i in range(len(highs)):
            if i == 0:
                sar_series.append(sar)
                continue
            sar = sar + af * (ep - sar)
            if bull:
                sar = min(sar, lows[i - 1], lows[i - 2] if i >= 2 else lows[i - 1])
                if lows[i] < sar:
                    bull = False
                    sar = ep
                    ep = lows[i]
                    af = af_init
                else:
                    if highs[i] > ep:
                        ep = highs[i]
                        af = min(af + af_step, af_max)
            else:
                sar = max(sar, highs[i - 1], highs[i - 2] if i >= 2 else highs[i - 1])
                if highs[i] > sar:
                    bull = True
                    sar = ep
                    ep = highs[i]
                    af = af_init
                else:
                    if lows[i] < ep:
                        ep = lows[i]
                        af = min(af + af_step, af_max)
            sar_series.append(sar)
        last_sar = sar_series[-1]
        prev_sar = sar_series[-2]
        px = float(df.close.iloc[-1])
        prev_px = float(df.close.iloc[-2])
        if direction == 'LONG':
            return not (last_sar > px and prev_sar > prev_px)
        return not (last_sar < px and prev_sar < prev_px)

    def _htf_bias_4h(self, df):
        if df is None or len(df) < 25:
            return 'NEUTRAL'
        c = df.close
        e21 = float(self.calculate_ema(c, 21).iloc[-1])
        e200 = float(self.calculate_ema(c, min(200, len(c))).iloc[-1])
        px = float(c.iloc[-1])
        if px > e200 and e21 >= e200 * 0.995:
            return 'LONG'
        if px < e200 and e21 <= e200 * 1.005:
            return 'SHORT'
        return 'NEUTRAL'

    def _rvol(self, df, lookback=20):
        if df is None or len(df) < lookback + 2:
            return 1.0
        avg = float(df.volume.iloc[-(lookback + 1):-1].mean())
        return float(df.volume.iloc[-1]) / max(avg, 1e-12)

    def _evaluate_direction(self, direction, price, atr, adx, d1, h4, h1, m15, btc_bullish, volume_24h_usd, required_score=None):
        long = direction == 'LONG'
        c = h1.close
        px = float(c.iloc[-1])

        ema8 = self.calculate_ema(c, 8)
        ema13 = self.calculate_ema(c, 13)
        ema21 = self.calculate_ema(c, 21)
        ema26 = self.calculate_ema(c, 26)
        ema200 = self.calculate_ema(c, min(200, len(c)))

        e8, e13, e21, e26, e200 = (
            float(ema8.iloc[-1]), float(ema13.iloc[-1]), float(ema21.iloc[-1]),
            float(ema26.iloc[-1]), float(ema200.iloc[-1])
        )
        prev_e8, prev_e26 = float(ema8.iloc[-2]), float(ema26.iloc[-2])

        rsi1 = self._calculate_rsi(c, 1)
        rsi14 = self._calculate_rsi(c, 14)
        rsi5_ema = self.calculate_ema(rsi1, 5)
        r1_now, r1_prev = float(rsi1.iloc[-1]), float(rsi1.iloc[-2])
        r14_now = float(rsi14.iloc[-1])
        r5_now = float(rsi5_ema.iloc[-1])

        macd_bull_rising, macd_bear_falling = self._macd_hist_rising(h1)
        sar_ok = self._sar_side_ok(h1, direction)

        h4_bias = self._htf_bias_4h(h4)
        rvol = self._rvol(h1, 20)

        atr_1h_s = self._calculate_atr(h1)
        atr_1h = float(atr_1h_s.iloc[-1]) if len(atr_1h_s) else float(atr or 0.0)
        stop_cap_pct = min(self.max_stop_pct, 12.0)
        max_sl_dist = px * (stop_cap_pct / 100.0)

        if long:
            htf_ok = h4_bias == 'LONG'
            trend_200_ok = px > e200 and htf_ok
            ribbon_ok = (e8 >= e13 >= e21 >= e26) or (prev_e8 <= prev_e26 and e8 > e26 and e21 > e200)
            not_overextended = (r1_now < 90.0) and (r14_now < 72.0)
            rsi_rebound_ok = (r1_prev <= 25.0) and (r1_now > r5_now) and not_overextended
            rsi_ema_ok = (r1_now >= r5_now) and not_overextended
            anti_chase_ok = sar_ok and not macd_bear_falling

            low_b = min(e21, e26, px * 0.992)
            high_b = max(e8, e13, px * 1.004)
            entry = min(px, high_b)
            swing_sl = min(float(h1.low.iloc[-6:].min()), entry - atr_1h * 1.5)
            sl = max(swing_sl, entry - max_sl_dist)
            if sl >= entry:
                sl = entry - max(max_sl_dist * 0.5, entry * 0.01)
            risk = max(entry - sl, entry * 0.01)
            tps = [entry + risk * 1.0, entry + risk * 1.75, entry + risk * 2.5]
        else:
            htf_ok = h4_bias == 'SHORT'
            trend_200_ok = px < e200 and htf_ok
            ribbon_ok = (e8 <= e13 <= e21 <= e26) or (prev_e8 >= prev_e26 and e8 < e26 and e21 < e200)
            not_overextended = (r1_now > 10.0) and (r14_now > 28.0)
            rsi_rebound_ok = (r1_prev >= 75.0) and (r1_now < r5_now) and not_overextended
            rsi_ema_ok = (r1_now <= r5_now) and not_overextended
            anti_chase_ok = sar_ok and not macd_bull_rising

            low_b = min(e8, e13, px * 0.996)
            high_b = max(e21, e26, px * 1.008)
            entry = max(px, low_b)
            swing_sl = max(float(h1.high.iloc[-6:].max()), entry + atr_1h * 1.5)
            sl = min(swing_sl, entry + max_sl_dist)
            if sl <= entry:
                sl = entry + max(max_sl_dist * 0.5, entry * 0.01)
            risk = max(sl - entry, entry * 0.01)
            tps = [entry - risk * 1.0, entry - risk * 1.75, entry - risk * 2.5]

        score = 0
        reasons = []
        rejects = []

        for ok, pts, lbl in (
            (htf_ok, 25, f'4H {h4_bias}'),
            (trend_200_ok, 20, 'EMA 200'),
            (ribbon_ok, 15, 'EMA 8/13/21/26'),
            (rsi_rebound_ok, 15, f'RSI(1) {r1_now:.0f} / RSI14 {r14_now:.0f}'),
            (rsi_ema_ok, 10, f'RSI/EMA5 {r5_now:.0f}'),
            (anti_chase_ok, 10, 'MACD/SAR Aligned'),
            (rvol >= self.min_rvol, 5, f'RVOL {rvol:.2f}x'),
        ):
            if ok:
                score += pts
                reasons.append(lbl)

        if btc_bullish is not None and ((long and not btc_bullish) or (not long and btc_bullish)):
            score -= 10
        if not self.allow_counter_trend and not htf_ok:
            score -= 20
        if not not_overextended:
            score -= 25
        if not anti_chase_ok:
            score -= 25

        score = max(0, min(100, int(score)))
        risk_pct = risk / max(entry, 1e-12) * 100
        rr = abs(tps[1] - entry) / max(risk, 1e-12)
        threshold = self.min_score if required_score is None else max(55, min(100, int(required_score)))

        if not self.allow_counter_trend and not htf_ok:
            rejects.append(f'4H ليس {direction}')
        if not trend_200_ok:
            rejects.append('عكس EMA 200')
        if not not_overextended:
            rejects.append('تشبّع ممتد — تجنب المطاردة')
        if not anti_chase_ok:
            rejects.append('زخم MACD/SAR يعاكس الاتجاه')
        if risk_pct > self.max_stop_pct:
            rejects.append('وقف الخسارة يتجاوز الحد المسموح')
        if risk_pct < 0.30:
            rejects.append('وقف ضيق جداً')
        if rr < self.min_tp2_rr:
            rejects.append('العائد إلى المخاطرة أقل من المطلوب')
        if score < threshold:
            rejects.append(f'التقييم أقل من {threshold}')

        return {
            'direction': direction, 'score': score, 'entry_low': min(low_b, high_b), 'entry_high': max(low_b, high_b),
            'entry_price': entry, 'stop_loss': sl, 'take_profits': tps, 'risk_pct': risk_pct,
            'rr_ratio': f'1 : {rr:.2f}', 'rr_ratio_num': rr, 'reasons': reasons, 'rejects': rejects,
            'bias': f'1H EMA200 | 4H {h4_bias}', 'setup_type': 'EMA_RIBBON_RSI_MACD_SAR',
            'adx': adx,
            'diagnostics': {
                'd1': trend_200_ok, 'h4': htf_ok, 'impulse': ribbon_ok, 'zone': rsi_rebound_ok,
                'structure': ribbon_ok, 'trigger15m': rsi_ema_ok and anti_chase_ok, 'adx': adx >= self.min_adx,
                'momentum': rsi_rebound_ok and anti_chase_ok, 'structure_source': 'EMA_8_13_21_26_200_MACD_SAR'
            }
        }

    def calculate_risk_management(self, entry_price, stop_loss, risk_pct=None, regime='1H', halve_size=False):
        entry = max(float(entry_price or 0), 1e-12)
        sl = float(stop_loss or entry * 0.98)
        dist = abs(entry - sl)
        req = self.default_risk_pct if risk_pct is None else float(risk_pct)
        req = req / 100 if req > 1 else req
        eff = min(max(req, .001), self.max_risk_cap_pct) * (.5 if halve_size else 1)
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
        t = list(take_profits or [])
        long = direction == 'LONG'
        if not e or not p:
            return {'action': 'HOLD', 'new_stop_loss': s, 'r_result': 0, 'message': ''}
        if (p <= s if long else p >= s):
            return {'action': 'STOP_HIT', 'new_stop_loss': s, 'r_result': -1, 'message': 'وقف الخسارة'}
        for i in range(min(3, len(t)) - 1, -1, -1):
            if (p >= float(t[i]) if long else p <= float(t[i])):
                signed = (p - e) if long else (e - p)
                return {
                    'action': f'TP{i+1}_REACHED',
                    'new_stop_loss': e if i == 0 else float(t[i - 1]),
                    'r_result': round(signed / max(abs(e - s), 1e-12), 2),
                    'message': f'TP{i+1} تحقق'
                }
        return {'action': 'HOLD', 'new_stop_loss': s, 'r_result': 0, 'message': ''}

    def analyze_multi_timeframe(self, ohlcv_daily=None, ohlcv_4h=None, ohlcv_1h=None, ohlcv_15m=None,
                                asset_type='crypto', btc_bullish=True, btc_closes=None,
                                funding_rate=None, volume_24h_usd=None, order_book=None, required_score=None):
        raw = [self.prepare_dataframe(x) for x in (ohlcv_daily, ohlcv_4h, ohlcv_1h, ohlcv_15m)]
        d, h4, h1, m15 = [self._closed_df(x) for x in raw]
        price = float(h1.close.iloc[-1]) if len(h1) else (float(d.close.iloc[-1]) if len(d) else 0)
        if min(map(len, (d, h4, h1, m15))) < 20:
            return 'WAIT', price, {'direction': 'WAIT', 'score': 0, 'reason': 'بيانات شموع مغلقة غير كافية', 'details': {}}
        atr_s = self._calculate_atr(h1)
        atr = float(atr_s.iloc[-1]) if len(atr_s) else 0.0
        adx = self._calculate_adx(h1)
        threshold = self.min_score if required_score is None else max(55, min(100, int(required_score)))
        candidates = [
            self._evaluate_direction(side, price, atr, adx, d, h4, h1, m15, btc_bullish, volume_24h_usd, threshold)
            for side in ('LONG', 'SHORT')
        ]
        valid = [x for x in candidates if not x['rejects'] and x['rr_ratio_num'] >= self.min_tp2_rr]
        best = max(valid, key=lambda x: x['score']) if valid else min(candidates, key=lambda x: (len(x['rejects']), -x['score']))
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
        if valid and asset_type == 'crypto':
            return best['direction'], price, payload
        return 'WAIT', price, {
            'direction': 'WAIT', 'score': best['score'],
            'reason': 'WAIT — ' + (' | '.join(best['rejects']) or 'NO TRADE'),
            'details': {**detail, 'diagnostics': best['diagnostics']}
        }
