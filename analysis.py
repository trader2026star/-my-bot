import datetime
import logging
import math
import uuid
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

logger = logging.getLogger("ObFvgBosEngine")


class StrategyEngine:
    """
    محرك استراتيجية Order Block + Fair Value Gap (FVG) + BOS:
    - سيولة 24h >= 20,000,000 USD
    - 4H لتحديد التحيز العام (LONG / SHORT / NEUTRAL)
    - 1H للكشف عن:
      1) هبوط/صعود سابق (Swing/Trend)
      2) منطقة Order Block (آخر شمعة معاكسة قبل الحركة الاندفاعية)
      3) حركة اندفاعية + كسر هيكل (BOS)
      4) فجوة سعرية (FVG)
      5) إعادة اختبار (Pullback) إلى OB/FVG مع شمعة رفض (Rejection)
    - SL أسفل/أعلى الـ OB بحد أقصى max_stop_pct
    - TP1: 1.75% (تأمين Break-Even)، TP2: 3.5%
    """

    def __init__(
        self,
        capital: float = 10000.0,
        risk_per_trade: float = 0.015,
        min_score: int = 100,
        max_stop_pct: float = 3.0,
        auto_min_score: int = 100,
        max_auto_risk_pct: float = 3.0,
        allow_counter_trend: bool = False,
        min_adx: float = 20.0,
        min_rvol: float = 1.0,
        max_24h_chase_pct: float = 80.0,
        min_liquidity_usd: float = 20_000_000.0,
        max_spread_pct: float = 0.25,
    ) -> None:
        self.capital = max(float(capital or 10000.0), 100.0)
        risk = float(risk_per_trade if risk_per_trade is not None else 0.015)
        if risk > 1:
            risk /= 100.0
        self.default_risk_pct = min(max(risk, 0.001), 0.03)

        cap = float(max_auto_risk_pct or 3.0)
        if cap > 1:
            cap /= 100.0
        self.max_risk_cap_pct = min(max(cap, 0.001), 0.03)
        self.risk_per_trade = self.default_risk_pct

        self.min_score = min(max(int(min_score or 100), 60), 100)
        self.auto_min_score = min(max(int(auto_min_score or 100), 60), 100)
        self.max_stop_pct = min(max(float(max_stop_pct or 3.0), 0.3), 5.0)
        self.allow_counter_trend = bool(allow_counter_trend)
        self.min_adx = float(min_adx or 20.0)
        self.min_rvol = float(min_rvol or 1.0)
        self.max_24h_chase_pct = float(max_24h_chase_pct or 80.0)
        self.min_liquidity_usd = max(float(min_liquidity_usd or 20_000_000.0), 20_000_000.0)
        self.max_spread_pct = float(max_spread_pct or 0.25)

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

    def _htf_bias_4h(self, df_4h: pd.DataFrame) -> str:
        if df_4h is None or len(df_4h) < 56:
            return "UNKNOWN"
        c = df_4h["close"].astype(float)
        ema21 = float(self._ema(c, 21).iloc[-1])
        ema55 = float(self._ema(c, 55).iloc[-1])
        px = float(c.iloc[-1])
        if len(c) >= 200:
            ema200 = float(self._ema(c, 200).iloc[-1])
            if px > ema200 and ema21 > ema55:
                return "LONG"
            if px < ema200 and ema21 < ema55:
                return "SHORT"
            return "NEUTRAL"
        if ema21 > ema55 and px >= ema55:
            return "LONG"
        if ema21 < ema55 and px <= ema55:
            return "SHORT"
        return "NEUTRAL"

    def _is_rejection_candle(self, df: pd.DataFrame, direction: str) -> bool:
        o = float(df["open"].iloc[-1])
        h = float(df["high"].iloc[-1])
        l = float(df["low"].iloc[-1])
        c = float(df["close"].iloc[-1])
        rng = max(h - l, 1e-12)
        body = abs(c - o)
        if direction == "LONG":
            lower_wick = max(min(o, c) - l, 0.0)
            return bool((c > o and lower_wick >= body * 1.2 and lower_wick / rng >= 0.30) or (c > o and body / rng >= 0.55))
        upper_wick = max(h - max(o, c), 0.0)
        return bool((c < o and upper_wick >= body * 1.2 and upper_wick / rng >= 0.30) or (c < o and body / rng >= 0.55))

    def _find_bullish_ob_fvg_bos(self, df: pd.DataFrame) -> Optional[Dict[str, float]]:
        n = len(df)
        if n < 25:
            return None
        highs = df["high"].astype(float).values
        lows = df["low"].astype(float).values
        opens = df["open"].astype(float).values
        closes = df["close"].astype(float).values

        # البحث عن آخر FVG صاعد (شمعة i-2 high < شمعة i low) خلال آخر 22 شمعة
        for i in range(n - 3, max(8, n - 23), -1):
            fvg_low = highs[i - 2]
            fvg_high = lows[i]
            if fvg_high <= fvg_low:
                continue

            # البحث عن Order Block هابط قبل الفجوة
            ob_idx = None
            for j in range(i - 1, max(3, i - 10), -1):
                if closes[j] < opens[j]:
                    ob_idx = j
                    break
            if ob_idx is None:
                continue

            ob_low = lows[ob_idx]
            ob_high = highs[ob_idx]

            # التحقق من وجود هبوط سابق قبل الـ OB وكسر هيكل (BOS) بعده
            prior_high = float(np.max(highs[max(0, ob_idx - 15) : ob_idx]))
            prev_low = float(np.min(lows[max(0, ob_idx - 10) : ob_idx]))
            if ob_low >= prev_low * 1.015:
                continue

            post_high = float(np.max(highs[ob_idx + 1 : n]))
            swing_ref = float(np.max(highs[max(0, ob_idx - 12) : max(ob_idx + 1, n - 3)]))
            if post_high <= swing_ref and post_high < prior_high * 0.995:
                continue

            # التحقق من أن السعر الحالي في Pullback إلى منطقة OB أو FVG
            zone_low = min(ob_low, fvg_low)
            zone_high = max(ob_high, fvg_high)
            curr_low = lows[-1]
            curr_close = closes[-1]
            in_zone = (curr_low <= zone_high * 1.005) and (curr_close >= zone_low * 0.992)
            if in_zone:
                return {
                    "ob_low": float(ob_low),
                    "ob_high": float(ob_high),
                    "fvg_low": float(fvg_low),
                    "fvg_high": float(fvg_high),
                    "zone_low": float(zone_low),
                    "zone_high": float(zone_high),
                }
        return None

    def _find_bearish_ob_fvg_bos(self, df: pd.DataFrame) -> Optional[Dict[str, float]]:
        n = len(df)
        if n < 25:
            return None
        highs = df["high"].astype(float).values
        lows = df["low"].astype(float).values
        opens = df["open"].astype(float).values
        closes = df["close"].astype(float).values

        for i in range(n - 3, max(8, n - 23), -1):
            fvg_high = lows[i - 2]
            fvg_low = highs[i]
            if fvg_high <= fvg_low:
                continue

            ob_idx = None
            for j in range(i - 1, max(3, i - 10), -1):
                if closes[j] > opens[j]:
                    ob_idx = j
                    break
            if ob_idx is None:
                continue

            ob_low = lows[ob_idx]
            ob_high = highs[ob_idx]

            post_low = float(np.min(lows[ob_idx + 1 : n]))
            swing_ref = float(np.min(lows[max(0, ob_idx - 12) : max(ob_idx + 1, n - 3)]))
            if post_low >= swing_ref:
                continue

            zone_low = min(ob_low, fvg_low)
            zone_high = max(ob_high, fvg_high)
            curr_high = highs[-1]
            curr_close = closes[-1]
            in_zone = (curr_high >= zone_low * 0.995) and (curr_close <= zone_high * 1.008)
            if in_zone:
                return {
                    "ob_low": float(ob_low),
                    "ob_high": float(ob_high),
                    "fvg_low": float(fvg_low),
                    "fvg_high": float(fvg_high),
                    "zone_low": float(zone_low),
                    "zone_high": float(zone_high),
                }
        return None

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
    ) -> Tuple[str, float, Dict[str, Any]]:
        raw_1h = self.prepare_dataframe(ohlcv_1h)
        raw_4h = self.prepare_dataframe(ohlcv_4h)
        df_1h = self._closed_df(raw_1h)
        df_4h = self._closed_df(raw_4h)

        no_trade_msg = "لا توجد إعدادات OB + FVG + BOS مكتملة حالياً"

        if str(asset_type or "crypto").lower() != "crypto":
            return "WAIT", 0.0, {"direction": "WAIT", "score": 0, "reason": no_trade_msg, "reasons": [no_trade_msg], "details": {"quality": "WEAK", "reasons": [no_trade_msg]}}

        if volume_24h_usd is not None and float(volume_24h_usd) < self.min_liquidity_usd:
            r = f"24h Volume < 20M ({float(volume_24h_usd):,.0f})"
            return "WAIT", 0.0, {"direction": "WAIT", "score": 0, "reason": no_trade_msg, "reasons": [r], "details": {"quality": "WEAK", "reasons": [r]}}

        if len(df_1h) < 40:
            r = f"1H candles < 40 ({len(df_1h)})"
            return "WAIT", 0.0, {"direction": "WAIT", "score": 0, "reason": no_trade_msg, "reasons": [r], "details": {"quality": "WEAK", "reasons": [r]}}

        htf_bias = self._htf_bias_4h(df_4h)
        live_px = float(df_1h["close"].iloc[-1])

        bull_setup = self._find_bullish_ob_fvg_bos(df_1h) if htf_bias != "SHORT" else None
        bear_setup = self._find_bearish_ob_fvg_bos(df_1h) if htf_bias != "LONG" else None

        rejects: List[str] = []
        chosen_dir: Optional[str] = None
        setup: Optional[Dict[str, float]] = None

        if bull_setup and self._is_rejection_candle(df_1h, "LONG"):
            chosen_dir = "LONG"
            setup = bull_setup
        elif bear_setup and self._is_rejection_candle(df_1h, "SHORT"):
            chosen_dir = "SHORT"
            setup = bear_setup
        else:
            if htf_bias == "LONG" and not bull_setup:
                rejects.append("No 1H Bullish OB+FVG+BOS pullback")
            elif htf_bias == "SHORT" and not bear_setup:
                rejects.append("No 1H Bearish OB+FVG+BOS pullback")
            else:
                rejects.append("No OB+FVG+BOS zone or rejection candle")

        if chosen_dir is None or setup is None:
            return (
                "WAIT",
                live_px,
                {
                    "direction": "WAIT",
                    "score": 0,
                    "setup_type": "OB-FVG-BOS-1H",
                    "timeframe": "1H (4H)",
                    "entry_price": round(live_px, 10),
                    "reasons": rejects,
                    "reason": no_trade_msg,
                    "details": {
                        "quality": "WEAK",
                        "regime": f"4H:{htf_bias}",
                        "risk_pct": 0.0,
                        "reasons": rejects,
                    },
                },
            )

        if chosen_dir == "LONG":
            raw_sl = setup["ob_low"] * 0.998
            sl_pct = ((live_px - raw_sl) / max(live_px, 1e-12)) * 100.0
            if sl_pct <= 0 or sl_pct > self.max_stop_pct:
                rejects.append(f"SL%={sl_pct:.2f}% out of (0,{self.max_stop_pct}]")
            sl = live_px * (1.0 - min(max(sl_pct, 0.3), self.max_stop_pct) / 100.0)
            tp1 = live_px * 1.0175
            tp2 = live_px * 1.035
        else:
            raw_sl = setup["ob_high"] * 1.002
            sl_pct = ((raw_sl - live_px) / max(live_px, 1e-12)) * 100.0
            if sl_pct <= 0 or sl_pct > self.max_stop_pct:
                rejects.append(f"SL%={sl_pct:.2f}% out of (0,{self.max_stop_pct}]")
            sl = live_px * (1.0 + min(max(sl_pct, 0.3), self.max_stop_pct) / 100.0)
            tp1 = live_px * 0.9825
            tp2 = live_px * 0.965

        if rejects:
            return (
                "WAIT",
                live_px,
                {
                    "direction": "WAIT",
                    "score": 0,
                    "setup_type": "OB-FVG-BOS-1H",
                    "timeframe": "1H (4H)",
                    "entry_price": round(live_px, 10),
                    "reasons": rejects,
                    "reason": no_trade_msg,
                    "details": {
                        "quality": "WEAK",
                        "regime": f"4H:{htf_bias}",
                        "risk_pct": round(sl_pct, 2),
                        "reasons": rejects,
                    },
                },
            )

        summary_line = (
            f"1H {chosen_dir} OB+FVG+BOS Rejection (4H:{htf_bias}) | "
            f"Zone={setup['zone_low']:.6f}-{setup['zone_high']:.6f}"
        )
        payload = {
            "signal_id": uuid.uuid4().hex[:16],
            "direction": chosen_dir,
            "score": 100,
            "setup_type": "OB-FVG-BOS-1H",
            "signal_label": f"OB+FVG {chosen_dir} 🎯",
            "timeframe": "1H (4H)",
            "entry_low": round(setup["zone_low"], 10),
            "entry_high": round(setup["zone_high"], 10),
            "entry_price": round(live_px, 10),
            "stop_loss": round(sl, 10),
            "take_profits": [round(tp1, 10), round(tp2, 10)],
            "rr_ratio": f"1 : {abs(tp2 - live_px) / max(abs(sl - live_px), 1e-12):.2f}",
            "reasons": [summary_line],
            "reason": summary_line,
            "details": {
                "quality": "STRONG",
                "regime": f"4H:{htf_bias} | OB+FVG+BOS",
                "risk_pct": round(sl_pct, 2),
                "reasons": [summary_line],
            },
        }
        return chosen_dir, live_px, payload
