"""SMC Liquidity Sweep + CHoCH + Supply/Demand Pullback Engine (4H Bias / 1H Execution)."""
import logging, math, uuid
import numpy as np
import pandas as pd

log = logging.getLogger('SmcSweepSdEngine')


class StrategyEngine:
    def __init__(self, capital=10000.0, risk_per_trade=0.015, min_score=75,
                 max_stop_pct=8.0, auto_min_score=75, max_auto_risk_pct=2.0,
                 allow_counter_trend=False, min_adx=14.0, min_rvol=0.85,
                 min_liquidity_usd=0.0, entry_min_liquidity_usd=0.0,
                 preferred_liquidity_usd=0.0, max_pump_extension_pct=250.0,
                 long_only=False, **kwargs):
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
        self.long_only = bool(long_only)
        self.min_adx = float(min_adx)
        self.min_rvol = float(min_rvol)
        self.min_volume_24h_usd = float(min_liquidity_usd or 0.0)
        self.entry_min_liquidity_usd = float(entry_min_liquidity_usd or 0.0)
        self.preferred_liquidity_usd = float(preferred_liquidity_usd or 0.0)
        self.max_pump_extension_pct = max(5.0, float(kwargs.get('max_pump_extension_pct', max_pump_extension_pct)))
        self.min_tp2_rr = 1.75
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

    def _detect_smc_setup(self, h1, direction):
        """Detect Liquidity Sweep (SSL/BSL) + CHoCH + Pullback into Demand/Supply zone."""
        if h1 is None or len(h1) < 35:
            return None
        long = direction == 'LONG'
        px = float(h1.close.iloc[-1])
        win = h1.iloc[-30:]
        ref = win.iloc[:-8]
        recent = win.iloc[-8:]

        if long:
            prev_low = float(ref.low.min())
            sweep_low = float(recent.low.min())
            swept_ssl = sweep_low < prev_low
            recent_high = float(recent.iloc[:-2].high.max()) if len(recent) > 3 else float(recent.high.max())
            choch_ok = float(h1.close.iloc[-2:].max()) > recent_high or px > float(ref.close.iloc[-5:].max())
            demand_low = sweep_low
            demand_high = min(px, float(demand_low + (float(recent.high.max()) - demand_low) * 0.45))
            in_pullback_zone = (px >= demand_low) and (px <= demand_high * 1.015)
            candle_range = max(float(h1.high.iloc[-1] - h1.low.iloc[-1]), 1e-12)
            lower_wick = max(min(float(h1.open.iloc[-1]), px) - float(h1.low.iloc[-1]), 0.0)
            rejection_ok = (lower_wick / candle_range >= 0.25) or (px > float(h1.open.iloc[-1]))
            return {
                'sweep': swept_ssl,
                'choch': choch_ok,
                'zone_low': demand_low,
                'zone_high': max(demand_low, demand_high),
                'in_zone': in_pullback_zone,
                'rejection': rejection_ok,
                'swing_target': float(ref.high.max()),
            }
        else:
            prev_high = float(ref.high.max())
            sweep_high = float(recent.high.max())
            swept_bsl = sweep_high > prev_high
            recent_low = float(recent.iloc[:-2].low.min()) if len(recent) > 3 else float(recent.low.min())
            choch_ok = float(h1.close.iloc[-2:].min()) < recent_low or px < float(ref.close.iloc[-5:].min())
            supply_high = sweep_high
            supply_low = max(px, float(supply_high - (supply_high - float(recent.low.min())) * 0.45))
            in_pullback_zone = (px <= supply_high) and (px >= supply_low * 0.985)
            candle_range = max(float(h1.high.iloc[-1] - h1.low.iloc[-1]), 1e-12)
            upper_wick = max(float(h1.high.iloc[-1]) - max(float(h1.open.iloc[-1]), px), 0.0)
            rejection_ok = (upper_wick / candle_range >= 0.25) or (px < float(h1.open.iloc[-1]))
            return {
                'sweep': swept_bsl,
                'choch': choch_ok,
                'zone_low': min(supply_low, supply_high),
                'zone_high': supply_high,
                'in_zone': in_pullback_zone,
                'rejection': rejection_ok,
                'swing_target': float(ref.low.min()),
            }

    def _evaluate_direction(self, direction, price, atr, adx, d1, h4, h1, m15, btc_bullish, volume_24h_usd, required_score=None):
        long = direction == 'LONG'
        c = h1.close
        px = float(c.iloc[-1])
        h4_bias = self._htf_bias_4h(h4)
        e200 = float(self.calculate_ema(c, min(200, len(c))).iloc[-1])
        rvol = self._rvol(h1, 20)
        atr_1h_s = self._calculate_atr(h1)
        atr_1h = float(atr_1h_s.iloc[-1]) if len(atr_1h_s) else float(atr or 0.0)

        smc = self._detect_smc_setup(h1, direction)
        if smc is None:
            return {
                'direction': direction, 'score': 0, 'entry_low': px, 'entry_high': px,
                'entry_price': px, 'stop_loss': px, 'take_profits': [px, px, px],
                'risk_pct': 0.0, 'rr_ratio': '1 : 0.00', 'rr_ratio_num': 0.0,
                'reasons': [], 'rejects': ['بيانات غير كافية'], 'bias': f'4H {h4_bias}',
                'setup_type': 'SMC_SWEEP_SD_PULLBACK', 'adx': adx, 'diagnostics': {}
            }

        htf_ok = (h4_bias == direction) or self.allow_counter_trend
        trend_200_ok = (px > e200) if long else (px < e200)
        stop_cap_pct = min(self.max_stop_pct, 8.0)
        max_sl_dist = px * (stop_cap_pct / 100.0)

        if long:
            entry = px
            low_b = smc['zone_low']
            high_b = max(smc['zone_high'], px * 1.002)
            sl = max(smc['zone_low'] - atr_1h * 0.4, entry - max_sl_dist)
            if sl >= entry:
                sl = entry - max(max_sl_dist * 0.5, entry * 0.01)
            risk = max(entry - sl, entry * 0.005)
            tp1 = max(entry + risk * 1.0, min(smc['swing_target'], entry + risk * 1.5))
            tps = [tp1, entry + risk * 1.75, entry + risk * 2.5]
        else:
            entry = px
            low_b = min(smc['zone_low'], px * 0.998)
            high_b = smc['zone_high']
            sl = min(smc['zone_high'] + atr_1h * 0.4, entry + max_sl_dist)
            if sl <= entry:
                sl = entry + max(max_sl_dist * 0.5, entry * 0.01)
            risk = max(sl - entry, entry * 0.005)
            tp1 = min(entry - risk * 1.0, max(smc['swing_target'], entry - risk * 1.5))
            tps = [tp1, entry - risk * 1.75, entry - risk * 2.5]

        score = 0
        reasons = []
        rejects = []

        for ok, pts, lbl in (
            (htf_ok, 20, f'4H {h4_bias}'),
            (smc['sweep'], 25, 'SSL Sweep' if long else 'BSL Sweep'),
            (smc['choch'], 20, 'CHoCH'),
            (smc['in_zone'], 15, 'Demand Zone' if long else 'Supply Zone'),
            (smc['rejection'], 10, 'Wick Rejection'),
            (trend_200_ok, 5, 'EMA 200'),
            (rvol >= self.min_rvol, 5, f'RVOL {rvol:.2f}x'),
        ):
            if ok:
                score += pts
                reasons.append(lbl)

        if btc_bullish is not None and ((long and not btc_bullish) or (not long and btc_bullish)):
            score -= 10
        if not self.allow_counter_trend and h4_bias != direction:
            score -= 25
            rejects.append(f'4H ليس {direction}')
        if not smc['sweep']:
            rejects.append('لا يوجد سحب سيولة (Sweep)')
        if not smc['choch']:
            rejects.append('لا يوجد CHoCH مؤكد')
        if not smc['in_zone']:
            rejects.append('السعر خارج منطقة الطلب/العرض')

        score = max(0, min(100, int(score)))
        risk_pct = risk / max(entry, 1e-12) * 100
        rr = abs(tps[1] - entry) / max(risk, 1e-12)
        threshold = self.min_score if required_score is None else max(55, min(100, int(required_score)))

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
            'entry_low': min(low_b, high_b), 'entry_high': max(low_b, high_b),
            'entry_price': entry, 'stop_loss': sl, 'take_profits': tps,
            'risk_pct': risk_pct, 'rr_ratio': f'1 : {rr:.2f}', 'rr_ratio_num': rr,
            'reasons': reasons, 'rejects': rejects,
            'bias': f'1H SMC | 4H {h4_bias}', 'setup_type': 'SMC_SWEEP_SD_PULLBACK',
            'adx': adx,
            'diagnostics': {
                'd1': trend_200_ok, 'h4': h4_bias == direction, 'impulse': smc['sweep'],
                'zone': smc['in_zone'], 'structure': smc['choch'], 'trigger15m': smc['rejection'],
                'adx': adx >= self.min_adx, 'momentum': smc['sweep'] and smc['choch'],
                'structure_source': 'SMC_SWEEP_CHOCH_SD'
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
