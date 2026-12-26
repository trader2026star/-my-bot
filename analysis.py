import math
import uuid
import pandas as pd


class StrategyEngine:
    """محرك استراتيجية Dr_Emran المضبوط: ارتداد MA/دعم-مقاومة + Fib 4H + فلاتر ضد الارتداد."""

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

    def _sma(self, s, n):
        return s.rolling(n, min_periods=max(1, n // 2)).mean()

    def _rsi(self, s, n=14):
        delta = s.diff()
        gain = delta.clip(lower=0.0).ewm(alpha=1.0 / n, adjust=False).mean()
        loss = (-delta.clip(upper=0.0)).ewm(alpha=1.0 / n, adjust=False).mean()
        rs = gain / loss.replace(0.0, 1e-12)
        return 100.0 - (100.0 / (1.0 + rs))

    def _levels_4h(self, h4):
        sub = h4.tail(60)
        hi = float(sub.high.max())
        lo = float(sub.low.min())
        rng = max(hi - lo, 1e-12)
        sma200 = float(self._sma(h4.close.astype(float), min(200, len(h4))).iloc[-1])
        return {
            'hi': hi,
            'lo': lo,
            'sma200': sma200,
            'fib_382': lo + rng * 0.382,
            'fib_618': lo + rng * 0.618,
            'fib_786': lo + rng * 0.786,
        }

    def _wait(self, px, why):
        return (
            'WAIT',
            float(px or 0.0),
            {
                'direction': 'WAIT',
                'score': 0,
                'reason': why,
                'details': {'regime': 'DR_EMRAN_WAIT', 'risk_pct': 0.0},
            },
        )

    def _score_side(self, side, h4, h1, m15, vol, is_btc, btc_bullish):
        px = float(m15.close.iloc[-1])
        lvl = self._levels_4h(h4)
        mc = m15.close.astype(float)
        mo = m15.open.astype(float)
        mh = m15.high.astype(float)
        ml = m15.low.astype(float)
        hl = h1.low.astype(float)
        hh = h1.high.astype(float)

        rsi = float(self._rsi(mc, 14).iloc[-1])
        sma20_15 = float(self._sma(mc, 20).iloc[-1])
        vol_avg = float(m15.volume.iloc[-21:-1].mean())
        rvol = float(m15.volume.iloc[-1]) / max(vol_avg, 1e-12)

        reasons = []
        score = 0

        if side == 'LONG':
            near_zone = (
                abs(px - lvl['sma200']) / max(px, 1e-12) <= 0.045
                or (lvl['fib_382'] * 0.96 <= px <= lvl['fib_786'] * 1.04)
                or (px >= sma20_15 and float(mc.iloc[-1]) > float(mo.iloc[-1]))
            )
            if not near_zone:
                return None, 'خارج مناطق SMA200/Fib/MA لـ LONG', 0
            score += 35
            reasons.append('MA/Fib zone')

            pulse_or_rebound = (
                (float(mc.iloc[-1]) > float(mo.iloc[-1]) and rvol >= max(1.5, self.min_rvol * 2.0))
                or (float(ml.iloc[-1]) <= float(hl.iloc[-2]) * 1.005 and float(mc.iloc[-1]) > float(mo.iloc[-1]))
            )
            if not pulse_or_rebound:
                return None, 'لا يوجد ارتداد أو اندفاع حجم لـ LONG', 35
            score += 30
            reasons.append('Rebound/Pulse')

            if rsi <= 72:
                score += 10
                reasons.append(f'RSI {rsi:.1f}')

            sl = min(float(hl.iloc[-1]) * 0.994, float(ml.iloc[-4:].min()) * 0.995)
            risk = (px - sl) / px * 100.0
            if sl >= px or risk < self.min_stop_pct or risk > self.max_stop_pct:
                return None, f'وقف LONG غير صالح ({risk:.2f}%)', score
            dist = px - sl
            tp1 = max(px + dist * 1.2, lvl['fib_618'] if lvl['fib_618'] > px * 1.01 else px + dist * 1.2)
            tp2 = max(tp1 * 1.015, lvl['hi'] * 0.98 if lvl['hi'] > tp1 * 1.01 else px + dist * 2.1)
            tp3 = max(tp2 * 1.015, px + dist * 3.0)
            rr = (tp2 - px) / dist
        else:
            # فلتر حماية SHORT ضد ارتداد البيتكوين
            if not is_btc and btc_bullish is True and rvol < 2.0:
                return None, 'فلتر حماية SHORT: BTC صاعد وRVOL أقل من 2.0x', 0

            near_zone = (
                abs(px - lvl['sma200']) / max(px, 1e-12) <= 0.045
                or (lvl['fib_618'] * 0.96 <= px <= lvl['hi'] * 1.04)
                or (px <= sma20_15 and float(mc.iloc[-1]) < float(mo.iloc[-1]))
            )
            if not near_zone:
                return None, 'خارج مناطق SMA200/Fib/MA لـ SHORT', 0
            score += 35
            reasons.append('MA/Fib zone')

            drop_or_reject = (
                (float(mc.iloc[-1]) < float(mo.iloc[-1]) and rvol >= max(1.5, self.min_rvol * 2.0))
                or (float(mh.iloc[-1]) >= float(hh.iloc[-2]) * 0.995 and float(mc.iloc[-1]) < float(mo.iloc[-1]))
            )
            if not drop_or_reject:
                return None, 'لا يوجد رفض أو هبوط بحجم لـ SHORT', 35
            score += 30
            reasons.append('Reject/Drop')

            if rsi >= 28:
                score += 10
                reasons.append(f'RSI {rsi:.1f}')

            sl = max(float(hh.iloc[-1]) * 1.006, float(mh.iloc[-4:].max()) * 1.005)
            risk = (sl - px) / px * 100.0
            if sl <= px or risk < self.min_stop_pct or risk > self.max_stop_pct:
                return None, f'وقف SHORT غير صالح ({risk:.2f}%)', score
            dist = sl - px
            tp1 = min(px - dist * 1.2, lvl['fib_382'] if lvl['fib_382'] < px * 0.99 else px - dist * 1.2)
            tp2 = min(tp1 * 0.985, lvl['lo'] * 1.02 if lvl['lo'] < tp1 * 0.99 else px - dist * 2.1)
            tp3 = min(tp2 * 0.985, px - dist * 3.0)
            rr = (px - tp2) / dist

        if rvol < self.min_rvol:
            return None, f'حجم منخفض ({rvol:.2f}x)', score
        score += 10 if vol >= self.preferred_liquidity_usd else 5
        reasons.append(f'Vol {rvol:.2f}x')

        if not is_btc and btc_bullish is not None:
            if (side == 'LONG' and not btc_bullish) or (side == 'SHORT' and btc_bullish):
                score -= 5
                reasons.append('BTC -5')

        score = min(100, max(0, score))
        if score < self.min_score or rr < 1.5 or rr > self.max_rr or min(tp1, tp2, tp3) <= 0:
            return None, f'الدرجة {score} أو R:R ({rr:.2f}) خارج النطاق', score

        pad = px * 0.003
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
                'regime': f'DR_EMRAN_{side} | {vol / 1e6:.1f}M',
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

        h4 = self._closed(self.prepare_dataframe(ohlcv_4h))
        h1 = self._closed(self.prepare_dataframe(ohlcv_1h))
        m15 = self._closed(self.prepare_dataframe(ohlcv_15m))
        if len(h4) < 50 or len(h1) < 30 or len(m15) < 30:
            return self._wait(float(m15.close.iloc[-1]) if len(m15) else 0.0, 'بيانات غير كافية')

        px = float(m15.close.iloc[-1])
        best = None
        best_why = 'لا توجد فرصة'
        best_sc = -1
        for side in ('LONG', 'SHORT'):
            payload, why, sc = self._score_side(side, h4, h1, m15, vol, is_btc, btc_bullish)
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
