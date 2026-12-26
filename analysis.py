import math
import uuid
import numpy as np
import pandas as pd


class StrategyEngine:
    """محرك SMC + Golden Fib (1D/4H/1H/15M) مع فلاتر EMA50 وVWAP."""

    def __init__(
        self,
        capital=10000.0,
        risk_per_trade=0.015,
        min_score=70,
        max_stop_pct=6.5,
        min_stop_pct=1.0,
        max_rr=6.0,
        min_rvol=0.50,
        min_liquidity_usd=3e6,
        entry_min_liquidity_usd=3e6,
        preferred_liquidity_usd=15e6,
    ):
        self.capital = max(float(capital or 10000), 100.0)
        r = float(risk_per_trade or 0.015)
        self.default_risk_pct = r / 100.0 if r > 1.0 else r
        self.min_score = int(min_score or 70)
        self.max_stop_pct = float(max_stop_pct or 6.5)
        self.min_stop_pct = float(min_stop_pct or 1.0)
        self.max_rr = float(max_rr or 6.0)
        self.min_rvol = float(min_rvol or 0.50)
        self.min_liquidity_usd = float(min_liquidity_usd or 0.0)
        self.entry_min_liquidity_usd = float(entry_min_liquidity_usd or 0.0)
        self.preferred_liquidity_usd = float(preferred_liquidity_usd or 15e6)

    def prepare_dataframe(self, bars):
        cols = ['ts', 'open', 'high', 'low', 'close', 'volume']
        if isinstance(bars, pd.DataFrame):
            d = bars.copy()
            if not set(cols).issubset(d.columns):
                return pd.DataFrame(columns=cols)
            return (
                d[cols]
                .apply(pd.to_numeric, errors='coerce')
                .dropna()
                .sort_values('ts')
                .drop_duplicates('ts')
                .reset_index(drop=True)
            )
        rows = []
        for b in bars or []:
            try:
                if len(b) < 6:
                    continue
                x = list(map(float, b[:6]))
                if not all(math.isfinite(z) for z in x) or min(x[1:5]) <= 0:
                    continue
                rows.append([x[0], x[1], max(x[2], x[1], x[4]), min(x[3], x[1], x[4]), x[4], max(0.0, x[5])])
            except Exception:
                continue
        if not rows:
            return pd.DataFrame(columns=cols)
        return (
            pd.DataFrame(rows, columns=cols)
            .sort_values('ts')
            .drop_duplicates('ts')
            .reset_index(drop=True)
        )

    def _closed(self, df):
        if df is None or len(df) < 2:
            return pd.DataFrame()
        return df.iloc[:-1].copy().reset_index(drop=True)

    def _ema(self, s, n):
        return s.astype(float).ewm(span=n, adjust=False).mean()

    def _vwap(self, df):
        sub = df.tail(96)
        tp = (sub.high + sub.low + sub.close) / 3.0
        vol = sub.volume.replace(0.0, np.nan)
        vwap = (tp * vol).sum() / vol.sum()
        if not math.isfinite(float(vwap or 0.0)):
            return float(sub.close.iloc[-1])
        return float(vwap)

    def _trend_1d(self, d1):
        c = d1.close.astype(float)
        ema50 = float(self._ema(c, 50).iloc[-1])
        px = float(c.iloc[-1])
        prev = float(c.iloc[-6]) if len(c) >= 6 else px
        if px >= ema50 and px >= prev:
            return 'BULL'
        if px <= ema50 and px <= prev:
            return 'BEAR'
        return 'RANGE'

    def _wave_4h(self, h4):
        sub = h4.tail(60)
        hi = float(sub.high.max())
        lo = float(sub.low.min())
        hi_idx = int(sub.high.values.argmax())
        lo_idx = int(sub.low.values.argmin())
        wave = 'BULL' if lo_idx < hi_idx else 'BEAR'
        rng = max(hi - lo, 1e-12)
        if wave == 'BULL':
            fibs = {
                '0.500': hi - rng * 0.500,
                '0.618': hi - rng * 0.618,
                '0.705': hi - rng * 0.705,
                '0.786': hi - rng * 0.786,
            }
        else:
            fibs = {
                '0.500': lo + rng * 0.500,
                '0.618': lo + rng * 0.618,
                '0.705': lo + rng * 0.705,
                '0.786': lo + rng * 0.786,
            }
        return wave, hi, lo, fibs

    def _smc_checks(self, side, h1, m15):
        h_high = h1.high.astype(float)
        h_low = h1.low.astype(float)
        h_close = h1.close.astype(float)
        h_open = h1.open.astype(float)

        m_high = m15.high.astype(float)
        m_low = m15.low.astype(float)
        m_close = m15.close.astype(float)
        m_open = m15.open.astype(float)

        checks = {}
        if side == 'LONG':
            prev_low_4h_proxy = float(h_low.iloc[-12:-2].min())
            sweep = bool(float(h_low.iloc[-1]) < prev_low_4h_proxy and float(h_close.iloc[-1]) > prev_low_4h_proxy)
            bos = bool(float(m_close.iloc[-1]) > float(m_high.iloc[-8:-1].max()))
            choch = bool(float(h_close.iloc[-1]) > float(h_high.iloc[-6:-1].max()) and float(h_open.iloc[-2]) > float(h_close.iloc[-2]))
            fvg = bool(float(m_low.iloc[-1]) > float(m_high.iloc[-3]))
            ob_idx = int((m_close.iloc[-12:-2] < m_open.iloc[-12:-2]).values.nonzero()[0][-1]) if (m_close.iloc[-12:-2] < m_open.iloc[-12:-2]).any() else None
            ob = False
            if ob_idx is not None:
                ob_zone_lo = float(m_low.iloc[-12:-2].iloc[ob_idx])
                ob_zone_hi = float(m_high.iloc[-12:-2].iloc[ob_idx])
                ob = bool(float(m_low.iloc[-1]) <= ob_zone_hi * 1.003 and float(m_close.iloc[-1]) >= ob_zone_lo * 0.997)
        else:
            prev_high_proxy = float(h_high.iloc[-12:-2].max())
            sweep = bool(float(h_high.iloc[-1]) > prev_high_proxy and float(h_close.iloc[-1]) < prev_high_proxy)
            bos = bool(float(m_close.iloc[-1]) < float(m_low.iloc[-8:-1].min()))
            choch = bool(float(h_close.iloc[-1]) < float(h_low.iloc[-6:-1].min()) and float(h_open.iloc[-2]) < float(h_close.iloc[-2]))
            fvg = bool(float(m_high.iloc[-1]) < float(m_low.iloc[-3]))
            ob_idx = int((m_close.iloc[-12:-2] > m_open.iloc[-12:-2]).values.nonzero()[0][-1]) if (m_close.iloc[-12:-2] > m_open.iloc[-12:-2]).any() else None
            ob = False
            if ob_idx is not None:
                ob_zone_lo = float(m_low.iloc[-12:-2].iloc[ob_idx])
                ob_zone_hi = float(m_high.iloc[-12:-2].iloc[ob_idx])
                ob = bool(float(m_high.iloc[-1]) >= ob_zone_lo * 0.997 and float(m_close.iloc[-1]) <= ob_zone_hi * 1.003)

        checks['sweep'] = sweep
        checks['ob'] = ob
        checks['fvg'] = fvg
        checks['bos'] = bos
        checks['choch'] = choch
        checks['count'] = sum(1 for k in ('sweep', 'ob', 'fvg', 'bos', 'choch') if checks[k])
        return checks

    def _wait(self, px, why):
        return (
            'WAIT',
            float(px or 0.0),
            {
                'direction': 'WAIT',
                'score': 0,
                'reason': why,
                'details': {'regime': 'SMC_FIB_WAIT', 'risk_pct': 0.0},
            },
        )

    def _evaluate_side(self, side, trend_1d, wave_4h, hi_4h, lo_4h, fibs, h1, m15, vol, is_btc, btc_bullish):
        px = float(m15.close.iloc[-1])
        ema50_1h = float(self._ema(h1.close, 50).iloc[-1])
        vwap_15m = self._vwap(m15)

        vol_avg = float(m15.volume.iloc[-21:-1].mean())
        rvol = float(m15.volume.iloc[-1]) / max(vol_avg, 1e-12)
        smc = self._smc_checks(side, h1, m15)

        against_trend = (side == 'LONG' and trend_1d == 'BEAR') or (side == 'SHORT' and trend_1d == 'BULL')
        strong_reversal = smc['choch'] and smc['sweep'] and (smc['bos'] or smc['fvg'])
        if against_trend and not strong_reversal:
            return None, f'عكس اتجاه 1D ({trend_1d}) بدون انعكاس قوي', 0

        fib_vals = sorted(fibs.values())
        fib_min, fib_max = fib_vals[0], fib_vals[-1]
        in_fib_zone = (fib_min * 0.985) <= px <= (fib_max * 1.015)

        if side == 'LONG':
            golden_lo = min(fibs['0.618'], fibs['0.705'])
            golden_hi = max(fibs['0.618'], fibs['0.705'])
            in_golden = (golden_lo * 0.992) <= px <= (golden_hi * 1.008)
        else:
            golden_lo = min(fibs['0.618'], fibs['0.705'])
            golden_hi = max(fibs['0.618'], fibs['0.705'])
            in_golden = (golden_lo * 0.992) <= px <= (golden_hi * 1.008)

        if not in_fib_zone:
            return None, f'خارج منطقة فيبوناتشي (0.500-0.786) لـ {side}', 0

        if smc['count'] < 2:
            return None, f'تأكيدات SMC غير كافية ({smc["count"]}/5)', 25

        score = 30
        reasons = ['Fib 0.5-0.786']
        if in_golden:
            score += 15
            reasons.append('Golden 0.618-0.705')

        for flag, label, pts in (
            ('sweep', 'Sweep', 10),
            ('ob', 'OB', 10),
            ('fvg', 'FVG', 8),
            ('bos', 'BOS', 8),
            ('choch', 'CHoCH', 10),
        ):
            if smc[flag]:
                score += pts
                reasons.append(label)

        filter_ok = (px >= ema50_1h and px >= vwap_15m) if side == 'LONG' else (px <= ema50_1h and px <= vwap_15m)
        if filter_ok:
            score += 12
            reasons.append('EMA50+VWAP')
        elif (px >= ema50_1h) if side == 'LONG' else (px <= ema50_1h):
            score += 6
            reasons.append('EMA50')

        if rvol >= self.min_rvol:
            score += 5 if vol < self.preferred_liquidity_usd else 9
            reasons.append(f'RVOL {rvol:.2f}x')

        if against_trend:
            score -= 8
            reasons.append('Reversal')
        elif not is_btc and btc_bullish is not None:
            if (side == 'LONG' and not btc_bullish) or (side == 'SHORT' and btc_bullish):
                score -= 6
                reasons.append('BTC-Filter')

        score = min(100, max(0, score))
        if score < self.min_score:
            return None, f'الدرجة {score} أقل من {self.min_score}', score

        if side == 'LONG':
            sl_cand = min(float(m15.low.iloc[-5:].min()) * 0.995, fibs['0.786'] * 0.992)
            sl = sl_cand if sl_cand < px else px * (1.0 - self.min_stop_pct / 100.0)
            risk = (px - sl) / px * 100.0
            if sl >= px or risk < self.min_stop_pct or risk > self.max_stop_pct:
                return None, f'وقف LONG خارج النطاق ({risk:.2f}%)', score
            dist = px - sl
            tp1 = max(px + dist * 1.5, fibs['0.500'] if fibs['0.500'] > px * 1.01 else px + dist * 1.5)
            tp2 = max(tp1 * 1.015, hi_4h * 0.985 if hi_4h > tp1 * 1.01 else px + dist * 2.5)
            tp3 = max(tp2 * 1.015, px + dist * 3.5)
            rr = (tp2 - px) / dist
        else:
            sl_cand = max(float(m15.high.iloc[-5:].max()) * 1.005, fibs['0.786'] * 1.008)
            sl = sl_cand if sl_cand > px else px * (1.0 + self.min_stop_pct / 100.0)
            risk = (sl - px) / px * 100.0
            if sl <= px or risk < self.min_stop_pct or risk > self.max_stop_pct:
                return None, f'وقف SHORT خارج النطاق ({risk:.2f}%)', score
            dist = sl - px
            tp1 = min(px - dist * 1.5, fibs['0.500'] if fibs['0.500'] < px * 0.99 else px - dist * 1.5)
            tp2 = min(tp1 * 0.985, lo_4h * 1.015 if lo_4h < tp1 * 0.99 else px - dist * 2.5)
            tp3 = min(tp2 * 0.985, px - dist * 3.5)
            rr = (px - tp2) / dist

        if rr < 1.5 or rr > self.max_rr or min(tp1, tp2, tp3) <= 0:
            return None, f'R:R ({rr:.2f}) خارج النطاق', score

        pad = px * 0.0025
        return {
            'signal_id': uuid.uuid4().hex[:16],
            'direction': side,
            'score': score,
            'entry_low': round(px - pad, 10),
            'entry_high': round(px + pad, 10),
            'entry_price': round(px, 10),
            'stop_loss': round(sl, 10),
            'take_profits': [round(tp1, 10), round(tp2, 10), round(tp3, 10)],
            'rr_ratio': f'1 : {rr:.2f}',
            'reason': ' | '.join(reasons),
            'details': {
                'regime': f'1D:{trend_1d} | 4H:{wave_4h} | SMC:{smc["count"]}/5',
                'risk_pct': round(risk, 2),
            },
        }, None, score

    def analyze_multi_timeframe(
        self,
        ohlcv_daily=None,
        ohlcv_4h=None,
        ohlcv_1h=None,
        ohlcv_15m=None,
        asset_type='crypto',
        btc_bullish=None,
        volume_24h_usd=None,
        is_btc=False,
    ):
        if str(asset_type).lower() != 'crypto':
            return self._wait(0.0, 'غير مؤهل')
        try:
            vol = float(volume_24h_usd)
        except Exception:
            return self._wait(0.0, 'حجم 24h غير متاح')
        if not math.isfinite(vol) or vol < self.min_liquidity_usd:
            return self._wait(0.0, f'سيولة أقل من {self.min_liquidity_usd / 1e6:.1f}M')

        d1 = self._closed(self.prepare_dataframe(ohlcv_daily))
        h4 = self._closed(self.prepare_dataframe(ohlcv_4h))
        h1 = self._closed(self.prepare_dataframe(ohlcv_1h))
        m15 = self._closed(self.prepare_dataframe(ohlcv_15m))
        if len(d1) < 50 or len(h4) < 50 or len(h1) < 50 or len(m15) < 30:
            return self._wait(float(m15.close.iloc[-1]) if len(m15) else 0.0, 'بيانات غير كافية')

        px = float(m15.close.iloc[-1])
        trend_1d = self._trend_1d(d1)
        wave_4h, hi_4h, lo_4h, fibs = self._wave_4h(h4)

        best = None
        best_why = 'لا توجد فرصة'
        best_sc = -1
        for side in ('LONG', 'SHORT'):
            payload, why, sc = self._evaluate_side(
                side, trend_1d, wave_4h, hi_4h, lo_4h, fibs, h1, m15, vol, is_btc, btc_bullish
            )
            if payload and (best is None or payload['score'] > best['score']):
                best = payload
            elif why and sc >= best_sc:
                best_sc = sc
                best_why = why

        if best:
            return best['direction'], px, best
        return self._wait(px, best_why)

    def calculate_risk_management(self, entry_price=None, stop_loss=None):
        risk_usd = self.capital * self.default_risk_pct
        out = {
            'capital': round(self.capital, 2),
            'risk_pct': round(self.default_risk_pct * 100.0, 2),
            'risk_amount_usd': round(risk_usd, 2),
            'max_stop_pct': self.max_stop_pct,
        }
        if entry_price and stop_loss:
            dist = abs(float(entry_price) - float(stop_loss))
            if dist > 0:
                qty = risk_usd / dist
                out['position_qty'] = round(qty, 6)
                out['notional_usd'] = round(qty * float(entry_price), 2)
        return out
