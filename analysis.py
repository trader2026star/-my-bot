import math
import uuid
import pandas as pd


class StrategyEngine:
    """محرك إشارات يدمج قواعد الانعكاس (LONG/SHORT) + حركة السعر (إشارات فقط)."""

    def __init__(
        self,
        capital=10000.0,
        risk_per_trade=0.015,
        min_score=75,
        max_stop_pct=6.5,
        auto_min_score=75,
        max_auto_risk_pct=6.5,
        allow_counter_trend=True,
        counter_trend_min_score=80,
        sweep_lookback_4h=18,
        bos_lookback_1h=9,
        min_adx=18,
        min_rvol=0.60,
        max_24h_chase_pct=80,
        min_liquidity_usd=5e6,
        entry_min_liquidity_usd=10e6,
        preferred_liquidity_usd=20e6,
        max_spread_pct=0.25,
    ):
        self.capital = max(float(capital or 10000), 100)
        r = float(risk_per_trade or 0.015)
        self.default_risk_pct = r / 100 if r > 1 else r
        self.max_stop_pct = float(max_stop_pct or 6.5)
        self.max_auto_risk_pct = float(max_auto_risk_pct or 6.5)
        self.min_score = int(min_score or 75)
        self.auto_min_score = int(auto_min_score or 75)
        self.allow_counter_trend = bool(allow_counter_trend)
        self.counter_trend_min_score = int(counter_trend_min_score or 80)
        self.sweep_lookback_4h = max(8, int(sweep_lookback_4h or 18))
        self.bos_lookback_1h = max(5, int(bos_lookback_1h or 9))
        self.min_adx = float(min_adx or 18)
        self.min_rvol = float(min_rvol or 0.6)
        self.max_24h_chase_pct = float(max_24h_chase_pct or 80)
        self.min_liquidity_usd = float(min_liquidity_usd or 0)
        self.entry_min_liquidity_usd = float(entry_min_liquidity_usd or 0)
        self.preferred_liquidity_usd = float(preferred_liquidity_usd or 20e6)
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

    def _rolling_vwap(self, df, window=30):
        q = df.tail(window)
        v = q.volume.astype(float)
        tp = (q.high + q.low + q.close) / 3.0
        return float((tp * v).sum() / v.sum()) if v.sum() > 0 else float(tp.iloc[-1])

    def _orderbook(self, ob, side):
        try:
            bids = ob['bids'][:10]
            asks = ob['asks'][:10]
            bd = sum(float(p) * float(q) for p, q, *_ in bids)
            ad = sum(float(p) * float(q) for p, q, *_ in asks)
            if not bids or not asks or bd + ad < 50000:
                return False, 'دفتر أوامر ضعيف'
            bb = float(bids[0][0])
            ba = float(asks[0][0])
            spread = (ba - bb) / bb * 100.0
            if spread < 0 or spread > self.max_spread_pct:
                return False, f'Spread {spread:.2f}% مرتفع'
            ratio = bd / max(ad, 1e-9) if side == 'LONG' else ad / max(bd, 1e-9)
            return ratio >= 0.95, f'OB ratio {ratio:.2f}'
        except Exception:
            return False, 'بيانات دفتر الأوامر غير متاحة'

    def _wait(self, px, why, regime='REVERSAL_PA', diag=None):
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

    def _reversal_candle(self, o, h, l, c, side):
        rng = max(h - l, 1e-12)
        body = abs(c - o)
        if side == 'LONG':
            lower_wick = min(o, c) - l
            is_hammer = (lower_wick >= body * 1.8) and ((c - l) / rng >= 0.65)
            is_bull_close = c > o and (body / rng >= 0.55)
            return is_hammer or is_bull_close
        upper_wick = h - max(o, c)
        is_shooting_star = (upper_wick >= body * 1.8) and ((h - c) / rng >= 0.65)
        is_bear_close = c < o and (body / rng >= 0.55)
        return is_shooting_star or is_bear_close

    def _rsi_divergence(self, close_s, rsi_s, side):
        if len(close_s) < 16:
            return False
        if side == 'LONG':
            p_prev = float(close_s.iloc[-14:-5].min())
            p_last = float(close_s.iloc[-5:].min())
            r_prev = float(rsi_s.iloc[-14:-5].min())
            r_last = float(rsi_s.iloc[-5:].min())
            return (p_last < p_prev) and (r_last > r_prev + 1.5) and (r_last < 52)
        p_prev = float(close_s.iloc[-14:-5].max())
        p_last = float(close_s.iloc[-5:].max())
        r_prev = float(rsi_s.iloc[-14:-5].max())
        r_last = float(rsi_s.iloc[-5:].max())
        return (p_last > p_prev) and (r_last < r_prev - 1.5) and (r_last > 48)

    def _eval_side(self, side, d, h4, h1, m15, vol, order_book, btc_bullish, diag):
        px = float(m15.close.iloc[-1])
        score = 0
        reasons = []

        dc = d.close.astype(float)
        de50 = float(self._ema(dc, 50).iloc[-1])
        daily_bias = 'LONG' if dc.iloc[-1] > de50 else 'SHORT'
        counter_trend = daily_bias != side
        if counter_trend and not self.allow_counter_trend:
            return None, f'اتجاه 1D يعاكس {side} والانعكاس غير مفعّل', 0

        h4_c = h4.close.astype(float)
        h4_h = h4.high.astype(float)
        h4_l = h4.low.astype(float)
        ema50_4h = float(self._ema(h4_c, 50).iloc[-1])
        vwap_4h = self._rolling_vwap(h4, 30)

        hc = h1.close.astype(float)
        hh = h1.high.astype(float)
        hl = h1.low.astype(float)

        mo = m15.open.astype(float)
        mh = m15.high.astype(float)
        ml = m15.low.astype(float)
        mc = m15.close.astype(float)
        ema20_15 = float(self._ema(mc, 20).iloc[-1])

        # 1) منطقة HTF موسّعة (دعم/تجميع لـ LONG، مقاومة/توزيع لـ SHORT)
        if side == 'LONG':
            d_zone = float(d.low.iloc[-30:-1].min())
            near_htf = (
                float(h4_l.iloc[-self.sweep_lookback_4h:].min()) <= d_zone * 1.05
                or float(h4_c.iloc[-1]) >= ema50_4h * 0.99
                or float(h4_c.iloc[-1]) >= vwap_4h * 0.99
            )
        else:
            d_zone = float(d.high.iloc[-30:-1].max())
            near_htf = (
                float(h4_h.iloc[-self.sweep_lookback_4h:].max()) >= d_zone * 0.95
                or float(h4_c.iloc[-1]) <= ema50_4h * 1.01
                or float(h4_c.iloc[-1]) <= vwap_4h * 1.01
            )
        if not near_htf:
            return None, f'لا توجد منطقة HTF واضحة لـ {side}', 0
        score += 20
        reasons.append(f'HTF zone ({side})')

        # 2) سحب سيولة 4H أو BOS/Breakout على 1H
        swept_idx = None
        start_j = max(19, len(h4) - self.sweep_lookback_4h)
        for j in range(len(h4) - 1, start_j - 1, -1):
            if side == 'LONG':
                prior_l = float(h4_l.iloc[max(0, j - 20) : j].min())
                if float(h4_l.iloc[j]) < prior_l and float(h4_c.iloc[j]) > prior_l:
                    swept_idx = j
                    break
            else:
                prior_h = float(h4_h.iloc[max(0, j - 20) : j].max())
                if float(h4_h.iloc[j]) > prior_h and float(h4_c.iloc[j]) < prior_h:
                    swept_idx = j
                    break

        if side == 'LONG':
            ref_1h = float(hh.iloc[-(self.bos_lookback_1h + 2) : -2].max())
            bos_1h = float(hc.iloc[-1]) > ref_1h
        else:
            ref_1h = float(hl.iloc[-(self.bos_lookback_1h + 2) : -2].min())
            bos_1h = float(hc.iloc[-1]) < ref_1h

        if swept_idx is None and not bos_1h:
            return None, f'انتظار سحب سيولة 4H أو BOS 1H لـ {side}', score
        score += 20
        reasons.append('4H sweep' if swept_idx is not None else '1H BOS')

        # 3) شمعة انعكاسية + إعادة اختبار 15M
        rev_ok = self._reversal_candle(
            float(mo.iloc[-1]), float(mh.iloc[-1]), float(ml.iloc[-1]), float(mc.iloc[-1]), side
        )
        if side == 'LONG':
            retest_ok = (float(ml.iloc[-5:].min()) <= ema20_15 * 1.005) and (float(mc.iloc[-1]) >= ema20_15 * 0.996)
        else:
            retest_ok = (float(mh.iloc[-5:].max()) >= ema20_15 * 0.995) and (float(mc.iloc[-1]) <= ema20_15 * 1.004)

        if not (rev_ok and retest_ok):
            return None, f'انتظار شمعة انعكاس وإعادة اختبار 15M لـ {side}', score
        diag['reversal_candle'] = True
        diag['retest_15m_pass'] = True
        score += 20
        reasons.append('15M reversal + retest')

        # 4) RSI Divergence
        rsi_1h = self._rsi(hc, 14)
        rsi_15 = self._rsi(mc, 14)
        has_div = self._rsi_divergence(hc, rsi_1h, side) or self._rsi_divergence(mc, rsi_15, side)
        if has_div:
            diag['rsi_div'] = True
            score += 15
            reasons.append('RSI divergence (+15)')

        # 5) تأكيد الحجم
        avg_vol_4h = float(h4.volume.iloc[-21:-1].mean())
        rv = float(h4.volume.iloc[-1]) / max(avg_vol_4h, 1e-12)
        avg_vol_15 = float(m15.volume.iloc[-21:-1].mean())
        rv_15 = float(m15.volume.iloc[-1]) / max(avg_vol_15, 1e-12)
        if rv < self.min_rvol and rv_15 < 1.3:
            return None, f'حجم ضعيف لـ {side} (4H {rv:.2f}x / 15M {rv_15:.2f}x)', score
        diag['rvol_4h_pass'] = True
        score += 10
        reasons.append(f'Volume {rv:.2f}x/{rv_15:.2f}x')

        # 6) دفتر الأوامر + السيولة + BTC
        ob_ok, ob_note = self._orderbook(order_book, side)
        if ob_ok:
            score += 5
            reasons.append(ob_note)
        if vol >= self.preferred_liquidity_usd:
            score += 5
        elif self.entry_min_liquidity_usd > 0 and vol < self.entry_min_liquidity_usd:
            return None, f'سيولة أقل من حد الدخول ({self.entry_min_liquidity_usd/1e6:.1f}M): مراقبة فقط', score

        if btc_bullish is not None and ((side == 'LONG' and not btc_bullish) or (side == 'SHORT' and btc_bullish)):
            score -= 5
            reasons.append('BTC counter (-5)')

        score = min(100, max(0, score))
        required = max(self.min_score, self.counter_trend_min_score) if counter_trend else self.min_score
        if score < required:
            return None, f'الدرجة {score} أقل من المطلوب {required} لـ {side}', score

        # 7) وقف هيكلي + أهداف
        if side == 'LONG':
            swing_low = float(h4_l.iloc[swept_idx]) if swept_idx is not None else float(ml.iloc[-8:].min())
            sl = min(swing_low, float(ml.iloc[-6:].min())) * 0.998
            risk = (px - sl) / px * 100.0
            if sl >= px or risk <= 0 or risk > self.max_stop_pct:
                return None, f'وقف LONG غير صالح ({risk:.2f}%)', score
            r_dist = px - sl
            tp1 = px + r_dist * 1.0
            tp2 = px + r_dist * 2.0
            tp3 = max(float(hh.iloc[-24:-1].max()), px + r_dist * 3.0)
            rr = (tp2 - px) / r_dist
        else:
            swing_high = float(h4_h.iloc[swept_idx]) if swept_idx is not None else float(mh.iloc[-8:].max())
            sl = max(swing_high, float(mh.iloc[-6:].max())) * 1.002
            risk = (sl - px) / px * 100.0
            if sl <= px or risk <= 0 or risk > self.max_stop_pct:
                return None, f'وقف SHORT غير صالح ({risk:.2f}%)', score
            r_dist = sl - px
            tp1 = px - r_dist * 1.0
            tp2 = px - r_dist * 2.0
            tp3 = min(float(hl.iloc[-24:-1].min()), px - r_dist * 3.0)
            rr = (px - tp2) / r_dist

        if rr < 2.0 or min(tp1, tp2, tp3) <= 0:
            return None, f'R:R أو أهداف غير صالحة لـ {side}', score

        zone_pad = px * 0.003
        regime = f'REVERSAL_{side}_COUNTER_1D' if counter_trend else f'REVERSAL_{side}_ALIGNED'
        payload = {
            'signal_id': uuid.uuid4().hex[:16],
            'direction': side,
            'score': score,
            'setup_type': 'BOTTOM_TOP_REVERSAL_PA',
            'timeframe': '1D/4H/1H/15M',
            'entry_low': round(px - zone_pad, 10),
            'entry_high': round(px + zone_pad, 10),
            'entry_price': round(px, 10),
            'stop_loss': round(sl, 10),
            'take_profits': [round(tp1, 10), round(tp2, 10), round(tp3, 10)],
            'rr_ratio': f'1 : {rr:.2f}',
            'reason': ' | '.join(reasons),
            'reasons': reasons,
            'diag': diag,
            'details': {
                'quality': 'STRONG' if score >= 88 else 'GOOD',
                'regime': f'{regime} | {vol/1e6:.1f}M',
                'risk_pct': round(risk, 2),
                'reasons': reasons,
                'rvol': round(rv, 2),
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
        diag = {'retest_15m_pass': False, 'rvol_4h_pass': False, 'rsi_div': False, 'reversal_candle': False}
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
            payload, why, stage_score = self._eval_side(side, d, h4, h1, m15, vol, order_book, btc_bullish, side_diag)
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
