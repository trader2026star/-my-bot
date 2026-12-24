import math
import numpy as np
import pandas as pd


class StrategyEngine:
    """
    MY EXPERT - 5M SCALPING
    Rebuilt from the visible Scalping BOT PRO chart concepts:
    EMA 9/21/50, VWAP, Bollinger Bands, relative volume and structure.
    Signals only: this class never places exchange orders.
    """

    def __init__(
        self,
        capital=10000,
        risk_per_trade=0.015,
        min_score=72,
        max_stop_pct=6.5,
        auto_min_score=72,
        max_auto_risk_pct=6.5,
        allow_counter_trend=True,
        counter_trend_min_score=82,
        sweep_lookback_4h=14,
        bos_lookback_1h=7,
        min_adx=15,
        min_rvol=1.15,
        max_24h_chase_pct=80,
        min_liquidity_usd=5_000_000,
        entry_min_liquidity_usd=10_000_000,
        preferred_liquidity_usd=20_000_000,
        max_spread_pct=0.25,
        **kwargs
    ):
        self.capital = float(capital)
        self.default_risk_pct = float(risk_per_trade)
        self.min_score = int(min_score)
        self.auto_min_score = int(auto_min_score)
        self.max_stop_pct = float(max_stop_pct)
        self.max_auto_risk_pct = float(max_auto_risk_pct)
        self.allow_counter_trend = bool(allow_counter_trend)
        self.counter_trend_min_score = int(counter_trend_min_score)
        self.sweep_lookback_4h = int(sweep_lookback_4h)
        self.bos_lookback_1h = int(bos_lookback_1h)
        self.min_adx = float(min_adx)
        self.min_rvol = float(min_rvol)
        self.max_24h_chase_pct = float(max_24h_chase_pct)
        self.min_liquidity_usd = float(min_liquidity_usd)
        self.entry_min_liquidity_usd = float(entry_min_liquidity_usd)
        self.preferred_liquidity_usd = float(preferred_liquidity_usd)
        self.max_spread_pct = float(max_spread_pct)

    @staticmethod
    def prepare_dataframe(data):
        if data is None:
            return pd.DataFrame()
        if isinstance(data, pd.DataFrame):
            df = data.copy()
        else:
            try:
                df = pd.DataFrame(data, columns=[
                    "timestamp", "open", "high", "low", "close", "volume"
                ])
            except Exception:
                return pd.DataFrame()
        if df.empty:
            return df
        aliases = {str(c).lower(): c for c in df.columns}
        required = ["open", "high", "low", "close", "volume"]
        if not all(k in aliases for k in required):
            if df.shape[1] >= 6:
                df = df.iloc[:, :6].copy()
                df.columns = ["timestamp", "open", "high", "low", "close", "volume"]
            else:
                return pd.DataFrame()
        else:
            df = df.rename(columns={aliases[k]: k for k in required})
        for c in required:
            df[c] = pd.to_numeric(df[c], errors="coerce")
        df = df.dropna(subset=required).reset_index(drop=True)
        return df

    @staticmethod
    def _closed_df(df):
        # CCXT's final candle is still forming; exclude it to avoid repainting.
        if df is None or len(df) < 3:
            return pd.DataFrame()
        return df.iloc[:-1].copy().reset_index(drop=True)

    @staticmethod
    def _ema(series, period):
        return series.ewm(span=period, adjust=False).mean()

    @staticmethod
    def _rolling_vwap(df, period=48):
        typical = (df["high"] + df["low"] + df["close"]) / 3.0
        vol = df["volume"].clip(lower=0)
        pv = typical * vol
        denom = vol.rolling(period, min_periods=max(5, period // 3)).sum()
        numer = pv.rolling(period, min_periods=max(5, period // 3)).sum()
        return numer / denom.replace(0, np.nan)

    @staticmethod
    def _orderbook(order_book):
        if not isinstance(order_book, dict):
            return None
        bids, asks = order_book.get("bids") or [], order_book.get("asks") or []
        try:
            bid_value = sum(float(x[0]) * float(x[1]) for x in bids[:10])
            ask_value = sum(float(x[0]) * float(x[1]) for x in asks[:10])
            total = bid_value + ask_value
            return (bid_value - ask_value) / total if total > 0 else None
        except Exception:
            return None

    def _htf_bias_4h(self, df):
        d = self._closed_df(self.prepare_dataframe(df))
        if len(d) < 55:
            return None
        e20 = self._ema(d["close"], 20).iloc[-1]
        e50 = self._ema(d["close"], 50).iloc[-1]
        return "LONG" if e20 > e50 else "SHORT" if e20 < e50 else None

    @staticmethod
    def _safe_float(value, default=0.0):
        try:
            x = float(value)
            return x if math.isfinite(x) else default
        except Exception:
            return default

    def calculate_risk_management(self, capital=None, risk_per_trade=None):
        cap = self.capital if capital is None else float(capital)
        risk = self.default_risk_pct if risk_per_trade is None else float(risk_per_trade)
        return {
            "capital": cap,
            "risk_pct": risk,
            "max_stop_pct": self.max_stop_pct,
        }

    def analyze_multi_timeframe(
        self,
        ohlcv_daily=None,
        ohlcv_4h=None,
        ohlcv_1h=None,
        ohlcv_15m=None,
        ohlcv_5m=None,
        asset_type="crypto",
        btc_bullish=None,
        btc_closes=None,
        order_book=None,
        volume_24h_usd=0,
        **kwargs
    ):
        empty = (None, None, {"reason": "بيانات 5M غير كافية", "diag": {}})
        if str(asset_type).lower() not in ("crypto", "cryptocurrency"):
            return None, None, {"reason": "الاستراتيجية مخصصة للعملات الرقمية", "diag": {}}

        raw = self.prepare_dataframe(ohlcv_5m)
        df = self._closed_df(raw)
        if len(df) < 65:
            return empty

        liquidity = self._safe_float(volume_24h_usd)
        if liquidity and liquidity < self.min_liquidity_usd:
            return None, None, {
                "reason": f"السيولة أقل من الحد الأدنى {self.min_liquidity_usd:,.0f}$",
                "diag": {"liquidity_pass": False}
            }

        c, h, l, v = df["close"], df["high"], df["low"], df["volume"]
        ema9 = self._ema(c, 9)
        ema21 = self._ema(c, 21)
        ema50 = self._ema(c, 50)
        vwap = self._rolling_vwap(df, 48)

        mid = c.rolling(20).mean()
        std = c.rolling(20).std(ddof=0)
        bb_upper = mid + 2 * std
        bb_lower = mid - 2 * std
        bb_width = (bb_upper - bb_lower) / mid.replace(0, np.nan)

        last = df.iloc[-1]
        prev = df.iloc[-2]
        px = float(last["close"])
        if px <= 0:
            return empty

        e9, e21, e50 = [float(x.iloc[-1]) for x in (ema9, ema21, ema50)]
        vw = self._safe_float(vwap.iloc[-1], px)
        upper = self._safe_float(bb_upper.iloc[-1], px)
        lower = self._safe_float(bb_lower.iloc[-1], px)
        width = self._safe_float(bb_width.iloc[-1], 0.0)
        prior_width = self._safe_float(bb_width.iloc[-6:-1].mean(), width)

        vol_avg = self._safe_float(v.iloc[-21:-1].mean(), 0.0)
        rvol = float(last["volume"]) / vol_avg if vol_avg > 0 else 0.0

        # Recent structure; use a small ATR-style buffer to avoid wick-tight stops.
        tr = pd.concat([
            h - l,
            (h - c.shift()).abs(),
            (l - c.shift()).abs()
        ], axis=1).max(axis=1)
        atr = self._safe_float(tr.rolling(14).mean().iloc[-1], px * 0.01)
        swing_low = float(l.iloc[-8:].min())
        swing_high = float(h.iloc[-8:].max())

        long_alignment = px > e9 > e21 > e50 and px > vw
        short_alignment = px < e9 < e21 < e50 and px < vw

        # Retest/pullback confirmation: price interacts with EMA9/21 or VWAP
        # and closes back in the direction of the trend.
        recent = df.iloc[-4:]
        long_retest = (
            float(recent["low"].min()) <= max(e9, e21, vw) * 1.003
            and px > e9 and px > float(prev["close"])
        )
        short_retest = (
            float(recent["high"].max()) >= min(e9, e21, vw) * 0.997
            and px < e9 and px < float(prev["close"])
        )

        # Momentum candle confirmation, not just a moving-average cross.
        candle_range = max(float(last["high"] - last["low"]), px * 1e-8)
        close_location = (px - float(last["low"])) / candle_range
        bullish_candle = px > float(last["open"]) and close_location >= 0.62
        bearish_candle = px < float(last["open"]) and close_location <= 0.38

        # Bollinger expansion supports momentum; extreme band extension is chased.
        expanding = width > prior_width * 1.03 if prior_width > 0 else False
        chase_long = px >= upper * 0.999 and (px - e21) / px > 0.012
        chase_short = px <= lower * 1.001 and (e21 - px) / px > 0.012

        obi = self._orderbook(order_book)
        btc_bias = None
        if btc_closes is not None:
            try:
                bc = pd.Series(btc_closes, dtype="float64").dropna()
                if len(bc) >= 21:
                    btc_bias = "LONG" if bc.iloc[-1] > bc.ewm(span=20, adjust=False).mean().iloc[-1] else "SHORT"
            except Exception:
                pass
        if btc_bias is None and btc_bullish is not None:
            btc_bias = "LONG" if bool(btc_bullish) else "SHORT"

        candidates = []
        if long_alignment and long_retest and bullish_candle and not chase_long:
            candidates.append("LONG")
        if short_alignment and short_retest and bearish_candle and not chase_short:
            candidates.append("SHORT")
        if not candidates:
            return None, px, {
                "reason": "لا يوجد توافق دخول مكتمل على 5M؛ انتظار إعادة اختبار وتأكيد إغلاق",
                "diag": {
                    "long_alignment": bool(long_alignment),
                    "short_alignment": bool(short_alignment),
                    "retest_5m_pass": bool(long_retest or short_retest),
                    "rvol_5m_pass": bool(rvol >= self.min_rvol),
                    "bb_expanding": bool(expanding),
                    "chase_block": bool(chase_long or chase_short),
                }
            }

        side = candidates[0]
        score = 52
        reasons = []
        if (long_alignment if side == "LONG" else short_alignment):
            score += 12
            reasons.append("توافق EMA 9/21/50")
        if px > vw if side == "LONG" else px < vw:
            score += 9
            reasons.append("السعر في الاتجاه الصحيح من VWAP")
        if long_retest if side == "LONG" else short_retest:
            score += 9
            reasons.append("إعادة اختبار ناجحة")
        if rvol >= self.min_rvol:
            score += 8
            reasons.append(f"حجم تداول نسبي {rvol:.2f}x")
        if expanding:
            score += 4
            reasons.append("اتساع Bollinger يؤكد الزخم")
        if (bullish_candle if side == "LONG" else bearish_candle):
            score += 5
            reasons.append("إغلاق شمعة تأكيدي")
        if obi is not None:
            if (side == "LONG" and obi > 0.08) or (side == "SHORT" and obi < -0.08):
                score += 4
                reasons.append("تأييد دفتر الأوامر")
            elif (side == "LONG" and obi < -0.20) or (side == "SHORT" and obi > 0.20):
                score -= 7
                reasons.append("ضغط معاكس في دفتر الأوامر")
        if btc_bias and btc_bias != side:
            score -= 5
            reasons.append("اتجاه BTC معاكس")
        if liquidity >= self.preferred_liquidity_usd:
            score += 3
            reasons.append("سيولة يومية مفضلة")
        score = max(0, min(100, int(score)))

        if liquidity and liquidity < self.entry_min_liquidity_usd:
            return None, px, {
                "reason": f"السيولة لا تحقق حد الدخول {self.entry_min_liquidity_usd:,.0f}$",
                "diag": {"liquidity_pass": False, "score_before_liquidity": score}
            }

        if score < self.min_score:
            return None, px, {
                "reason": f"التقييم {score}/100 أقل من الحد المطلوب {self.min_score}",
                "score": score,
                "diag": {"retest_5m_pass": True, "rvol_5m_pass": rvol >= self.min_rvol}
            }

        if side == "LONG":
            structural_stop = min(swing_low, e21 - atr * 0.35)
            stop = structural_stop - atr * 0.20
            risk = px - stop
            if risk <= 0:
                return None, px, {"reason": "وقف غير صالح", "diag": {}}
            entry_low = min(e9, e21, vw)
            entry_high = max(e9, e21, vw)
            if entry_low >= px:
                entry_low = px * 0.997
            if entry_high > px:
                entry_high = px
            tps = [px + risk * r for r in (1.0, 2.0, 3.0)]
        else:
            structural_stop = max(swing_high, e21 + atr * 0.35)
            stop = structural_stop + atr * 0.20
            risk = stop - px
            if risk <= 0:
                return None, px, {"reason": "وقف غير صالح", "diag": {}}
            entry_low = min(e9, e21, vw)
            entry_high = max(e9, e21, vw)
            if entry_high <= px:
                entry_high = px * 1.003
            if entry_low < px:
                entry_low = px
            tps = [px - risk * r for r in (1.0, 2.0, 3.0)]

        risk_pct = risk / px * 100
        if risk_pct > self.max_stop_pct or risk_pct <= 0:
            return None, px, {
                "reason": f"الوقف الهيكلي واسع ({risk_pct:.2f}%) ويتجاوز الحد {self.max_stop_pct:.2f}%",
                "diag": {"stop_pct": risk_pct}
            }
        if side == "SHORT" and min(tps) <= 0:
            return None, px, {"reason": "الأهداف المحسوبة غير صالحة", "diag": {}}

        payload = {
            "direction": side,
            "score": score,
            "entry_low": float(entry_low),
            "entry_high": float(entry_high),
            "entry_price": float(px),
            "stop_loss": float(stop),
            "take_profits": [float(x) for x in tps],
            "rr_ratio": 2.0,
            "reason": " | ".join(reasons),
            "details": {
                "risk_pct": float(risk_pct),
                "regime": "5M EMA/VWAP/Bollinger scalping",
                "rvol_5m": float(rvol),
                "bb_width": float(width),
                "vwap": float(vw),
                "ema9": float(e9),
                "ema21": float(e21),
                "ema50": float(e50),
                "atr": float(atr),
                "liquidity_usd": float(liquidity),
                "orderbook_imbalance": obi,
            },
            "diag": {
                "retest_5m_pass": True,
                "rvol_5m_pass": bool(rvol >= self.min_rvol),
                "ema_alignment_pass": True,
                "vwap_pass": True,
                "bb_expanding": bool(expanding),
                "btc_bias": btc_bias,
            }
        }
        return side, px, payload
