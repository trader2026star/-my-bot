import datetime
import logging
import math
import uuid
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

logger = logging.getLogger("GanaasSmcSweepEngine")


class StrategyEngine:
    """
    GANAAS - ICT/SMC Liquidity Sweep + Displacement + MSS + FVG + OB/Engulfing/EQ Engine:
    - HTF/LTF bias (1h / 15m)
    - BSL/SSL sweeps (including EQH/EQL)
    - CHoCH / BOS / MSS body-close confirmation
    - Order Block (OB) & Fair Value Gap (FVG / IMB) retrace entries
    - Engulfing / Rejection candle confirmation + Equilibrium (50% Discount/Premium) scoring
    """

    def __init__(
        self,
        capital: float = 10000.0,
        risk_per_trade: float = 0.015,
        min_score: int = 75,
        max_stop_pct: float = 9.5,
        auto_min_score: int = 75,
        max_auto_risk_pct: float = 2.0,
        allow_counter_trend: bool = False,
        min_adx: float = 16.0,
        min_rvol: float = 1.15,
        max_24h_chase_pct: float = 80.0,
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

        self.min_score = min(max(int(min_score or 75), 55), 95)
        self.auto_min_score = min(max(int(auto_min_score or 75), 55), 95)
        self.max_stop_pct = min(max(float(max_stop_pct or 9.5), 0.5), 35.0)
        self.allow_counter_trend = bool(allow_counter_trend)
        self.min_adx = max(float(min_adx or 16.0), 0.0)
        self.min_rvol = max(float(min_rvol or 1.15), 0.8)
        self.max_24h_chase_pct = max(float(max_24h_chase_pct or 80.0), 15.0)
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

    def _atr(self, df: pd.DataFrame, period: int = 14) -> float:
        if df is None or len(df) < 3:
            return 0.0
        h = df["high"].astype(float).to_numpy()
        l = df["low"].astype(float).to_numpy()
        c = df["close"].astype(float).to_numpy()
        prev_c = c[:-1]
        tr = np.maximum(
            h[1:] - l[1:],
            np.maximum(np.abs(h[1:] - prev_c), np.abs(l[1:] - prev_c)),
        )
        eff_period = min(period, len(tr))
        return float(np.mean(tr[-eff_period:]))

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

    def _candle_confirmation(self, df: pd.DataFrame, direction: str) -> Tuple[bool, str]:
        """رصد شمعة ابتلاعية (Engulfing) أو ذيل رفض (Hammer / Shooting Star) على آخر شمعة مغلقة."""
        if df is None or len(df) < 2:
            return False, ""
        o = df["open"].astype(float).to_numpy()
        h = df["high"].astype(float).to_numpy()
        l = df["low"].astype(float).to_numpy()
        c = df["close"].astype(float).to_numpy()

        po, pc = o[-2], c[-2]
        co, ch, cl, cc = o[-1], h[-1], l[-1], c[-1]
        rng = max(ch - cl, 1e-12)
        body = abs(cc - co)

        if direction == "LONG":
            engulf = (cc > co) and (pc < po) and (cc >= po) and (co <= pc)
            lower_wick = max(min(co, cc) - cl, 0.0)
            hammer = (cc > co) and (lower_wick >= body * 1.8) and (lower_wick / rng >= 0.45)
            if engulf:
                return True, "Bullish Engulfing"
            if hammer:
                return True, "Hammer Rejection"
        else:
            engulf = (cc < co) and (pc > po) and (cc <= po) and (co >= pc)
            upper_wick = max(ch - max(co, cc), 0.0)
            shooting_star = (cc < co) and (upper_wick >= body * 1.8) and (upper_wick / rng >= 0.45)
            if engulf:
                return True, "Bearish Engulfing"
            if shooting_star:
                return True, "Shooting Star Rejection"
        return False, ""

    def _detect_smc_setup(self, df: pd.DataFrame, live_px: float, direction: str) -> Dict[str, Any]:
        out = {
            "sweep_ok": False,
            "equal_levels": False,
            "displacement_ok": False,
            "mss_ok": False,
            "bos_ok": False,
            "choch_ok": False,
            "ob_ok": False,
            "fvg_ok": False,
            "retrace_ok": False,
            "candle_ok": False,
            "candle_tag": "",
            "eq_zone_ok": False,
            "eq_tag": "",
            "fvg_low": 0.0,
            "fvg_high": 0.0,
            "ob_low": 0.0,
            "ob_high": 0.0,
            "sweep_extreme": 0.0,
            "swing_level": 0.0,
            "rvol": 1.0,
        }
        if df is None or len(df) < 35:
            return out

        atr = self._atr(df, period=14)
        if atr <= 0:
            return out

        o = df["open"].astype(float).to_numpy()
        h = df["high"].astype(float).to_numpy()
        l = df["low"].astype(float).to_numpy()
        c = df["close"].astype(float).to_numpy()
        v = df["volume"].astype(float).to_numpy()

        avg_v = float(np.mean(v[-25:-5])) if len(v) > 25 else float(np.mean(v[:-1]))
        recent_max_v = float(np.max(v[-6:]))
        out["rvol"] = round(recent_max_v / avg_v, 2) if avg_v > 0 else 1.0

        ref_start = max(0, len(df) - 32)
        ref_end = len(df) - 6
        if ref_end - ref_start < 10:
            return out

        ref_lows = l[ref_start:ref_end]
        ref_highs = h[ref_start:ref_end]
        act_start = len(df) - 6
        is_long = direction == "LONG"

        # منطقة التوازن 50% (Discount / Premium) من نطاق آخر 32 شمعة
        range_high = float(np.max(h[ref_start:]))
        range_low = float(np.min(l[ref_start:]))
        eq_mid = (range_high + range_low) * 0.5

        candle_ok, candle_tag = self._candle_confirmation(df, direction)
        out["candle_ok"] = candle_ok
        out["candle_tag"] = candle_tag

        if is_long:
            out["eq_zone_ok"] = live_px <= eq_mid
            out["eq_tag"] = "Discount (<=50%)" if out["eq_zone_ok"] else "Premium (>50%)"

            sorted_lows = np.sort(ref_lows)
            low1, low2 = float(sorted_lows[0]), float(sorted_lows[1])
            equal_lows = abs(low2 - low1) <= (atr * 0.35)
            pool_low = low1

            sweep_low = float(np.min(l[act_start:]))
            sweep_idx = act_start + int(np.argmin(l[act_start:]))
            sweep_ok = sweep_low < pool_low

            swing_start = max(ref_start, sweep_idx - 10)
            swing_high = float(np.max(h[swing_start : sweep_idx + 1])) if sweep_idx >= swing_start else float(np.max(ref_highs[-8:]))
            prev_high = float(np.max(ref_highs[-14:-6])) if len(ref_highs) >= 14 else swing_high

            best_fvg = None
            disp_ok = False
            mss_ok = False
            bos_ok = False
            choch_ok = False
            ob_zone = None

            for i in range(max(sweep_idx, act_start), len(df)):
                body = c[i] - o[i]
                if c[i] > swing_high and body > 0:
                    mss_ok = True
                    choch_ok = True
                if c[i] > prev_high and body > 0:
                    bos_ok = True
                if body >= atr * 0.9:
                    disp_ok = True
                    if i > 0 and c[i - 1] < o[i - 1]:
                        ob_zone = (float(l[i - 1]), float(h[i - 1]))

                if i >= 2 and (i - 1) >= sweep_idx:
                    c1_high = float(h[i - 2])
                    c3_low = float(l[i])
                    disp_body = float(c[i - 1] - o[i - 1])
                    if c3_low > c1_high and disp_body >= atr * 0.75:
                        best_fvg = (c1_high, c3_low)

            out["equal_levels"] = bool(equal_lows)
            out["sweep_ok"] = bool(sweep_ok)
            out["displacement_ok"] = bool(disp_ok)
            out["mss_ok"] = bool(mss_ok)
            out["bos_ok"] = bool(bos_ok)
            out["choch_ok"] = bool(choch_ok)
            out["sweep_extreme"] = sweep_low
            out["swing_level"] = swing_high

            if ob_zone is not None:
                out["ob_ok"] = True
                out["ob_low"], out["ob_high"] = ob_zone

            if best_fvg is not None:
                fvg_low, fvg_high = best_fvg
                out["fvg_ok"] = True
                out["fvg_low"] = fvg_low
                out["fvg_high"] = fvg_high
                in_fvg = (fvg_low - atr * 0.15) <= live_px <= (fvg_high + atr * 0.25)
                in_ob = ob_zone is not None and (ob_zone[0] - atr * 0.15) <= live_px <= (ob_zone[1] + atr * 0.25)
                if in_fvg or in_ob:
                    out["retrace_ok"] = True

        else:
            out["eq_zone_ok"] = live_px >= eq_mid
            out["eq_tag"] = "Premium (>=50%)" if out["eq_zone_ok"] else "Discount (<50%)"

            sorted_highs = np.sort(ref_highs)[::-1]
            high1, high2 = float(sorted_highs[0]), float(sorted_highs[1])
            equal_highs = abs(high1 - high2) <= (atr * 0.35)
            pool_high = high1

            sweep_high = float(np.max(h[act_start:]))
            sweep_idx = act_start + int(np.argmax(h[act_start:]))
            sweep_ok = sweep_high > pool_high

            swing_start = max(ref_start, sweep_idx - 10)
            swing_low = float(np.min(l[swing_start : sweep_idx + 1])) if sweep_idx >= swing_start else float(np.min(ref_lows[-8:]))
            prev_low = float(np.min(ref_lows[-14:-6])) if len(ref_lows) >= 14 else swing_low

            best_fvg = None
            disp_ok = False
            mss_ok = False
            bos_ok = False
            choch_ok = False
            ob_zone = None

            for i in range(max(sweep_idx, act_start), len(df)):
                body = o[i] - c[i]
                if c[i] < swing_low and body > 0:
                    mss_ok = True
                    choch_ok = True
                if c[i] < prev_low and body > 0:
                    bos_ok = True
                if body >= atr * 0.9:
                    disp_ok = True
                    if i > 0 and c[i - 1] > o[i - 1]:
                        ob_zone = (float(l[i - 1]), float(h[i - 1]))

                if i >= 2 and (i - 1) >= sweep_idx:
                    c1_low = float(l[i - 2])
                    c3_high = float(h[i])
                    disp_body = float(o[i - 1] - c[i - 1])
                    if c1_low > c3_high and disp_body >= atr * 0.75:
                        best_fvg = (c3_high, c1_low)

            out["equal_levels"] = bool(equal_highs)
            out["sweep_ok"] = bool(sweep_ok)
            out["displacement_ok"] = bool(disp_ok)
            out["mss_ok"] = bool(mss_ok)
            out["bos_ok"] = bool(bos_ok)
            out["choch_ok"] = bool(choch_ok)
            out["sweep_extreme"] = sweep_high
            out["swing_level"] = swing_low

            if ob_zone is not None:
                out["ob_ok"] = True
                out["ob_low"], out["ob_high"] = ob_zone

            if best_fvg is not None:
                fvg_low, fvg_high = best_fvg
                out["fvg_ok"] = True
                out["fvg_low"] = fvg_low
                out["fvg_high"] = fvg_high
                in_fvg = (fvg_low - atr * 0.25) <= live_px <= (fvg_high + atr * 0.15)
                in_ob = ob_zone is not None and (ob_zone[0] - atr * 0.25) <= live_px <= (ob_zone[1] + atr * 0.15)
                if in_fvg or in_ob:
                    out["retrace_ok"] = True

        return out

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
        raw_15m = self.prepare_dataframe(ohlcv_15m)
        raw_1h = self.prepare_dataframe(ohlcv_1h)
        df_15m = self._closed_df(raw_15m)

        if len(df_15m) < 35:
            return (
                "WAIT",
                0.0,
                {
                    "direction": "WAIT",
                    "score": 0,
                    "reason": "WAIT — بيانات 15m غير كافية",
                    "details": {"quality": "WEAK", "reasons": [f"15m={len(df_15m)}"]},
                },
            )

        live_px = float(raw_15m["close"].iloc[-1])
        atr_15m = max(self._atr(df_15m, period=14), live_px * 0.004)
        depth = self._analyze_order_book_and_depth(order_book, live_px)

        h1_bias = "NEUTRAL"
        if len(raw_1h) >= 21:
            c1h = raw_1h["close"].astype(float)
            s20_1h = float(c1h.rolling(20).mean().iloc[-1])
            if float(c1h.iloc[-1]) > s20_1h:
                h1_bias = "LONG"
            elif float(c1h.iloc[-1]) < s20_1h:
                h1_bias = "SHORT"

        results = []
        for direction in ("LONG", "SHORT"):
            is_long = direction == "LONG"
            smc = self._detect_smc_setup(df_15m, live_px, direction)
            score = 0
            reasons = []
            rejects = []

            if smc["sweep_ok"]:
                score += 20
                liq_tag = "SSL (EQL Sweep)" if (is_long and smc["equal_levels"]) else (
                    "BSL (EQH Sweep)" if ((not is_long) and smc["equal_levels"]) else ("SSL Sweep" if is_long else "BSL Sweep")
                )
                reasons.append(f"مسح سيولة {liq_tag}")
                if smc["equal_levels"]:
                    score += 3
            else:
                rejects.append("لم يحدث مسح للسيولة (SSL/BSL)")

            if smc["displacement_ok"]:
                score += 14
                reasons.append("Displacement (إزاحة قوية)")
            else:
                rejects.append("غياب Displacement")

            if smc["mss_ok"]:
                score += 18
                reasons.append("MSS + CHoCH (إغلاق جسم)")
            else:
                rejects.append("غياب MSS")

            if smc["bos_ok"]:
                score += 4
                reasons.append("BOS مؤكد")

            if smc["ob_ok"]:
                score += 4
                reasons.append("OB (Order Block) محدد")

            if smc["fvg_ok"]:
                reasons.append("FVG / IMB (فجوة بين 3 شموع)")
                if smc["retrace_ok"]:
                    score += 18
                    reasons.append("رجوع السعر لـ POI (FVG/OB)")
                else:
                    rejects.append("في انتظار رجوع السعر لـ POI (FVG/OB)")
            else:
                rejects.append("لا توجد فجوة FVG واضحة")

            if smc["candle_ok"]:
                score += 6
                reasons.append(f"تأكيد شمعة: {smc['candle_tag']}")

            if smc["eq_zone_ok"]:
                score += 5
                reasons.append(smc["eq_tag"])
            else:
                reasons.append(smc["eq_tag"])

            rvol = smc["rvol"]
            if rvol >= self.min_rvol:
                score += 6
                reasons.append(f"RVOL: {rvol:.2f}x")
            elif rvol < 0.75:
                rejects.append(f"RVOL منخفض ({rvol:.2f}x)")

            if depth.get("available"):
                obi = float(depth.get("obi") or 0.0)
                spr = float(depth.get("spread_pct") or 0.0)
                if spr > self.max_spread_pct:
                    rejects.append(f"سبريد مرتفع ({spr:.3f}%)")
                if (is_long and obi < -0.25) or ((not is_long) and obi > 0.25):
                    rejects.append(f"دفتر أوامر معاكس ({depth['summary']})")
                else:
                    reasons.append(depth["summary"])

            if not self.allow_counter_trend and h1_bias in ("LONG", "SHORT") and h1_bias != direction:
                score = max(0, score - 10)

            if funding_rate is not None:
                fr = float(funding_rate)
                if is_long and fr > self.max_funding_rate:
                    rejects.append("Funding مرتفع")
                if (not is_long) and fr < self.min_funding_rate:
                    rejects.append("Funding سلبي")

            sweep_ext = smc["sweep_extreme"]
            if is_long:
                raw_sl = (sweep_ext - atr_15m * 0.25) if sweep_ext > 0 else (live_px - atr_15m * 1.5)
                if raw_sl >= live_px:
                    raw_sl = live_px - atr_15m * 1.4
                dist = max(live_px - raw_sl, live_px * 0.008)
                sl = live_px - dist
                tp1, tp2, tp3 = live_px + dist, live_px + dist * 1.75, live_px + dist * 2.5
            else:
                raw_sl = (sweep_ext + atr_15m * 0.25) if sweep_ext > 0 else (live_px + atr_15m * 1.5)
                if raw_sl <= live_px:
                    raw_sl = live_px + atr_15m * 1.4
                dist = max(raw_sl - live_px, live_px * 0.008)
                sl = live_px + dist
                tp1, tp2, tp3 = live_px - dist, live_px - dist * 1.75, live_px - dist * 2.5

            stop_pct = (dist / max(live_px, 1e-12)) * 100.0
            if stop_pct > self.max_stop_pct:
                rejects.append(f"الوقف واسع ({stop_pct:.2f}% > {self.max_stop_pct:.1f}%)")

            rr3 = abs(tp3 - live_px) / max(dist, 1e-12)
            results.append(
                {
                    "direction": direction,
                    "score": min(score, 100),
                    "reasons": reasons,
                    "rejects": rejects,
                    "sl": sl,
                    "tp1": tp1,
                    "tp2": tp2,
                    "tp3": tp3,
                    "rr3": rr3,
                    "stop_pct": stop_pct,
                    "fvg_low": smc["fvg_low"],
                    "fvg_high": smc["fvg_high"],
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
            entry_lo = best["fvg_low"] if best["fvg_low"] > 0 else live_px * 0.998
            entry_hi = best["fvg_high"] if best["fvg_high"] > 0 else live_px * 1.002
            if entry_lo > entry_hi:
                entry_lo, entry_hi = entry_hi, entry_lo

            payload = {
                "signal_id": uuid.uuid4().hex[:16],
                "direction": chosen,
                "score": best["score"],
                "setup_type": "GANAAS-SMC-SWEEP-FVG-EQ",
                "signal_label": f"SMC+EQ {chosen} 🎯",
                "timeframe": "15m",
                "entry_low": round(entry_lo, 10),
                "entry_high": round(entry_hi, 10),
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
                "reason": f"SMC+EQ {chosen} ({best['score']}%) | RR:1:{best['rr3']:.2f}",
                "details": {
                    "quality": "STRONG" if best["score"] >= 85 else "GOOD",
                    "regime": f"HTF(1h):{h1_bias} | LTF(15m):SMC+EQ",
                    "risk_pct": round(best["stop_pct"], 2),
                    "reasons": best["reasons"],
                },
            }
            return chosen, live_px, payload

        best = max(results, key=lambda x: x["score"])
        block = " | ".join(best["rejects"]) if best["rejects"] else f"Score {best['score']}/{self.min_score}"
        return (
            "WAIT",
            live_px,
            {
                "direction": "WAIT",
                "score": best["score"],
                "setup_type": "GANAAS-SMC-SWEEP-FVG-EQ",
                "timeframe": "15m",
                "entry_price": round(live_px, 10),
                "stop_loss": round(best["sl"], 10),
                "take_profits": [round(best["tp1"], 10), round(best["tp2"], 10), round(best["tp3"], 10)],
                "reasons": best["reasons"],
                "reason": f"WAIT — NO TRADE ({block})",
                "details": {
                    "quality": "WEAK",
                    "regime": f"HTF(1h):{h1_bias} | LTF(15m):SMC+EQ",
                    "risk_pct": round(best["stop_pct"], 2),
                    "reasons": best["reasons"],
                },
            },
        )
