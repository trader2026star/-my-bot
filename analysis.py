import math
import uuid
import pandas as pd


class StrategyEngine:
    """محرك مزدوج: ارتداد من Pivot/Fib + زخم اختراق/اندفاع مع حجم (إشارات فقط)."""

    def __init__(
        self,
        capital=10000.0,
        risk_per_trade=0.015,
        min_score=70,
        max_stop_pct=6.5,
        auto_min_score=70,
        max_auto_risk_pct=6.5,
        allow_counter_trend=True,
        counter_trend_min_score=72,
        sweep_lookback_4h=18,
        bos_lookback_1h=9,
        min_adx=18,
        min_rvol=0.50,
        max_24h_chase_pct=80,
        min_liquidity_usd=3e6,
        entry_min_liquidity_usd=3e6,
        preferred_liquidity_usd=15e6,
        max_spread_pct=0.25,
    ):
        self.capital = max(float(capital or 10000), 100)
        r = float(risk_per_trade or 0.015)
        self.default_risk_pct = r / 100 if r > 1 else r
        self.max_stop_pct = float(max_stop_pct or 6.5)
        self.max_auto_risk_pct = float(max_auto_risk_pct or 6.5)
        self.min_score = int(min_score or 70)
        self.auto_min_score = int(auto_min_score or 70)
        self.allow_counter_trend = bool(allow_counter_trend)
        self.counter_trend_min_score = int(counter_trend_min_score or 72)
        self.sweep_lookback_4h = max(8, int(sweep_lookback_4h or 18))
        self.bos_lookback_1h = max(5, int(bos_lookback_1h or 9))
        self.min_adx = float(min_adx or 18)
        self.min_rvol = float(min_rvol or 0.5)
        self.max_24h_chase_pct = float(max_24h_chase_pct or 80)
        self.min_liquidity_usd = float(min_liquidity_usd or 0)
        self.entry_min_liquidity_usd = float(entry_min_liquidity_usd or 0)
        self.preferred_liquidity_usd = float(preferred_liquidity_usd or 15e6)
        self.max_spread_pct = float(max_spread_pct or 0.25)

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

    def _closed_df(self, df):
        if df is None or len(df) < 2:
            return pd.DataFrame()
        return df.iloc[:-1].copy().reset_index(drop=True)

    def _ema(self, s, n):
        return s.ewm(span=n, adjust=False).mean()

    def _rsi(self, s, period=14):
        delta = s.diff()
        gain = delta.clip(lower=0.0).ewm(alpha=1 / period, adjust=False).mean()
        loss = (-delta.clip(upper=0.0)).ewm(alpha=1 / period, adjust=False).mean()
        rs = gain / loss.replace(0.0, 1e-12)
        return 100.0 - (100.0 / (1.0 + rs))

    def _htf_bias_4h(self, df):
        if df is None or len(df) < 55:
            return 'UNKNOWN'
        c = df.close.astype(float)
        e = self._ema(c, 50).iloc[-1]
        return 'LONG' if c.iloc[-1] > e * 1.003 else 'SHORT' if c.iloc[-1] < e * 0.997 else 'NEUTRAL'

    def _pivots_from_daily(self, d):
        prev = d.iloc[-2]
        h, l, c = float(prev.high), float(prev.low), float(prev.close)
        p = (h + l + c) / 3.0
        return {
            'P': p,
            'R1': 2.0 * p - l,
            'S1': 2.0 * p - h,
            'R2': p + (h - l),
            'S2': p - (h - l),
        }

    def _fib_levels(self, df, lookback=48):
        sub = df.tail(lookback)
        hi = float(sub.high.max())
        lo = float(sub.low.min())
        rng = max(hi - lo, 1e-12)
        return {
            'hi': hi,
            'lo': lo,
            'f382': lo + rng * 0.382,
            'f500': lo + rng * 0.500,
            'f618': lo + rng * 0.618,
            'f786': lo + rng * 0.786,
        }

    def _wick_rejection(self, o, h, l, c, side):
        rng = max(h - l, 1e-12)
        body = abs(c - o)
        if side == 'LONG':
            lower_wick = min(o, c) - l
            return (lower_wick / rng >= 0.40) and (lower_wick >= body * 1.05) and (c >= l + rng * 0.55)
        upper_wick = h - max(o, c)
        return (upper_wick / rng >= 0.40) and (upper_wick >= body * 1.05) and (c <= h - rng * 0.55)

    def _wait(self, px, why, regime='DUAL_PIVOT_FIB', diag=None):
        return (
            'WAIT',
            float(px or 0),
            {
                'direction': 'WAIT',
                'score': 0,
                'reason': why,
                'reasons': [why],
                'diag': diag or {},
                'details': {'quality': 'WEAK', 'regime': regime, 'risk_pct': 0, 'reasons': [why]},
            },
        )

    def _eval_side(self, side, d, h4, h1, m15, vol, btc_bullish, change_24h_pct, diag):
        px = float(m15.close.iloc[-1])
        piv = self._pivots_from_daily(d)
        fib = self._fib_levels(h4, lookback=48)

        mc = m15.close.astype(float)
        mo = m15.open.astype(float)
        mh = m15.high.astype(float)
        ml = m15.low.astype(float)
        rsi_15 = self._rsi(mc, 14)
        rsi_val = float(rsi_15.iloc[-1])

        avg_vol_15 = float(m15.volume.iloc[-21:-1].mean())
        rv_15 = float(m15.volume.iloc[-1]) / max(avg_vol_15, 1e-12)
        avg_vol_4h = float(h4.volume.iloc[-21:-1].mean())
        rv_4h = float(h4.volume.iloc[-1]) / max(avg_vol_4h, 1e-12)

        tol = px * 0.03
        if side == 'LONG':
            hit_lvl = next((k for k in ('S2', 'S1', 'P', 'R1') if abs(px - piv[k]) <= tol), None)
            in_fib = (fib['f382'] - tol) <= px <= (fib['hi'] + tol)
            rej_ok = self._wick_rejection(float(mo.iloc[-1]), float(mh.iloc[-1]), float(ml.iloc[-1]), float(mc.iloc[-1]), 'LONG') or (
                self._wick_rejection(float(mo.iloc[-2]), float(mh.iloc[-2]), float(ml.iloc[-2]), float(mc.iloc[-2]), 'LONG')
            )
            osc_ok = (rsi_val <= 48) or (float(rsi_15.iloc[-1]) > float(rsi_15.iloc[-4]) and float(mc.iloc[-1]) < float(mc.iloc[-4]))
            # مسار الزخم الصاعد (شبيه بـ CYPH / GWEI مع حجم اندفاعي)
            prev_hi_15 = float(mh.iloc[-10:-1].max())
            mom_ok = (
                (float(mc.iloc[-1]) > float(mo.iloc[-1]))
                and (float(mc.iloc[-1]) >= prev_hi_15 * 0.997 or px >= piv['P'])
                and (rv_15 >= max(1.4, self.min_rvol * 2.2))
                and (change_24h_pct is None or float(change_24h_pct) <= self.max_24h_chase_pct)
            )
        else:
            hit_lvl = next((k for k in ('R2', 'R1', 'P', 'S1') if abs(px - piv[k]) <= tol), None)
            in_fib = (fib['lo'] - tol) <= px <= (fib['f786'] + tol)
            rej_ok = self._wick_rejection(float(mo.iloc[-1]), float(mh.iloc[-1]), float(ml.iloc[-1]), float(mc.iloc[-1]), 'SHORT') or (
                self._wick_rejection(float(mo.iloc[-2]), float(mh.iloc[-2]), float(ml.iloc[-2]), float(mc.iloc[-2]), 'SHORT')
            )
            osc_ok = (rsi_val >= 52) or (float(rsi_15.iloc[-1]) < float(rsi_15.iloc[-4]) and float(mc.iloc[-1]) > float(mc.iloc[-4]))
            prev_lo_15 = float(ml.iloc[-10:-1].min())
            mom_ok = (
                (float(mc.iloc[-1]) < float(mo.iloc[-1]))
                and (float(mc.iloc[-1]) <= prev_lo_15 * 1.003 or px <= piv['P'])
                and (rv_15 >= max(1.4, self.min_rvol * 2.2))
            )

        mode = None
        score = 0
        reasons = []

        if (hit_lvl or in_fib) and rej_ok and osc_ok:
            mode = 'REJECTION'
            score += 55
            reasons.append(f'Lvl {hit_lvl or "FIB"}')
            reasons.append('15M rejection')
            reasons.append(f'RSI {rsi_val:.1f}')
            diag['retest_15m_pass'] = True
        elif mom_ok:
            mode = 'MOMENTUM'
            score += 55
            reasons.append(f'Mom {side}')
            reasons.append(f'Pivot P {_fmt_ref(piv["P"])}')
            reasons.append(f'Vol {rv_15:.2f}x')
            diag['retest_15m_pass'] = True
        else:
            if not (hit_lvl or in_fib):
                return None, f'خارج مناطق Pivot/Fib وزخم {side}', 0
            if not rej_ok:
                return None, f'لا يوجد ذيل رفض أو اندفاع حجم لـ {side}', 25
            return None, f'الزخم/RSI غير مكتمل لـ {side}', 40

        if rv_15 >= self.min_rvol or rv_4h >= self.min_rvol:
            score += 15
            diag['rvol_4h_pass'] = True
            reasons.append(f'RVOL {rv_15:.2f}x')
        else:
            return None, f'حجم ضعيف ({rv_15:.2f}x)', score

        if vol >= self.preferred_liquidity_usd:
            score += 10
        elif self.entry_min_liquidity_usd > 0 and vol < self.entry_min_liquidity_usd:
            return None, f'سيولة أقل من حد الدخول ({self.entry_min_liquidity_usd/1e6:.1f}M)', score

        if btc_bullish is not None and ((side == 'LONG' and not btc_bullish) or (side == 'SHORT' and btc_bullish)):
            score -= 5
            reasons.append('BTC counter (-5)')

        daily_bear = float(d.close.iloc[-1]) < float(self._ema(d.close.astype(float), 50).iloc[-1])
        counter_trend = (side == 'LONG' and daily_bear) or (side == 'SHORT' and not daily_bear)
        if counter_trend and not self.allow_counter_trend:
            return None, 'عكس الاتجاه اليومي غير مفعّل', score

        score = min(100, max(0, score + 10))
        required = max(self.min_score, self.counter_trend_min_score) if counter_trend else self.min_score
        if score < required:
            return None, f'الدرجة {score} أقل من {required}', score

        if side == 'LONG':
            sl = min(float(ml.iloc[-4:].min()), piv['S2'] if px > piv['S2'] else fib['lo']) * 0.996
            risk = (px - sl) / px * 100.0
            if sl >= px or risk <= 0 or risk > self.max_stop_pct:
                return None, f'وقف LONG غير صالح ({risk:.2f}%)', score
            r_dist = px - sl
            tp1 = max(px + r_dist * 1.1, piv['P'] if piv['P'] > px * 1.005 else px + r_dist * 1.1)
            tp2 = max(tp1 * 1.01, piv['R1'] if piv['R1'] > tp1 else px + r_dist * 2.0)
            tp3 = max(tp2 * 1.01, fib['hi'] if fib['hi'] > tp2 else px + r_dist * 3.0)
            rr = (tp2 - px) / r_dist
        else:
            sl = max(float(mh.iloc[-4:].max()), piv['R2'] if px < piv['R2'] else fib['hi']) * 1.004
            risk = (sl - px) / px * 100.0
            if sl <= px or risk <= 0 or risk > self.max_stop_pct:
                return None, f'وقف SHORT غير صالح ({risk:.2f}%)', score
            r_dist = sl - px
            tp1 = min(px - r_dist * 1.1, piv['P'] if piv['P'] < px * 0.995 else px - r_dist * 1.1)
            tp2 = min(tp1 * 0.99, piv['S1'] if piv['S1'] < tp1 else px - r_dist * 2.0)
            tp3 = min(tp2 * 0.99, fib['lo'] if fib['lo'] < tp2 else px - r_dist * 3.0)
            rr = (px - tp2) / r_dist

        if rr < 1.5 or min(tp1, tp2, tp3) <= 0:
            return None, 'R:R أو أهداف غير صالحة', score

        pad = px * 0.003
        regime = f'{mode}_{side}' + ('_COUNTER_1D' if counter_trend else '_ALIGNED')
        payload = {
            'signal_id': uuid.uuid4().hex[:16],
            'direction': side,
            'score': score,
            'setup_type': f'{mode}_PIVOT_FIB',
            'timeframe': '1D/4H/1H/15M',
            'entry_low': round(px - pad, 10),
            'entry_high': round(px + pad, 10),
            'entry_price': round(px, 10),
            'stop_loss': round(sl, 10),
            'take_profits': [round(tp1, 10), round(tp2, 10), round(tp3, 10)],
            'rr_ratio': f'1 : {rr:.2f}',
            'reason': ' | '.join(reasons),
            'reasons': reasons,
            'diag': diag,
            'details': {
                'quality': 'STRONG' if score >= 85 else 'GOOD',
                'regime': f'{regime} | {vol/1e6:.1f}M',
                'risk_pct': round(risk, 2),
                'reasons': reasons,
                'rvol': round(rv_15, 2),
                'liquidity_usd': vol,
            },
        }
        return payload, None, score

    def analyze_multi_timeframe(
        self,
        ohlcv_daily=None,
        ohlcv_4h=None,
        ohlcv_1h=None,
        ohlcv_15m=None,
        ohlcv_5m=None,
        asset_type='crypto',
        btc_bullish=None,
        btc_closes=None,
        funding_rate=None,
        oi_change_pct=None,
        order_book=None,
        change_24h_pct=None,
        volume_24h_usd=None,
    ):
        diag = {'retest_15m_pass': False, 'rvol_4h_pass': False}
        if str(asset_type).lower() != 'crypto':
            return self._wait(0, 'الأصل ليس عقد كريبتو USDT مؤهل', diag=diag)
        if volume_24h_usd is None:
            return self._wait(0, 'حجم تداول 24 ساعة غير متاح', diag=diag)
        try:
            vol = float(volume_24h_usd)
        except Exception:
            return self._wait(0, 'بيانات السيولة غير صالحة', diag=diag)
        if not math.isfinite(vol) or vol < self.min_liquidity_usd:
            return self._wait(0, f'مستبعد: سيولة أقل من {self.min_liquidity_usd/1e6:.1f}M USD', diag=diag)

        frames = {
            k: self._closed_df(self.prepare_dataframe(v))
            for k, v in [('1D', ohlcv_daily), ('4H', ohlcv_4h), ('1H', ohlcv_1h), ('15M', ohlcv_15m)]
        }
        need = {'1D': 60, '4H': 60, '1H': 50, '15M': 35}
        for k, n in need.items():
            if len(frames[k]) < n:
                return self._wait(
                    float(frames['4H'].close.iloc[-1]) if len(frames['4H']) else 0,
                    f'بيانات {k} غير كافية ({len(frames[k])}/{n})',
                    diag=diag,
                )

        d, h4, h1, m15 = [frames[k] for k in ('1D', '4H', '1H', '15M')]
        px = float(m15.close.iloc[-1])
        order = ('LONG', 'SHORT') if btc_bullish is not False else ('SHORT', 'LONG')
        best_payload = None
        best_why = 'لم تتكون إشارة'
        best_stage_score = -1

        for side in order:
            side_diag = dict(diag)
            payload, why, stage_score = self._eval_side(
                side, d, h4, h1, m15, vol, btc_bullish, change_24h_pct, side_diag
            )
            if payload:
                diag.update(side_diag)
                if best_payload is None or payload['score'] > best_payload['score']:
                    best_payload = payload
            elif why and stage_score >= best_stage_score:
                best_stage_score = stage_score
                best_why = why
                diag.update(side_diag)

        if best_payload:
            return best_payload['direction'], px, best_payload
        return self._wait(px, best_why, diag=diag)

    def calculate_risk_management(self, entry_price=None, stop_loss=None):
        risk_amount = self.capital * self.default_risk_pct
        out = {
            'capital': round(self.capital, 2),
            'risk_pct': round(self.default_risk_pct * 100, 2),
            'risk_amount_usd': round(risk_amount, 2),
            'max_stop_pct': self.max_stop_pct,
        }
        if entry_price and stop_loss:
            dist = abs(float(entry_price) - float(stop_loss))
            if dist > 0:
                qty = risk_amount / dist
                out['position_qty'] = round(qty, 6)
                out['notional_usd'] = round(qty * float(entry_price), 2)
        return out


def _fmt_ref(val):
    try:
        x = float(val)
    except Exception:
        return '-'
    prec = 6 if x < 0.01 else 4 if x < 100 else 2
    return f'{x:.{prec}f}'
