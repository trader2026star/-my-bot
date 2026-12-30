"""Compact Daily Breakout + EMA/MACD/SAR Momentum engine (compatible with main.py)."""
import math, uuid
import numpy as np
import pandas as pd


class StrategyEngine:
    def __init__(self, capital=10000.0, risk_per_trade=0.015, min_score=65,
                 max_stop_pct=25.0, auto_min_score=65, max_auto_risk_pct=2.0,
                 allow_counter_trend=False, min_adx=14.0, min_rvol=0.85,
                 min_liquidity_usd=5_000_000, entry_min_liquidity_usd=5_000_000,
                 preferred_liquidity_usd=10_000_000, range_extreme_low=0.25,
                 range_extreme_high=0.75, rsi_short_min=55.0, rsi_long_max=45.0,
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
        self.rsi_short_min = float(rsi_short_min)
        self.rsi_long_max = float(rsi_long_max)
        self.require_deviation = bool(require_deviation)
        self.max_pump_extension_pct = max(5.0, float(kwargs.get('max_pump_extension_pct', max_pump_extension_pct)))
        self.min_tp2_rr = 1.5
        self.fee_rate, self.slippage_rate, self.funding_buffer_rate = .0006, .0005, .0004
        self.news_filter_status = self.oi_status = 'UNAVAILABLE'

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
                if all(math.isfinite(x) for x in (ts, o, h, l, c, v)) and min(o, h, l, c) > 0:
                    rows.append([ts, o, max(h, o, c), min(l, o, c), c, max(v, 0)])
            except Exception:
                continue
        return (pd.DataFrame(rows, columns=cols).sort_values('ts').drop_duplicates('ts').reset_index(drop=True)
                if rows else pd.DataFrame(columns=cols))

    def _closed_df(self, df):
        if df is None or df.empty:
            return pd.DataFrame(columns=['ts', 'open', 'high', 'low', 'close', 'volume'])
        return df.iloc[:-1].copy().reset_index(drop=True) if len(df) > 1 else df.copy()

    def calculate_ema(self, s, p):
        return pd.to_numeric(s, errors='coerce').ewm(span=max(1, int(p)), adjust=False).mean()

    def _macd(self, s):
        c = pd.to_numeric(s, errors='coerce')
        m = c.ewm(span=12, adjust=False).mean() - c.ewm(span=26, adjust=False).mean()
        sig = m.ewm(span=9, adjust=False).mean()
        return float(m.iloc[-1]), float(sig.iloc[-1]), float((m - sig).iloc[-1])

    def _sar_bias(self, df, step=0.02, max_step=0.2):
        if df is None or len(df) < 10:
            return 'NEUTRAL'
        h, l, c = df.high.to_numpy(float), df.low.to_numpy(float), df.close.to_numpy(float)
        bull, af, ep, sar = c[-1] >= c[0], step, h[0] if c[-1] >= c[0] else l[0], l[0] if c[-1] >= c[0] else h[0]
        for i in range(1, len(c)):
            sar += af * (ep - sar)
            if bull:
                sar = min(sar, l[i - 1], l[max(0, i - 2)])
                if l[i] < sar:
                    bull, sar, ep, af = False, ep, l[i], step
                elif h[i] > ep:
                    ep, af = h[i], min(af + step, max_step)
            else:
                sar = max(sar, h[i - 1], h[max(0, i - 2)])
                if h[i] > sar:
                    bull, sar, ep, af = True, ep, h[i], step
                elif l[i] < ep:
                    ep, af = l[i], min(af + step, max_step)
        return 'BULLISH' if bull else 'BEARISH'

    def _atr(self, df, period=14):
        if df is None or len(df) < 2:
            return pd.Series(dtype=float)
        prev = df.close.shift(1).fillna(df.open)
        tr = pd.concat([(df.high - df.low).abs(), (df.high - prev).abs(), (df.low - prev).abs()], axis=1).max(axis=1)
        return tr.ewm(alpha=1 / max(period, 1), adjust=False).mean()

    def _adx(self, df, period=14):
        if df is None or len(df) < period + 2:
            return 0.0
        up, dn = df.high.diff(), -df.low.diff()
        atr = self._atr(df, period).replace(0, np.nan)
        pdi = 100 * pd.Series(np.where((up > dn) & (up > 0), up, 0), index=df.index).ewm(alpha=1 / period, adjust=False).mean() / atr
        mdi = 100 * pd.Series(np.where((dn > up) & (dn > 0), dn, 0), index=df.index).ewm(alpha=1 / period, adjust=False).mean() / atr
        z = float((100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)).ewm(alpha=1 / period, adjust=False).mean().iloc[-1])
        return round(z, 2) if math.isfinite(z) else 0.0

    def _bias(self, df):
        if df is None or len(df) < 25:
            return 'NEUTRAL'
        c = df.close
        e7, e25, e99 = self.calculate_ema(c, 7).iloc[-1], self.calculate_ema(c, 25).iloc[-1], self.calculate_ema(c, min(99, len(c))).iloc[-1]
        return 'BULLISH' if c.iloc[-1] > e7 > e25 > e99 else 'BEARISH' if c.iloc[-1] < e7 < e25 < e99 else 'NEUTRAL'

    def _htf_bias_4h(self, df):
        b = self._bias(df)
        return 'LONG' if b == 'BULLISH' else 'SHORT' if b == 'BEARISH' else 'NEUTRAL'

    def _rvol(self, df, lookback=20):
        if df is None or len(df) < lookback + 2:
            return 1.0
        avg = float(df.volume.iloc[-(lookback + 1):-1].mean())
        return float(df.volume.iloc[-1]) / max(avg, 1e-12)

    def _eval(self, direction, d, h4, h1, m15, atr_d, adx, btc_bullish, vol, threshold):
        long = direction == 'LONG'
        same, opp = ('BULLISH', 'BEARISH') if long else ('BEARISH', 'BULLISH')
        cd = float(d.close.iloc[-1])
        e7 = float(self.calculate_ema(d.close, 7).iloc[-1])
        e25 = float(self.calculate_ema(d.close, 25).iloc[-1])
        macd, sig, hist = self._macd(d.close)
        sar = self._sar_bias(d.tail(40))
        rvol = max(self._rvol(d, min(20, max(5, len(d) - 2))), self._rvol(h1, 20))
        db, h4b, h1b = self._bias(d), self._bias(h4), self._bias(h1)
        max_sl = cd * (self.max_stop_pct / 100.0)
        buf = max(float(atr_d or 0.0) * 0.5, cd * 0.02)

        if long:
            prev_hi = float(d.high.iloc[-21:-1].max()) if len(d) >= 22 else float(d.high.iloc[:-1].max())
            brk = cd > prev_hi * 0.99
            ema_ok = cd >= e7 >= e25
            macd_ok = macd > sig and hist >= 0
            sar_ok = sar == 'BULLISH'
            ext = ((cd - e7) / max(e7, 1e-12)) * 100
            over = ext > self.max_pump_extension_pct
            low_b = min(cd * 0.985, max(e7, prev_hi * 0.995))
            high_b = max(cd * 1.005, low_b * 1.015)
            entry = (low_b + high_b) / 2
            sl = max(min(e25 - buf * 0.3, entry * 0.90), entry - max_sl)
            if sl >= entry:
                sl = entry - max(max_sl * 0.5, entry * 0.01)
            risk = max(entry - sl, entry * 0.01)
            tps = [entry + risk * 1.0, entry + risk * 1.75, entry + risk * 2.5]
        else:
            prev_lo = float(d.low.iloc[-21:-1].min()) if len(d) >= 22 else float(d.low.iloc[:-1].min())
            brk = cd < prev_lo * 1.01
            ema_ok = cd <= e7 <= e25
            macd_ok = macd < sig and hist <= 0
            sar_ok = sar == 'BEARISH'
            ext = ((e7 - cd) / max(e7, 1e-12)) * 100
            over = ext > self.max_pump_extension_pct
            high_b = max(cd * 1.015, min(e7, prev_lo * 1.005))
            low_b = min(cd * 0.995, high_b * 0.985)
            entry = (low_b + high_b) / 2
            sl = min(max(e25 + buf * 0.3, entry * 1.10), entry + max_sl)
            if sl <= entry:
                sl = entry + max(max_sl * 0.5, entry * 0.01)
            risk = max(sl - entry, entry * 0.01)
            tps = [entry - risk * 1.0, entry - risk * 1.75, entry - risk * 2.5]

        score, reasons = 0, []
        for ok, pts, lbl in ((brk, 25, 'اختراق 1D'), (ema_ok, 20, 'EMA 7/25'), (macd_ok, 20, 'MACD'),
                              (sar_ok, 15, f'SAR {sar}'), (rvol >= self.min_rvol, 10, f'RVOL {rvol:.2f}x'),
                              (h4b == same or h1b == same, 10, 'تأكيد فرعي')):
            if ok:
                score += pts
                reasons.append(lbl)
        if over:
            score -= 20
        if btc_bullish is not None and ((long and not btc_bullish) or (not long and btc_bullish)):
            score -= 5
        if db == opp and not self.allow_counter_trend:
            score -= 18
        score = max(0, min(100 if (brk and ema_ok and macd_ok and sar_ok) else 92, int(score)))

        risk_pct = risk / max(entry, 1e-12) * 100
        rr = abs(tps[1] - entry) / max(risk, 1e-12)
        rejects = []
        if vol is not None and vol < self.min_volume_24h_usd:
            rejects.append('السيولة أقل من الحد')
        if over:
            rejects.append(f'تمدد {ext:.1f}%')
        if not self.allow_counter_trend and db == opp and h4b == opp:
            rejects.append('عكس الاتجاه')
        if risk_pct > self.max_stop_pct or risk_pct < 0.30:
            rejects.append('الوقف خارج الحدود')
        if rr < self.min_tp2_rr:
            rejects.append('R:R أقل من المطلوب')
        if score < threshold:
            rejects.append(f'التقييم < {threshold}')

        bias = f'1D {db} / 4H {h4b} / 1H {h1b}'
        return {
            'direction': direction, 'score': score, 'entry_low': low_b, 'entry_high': high_b,
            'entry_price': entry, 'stop_loss': sl, 'take_profits': tps, 'risk_pct': risk_pct,
            'rr_ratio': f'1 : {rr:.2f}', 'rr_ratio_num': rr, 'reasons': reasons, 'rejects': rejects,
            'bias': bias, 'setup_type': 'DAILY_BREAKOUT_MOMENTUM', 'adx': adx,
            'diagnostics': {'d1': brk, 'h4': h4b == same, 'impulse': ema_ok, 'zone': not over,
                            'structure': sar_ok, 'trigger15m': macd_ok, 'adx': adx >= self.min_adx,
                            'momentum': macd_ok and sar_ok, 'structure_source': 'DAILY_EMA_MACD_SAR'}
        }

    def analyze_multi_timeframe(self, ohlcv_daily=None, ohlcv_4h=None, ohlcv_1h=None, ohlcv_15m=None,
                                asset_type='crypto', btc_bullish=True, btc_closes=None,
                                funding_rate=None, volume_24h_usd=None, order_book=None, required_score=None):
        d, h4, h1, m15 = [self._closed_df(self.prepare_dataframe(x)) for x in (ohlcv_daily, ohlcv_4h, ohlcv_1h, ohlcv_15m)]
        price = float(d.close.iloc[-1]) if len(d) else (float(m15.close.iloc[-1]) if len(m15) else 0)
        if min(map(len, (d, h4, h1, m15))) < 20:
            return 'WAIT', price, {'direction': 'WAIT', 'score': 0, 'reason': 'بيانات غير كافية', 'details': {}}
        atr = float(self._atr(d).iloc[-1]) if len(d) > 1 else 0.0
        adx = self._adx(d)
        th = self.min_score if required_score is None else max(55, min(100, int(required_score)))
        cands = [self._eval(side, d, h4, h1, m15, atr, adx, btc_bullish, volume_24h_usd, th) for side in ('LONG', 'SHORT')]
        valid = [x for x in cands if not x['rejects'] and x['rr_ratio_num'] >= self.min_tp2_rr]
        best = max(valid, key=lambda x: x['score']) if valid else min(cands, key=lambda x: (len(x['rejects']), -x['score']))
        detail = {'risk_pct': round(best['risk_pct'], 2), 'regime': best['bias'], 'setup_type': best['setup_type'],
                  'mtf_summary': best['bias'], 'confirmation_evidence': '، '.join(best['reasons']),
                  'structure_source': best['diagnostics']['structure_source'], 'entry_model': best['setup_type']}
        if valid and asset_type == 'crypto':
            return best['direction'], price, {
                'signal_id': uuid.uuid4().hex[:16], 'direction': best['direction'], 'score': best['score'],
                'entry_low': best['entry_low'], 'entry_high': best['entry_high'], 'entry_price': best['entry_price'],
                'stop_loss': best['stop_loss'], 'take_profits': best['take_profits'], 'rr_ratio': best['rr_ratio'],
                'reason': ' | '.join(best['reasons']), 'details': {**detail, 'diagnostics': best['diagnostics']},
                'setup_type': best['setup_type']
            }
        return 'WAIT', price, {'direction': 'WAIT', 'score': best['score'],
                                'reason': 'WAIT — ' + (' | '.join(best['rejects']) or 'NO TRADE'),
                                'details': {**detail, 'diagnostics': best['diagnostics']}}

    def calculate_risk_management(self, entry_price, stop_loss, risk_pct=None, regime='1D', halve_size=False):
        entry, sl = max(float(entry_price or 0), 1e-12), float(stop_loss or entry * 0.99)
        dist = abs(entry - sl)
        req = self.default_risk_pct if risk_pct is None else float(risk_pct)
        eff = min(max(req / 100 if req > 1 else req, .001), self.max_risk_cap_pct) * (.5 if halve_size else 1)
        units = self.capital * eff / max(dist + entry * (self.fee_rate * 2 + self.slippage_rate + self.funding_buffer_rate), 1e-12)
        return {'capital': self.capital, 'effective_risk_budget_pct': round(eff * 100, 2),
                'risk_cash': round(self.capital * eff, 2), 'risk_pct': round(dist / entry * 100, 2),
                'position_size_units': round(units, 6)}

    def evaluate_open_position(self, direction, entry_price, stop_loss, take_profits, current_price, candles_15m=None):
        e, s, p, t = float(entry_price), float(stop_loss), float(current_price), list(take_profits or [])
        long = direction == 'LONG'
        if not e or not p:
            return {'action': 'HOLD', 'new_stop_loss': s, 'r_result': 0, 'message': ''}
        if (p <= s if long else p >= s):
            return {'action': 'STOP_HIT', 'new_stop_loss': s, 'r_result': -1, 'message': 'وقف الخسارة'}
        for i in range(min(3, len(t)) - 1, -1, -1):
            if (p >= float(t[i]) if long else p <= float(t[i])):
                signed = (p - e) if long else (e - p)
                return {'action': f'TP{i+1}_REACHED', 'new_stop_loss': e if i == 0 else float(t[i - 1]),
                        'r_result': round(signed / max(abs(e - s), 1e-12), 2), 'message': f'TP{i+1} تحقق'}
        return {'action': 'HOLD', 'new_stop_loss': s, 'r_result': 0, 'message': ''}
