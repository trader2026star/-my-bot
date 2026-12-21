import datetime
import logging
import math
import uuid
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

logger = logging.getLogger("QuantEmaAdxEngine")


class StrategyEngine:
    """
    نسخة analysis.py المحدّثة:
    - 24h Volume >= 5,000,000 USD (يُتجاوز عند فحص عملة محددة بالاسم)
    - 1H للدخول مع عدم معاكسة اتجاه 4H
    - ADX(14) > 20
    - EMA(200), EMA(21) vs EMA(55) + Pullback على EMA 21/55 + شمعة انعكاسية
    - RSI(14): LONG [45..68], SHORT [32..55]
    - Volume شمعة الدخول > متوسط آخر 10 شموع
    - SL: max(swing, 1.5 * ATR(14)) بحد أقصى 2%
    - TP1: 1.75% (تأمين الصفقة)، TP2: 3.5%
    """

    def __init__(
        self,
        capital: float = 10000.0,
        risk_per_trade: float = 0.015,
        min_score: int = 100,
        max_stop_pct: float = 2.0,
        auto_min_score: int = 100,
        max_auto_risk_pct: float = 2.0,
        allow_counter_trend: bool = False,
        min_adx: float = 20.0,
        min_rvol: float = 1.0,
        max_24h_chase_pct: float = 80.0,
        min_liquidity_usd: float = 5_000_000.0,
        max_spread_pct: float = 0.25,
    ) -> None:
        self.capital = max(float(capital or 10000.0), 100.0)
        risk = float(risk_per_trade if risk_per_trade is not None else 0.015)
        if risk > 1:
            risk /= 100.0
        self.default_risk_pct = min(max(risk, 0.001), 0.02)

        cap = float(max_auto_risk_pct or 2.0)
        if cap > 1:
            cap /= 100.0
        self.max_risk_cap_pct = min(max(cap, 0.001), 0.02)
        self.risk_per_trade = self.default_risk_pct

        self.min_score = min(max(int(min_score or 100), 60), 100)
        self.auto_min_score = min(max(int(auto_min_score or 100), 60), 100)
        self.max_stop_pct = min(max(float(max_stop_pct or 2.0), 0.3), 2.0)
        self.allow_counter_trend = bool(allow_counter_trend)
        self.min_adx = max(float(min_adx or 20.0), 0.0)
        self.min_rvol = max(float(min_rvol or 1.0), 0.5)
        self.max_24h_chase_pct = max(float(max_24h_chase_pct or 80.0), 15.0)
        self.min_liquidity_usd = max(float(min_liquidity_usd or 5_000_000.0), 0.0)
        self.max_spread_pct = max(float(max_spread_pct or 0.25), 0.05)

        self.min_funding_rate = -0.0015
        self.max_funding_rate = 0.0015

    def get_session_status(self, utc_hour: Optional[int] = None) -> Dict[str, Any]:
        if utc_hour is None:
            utc_hour = datetime.datetime.now(datetime.timezone.utc).hour
        h = int(utc_hour) % 24
        if 7 <= h < 13:
            return {"name": "جلسة لندن", "code": "LONDON", "active": True}
        if 13 <= h < 16:
            return {"name": "تداخل لندن ونيويورك", "code": "LONDON_NY", "active": True}
        if 16 <= h < 22:
            return {"name": "جلسة نيويورك", "code": "NY", "active": True}
        if 22 <= h or h < 2:
            return {"name": "بعد نيويورك", "code": "POST_NY", "active": False}
        return {"name": "جلسة آسيا", "code": "ASIA", "active": True}

    def prepare_dataframe(self, bars: Optional[List[Any]]) -> pd.DataFrame:
        cols = ["ts", "open", "high", "low", "close", "volume"]
        if not isinstance(bars, list) or not bars:
            return pd.DataFrame(columns=cols)
        rows = []
        for bar in bars:
            try:
                if not isinstance(bar, (list, tuple)) or len(bar) < 5:
                    continue
                ts, op, hi, lo, cl = map(float, bar[:5])
                vol = float(bar[5] or 0.0) if len(bar) > 5 else 0.0
                if not all(math.isfinite(x) for x in (ts, op, hi, lo, cl, vol)):
                    continue
                if min(op, hi, lo, cl) <= 0:
                    continue
                rows.append([ts, op, max(hi, op, cl), min(lo, op, cl), cl, max(vol, 0.0)])
            except (TypeError, ValueError, OverflowError):
                continue
        if not rows:
            return pd.DataFrame(columns=cols)
        df = pd.DataFrame(rows, columns=cols)
        return df.sort_values("ts").drop_duplicates("ts", keep="last").reset_index(drop=True)

    def _closed_df(self, df: Optional[pd.DataFrame]) -> pd.DataFrame:
        cols = ["ts", "open", "high", "low", "close", "volume"]
        if df is None or df.empty:
            return pd.DataFrame(columns=cols)
        return df.iloc[:-1].copy().reset_index(drop=True) if len(df) >= 2 else df.copy()

    def _ema(self, s: pd.Series, period: int) -> pd.Series:
        return s.ewm(span=period, adjust=False).mean()

    def _rsi(self, s: pd.Series, period: int = 14) -> float:
        delta = s.diff()
        gain = delta.clip(lower=0.0).ewm(alpha=1.0 / period, adjust=False).mean()
        loss = (-delta.clip(upper=0.0)).ewm(alpha=1.0 / period, adjust=False).mean()
        rs = gain / loss.replace(0.0, np.nan)
        rsi = 100.0 - (100.0 / (1.0 + rs))
        val = float(rsi.iloc[-1]) if not rsi.empty else 50.0
        return val if math.isfinite(val) else 50.0

    def _atr_series(self, df: pd.DataFrame, period: int = 14) -> pd.Series:
        h = df["high"].astype(float)
        l = df["low"].astype(float)
        c = df["close"].astype(float)
        prev_c = c.shift(1)
        tr = pd.concat(
            [(h - l), (h - prev_c).abs(), (l - prev_c).abs()],
            axis=1,
        ).max(axis=1)
        return tr.ewm(alpha=1.0 / period, adjust=False).mean()

    def _adx(self, df: pd.DataFrame, period: int = 14) -> float:
        if df is None or len(df) < period + 2:
            return 0.0
        h = df["high"].astype(float)
        l = df["low"].astype(float)
        c = df["close"].astype(float)

        up_move = h.diff()
        down_move = -l.diff()
        plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
        minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)

        prev_c = c.shift(1)
        tr = pd.concat(
            [(h - l), (h - prev_c).abs(), (l - prev_c).abs()],
            axis=1,
        ).max(axis=1)

        atr = tr.ewm(alpha=1.0 / period, adjust=False).mean().replace(0.0, np.nan)
        plus_di = 100.0 * pd.Series(plus_dm, index=df.index).ewm(alpha=1.0 / period, adjust=False).mean() / atr
        minus_di = 100.0 * pd.Series(minus_dm, index=df.index).ewm(alpha=1.0 / period, adjust=False).mean() / atr

        dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0.0, np.nan)
        adx = dx.ewm(alpha=1.0 / period, adjust=False).mean()
        val = float(adx.iloc[-1]) if not adx.empty else 0.0
        return val if math.isfinite(val) else 0.0

    def _htf_bias_4h(self, df_4h: pd.DataFrame) -> str:
        if df_4h is None or len(df_4h) < 56:
            return "UNKNOWN"
        c = df_4h["close"].astype(float)
        ema21 = self._ema(c, 21)
        ema55 = self._ema(c, 55)
        px = float(c.iloc[-1])
        e21 = float(ema21.iloc[-1])
        e55 = float(ema55.iloc[-1])
        if len(c) >= 200:
            ema200 = float(self._ema(c, 200).iloc[-1])
            if px > ema200 and e21 > e55:
                return "LONG"
            if px < ema200 and e21 < e55:
                return "SHORT"
            return "NEUTRAL"
        if e21 > e55 and px >= e55:
            return "LONG"
        if e21 < e55 and px <= e55:
            return "SHORT"
        return "NEUTRAL"

    def _is_reversal_candle(self, df: pd.DataFrame, direction: str) -> bool:
        o = float(df["open"].iloc[-1])
        h = float(df["high"].iloc[-1])
        l = float(df["low"].iloc[-1])
        c = float(df["close"].iloc[-1])
        rng = max(h - l, 1e-12)
        body = abs(c - o)

        if direction == "LONG":
            lower_wick = max(min(o, c) - l, 0.0)
            hammer = (c > o) and (lower_wick >= body * 1.5) and (lower_wick / rng >= 0.35)
            bull_body = (c > o) and (body / rng >= 0.55)
            return bool(hammer or bull_body)
        else:
            upper_wick = max(h - max(o, c), 0.0)
            shooting_star = (c < o) and (upper_wick >= body * 1.5) and (upper_wick / rng >= 0.35)
            bear_body = (c < o) and (body / rng >= 0.55)
            return bool(shooting_star or bear_body)

    def analyze_multi_timeframe(
        self,
        ohlcv_daily: Optional[List[Any]] = None,
        ohlcv_4h: Optional[List[Any]] = None,
        ohlcv_1h: Optional[List[Any]] = None,
        ohlcv_15m: Optional[List[Any]] = None,
        ohlcv_5m: Optional[List[Any]] = None,
        asset_type: str = "crypto",
        btc_bullish: Optional[bool] = True,
        btc_closes: Optional[List[float]] = None,
        funding_rate: Optional[float] = None,
        oi_change_pct: Optional[float] = None,
        order_book: Optional[Dict[str, Any]] = None,
        change_24h_pct: Optional[float] = None,
        volume_24h_usd: Optional[float] = None,
        bypass_liquidity_filter: bool = False,
    ) -> Tuple[str, float, Dict[str, Any]]:
        raw_1h = self.prepare_dataframe(ohlcv_1h)
        raw_4h = self.prepare_dataframe(ohlcv_4h)
        df_1h = self._closed_df(raw_1h)
        df_4h = self._closed_df(raw_4h)

        no_trade_msg = "لا توجد صفقات آمنة حالياً - السوق في حالة تذبذب أو عدم وضوح اتجاه"

        if str(asset_type or "crypto").lower() != "crypto":
            return "WAIT", 0.0, {"direction": "WAIT", "score": 0, "reason": no_trade_msg, "details": {"quality": "WEAK", "reasons": [no_trade_msg]}}

        if (not bypass_liquidity_filter) and volume_24h_usd is not None and float(volume_24h_usd) < self.min_liquidity_usd:
            return (
                "WAIT",
                0.0,
                {
                    "direction": "WAIT",
                    "score": 0,
                    "reason": no_trade_msg,
                    "details": {"quality": "WEAK", "reasons": [f"24h Volume < 5M ({float(volume_24h_usd):,.0f})"]},
                },
            )

        if len(df_1h) < 205:
            return (
                "WAIT",
                0.0,
                {
                    "direction": "WAIT",
                    "score": 0,
                    "reason": no_trade_msg,
                    "details": {"quality": "WEAK", "reasons": [f"1H candles < 205 ({len(df_1h)})"]},
                },
            )

        c = df_1h["close"].astype(float)
        l = df_1h["low"].astype(float)
        h = df_1h["high"].astype(float)
        v = df_1h["volume"].astype(float)

        ema21 = float(self._ema(c, 21).iloc[-1])
        ema55 = float(self._ema(c, 55).iloc[-1])
        ema200 = float(self._ema(c, 200).iloc[-1])
        rsi14 = self._rsi(c, 14)
        adx14 = self._adx(df_1h, 14)
        atr14 = float(self._atr_series(df_1h, 14).iloc[-1])
        live_px = float(c.iloc[-1])

        vol_now = float(v.iloc[-1])
        vol_avg10 = float(v.iloc[-11:-1].mean()) if len(v) >= 11 else float(v.iloc[:-1].mean())
        vol_ok = vol_avg10 > 0 and vol_now > vol_avg10

        htf_bias = self._htf_bias_4h(df_4h)

        # تحديد الاتجاه المرشح على 1H مع عدم معاكسة 4H
        long_1h = (live_px > ema200) and (ema21 > ema55)
        short_1h = (live_px < ema200) and (ema21 < ema55)

        if long_1h and htf_bias != "SHORT":
            direction = "LONG"
        elif short_1h and htf_bias != "LONG":
            direction = "SHORT"
        else:
            return (
                "WAIT",
                live_px,
                {
                    "direction": "WAIT",
                    "score": 0,
                    "setup_type": "QUANT-EMA-ADX-1H-V2",
                    "timeframe": "1H (4H)",
                    "entry_price": round(live_px, 10),
                    "reasons": [f"1H/4H conflict or neutral (4H={htf_bias})"],
                    "reason": no_trade_msg,
                    "details": {"quality": "WEAK", "regime": f"4H:{htf_bias} | ADX:{adx14:.1f}", "reasons": [no_trade_msg]},
                },
            )

        rejects: List[str] = []
        if adx14 <= self.min_adx:
            rejects.append(f"ADX(14)={adx14:.1f} <= {self.min_adx:.0f}")
        if not vol_ok:
            rejects.append("Volume <= Avg10")

        is_long = direction == "LONG"
        if is_long:
            if not (45.0 <= rsi14 <= 68.0):
                rejects.append(f"RSI(14)={rsi14:.1f} out of [45,68]")
            near_ema = (
                (abs(live_px - ema21) / ema21 <= 0.015)
                or (abs(live_px - ema55) / ema55 <= 0.015)
                or (float(l.iloc[-1]) <= ema21 <= live_px)
                or (float(l.iloc[-1]) <= ema55 <= live_px)
            )
            if not near_ema:
                rejects.append("No Pullback to EMA 21/55")
            if not self._is_reversal_candle(df_1h, "LONG"):
                rejects.append("No bullish reversal candle")

            swing_low = float(l.iloc[-10:].min())
            raw_sl = min(swing_low, live_px - (1.5 * atr14))
            sl_pct = ((live_px - raw_sl) / max(live_px, 1e-12)) * 100.0
            if sl_pct > 2.0 or sl_pct <= 0.0:
                rejects.append(f"SL%={sl_pct:.2f}% > 2%")
            sl = live_px * (1.0 - min(max(sl_pct, 0.3), 2.0) / 100.0)
            tp1 = live_px * 1.0175
            tp2 = live_px * 1.035
        else:
            if not (32.0 <= rsi14 <= 55.0):
                rejects.append(f"RSI(14)={rsi14:.1f} out of [32,55]")
            near_ema = (
                (abs(live_px - ema21) / ema21 <= 0.015)
                or (abs(live_px - ema55) / ema55 <= 0.015)
                or (live_px <= ema21 <= float(h.iloc[-1]))
                or (live_px <= ema55 <= float(h.iloc[-1]))
            )
            if not near_ema:
                rejects.append("No Pullback to EMA 21/55")
            if not self._is_reversal_candle(df_1h, "SHORT"):
                rejects.append("No bearish reversal candle")

            swing_high = float(h.iloc[-10:].max())
            raw_sl = max(swing_high, live_px + (1.5 * atr14))
            sl_pct = ((raw_sl - live_px) / max(live_px, 1e-12)) * 100.0
            if sl_pct > 2.0 or sl_pct <= 0.0:
                rejects.append(f"SL%={sl_pct:.2f}% > 2%")
            sl = live_px * (1.0 + min(max(sl_pct, 0.3), 2.0) / 100.0)
            tp1 = live_px * 0.9825
            tp2 = live_px * 0.965

        if rejects:
            return (
                "WAIT",
                live_px,
                {
                    "direction": "WAIT",
                    "score": 0,
                    "setup_type": "QUANT-EMA-ADX-1H-V2",
                    "timeframe": "1H (4H)",
                    "entry_price": round(live_px, 10),
                    "stop_loss": round(sl, 10),
                    "take_profits": [round(tp1, 10), round(tp2, 10)],
                    "reasons": rejects,
                    "reason": no_trade_msg,
                    "details": {
                        "quality": "WEAK",
                        "regime": f"4H:{htf_bias} | ADX:{adx14:.1f} | RSI:{rsi14:.1f}",
                        "risk_pct": round(sl_pct, 2),
                        "reasons": rejects,
                    },
                },
            )

        summary_line = (
            f"EMA(200/55/21) {direction}, RSI(14)={rsi14:.1f}, ADX(14)={adx14:.1f}, "
            f"Vol={vol_now:.0f} > Avg10={vol_avg10:.0f}"
        )
        payload = {
            "signal_id": uuid.uuid4().hex[:16],
            "direction": direction,
            "score": 100,
            "setup_type": "QUANT-EMA-ADX-1H-V2",
            "signal_label": f"QUANT {direction} 🎯",
            "timeframe": "1H (4H)",
            "entry_low": round(live_px, 10),
            "entry_high": round(live_px, 10),
            "entry_price": round(live_px, 10),
            "stop_loss": round(sl, 10),
            "take_profits": [round(tp1, 10), round(tp2, 10)],
            "rr_ratio": f"1 : {abs(tp2 - live_px) / max(abs(sl - live_px), 1e-12):.2f}",
            "reasons": [summary_line],
            "reason": summary_line,
            "details": {
                "quality": "STRONG",
                "regime": f"4H:{htf_bias} | ADX:{adx14:.1f} | RSI:{rsi14:.1f}",
                "risk_pct": round(sl_pct, 2),
                "reasons": [summary_line],
            },
        }
        return direction, live_px, payload
