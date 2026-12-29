"""MY EXPERT Reclaim & Support/Resistance Retest signal engine. Signal-only."""
import logging, math, uuid
from typing import Any, Dict, List, Optional
import numpy as np
import pandas as pd

log = logging.getLogger('ReclaimEngine')


class StrategyEngine:
    def __init__(self, capital=10000.0, risk_per_trade=0.015, min_score=70,
                 max_stop_pct=25.0, auto_min_score=70, max_auto_risk_pct=2.0,
                 allow_counter_trend=False, min_adx=14.0, min_rvol=0.75,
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
        self.max_stop_pct = min(max(float(max_stop_pct or 25.0), .3), 60.0)
        self.allow_counter_trend = bool(allow_counter_trend)
        self.min_adx = float(min_adx)
        self.min_rvol = float(min_rvol)
        self.min_volume_24h_usd = float(min_liquidity_usd)
        self.entry_min_liquidity_usd = float(entry_min_liquidity_usd)
        self.preferred_liquidity_usd = float(preferred_liquidity_usd)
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

    def _rvol(self, df, lookback=20):
        if df is None or len(df) < lookback + 2:
            return 1.0
        avg = float(df.volume.iloc[-(lookback + 1):-1].mean())
        last = float(df.volume.iloc[-1])
        return last / max(avg, 1e-12)

    def _evaluate_reclaim(self, direction, d, h4, h1, m15, atr, adx, btc_bullish, volume_24h_usd, threshold):
        long = direction == 'LONG'
        same = 'BULLISH' if long else 'BEARISH'
        opposite = 'BEARISH' if long else 'BULLISH'

        h4_win = h4.iloc[-30:-1]
        h1_win = h1.iloc[-24:-1]
        if len(h4_win) < 10 or len(h1_win) < 10:
            return None

        c15 = float(m15.close.iloc[-1])
        o15 = float(m15.open.iloc[-1])
        c1 = float(h1.close.iloc[-1])
        o1 = float(h1.open.iloc[-1])
        c4 = float(h4.close.iloc[-1])

        rsi15 = self._calculate_rsi(m15.close, 14)
        rvol15 = self._rvol(m15, 20)
        rvol4 = self._rvol(h4, 20)

        max_sl_dist = c15 * (self.max_stop_pct / 100.0)

        if long:
            pivot = float(h1.iloc[-12:-1].low.quantile(0.35))
            band_low = min(pivot * 0.996, c15 * 0.995)
            band_high = max(pivot * 1.004, c15 * 1.005)
            if (band_high - band_low) / max(c15, 1e-12) > 0.025:
                band_low, band_high = c15 * 0.992, c15 * 1.008
            entry = (band_low + band_high) / 2
            reclaimed_15m = (c15 >= pivot * 0.997) and (float(m15.low.iloc[-6:].min()) <= pivot * 1.01)
            reclaimed_1h = (c1 >= pivot * 0.995)
            h4_ok = c4 >= float(h4.low.iloc[-4:-1].min()) * 0.992
            rsi_ok = rsi15 >= 45.0
            candle_ok = c15 > o15 or c1 > o1
            raw_sl = min(float(h1.low.iloc[-10:].min()), pivot) * 0.988
            sl = max(raw_sl, entry - max_sl_dist)
            if sl >= entry:
                sl = entry - max(max_sl_dist * 0.5, entry * 0.004)
            risk = max(entry - sl, entry * 0.004)
            tps = [entry + risk * 0.85, entry + risk * 1.70, entry + risk * 2.55]
        else:
            pivot = float(h1.iloc[-12:-1].high.quantile(0.65))
            band_low = min(pivot * 0.996, c15 * 0.995)
            band_high = max(pivot * 1.004, c15 * 1.005)
            if (band_high - band_low) / max(c15, 1e-12) > 0.025:
                band_low, band_high = c15 * 0.992, c15 * 1.008
            entry = (band_low + band_high) / 2
            reclaimed_15m = (c15 <= pivot * 1.003) and (float(m15.high.iloc[-6:].max()) >= pivot * 0.99)
            reclaimed_1h = (c1 <= pivot * 1.005)
            h4_ok = c4 <= float(h4.high.iloc[-4:-1].max()) * 1.008
            rsi_ok = rsi15 <= 55.0
            candle_ok = c15 < o15 or c1 < o1
            raw_sl = max(float(h1.high.iloc[-10:].max()), pivot) * 1.012
            sl = min(raw_sl, entry + max_sl_dist)
            if sl <= entry:
                sl = entry + max(max_sl_dist * 0.5, entry * 0.004)
            risk = max(sl - entry, entry * 0.004)
            tps = [entry - risk * 0.85, entry - risk * 1.70, entry - risk * 2.55]

        d_bias = self._tf_bias(d)
        h4_bias = self._tf_bias(h4)
        h1_bias = self._tf_bias(h1)

        score = 0
        reasons = []
        checks = [
            (reclaimed_15m, 22, 'استعادة المستوى على 15M'),
            (reclaimed_1h, 16, 'ثبات 1H قرب النطاق'),
            (h4_ok, 14, 'عدم كسر إبطال 4H'),
            (candle_ok, 12, 'شمعة تأكيد'),
            (rvol15 >= self.min_rvol or rvol4 >= 1.0, 10, f'فوليوم {max(rvol15, rvol4):.2f}x'),
            (rsi_ok, 10, f'RSI15 {rsi15:.1f}'),
            (h4_bias == same, 10, 'توافق 4H'),
            (d_bias == same, 8, 'توافق 1D'),
            (adx >= self.min_adx, 6, 'ADX'),
        ]
        for ok, pts, label in checks:
            if ok:
                score += pts
                reasons.append(label)

        if btc_bullish is not None and ((long and not btc_bullish) or (not long and btc_bullish)):
            score -= 4
        if h4_bias == opposite and not self.allow_counter_trend:
            score -= 18

        score = max(0, min(100, int(score)))
        risk_pct = risk / max(entry, 1e-12) * 100
        rr = abs(tps[1] - entry) / max(risk, 1e-12)

        rejects = []
        if volume_24h_usd is not None and volume_24h_usd < self.min_volume_24h_usd:
            rejects.append('السيولة أقل من الحد')
        if not self.allow_counter_trend and d_bias == opposite and h4_bias == opposite and h1_bias == opposite:
            rejects.append('عكس الاتجاه العام على كل الفريمات')
        if risk_pct > self.max_stop_pct:
            rejects.append('وقف الخسارة يتجاوز الحد المسموح')
        if risk_pct < 0.15:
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
            'setup_type': 'RECLAIM_RANGE_15M_1H_4H',
            'adx': adx,
            'diagnostics': {
                'd1': d_bias == same, 'h4': h4_ok, 'impulse': h4_ok,
                'zone': reclaimed_1h, 'structure': reclaimed_15m,
                'trigger15m': candle_ok, 'adx': adx >= self.min_adx,
                'momentum': rsi_ok, 'structure_source': 'RECLAIM_PIVOT'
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
        threshold = self.min_score if required_score is None else max(60, min(100, int(required_score)))

        candidates = [
            x for x in (
                self._evaluate_reclaim('LONG', d, h4, h1, m15, atr, adx, btc_bullish, volume_24h_usd, threshold),
                self._evaluate_reclaim('SHORT', d, h4, h1, m15, atr, adx, btc_bullish, volume_24h_usd, threshold),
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
                return {'action': f'TP{i+1}_REACHED', 'new_stop_loss': e if i == 0 else float(t[i - 1]), 'r_result': round(abs(p - e) / max(abs(e - s), 1e-12), 2), 'message': f'TP{i+1} تحقق'}
        return {'action': 'HOLD', 'new_stop_loss': s, 'r_result': 0, 'message': ''}
