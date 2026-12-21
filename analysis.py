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
    GANAAS - ICT/SMC Liquidity Sweep + Displacement + MSS + FVG Engine:
    1. Liquidity Sweep: Equal lows/highs or recent swing sweep (no first-touch entry).
    2. Displacement: Strong impulsive candle after the sweep.
    3. Market Structure Shift (MSS): Body close beyond Swing High/Low (not wick).
    4. Fair Value Gap (FVG): 3-candle imbalance created by the displacement leg.
    5. Entry & SL: Entry on price retrace into FVG; SL behind the Sweep Low/High.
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

    def _detect_smc_setup(self, df: pd.DataFrame, live_px: float, direction: str) -> Dict[str, Any]:
        """
        فحص خطوات الصورة الـ 5:
        1. Equal Lows/Highs + Sweep (مسح السيولة)
        2. Displacement (شمعة إزاحة قوية)
        3. Market Structure Shift (إغلاق جسم فوق Swing High / تحت Swing Low)
        4. Fair Value Gap (فجوة بين 3 شموع)
        5. Retrace into FVG + SL خلف قاع/قمة المسح
        """
        out = {
            "sweep_ok": False,
            "equal_levels": False,
            "displacement_ok": False,
            "mss_ok": False,
            "fvg_ok": False,
            "retrace_ok": False,
            "fvg_low": 0.0,
            "fvg_high": 0.0,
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

        # نافذة المرجع (من 30 شمعة إلى 7 شموع قبل الأخيرة) لتحديد القيعان/القمم المتساوية
        ref_start = max(0, len(df) - 32)
        ref_end = len(df) - 6
        if ref_end - ref_start < 10:
            return out

        ref_lows = l[ref_start:ref_end]
        ref_highs = h[ref_start:ref_end]

        # نافذة الحركة الحديثة (آخر 6 شموع مغلقة) للمسح + الإزاحة + MSS + FVG
        act_start = len(df) - 6
        is_long = direction == "LONG"

        if is_long:
            # 1. قيعان متساوية (Equal Lows) أو قاع مرجعي
            sorted_lows = np.sort(ref_lows)
            low1, low2 = float(sorted_lows[0]), float(sorted_lows[1])
            equal_lows = abs(low2 - low1) <= (atr * 0.35)
            pool_low = low1

            # مسح القاع في نافذة الحركة الحديثة
            sweep_low = float(np.min(l[act_start:]))
            sweep_idx = act_start + int(np.argmin(l[act_start:]))
            sweep_ok = sweep_low < pool_low

            # آخر Swing High قبل أو عند المسح (لتحقيق MSS)
            swing_start = max(ref_start, sweep_idx - 10)
            swing_high = float(np.max(h[swing_start : sweep_idx + 1])) if sweep_idx >= swing_start else float(np.max(ref_highs[-8:]))

            # 2 & 3 & 4: البحث من شمعة المسح للأمام عن Displacement + Body Close MSS + FVG
            best_fvg = None
            disp_ok = False
            mss_ok = False

            for i in range(max(sweep_idx, act_start), len(df)):
                body = c[i] - o[i]
                # إغلاق جسم فوق Swing High (MSS)
                if c[i] > swing_high and body > 0:
                    mss_ok = True
                # شمعة إزاحة صاعدة قوية
                if body >= atr * 0.9:
                    disp_ok = True

                # فجوة FVG بين شمعة i-2 وشمعة i (شمعة i-1 هي الإزاحة)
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
            out["sweep_extreme"] = sweep_low
            out["swing_level"] = swing_high

            if best_fvg is not None:
                fvg_low, fvg_high = best_fvg
                out["fvg_ok"] = True
                out["fvg_low"] = fvg_low
                out["fvg_high"] = fvg_high
                # 5. رجوع السعر لمنطقة الـ FVG (داخل الفجوة أو أعلى حافتها بـ 0.25 ATR)
                if (fvg_low - atr * 0.15) <= live_px <= (fvg_high + atr * 0.25):
                    out["retrace_ok"] = True

        else:
            # SHORT: عكس الشروط تماماً (Equal Highs -> Sweep High -> Bearish Displacement -> Body Close < Swing Low -> Bearish FVG -> Retrace)
            sorted_highs = np.sort(ref_highs)[::-1]
            high1, high2 = float(sorted_highs[0]), float(sorted_highs[1])
            equal_highs = abs(high1 - high2) <= (atr * 0.35)
            pool_high = high1

            sweep_high = float(np.max(h[act_start:]))
            sweep_idx = act_start + int(np.argmax(h[act_start:]))
            sweep_ok = sweep_high > pool_high

            swing_start = max(ref_start, sweep_idx - 10)
            swing_low = float(np.min(l[swing_start : sweep_idx + 1])) if sweep_idx >= swing_start else float(np.min(ref_lows[-8:]))

            best_fvg = None
            disp_ok = False
            mss_ok = False

            for i in range(max(sweep_idx, act_start), len(df)):
                body = o[i] - c[i]
                if c[i] < swing_low and body > 0:
                    mss_ok = True
                if body >= atr * 0.9:
                    disp_ok = True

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
            out["sweep_extreme"] = sweep_high
            out["swing_level"] = swing_low

            if best_fvg is not None:
                fvg_low, fvg_high = best_fvg
                out["fvg_ok"] = True
                out["fvg_low"] = fvg_low
                out["fvg_high"] = fvg_high
                if (fvg_low - atr * 0.25) <= live_px <= (fvg_high + atr * 0.15):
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
        session = self.get_session_status()

        # فلتر سياق 1h خفيف لتجنب الصدام مع موجة عنيفة عكسية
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

            # 1. مسح السيولة (Liquidity Sweep)
            if smc["sweep_ok"]:
                score += 25
                lbl = "مسح قيعان متساوية (Equal Lows Sweep)" if (is_long and smc["equal_levels"]) else (
                    "مسح قمم متساوية (Equal Highs Sweep)" if ((not is_long) and smc["equal_levels"]) else f"مسح سيولة {direction}"
                )
                reasons.append(lbl)
                if smc["equal_levels"]:
                    score += 5
            else:
                rejects.append("لم يحدث مسح للسيولة")

            # 2. إزاحة سعرية قوية (Displacement)
            if smc["displacement_ok"]:
                score += 20
                reasons.append("1️⃣ Displacement (شمعة إزاحة قوية)")
            else:
                rejects.append("غياب Displacement")

            # 3. تغيير هيكل السوق بإغلاق جسم (MSS Body Close)
            if smc["mss_ok"]:
                score += 25
                reasons.append("2️⃣ Market Structure Shift (إغلاق جسم فوق/تحت السوينج)")
            else:
                rejects.append("غياب MSS بإغلاق جسم")

            # 4 & 5. فجوة FVG + رجوع السعر عليها (Entry)
            if smc["fvg_ok"]:
                reasons.append("3️⃣ Fair Value Gap (فجوة بين 3 شموع)")
                if smc["retrace_ok"]:
                    score += 20
                    reasons.append("رجوع السعر لمنطقة الـ FVG (دخول مؤكد)")
                else:
                    rejects.append("في انتظار رجوع السعر لمنطقة FVG")
            else:
                rejects.append("لا توجد فجوة FVG واضحة")

            # السيولة ودفتر الأوامر
            rvol = smc["rvol"]
            if rvol >= self.min_rvol:
                score += 5
                reasons.append(f"RVOL: {rvol:.2f}x")
            elif rvol < 0.75:
                rejects.append(f"سيولة منخفضة جداً (RVOL {rvol:.2f}x)")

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

            # وقف الخسارة خلف قاع/قمة المسح (كما في الصورة 8) + هامش أمان صغير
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
                "setup_type": "GANAAS-SMC-SWEEP-FVG",
                "signal_label": f"Sweep+MSS+FVG {chosen} 🎯",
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
                "reason": f"Sweep+MSS+FVG {chosen} ({best['score']}%) | RR:1:{best['rr3']:.2f}",
                "details": {
                    "quality": "STRONG" if best["score"] >= 85 else "GOOD",
                    "regime": f"1h Bias:{h1_bias} | Sweep+MSS+FVG",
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
                "setup_type": "GANAAS-SMC-SWEEP-FVG",
                "timeframe": "15m",
                "entry_price": round(live_px, 10),
                "stop_loss": round(best["sl"], 10),
                "take_profits": [round(best["tp1"], 10), round(best["tp2"], 10), round(best["tp3"], 10)],
                "reasons": best["reasons"],
                "reason": f"WAIT — NO TRADE ({block})",
                "details": {
                    "quality": "WEAK",
                    "regime": f"1h Bias:{h1_bias} | Sweep+MSS+FVG",
                    "risk_pct": round(best["stop_pct"], 2),
                    "reasons": best["reasons"],
                },
            },
        )
