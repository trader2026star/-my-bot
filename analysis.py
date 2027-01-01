"""AI-Scored Regime & Pullback Engine (4H Bias / 1H Execution, zero paid APIs)."""
import logging, math, uuid
import numpy as np
import pandas as pd

log = logging.getLogger('AiRegimeEngine')


class StrategyEngine:
    def __init__(self, capital=10000.0, risk_per_trade=0.015, min_score=78,
                 max_stop_pct=6.5, auto_min_score=80, max_auto_risk_pct=2.0,
                 allow_counter_trend=False, min_adx=18.0, min_rvol=1.0,
                 min_liquidity_usd=0.0, entry_min_liquidity_usd=0.0,
                 preferred_liquidity_usd=0.0, max_pump_extension_pct=250.0,
                 long_only=False, **kwargs):
        self.capital = max(float(capital or 10000), 100)
        r = float(risk_per_trade or .015)
        self.default_risk_pct = min(max(r / 100 if r > 1 else r, .001), .02)
        cap = float(max_auto_risk_pct or 2)
        self.max_risk_cap_pct = min(max(cap / 100 if cap > 1 else cap, .001), .02)
        self.risk_per_trade = self.default_risk_pct
        self.min_score = max(60, min(100, int(min_score or 78)))
        self.auto_min_score = max(65, min(100, int(auto_min_score or 80)))
        self.max_stop_pct = min(max(float(max_stop_pct or 6.5), .4), 60.0)
        self.allow_counter_trend = bool(allow_counter_trend)
        self.long_only = bool(long_only)
        self.min_adx = float(min_adx)
        self.min_rvol = float(min_rvol)
        self.min_volume_24h_usd = float(min_liquidity_usd or 0.0)
        self.entry_min_liquidity_usd = float(entry_min_liquidity_usd or 0.0)
        self.preferred_liquidity_usd = float(preferred_liquidity_usd or 0.0)
        self.max_pump_extension_pct = max(5.0, float(kwargs.get('max_pump_extension_pct', max_pump_extension_pct)))
        self.min_tp2_rr = 1.85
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
        gain = delta.clip(lower=0).ewm(alpha=1 / max(period, 1), adjust=False).mean()
        loss = (-delta.clip(upper=0)).ewm(alpha=1 / max(period, 1), adjust=False).mean()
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

    def _htf_bias_4h(self, df):
        if df is None or len(df) < 60:
            return 'NEUTRAL'
        c = df.close
        e21 = float(self.calculate_ema(c, 21).iloc[-1])
        e50 = float(self.calculate_ema(c, 50).iloc[-1])
        e200 = float(self.calculate_ema(c, min(200, len(c))).iloc[-1])
        px = float(c.iloc[-1])
        slope_50 = float(self.calculate_ema(c, 50).iloc[-1] - self.calculate_ema(c, 50).iloc[-6])
        if px > e200 and e21 > e50 and slope_50 > 0:
            return 'LONG'
        if px < e200 and e21 < e50 and slope_50 < 0:
            return 'SHORT'
        return 'NEUTRAL'

    def _rvol(self, df, lookback=20):
        if df is None or len(df) < lookback + 2:
            return 1.0
        avg = float(df.volume.iloc[-(lookback + 1):-1].mean())
        return float(df.volume.iloc[-1]) / max(avg, 1e-12)

    def _ai_regime_probability(self, h4, h1, direction, adx, rvol, atr_pct, btc_bullish):
        """Local probabilistic AI scoring: trend persistence, wick noise, pullback quality."""
        long = direction == 'LONG'
        c1 = h1.close
        px = float(c1.iloc[-1])
        ret_3 = (px - float(c1.iloc[-4])) / max(float(c1.iloc[-4]), 1e-12) * 100
        chase_penalty = 0.0
        if long and ret_3 > 4.5:
            chase_penalty = 28.0
        elif (not long) and ret_3 < -4.5:
            chase_penalty = 28.0

        win = h1.iloc[-8:]
        ranges = (win.high - win.low).replace(0, np.nan)
        bodies = (win.close - win.open).abs()
        body_ratio = float((bodies / ranges).fillna(0.4).mean())
        noise_score = max(0.0, min(20.0, body_ratio * 25.0))

        e21 = float(self.calculate_ema(c1, 21).iloc[-1])
        e50 = float(self.calculate_ema(c1, 50).iloc[-1])
        dist_21_pct = abs(px - e21) / max(px, 1e-12) * 100
        pullback_score = 25.0 if dist_21_pct <= 1.8 else (12.0 if dist_21_pct <= 3.5 else 0.0)

        rsi14 = float(self._calculate_rsi(c1, 14).iloc[-1])
        if long:
            rsi_score = 20.0 if 38.0 <= rsi14 <= 62.0 else (8.0 if rsi14 < 68.0 else 0.0)
        else:
            rsi_score = 20.0 if 38.0 <= rsi14 <= 62.0 else (8.0 if rsi14 > 32.0 else 0.0)

        adx_score = 15.0 if adx >= 22.0 else (8.0 if adx >= self.min_adx else 0.0)
        vol_score = 10.0 if rvol >= 1.25 else (5.0 if rvol >= self.min_rvol else 0.0)
        vol_noise_penalty = 15.0 if atr_pct > 4.2 else 0.0

        btc_align = 10.0 if (btc_bullish is None or (long and btc_bullish) or ((not long) and (not btc_bullish))) else -15.0

        raw_prob = (
            pullback_score + rsi_score + noise_score + adx_score + vol_score + btc_align
            - chase_penalty - vol_noise_penalty
        )
        prob = max(5.0, min(95.0, round(raw_prob + 10.0, 1)))
        return prob, {
            'rsi14': round(rsi14, 1),
            'dist_ema21_pct': round(dist_21_pct, 2),
            'ret_3h_pct': round(ret_3, 2),
            'atr_pct': round(atr_pct, 2),
            'chase_blocked': chase_penalty > 0,
            'high_noise': atr_pct > 4.2,
        }

    def _evaluate_direction(self, direction, price, atr, adx, d1, h4, h1, m15, btc_bullish, volume_24h_usd, required_score=None):
        long = direction == 'LONG'
        c1 = h1.close
        px = float(c1.iloc[-1])
        h4_bias = self._htf_bias_4h(h4)

        e21 = float(self.calculate_ema(c1, 21).iloc[-1])
        e50 = float(self.calculate_ema(c1, 50).iloc[-1])
        e200 = float(self.calculate_ema(c1, min(200, len(c1))).iloc[-1])
        rvol = self._rvol(h1, 20)
        atr_1h = float(atr or 0.0)
        atr_pct = (atr_1h / max(px, 1e-12)) * 100.0

        ai_prob, ai_meta = self._ai_regime_probability(h4, h1, direction, adx, rvol, atr_pct, btc_bullish)

        stop_cap_pct = min(self.max_stop_pct, 6.5)
        max_sl_dist = px * (stop_cap_pct / 100.0)

        if long:
            trend_ok = px > e200 and e21 >= e50 * 0.992
            zone_low = min(e21, e50) * 0.992
            zone_high = max(e21, px) * 1.003
            entry = min(px, max(e21, px * 0.998))
            struct_sl = float(h1.low.iloc[-8:].min()) - atr_1h * 0.5
            sl = max(struct_sl, entry - max_sl_dist)
            if sl >= entry:
                sl = entry - max(max_sl_dist * 0.5, entry * 0.008)
            risk = max(entry - sl, entry * 0.005)
            tps = [entry + risk * 1.1, entry + risk * 1.85, entry + risk * 2.8]
        else:
            trend_ok = px < e200 and e21 <= e50 * 1.008
            zone_low = min(e21, px) * 0.997
            zone_high = max(e21, e50) * 1.008
            entry = max(px, min(e21, px * 1.002))
            struct_sl = float(h1.high.iloc[-8:].max()) + atr_1h * 0.5
            sl = min(struct_sl, entry + max_sl_dist)
            if sl <= entry:
                sl = entry + max(max_sl_dist * 0.5, entry * 0.008)
            risk = max(sl - entry, entry * 0.005)
            tps = [entry - risk * 1.1, entry - risk * 1.85, entry - risk * 2.8]

        reasons = []
        rejects = []
        score = int(round(ai_prob))

        if h4_bias == direction:
            score += 8
            reasons.append(f'4H {h4_bias}')
        elif not self.allow_counter_trend:
            rejects.append(f'4H ليس {direction}')
            score -= 25

        if trend_ok:
            reasons.append('EMA 200/50/21')
        else:
            rejects.append('تعارض اتجاه المتوسطات')

        if ai_meta['chase_blocked']:
            rejects.append('شمعة ممتدة — رفض المطاردة')
            score = min(score, 60)
        else:
            reasons.append(f"AI {ai_prob:.0f}%")

        if ai_meta['high_noise']:
            rejects.append('تذبذب/ذيول عالية جداً')

        reasons.append(f"RSI14 {ai_meta['rsi14']:.0f} | RVOL {rvol:.2f}x")
        score = max(0, min(100, int(score)))

        risk_pct = risk / max(entry, 1e-12) * 100
        rr = abs(tps[1] - entry) / max(risk, 1e-12)
        threshold = self.min_score if required_score is None else max(60, min(100, int(required_score)))

        if risk_pct > self.max_stop_pct:
            rejects.append('الوقف يتجاوز الحد المسموح')
        if risk_pct < 0.35:
            rejects.append('وقف ضيق جداً')
        if rr < self.min_tp2_rr:
            rejects.append('R:R أقل من 1.85')
        if ai_prob < 65.0:
            rejects.append('احتمالية AI منخفضة')
        if score < threshold:
            rejects.append(f'التقييم أقل من {threshold}')

        return {
            'direction': direction, 'score': score,
            'entry_low': min(zone_low, zone_high), 'entry_high': max(zone_low, zone_high),
            'entry_price': entry, 'stop_loss': sl, 'take_profits': tps,
            'risk_pct': risk_pct, 'rr_ratio': f'1 : {rr:.2f}', 'rr_ratio_num': rr,
            'rvol': round(float(rvol), 2),
            'reasons': reasons, 'rejects': rejects,
            'bias': f'AI {ai_prob:.0f}% | 4H {h4_bias}', 'setup_type': 'AI_REGIME_PULLBACK',
            'adx': adx,
            'diagnostics': {
                'd1': trend_ok, 'h4': h4_bias == direction, 'impulse': not ai_meta['chase_blocked'],
                'zone': ai_meta['dist_ema21_pct'] <= 3.5, 'structure': trend_ok,
                'trigger15m': not ai_meta['high_noise'], 'adx': adx >= self.min_adx,
                'momentum': ai_prob >= 65.0, 'structure_source': 'AI_REGIME_SCORER'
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
            'position_size_units': round(units, 6), 'suggested_leverage': '2x - 3x',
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
        threshold = self.min_score if required_score is None else max(60, min(100, int(required_score)))
        sides = ('LONG',) if self.long_only else ('LONG', 'SHORT')
        candidates = [
            self._evaluate_direction(side, price, atr, adx, d, h4, h1, m15, btc_bullish, volume_24h_usd, threshold)
            for side in sides
        ]
        valid = [x for x in candidates if not x['rejects'] and x['rr_ratio_num'] >= self.min_tp2_rr]
        best = max(valid, key=lambda x: x['score']) if valid else min(candidates, key=lambda x: (len(x['rejects']), -x['score']))
        detail = {
            'risk_pct': round(best['risk_pct'], 2), 'regime': best['bias'],
            'setup_type': best['setup_type'], 'mtf_summary': best['bias'],
            'confirmation_evidence': '، '.join(best['reasons']),
            'structure_source': best['diagnostics']['structure_source'],
            'entry_model': best['setup_type'],
            'rvol': best.get('rvol', 0.0),
        }
        payload = {
            'signal_id': uuid.uuid4().hex[:16], 'direction': best['direction'], 'score': best['score'],
            'entry_low': best['entry_low'], 'entry_high': best['entry_high'], 'entry_price': best['entry_price'],
            'stop_loss': best['stop_loss'], 'take_profits': best['take_profits'], 'rr_ratio': best['rr_ratio'],
            'rvol': best.get('rvol', 0.0),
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
