"""SMC + Price Action + Fibonacci (4H -> 1H -> 15m) signal engine. Signal-only."""
import logging, math, uuid
import numpy as np
import pandas as pd

log = logging.getLogger('SmcFibEngine')


class StrategyEngine:
    def __init__(self, capital=10000.0, risk_per_trade=0.015, min_score=65,
                 max_stop_pct=25.0, auto_min_score=65, max_auto_risk_pct=2.0,
                 allow_counter_trend=False, min_adx=14.0, min_rvol=0.85,
                 min_liquidity_usd=5_000_000, entry_min_liquidity_usd=5_000_000,
                 preferred_liquidity_usd=10_000_000, max_pump_extension_pct=250.0, **kwargs):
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
        e20 = float(self.calculate_ema(c, 20).iloc[-1])
        e50 = float(self.calculate_ema(c, min(50, len(c))).iloc[-1])
        px = float(c.iloc[-1])
        if px > e20 > e50:
            return 'LONG'
        if px < e20 < e50:
            return 'SHORT'
        return 'NEUTRAL'

    def _rvol(self, df, lookback=20):
        if df is None or len(df) < lookback + 2:
            return 1.0
        avg = float(df.volume.iloc[-(lookback + 1):-1].mean())
        return float(df.volume.iloc[-1]) / max(avg, 1e-12)

    def _detect_smc_1h(self, h1):
        prev_hi = float(h1.high.iloc[-21:-1].max())
        prev_lo = float(h1.low.iloc[-21:-1].min())
        last = h1.iloc[-1]
        c = float(last.close)
        h = float(last.high)
        l = float(last.low)
        bos_bull = c > prev_hi
        bos_bear = c < prev_lo
        sweep_low = l < prev_lo and c > prev_lo
        sweep_high = h > prev_hi and c < prev_hi
        fvg_bull = False
        fvg_bear = False
        if len(h1) >= 3:
            c1, c3 = h1.iloc[-3], h1.iloc[-1]
            fvg_bull = float(c3.low) > float(c1.high)
            fvg_bear = float(c3.high) < float(c1.low)
        ob_bull = (float(h1.iloc[-2].close) < float(h1.iloc[-2].open)) and bos_bull
        ob_bear = (float(h1.iloc[-2].close) > float(h1.iloc[-2].open)) and bos_bear
        return {
            'bos_bull': bos_bull, 'bos_bear': bos_bear,
            'sweep_low': sweep_low, 'sweep_high': sweep_high,
            'fvg_bull': fvg_bull, 'fvg_bear': fvg_bear,
            'ob_bull': ob_bull, 'ob_bear': ob_bear,
        }

    def _fib_zone_check(self, df, direction):
        swing_hi = float(df.high.iloc[-50:].max())
        swing_lo = float(df.low.iloc[-50:].min())
        rng = max(swing_hi - swing_lo, 1e-12)
        px = float(df.close.iloc[-1])
        if direction == 'LONG':
            # Retracement from swing_hi down toward swing_lo: 0.618 - 0.886 discount zone
            retr = (swing_hi - px) / rng
            in_zone = 0.50 <= retr <= 0.92
            ote_low = swing_hi - rng * 0.886
            ote_high = swing_hi - rng * 0.618
        else:
            # Retracement from swing_lo up toward swing_hi: 0.618 - 0.886 premium zone
            retr = (px - swing_lo) / rng
            in_zone = 0.50 <= retr <= 0.92
            ote_low = swing_lo + rng * 0.618
            ote_high = swing_lo + rng * 0.886
        return in_zone, retr, min(ote_low, ote_high), max(ote_low, ote_high)

    def _candle_pattern_15m(self, m15):
        row = m15.iloc[-1]
        o, h, l, c = float(row.open), float(row.high), float(row.low), float(row.close)
        rng = max(h - l, 1e-12)
        body = abs(c - o)
        upper_wick = h - max(o, c)
        lower_wick = min(o, c) - l
        if body <= rng * 0.12 and rng > 0:
            return 'DOJI'
        if lower_wick >= body * 2.0 and upper_wick <= rng * 0.2:
            return 'HAMMER_BULL'
        if upper_wick >= body * 2.0 and lower_wick <= rng * 0.2:
            return 'SHOOTING_STAR_BEAR'
        if body >= rng * 0.78:
            return 'MARUBOZU_BULL' if c > o else 'MARUBOZU_BEAR'
        return 'NONE'

    def _evaluate_direction(self, direction, price, atr, adx, d1, h4, h1, m15, btc_bullish, volume_24h_usd, required_score=None):
        long = direction == 'LONG'
        h4_bias = self._htf_bias_4h(h4)
        smc = self._detect_smc_1h(h1)
        fib_ok, retr, fib_low, fib_high = self._fib_zone_check(h4, direction)
        candle_pat = self._candle_pattern_15m(m15)
        rvol = max(self._rvol(h1, 20), self._rvol(m15, 20))

        px = float(m15.close.iloc[-1])
        atr_15m_s = self._calculate_atr(m15)
        atr_15m = float(atr_15m_s.iloc[-1]) if len(atr_15m_s) else float(atr or 0.0)
        stop_cap_pct = min(self.max_stop_pct, 18.0)
        max_sl_dist = px * (stop_cap_pct / 100.0)

        if long:
            htf_ok = h4_bias == 'LONG'
            smc_bos = smc['bos_bull']
            smc_zone = smc['fvg_bull'] or smc['ob_bull']
            sweep_ok = smc['sweep_low']
            candle_ok = candle_pat in ('HAMMER_BULL', 'MARUBOZU_BULL', 'DOJI')
            entry = px
            low_b = min(px * 0.99, fib_low) if fib_ok else px * 0.985
            high_b = max(px * 1.005, min(px * 1.015, fib_high)) if fib_ok else px * 1.015
            swing_sl = float(m15.low.iloc[-12:].min()) - atr_15m * 0.5
            sl = max(swing_sl, entry - max_sl_dist)
            if sl >= entry:
                sl = entry - max(max_sl_dist * 0.4, entry * 0.01)
            risk = max(entry - sl, entry * 0.01)
            tps = [entry + risk * 1.0, entry + risk * 1.75, entry + risk * 2.5]
        else:
            htf_ok = h4_bias == 'SHORT'
            smc_bos = smc['bos_bear']
            smc_zone = smc['fvg_bear'] or smc['ob_bear']
            sweep_ok = smc['sweep_high']
            candle_ok = candle_pat in ('SHOOTING_STAR_BEAR', 'MARUBOZU_BEAR', 'DOJI')
            entry = px
            low_b = max(px * 0.985, fib_low) if fib_ok else px * 0.985
            high_b = max(px * 1.01, fib_high) if fib_ok else px * 1.015
            swing_sl = float(m15.high.iloc[-12:].max()) + atr_15m * 0.5
            sl = min(swing_sl, entry + max_sl_dist)
            if sl <= entry:
                sl = entry + max(max_sl_dist * 0.4, entry * 0.01)
            risk = max(sl - entry, entry * 0.01)
            tps = [entry - risk * 1.0, entry - risk * 1.75, entry - risk * 2.5]

        score = 0
        reasons = []
        rejects = []

        for ok, pts, lbl in (
            (htf_ok, 25, f'4H {h4_bias}'),
            (smc_bos, 20, 'BOS 1H'),
            (smc_zone, 15, 'OB/FVG 1H'),
            (fib_ok, 15, f'Fib {retr*100:.1f}%'),
            (sweep_ok, 10, 'Liquidity Sweep'),
            (candle_ok, 10, f'Candle {candle_pat}'),
            (rvol >= self.min_rvol, 5, f'RVOL {rvol:.2f}x'),
        ):
            if ok:
                score += pts
                reasons.append(lbl)

        if btc_bullish is not None and ((long and not btc_bullish) or (not long and btc_bullish)):
            score -= 5
        if not self.allow_counter_trend and not htf_ok and h4_bias != 'NEUTRAL':
            score -= 15

        score = max(0, min(100, int(score)))
        risk_pct = risk / max(entry, 1e-12) * 100
        rr = abs(tps[1] - entry) / max(risk, 1e-12)
        threshold = self.min_score if required_score is None else max(55, min(100, int(required_score)))

        if volume_24h_usd is not None and volume_24h_usd < self.min_volume_24h_usd:
            rejects.append('السيولة أقل من الحد')
        if not self.allow_counter_trend and not htf_ok and h4_bias != 'NEUTRAL':
            rejects.append('عكس اتجاه 4H')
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
            'bias': f'4H {h4_bias} | SMC+FIB', 'setup_type': 'SMC_FIB_PRICE_ACTION',
            'adx': adx,
            'diagnostics': {
                'd1': htf_ok, 'h4': htf_ok, 'impulse': smc_bos, 'zone': fib_ok or smc_zone,
                'structure': smc_zone, 'trigger15m': candle_ok, 'adx': adx >= self.min_adx,
                'momentum': sweep_ok or smc_bos, 'structure_source': 'SMC_FIB_15M_CANDLES'
            }
        }

    def calculate_risk_management(self, entry_price, stop_loss, risk_pct=None, regime='4H', halve_size=False):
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
        price = float(m15.close.iloc[-1]) if len(m15) else (float(d.close.iloc[-1]) if len(d) else 0)
        if min(map(len, (d, h4, h1, m15))) < 20:
            return 'WAIT', price, {'direction': 'WAIT', 'score': 0, 'reason': 'بيانات شموع مغلقة غير كافية', 'details': {}}
        atr_s = self._calculate_atr(h4)
        atr = float(atr_s.iloc[-1]) if len(atr_s) else 0.0
        adx = self._calculate_adx(h4)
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
