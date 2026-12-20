import datetime
import logging
import math
import uuid
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

logger = logging.getLogger("GanaasSmaCrossoverEngine")


class StrategyEngine:
    """
    GANAAS - SMA Crossover Engine (15 SMA & 20 SMA Momentum Setup):
    - Trend bias: Strict price alignment with 15 SMA & 20 SMA.
    - Entry signal: Bullish/Bearish crossover within last 6 closed 1h candles (15 SMA x 20 SMA).
    - Confirmation: Wick rejection + directional candle body + soft RVOL scoring.
    - Risk controls: ATR-based dynamic SL + multi-target TP1/TP2/TP3.
    """

    def __init__(
        self,
        capital: float = 10000.0,
        risk_per_trade: float = 0.015,
        min_score: int = 70,
        max_stop_pct: float = 9.5,
        auto_min_score: int = 78,
        max_auto_risk_pct: float = 2.0,
        allow_counter_trend: bool = False,
        min_adx: float = 18.0,
        min_rvol: float = 1.0,
        max_24h_chase_pct: float = 80.0,
        max_15m_chase_pct: float = 7.5,
        min_liquidity_usd: float = 150000.0,
        min_momentum_pct: int = 45,
        require_trend_alignment: bool = True,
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

        self.min_score = min(max(int(min_score or 70), 50), 95)
        self.auto_min_score = min(max(int(auto_min_score or 78), 50), 95)
        self.max_stop_pct = min(max(float(max_stop_pct or 9.5), 0.5), 35.0)
        self.allow_counter_trend = bool(allow_counter_trend)
        self.min_adx = max(float(min_adx or 18.0), 0.0)
        self.min_rvol = max(float(min_rvol or 1.0), 0.3)
        self.max_24h_chase_pct = max(float(max_24h_chase_pct or 80.0), 15.0)
        self.max_15m_chase_pct = max(float(max_15m_chase_pct or 7.5), 2.0)
        self.min_liquidity_usd = max(float(min_liquidity_usd or 0.0), 0.0)
        self.min_momentum_pct = min(max(int(min_momentum_pct or 0), 0), 95)
        self.require_trend_alignment = bool(require_trend_alignment)
        self.max_spread_pct = max(float(max_spread_pct or 0.25), 0.05)

        self.min_funding_rate = -0.0015
        self.max_funding_rate = 0.0015
        self.fee_rate = 0.0006
        self.slippage_rate = 0.0005
        self.funding_buffer_rate = 0.0004

        self.market_cap_status = "UNAVAILABLE"
        self.oi_status = "UNAVAILABLE"
        self.whale_status = "UNAVAILABLE"
        self.spot_vs_futures_status = "UNAVAILABLE"
        self.news_filter_status = "UNAVAILABLE"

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

    def _atr_pct(self, df: pd.DataFrame, period: int = 14) -> float:
        if df is None or len(df) < 3:
            return 1.5
        h = df["high"].astype(float).to_numpy()
        l = df["low"].astype(float).to_numpy()
        c = df["close"].astype(float).to_numpy()
        prev_c = c[:-1]
        tr = np.maximum(
            h[1:] - l[1:],
            np.maximum(np.abs(h[1:] - prev_c), np.abs(l[1:] - prev_c)),
        )
        eff_period = min(period, len(tr))
        atr = float(np.mean(tr[-eff_period:]))
        px = max(float(c[-1]), 1e-12)
        return max((atr / px) * 100.0, 0.5)

    def _analyze_order_book_and_depth(
        self, order_book: Optional[Dict[str, Any]], mid_price: float
    ) -> Dict[str, Any]:
        empty = {
            "available": False,
            "obi": None,
            "spread_pct": None,
            "depth_skew_1pct": None,
            "summary": "OB:UNAVAILABLE",
        }
        if not isinstance(order_book, dict) or mid_price <= 0:
            return empty
        bids = [
            (float(x[0]), float(x[1]))
            for x in (order_book.get("bids") or [])[:40]
            if isinstance(x, (list, tuple))
            and len(x) >= 2
            and float(x[0] or 0) > 0
            and float(x[1] or 0) > 0
        ]
        asks = [
            (float(x[0]), float(x[1]))
            for x in (order_book.get("asks") or [])[:40]
            if isinstance(x, (list, tuple))
            and len(x) >= 2
            and float(x[0] or 0) > 0
            and float(x[1] or 0) > 0
        ]
        if not bids or not asks:
            return empty
        spread_pct = ((asks[0][0] - bids[0][0]) / max(mid_price, 1e-12)) * 100.0
        bid_top = sum(p * q for p, q in bids[:15])
        ask_top = sum(p * q for p, q in asks[:15])
        obi = ((bid_top - ask_top) / (bid_top + ask_top)) if (bid_top + ask_top) > 0 else 0.0
        lim_b, lim_a = mid_price * 0.99, mid_price * 1.01
        b1 = sum(p * q for p, q in bids if p >= lim_b)
        a1 = sum(p * q for p, q in asks if p <= lim_a)
        skew_1 = ((b1 - a1) / (b1 + a1)) if (b1 + a1) > 0 else 0.0
        return {
            "available": True,
            "obi": round(obi, 3),
            "spread_pct": round(spread_pct, 4),
            "depth_skew_1pct": round(skew_1, 3),
            "summary": f"OBI:{obi:+.2f} | Depth1%:{skew_1:+.2f} | Spr:{spread_pct:.3f}%",
        }

    def _sma_crossover_signals(self, df: pd.DataFrame) -> Dict[str, Any]:
        if df is None or len(df) < 22:
            return {
                "valid": False,
                "bull_cross": False,
                "bear_cross": False,
                "sma15": 0.0,
                "sma20": 0.0,
                "bull_confirm": False,
                "bear_confirm": False,
                "rvol": 0.0,
            }

        c = df["close"].astype(float)
        o = df["open"].astype(float)
        h = df["high"].astype(float)
        l = df["low"].astype(float)
        v = df["volume"].astype(float)

        sma15 = c.rolling(15).mean()
        sma20 = c.rolling(20).mean()

        s15_prev, s15_cur = float(sma15.iloc[-2]), float(sma15.iloc[-1])
        s20_prev, s20_cur = float(sma20.iloc[-2]), float(sma20.iloc[-1])

        bull_cross_now = (s15_prev <= s20_prev) and (s15_cur > s20_cur)
        bear_cross_now = (s15_prev >= s20_prev) and (s15_cur < s20_cur)

        # نافذة آخر 6 شموع مغلقة للتقاطع لتجنب تفويت بداية الموجات
        s15_arr = sma15.to_numpy()
        s20_arr = sma20.to_numpy()
        bull_cross_recent = bull_cross_now or any(
            (s15_arr[i - 1] <= s20_arr[i - 1]) and (s15_arr[i] > s20_arr[i])
            for i in range(max(1, len(s15_arr) - 6), len(s15_arr))
            if math.isfinite(s15_arr[i - 1]) and math.isfinite(s15_arr[i])
        )
        bear_cross_recent = bear_cross_now or any(
            (s15_arr[i - 1] >= s20_arr[i - 1]) and (s15_arr[i] < s20_arr[i])
            for i in range(max(1, len(s15_arr) - 6), len(s15_arr))
            if math.isfinite(s15_arr[i - 1]) and math.isfinite(s15_arr[i])
        )

        cur_o, cur_c, cur_h, cur_l = float(o.iloc[-1]), float(c.iloc[-1]), float(h.iloc[-1]), float(l.iloc[-1])
        rng = max(cur_h - cur_l, 1e-12)
        lower_wick = max(min(cur_o, cur_c) - cur_l, 0.0)
        upper_wick = max(cur_h - max(cur_o, cur_c), 0.0)

        bull_candle = cur_c > cur_o
        bear_candle = cur_c < cur_o
        bull_wick = (lower_wick / rng) >= 0.25
        bear_wick = (upper_wick / rng) >= 0.25

        avg_v = float(v.iloc[-21:-1].mean()) if len(v) > 21 else float(v.iloc[:-1].mean())
        rvol = float(v.iloc[-1] / avg_v) if avg_v > 0 else 1.0

        return {
            "valid": True,
            "bull_cross": bool(bull_cross_recent),
            "bear_cross": bool(bear_cross_recent),
            "bull_cross_now": bool(bull_cross_now),
            "bear_cross_now": bool(bear_cross_now),
            "sma15": s15_cur,
            "sma20": s20_cur,
            "bull_confirm": bool(bull_candle or bull_wick),
            "bear_confirm": bool(bear_candle or bear_wick),
            "rvol": round(rvol, 2),
        }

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
        raw_15m = self.prepare_dataframe(ohlcv_15m)
        df_1h = self._closed_df(raw_1h)

        if len(df_1h) < 22:
            return (
                "WAIT",
                0.0,
                {
                    "direction": "WAIT",
                    "score": 0,
                    "reason": "WAIT — بيانات 1h غير كافية لحساب 15/20 SMA",
                    "details": {"quality": "WEAK", "reasons": [f"1h={len(df_1h)}"]},
                },
            )

        live_px = float(raw_15m["close"].iloc[-1]) if not raw_15m.empty else float(raw_1h["close"].iloc[-1])
        sma_info = self._sma_crossover_signals(df_1h)
        depth = self._analyze_order_book_and_depth(order_book, live_px)
        session = self.get_session_status()
        atr_pct = self._atr_pct(df_1h, period=14)
        stop_pct = min(max(atr_pct * 1.15, 1.3), self.max_stop_pct)

        sma15 = sma_info["sma15"]
        sma20 = sma_info["sma20"]
        rvol = sma_info["rvol"]

        if live_px > sma15 and live_px > sma20:
            preferred_dir = "LONG"
        elif live_px < sma15 and live_px < sma20:
            preferred_dir = "SHORT"
        else:
            preferred_dir = "LONG" if sma15 >= sma20 else "SHORT"

        results = []
        for direction in ("LONG", "SHORT"):
            is_long = direction == "LONG"
            score = 0
            reasons = []
            rejects = []

            trend_ok = (live_px > sma15 and live_px > sma20) if is_long else (live_px < sma15 and live_px < sma20)
            if trend_ok:
                score += 30
                reasons.append(f"السعر متوافق مع اتجاه {direction} فوق/تحت 15/20 SMA")
            else:
                rejects.append(f"السعر غير متوافق مع اتجاه {direction} (15/20 SMA)")

            cross_ok = sma_info["bull_cross"] if is_long else sma_info["bear_cross"]
            if cross_ok:
                score += 35
                reasons.append("تقاطع SMA (15 x 20) خلال آخر 6 شموع")
            else:
                rejects.append("لا يوجد تقاطع SMA (15 x 20) حديث")

            confirm_ok = sma_info["bull_confirm"] if is_long else sma_info["bear_confirm"]
            if confirm_ok:
                score += 15
                reasons.append("تأكيد شمعة/ذيل رفض")
            else:
                score += 5
                reasons.append("تأكيد جزئي")

            # RVOL عامل ترجيح وليس رفضاً قاطعاً
            if rvol >= self.min_rvol:
                score += 12
                reasons.append(f"RVOL: {rvol:.2f}x")
            elif rvol >= 0.75:
                score += 6
                reasons.append(f"RVOL متوسط: {rvol:.2f}x")
            else:
                reasons.append(f"RVOL منخفض: {rvol:.2f}x")

            if depth.get("available"):
                obi = float(depth.get("obi") or 0.0)
                if (is_long and obi >= 0.0) or ((not is_long) and obi <= 0.0):
                    score += 5
                    reasons.append(depth["summary"])

            if session.get("active"):
                score += 3

            if funding_rate is not None:
                fr = float(funding_rate)
                if is_long and fr > self.max_funding_rate:
                    rejects.append("Funding مرتفع")
                if (not is_long) and fr < self.min_funding_rate:
                    rejects.append("Funding سلبي")

            if is_long:
                sl = live_px * (1.0 - stop_pct / 100.0)
                dist = max(live_px - sl, live_px * 0.01)
                tp1, tp2, tp3 = live_px + dist, live_px + dist * 1.75, live_px + dist * 2.5
            else:
                sl = live_px * (1.0 + stop_pct / 100.0)
                dist = max(sl - live_px, live_px * 0.01)
                tp1, tp2, tp3 = live_px - dist, live_px - dist * 1.75, live_px - dist * 2.5

            rr3 = abs(tp3 - live_px) / max(dist, 1e-12)
            results.append(
                {
                    "direction": direction,
                    "score": score,
                    "reasons": reasons,
                    "rejects": rejects,
                    "sl": sl,
                    "tp1": tp1,
                    "tp2": tp2,
                    "tp3": tp3,
                    "rr3": rr3,
                }
            )

        qualified = [
            x
            for x in results
            if str(asset_type or "crypto").lower() == "crypto"
            and x["score"] >= self.min_score
            and not x["rejects"]
        ]

        if qualified:
            best = max(qualified, key=lambda x: x["score"])
            chosen = best["direction"]
            band = live_px * 0.0025
            payload = {
                "signal_id": uuid.uuid4().hex[:16],
                "direction": chosen,
                "score": best["score"],
                "setup_type": "GANAAS-SMA-15-20",
                "signal_label": f"SMA 15/20 {chosen} 📈",
                "timeframe": "1h",
                "entry_low": round(live_px - band, 10),
                "entry_high": round(live_px + band, 10),
                "entry_price": round(live_px, 10),
                "stop_loss": round(best["sl"], 10),
                "take_profits": [
                    round(best["tp1"], 10),
                    round(best["tp2"], 10),
                    round(best["tp3"], 10),
                    round(best["tp3"], 10),
                ],
                "rr_ratio": f"1 : {best['rr3']:.2f}",
                "reasons": best["reasons"],
                "reason": f"SMA 15/20 {chosen} ({best['score']}%) | RR:1:{best['rr3']:.2f}",
                "details": {
                    "quality": "STRONG" if best["score"] >= 80 else "GOOD",
                    "regime": f"SMA15:{sma15:.4f} | SMA20:{sma20:.4f}",
                    "reasons": best["reasons"],
                },
            }
            return chosen, live_px, payload

        best = next((x for x in results if x["direction"] == preferred_dir), results[0])
        block = " | ".join(best["rejects"]) if best["rejects"] else f"Score {best['score']}/{self.min_score}"
        return (
            "WAIT",
            live_px,
            {
                "direction": "WAIT",
                "score": best["score"],
                "setup_type": "GANAAS-SMA-15-20",
                "timeframe": "1h",
                "entry_price": round(live_px, 10),
                "stop_loss": round(best["sl"], 10),
                "take_profits": [round(best["tp1"], 10), round(best["tp2"], 10), round(best["tp3"], 10)],
                "reasons": best["reasons"],
                "reason": f"WAIT — NO TRADE ({block})",
                "details": {
                    "quality": "WEAK",
                    "regime": f"SMA15:{sma15:.4f} | SMA20:{sma20:.4f}",
                    "reasons": best["reasons"],
                },
            },
        )
