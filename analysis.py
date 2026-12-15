import logging
import math
import uuid
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

logger = logging.getLogger("MtfProEngine")


class StrategyEngine:
    """
    MTF PRO Swing — Crypto Futures, LONG + SHORT, signal-only.

    Decision flow:
      1D = primary market bias
      4H = setup, liquidity sweep, displacement, OB/FVG context
      1H = structure confirmation (BOS / CHoCH)
      15M = entry trigger and anti-chase filter

    The engine never places orders. Signals are returned to main.py.
    """

    def __init__(
        self,
        capital: float = 10000.0,
        risk_per_trade: float = 0.015,
        min_score: int = 70,
        max_stop_pct: float = 5.5,
        auto_min_score: int = 70,
        max_auto_risk_pct: float = 2.0,
        allow_counter_trend: bool = False,
        min_adx: float = 18.0,
        min_rvol: float = 1.25,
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
        self.min_score = min(max(int(min_score or 70), 55), 95)
        self.auto_min_score = min(max(int(auto_min_score or 70), 55), 95)
        self.max_stop_pct = min(max(float(max_stop_pct or 5.5), 0.3), 12.0)
        self.allow_counter_trend = bool(allow_counter_trend)
        self.min_adx = max(float(min_adx or 18.0), 0.0)
        self.min_rvol = max(float(min_rvol or 1.25), 0.5)
        self.min_funding_rate = -0.0012
        self.max_funding_rate = 0.0012
        self.min_volume_24h_usd = 5_000_000.0
        self.min_tp2_rr = 2.0
        self.fee_rate = 0.0006
        self.slippage_rate = 0.0005
        self.funding_buffer_rate = 0.0004
        self.news_filter_status = "UNAVAILABLE (No verified live news feed configured)"
        self.oi_status = "UNAVAILABLE (No verified live Open Interest feed configured)"

    # ------------------------------------------------------------------
    # Data preparation and indicators
    # ------------------------------------------------------------------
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

    def calculate_ema(self, series: pd.Series, period: int) -> pd.Series:
        p = max(int(period or 1), 1)
        return pd.to_numeric(series, errors="coerce").astype(float).ewm(
            span=p, adjust=False, min_periods=1
        ).mean()

    def _calculate_atr(self, df: pd.DataFrame, period: int = 14) -> pd.Series:
        if df is None or df.empty:
            return pd.Series(dtype=float)
        high, low, close = (df[x].astype(float) for x in ("high", "low", "close"))
        prev = close.shift(1).fillna(df["open"].astype(float))
        tr = pd.concat([(high - low).abs(), (high - prev).abs(), (low - prev).abs()], axis=1).max(axis=1)
        return tr.ewm(alpha=1 / max(int(period or 14), 1), adjust=False, min_periods=1).mean()

    def _calculate_adx(self, df: pd.DataFrame, period: int = 14) -> float:
        try:
            if df is None or len(df) < 10:
                return 0.0
            h, l = df["high"].astype(float), df["low"].astype(float)
            up, down = h.diff(), -l.diff()
            plus = pd.Series(np.where((up > down) & (up > 0), up, 0.0), index=df.index)
            minus = pd.Series(np.where((down > up) & (down > 0), down, 0.0), index=df.index)
            atr = self._calculate_atr(df, period).replace(0, np.nan)
            p = max(int(period or 14), 1)
            pdi = 100 * plus.ewm(alpha=1 / p, adjust=False).mean() / atr
            mdi = 100 * minus.ewm(alpha=1 / p, adjust=False).mean() / atr
            dx = (100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)).fillna(0)
            val = float(dx.ewm(alpha=1 / p, adjust=False).mean().iloc[-1])
            return round(min(max(val, 0.0), 100.0), 2) if math.isfinite(val) else 0.0
        except Exception:
            logger.exception("ADX calculation failed")
            return 0.0

    def _tf_bias(self, df: Optional[pd.DataFrame]) -> str:
        if df is None or len(df) < 20:
            return "NEUTRAL"
        c = df["close"].astype(float)
        e20 = float(self.calculate_ema(c, 20).iloc[-1])
        e50 = float(self.calculate_ema(c, min(50, len(c))).iloc[-1])
        px = float(c.iloc[-1])
        if px > e20 > e50:
            return "BULLISH"
        if px < e20 < e50:
            return "BEARISH"
        return "NEUTRAL"

    def _trend_4h_bias(self, df_4h: pd.DataFrame) -> Dict[str, Any]:
        c = df_4h["close"].astype(float)
        e20 = float(self.calculate_ema(c, 20).iloc[-1])
        e50 = float(self.calculate_ema(c, min(50, len(c))).iloc[-1])
        e200 = float(self.calculate_ema(c, min(200, len(c))).iloc[-1])
        px = float(c.iloc[-1])
        bull = e20 > e50 > e200 and px > e20
        bear = e20 < e50 < e200 and px < e20
        bias = "BULLISH" if bull else "BEARISH" if bear else self._tf_bias(df_4h)
        return {
            "bias": bias,
            "strong_bull": bull,
            "strong_bear": bear,
            "ema20": e20,
            "ema50": e50,
            "ema200": e200,
        }

    def _mtf_alignment_summary(self, df_daily, df_4h, df_1h, df_15m=None) -> Dict[str, Any]:
        d, h4, h1, m15 = map(self._tf_bias, (df_daily, df_4h, df_1h, df_15m))
        bull = sum(x == "BULLISH" for x in (d, h4, h1))
        bear = sum(x == "BEARISH" for x in (d, h4, h1))
        return {
            "d1_bias": d,
            "h4_bias": h4,
            "h1_bias": h1,
            "m15_bias": m15,
            "bull_count": bull,
            "bear_count": bear,
            "summary": f"1D:{d} | 4H:{h4} | 1H:{h1} | 15M:{m15}",
        }

    def _momentum_metrics(self, df: pd.DataFrame) -> Dict[str, Any]:
        c, o = df["close"].astype(float), df["open"].astype(float)
        n = len(c)
        e8, e13, e21 = (float(self.calculate_ema(c, p).iloc[-1]) for p in (8, 13, 21))
        px = float(c.iloc[-1])
        base = float(c.iloc[max(0, n - 5)])
        ret = (px / base - 1) * 100 if base else 0.0
        recent = min(4, n)
        bull_c = sum(c.iloc[i] > o.iloc[i] for i in range(n - recent, n))
        bear_c = sum(c.iloc[i] < o.iloc[i] for i in range(n - recent, n))
        return {
            "ema8": e8,
            "ema13": e13,
            "ema21": e21,
            "above_ema21": px > e21,
            "below_ema21": px < e21,
            "ema_stack_bull": px > e8 > e13 > e21,
            "ema_stack_bear": px < e8 < e13 < e21,
            "ret_pct": round(ret, 2),
            "bull_momentum": ret > 0.25 and px > e21 and bull_c >= 2,
            "bear_momentum": ret < -0.25 and px < e21 and bear_c >= 2,
        }

    # ------------------------------------------------------------------
    # Market structure, liquidity and zones
    # ------------------------------------------------------------------
    def _detect_smc_concepts(self, df: pd.DataFrame) -> Dict[str, Any]:
        n = len(df)
        o, h, l, c, v = [df[x].astype(float).to_numpy() for x in ("open", "high", "low", "close", "volume")]
        last = n - 1
        ref_h = float(np.max(h[max(0, n - 22):last - 1])) if n > 5 else float(h[-2])
        ref_l = float(np.min(l[max(0, n - 22):last - 1])) if n > 5 else float(l[-2])
        avg_v = float(np.mean(v[max(0, n - 21):last])) if last > 0 else 0.0
        rvol = float(v[-1] / avg_v) if avg_v > 0 else 0.0

        bull_sweep = bool(l[-1] < ref_l and c[-1] > ref_l and c[-1] > o[-1])
        bear_sweep = bool(h[-1] > ref_h and c[-1] < ref_h and c[-1] < o[-1])
        rng = max(h[-1] - l[-1], 1e-12)
        lower_wick = min(o[-1], c[-1]) - l[-1]
        upper_wick = h[-1] - max(o[-1], c[-1])
        bull_rejection = bool(lower_wick / rng >= 0.38 and c[-1] > o[-1])
        bear_rejection = bool(upper_wick / rng >= 0.38 and c[-1] < o[-1])

        prior_h = float(np.max(h[max(0, n - 8):last]))
        prior_l = float(np.min(l[max(0, n - 8):last]))
        bull_mss = bool(c[-1] > prior_h)
        bear_mss = bool(c[-1] < prior_l)

        bull_fvg = bear_fvg = bull_ob = bear_ob = None
        for i in range(max(2, n - 12), n):
            if l[i] > h[i - 2]:
                lo, hi = float(h[i - 2]), float(l[i])
                if c[-1] >= lo:
                    bull_fvg = (lo, hi)
            if h[i] < l[i - 2]:
                lo, hi = float(h[i]), float(l[i - 2])
                if c[-1] <= hi:
                    bear_fvg = (lo, hi)
        for i in range(max(0, n - 8), n - 1):
            body_next = abs(c[i + 1] - o[i + 1])
            if c[i] < o[i] and c[i + 1] > h[i] and body_next >= 0.65 * max(rng, 1e-12):
                bull_ob = (float(l[i]), float(h[i]))
            if c[i] > o[i] and c[i + 1] < l[i] and body_next >= 0.65 * max(rng, 1e-12):
                bear_ob = (float(l[i]), float(h[i]))

        return {
            "rvol": round(rvol, 2),
            "ref_high": ref_h,
            "ref_low": ref_l,
            "recent_high": float(np.max(h[max(0, n - 12):])),
            "recent_low": float(np.min(l[max(0, n - 12):])),
            "bull_sweep": bull_sweep,
            "bear_sweep": bear_sweep,
            "bull_rejection": bull_rejection,
            "bear_rejection": bear_rejection,
            "bull_mss": bull_mss,
            "bear_mss": bear_mss,
            "bull_fvg": bull_fvg,
            "bear_fvg": bear_fvg,
            "bull_ob": bull_ob,
            "bear_ob": bear_ob,
            "eqh_found": False,
            "eql_found": False,
        }

    def _volume_profile_poc(self, df: pd.DataFrame, bins: int = 24) -> Dict[str, Any]:
        sub = df.iloc[-min(60, len(df)):]
        lo, hi = float(sub.low.min()), float(sub.high.max())
        px = float(sub.close.iloc[-1])
        vols = sub.volume.to_numpy(dtype=float)
        closes = sub.close.to_numpy(dtype=float)
        if hi <= lo or float(vols.sum()) <= 0:
            return {
                "poc_price": px,
                "near_poc_bull": False,
                "near_poc_bear": False,
                "trend_support": lo,
                "trend_resistance": hi,
                "near_trend_bull": False,
                "near_trend_bear": False,
            }
        edges = np.linspace(lo, hi, max(int(bins), 8) + 1)
        hist, _ = np.histogram(closes, bins=edges, weights=vols)
        k = int(np.argmax(hist))
        poc = float((edges[k] + edges[k + 1]) / 2)
        atr = float(self._calculate_atr(sub).iloc[-1])
        tol = max(atr * 0.45, px * 0.002)
        support = float(sub.low.iloc[-12:].min())
        resistance = float(sub.high.iloc[-12:].max())
        return {
            "poc_price": poc,
            "near_poc_bull": abs(px - poc) <= tol and px >= poc,
            "near_poc_bear": abs(px - poc) <= tol and px <= poc,
            "trend_support": support,
            "trend_resistance": resistance,
            "near_trend_bull": abs(px - support) <= tol,
            "near_trend_bear": abs(px - resistance) <= tol,
        }

    def _detect_mtf_setup_type(self, is_long, mtf, smc, mom, vp) -> str:
        if is_long:
            if smc.get("bull_sweep") and (smc.get("bull_mss") or mom.get("bull_momentum")):
                return "LIQUIDITY_SWEEP_REVERSAL"
            if smc.get("bull_ob") or smc.get("bull_fvg"):
                return "PULLBACK_TREND"
            if smc.get("bull_mss"):
                return "BREAKOUT_CONTINUATION"
        else:
            if smc.get("bear_sweep") and (smc.get("bear_mss") or mom.get("bear_momentum")):
                return "LIQUIDITY_SWEEP_REVERSAL"
            if smc.get("bear_ob") or smc.get("bear_fvg"):
                return "PULLBACK_TREND"
            if smc.get("bear_mss"):
                return "BREAKOUT_CONTINUATION"
        return "MTF_ALIGNMENT"

    def _classify_regime(self, bias_4h, mtf, adx, atr_pct, tf_label="1h") -> str:
        b = bias_4h.get("bias", "NEUTRAL")
        tag = f"MTF {max(mtf.get('bull_count', 0), mtf.get('bear_count', 0))}/3"
        if atr_pct >= 3.8:
            return f"High Volatility ({atr_pct:.2f}% ATR | {tf_label.upper()} ADX {adx:.1f} | {tag})"
        if b == "BULLISH":
            return f"{'Strong ' if bias_4h.get('strong_bull') else ''}4H Bullish ({tf_label.upper()} ADX {adx:.1f} | {tag})"
        if b == "BEARISH":
            return f"{'Strong ' if bias_4h.get('strong_bear') else ''}4H Bearish ({tf_label.upper()} ADX {adx:.1f} | {tag})"
        return f"4H Range / Liquidity ({tf_label.upper()} ADX {adx:.1f} | {tag})"

    def _tf_hours_per_candle(self, tf_label: str) -> float:
        return {"15m": 0.25, "1h": 1.0, "4h": 4.0, "1d": 24.0}.get(str(tf_label).lower(), 1.0)

    def _signal_label(self, direction, score, aligned_count, setup_type="") -> str:
        tag = {
            "PULLBACK_TREND": " [تصحيح ترند]",
            "LIQUIDITY_SWEEP_REVERSAL": " [سحب سيولة]",
            "BREAKOUT_CONTINUATION": " [كسر هيكل]",
        }.get(setup_type, "")
        if direction == "LONG":
            return ("MTF PRO شراء قوي 🚀" if score >= 88 and aligned_count >= 2 else "MTF PRO شراء 🟢") + tag
        if direction == "SHORT":
            return ("MTF PRO بيع قوي 🔻" if score >= 88 and aligned_count >= 2 else "MTF PRO بيع 🔴") + tag
        return "انتظار - عدم اكتمال الشروط"

    # ------------------------------------------------------------------
    # Candidate construction
    # ------------------------------------------------------------------
    def _evaluate_direction(
        self,
        direction,
        live_price,
        atr_tf,
        adx,
        tf_label,
        smc,
        mom,
        vp,
        mtf,
        bias_4h,
        funding_rate=None,
        volume_24h_usd=None,
        df_1h=None,
        df_15m=None,
        df_4h=None,
    ) -> Dict[str, Any]:
        long = direction == "LONG"
        px = max(float(live_price or 0), 1e-12)
        atr = max(float(atr_tf or 0), px * 0.001)
        d1, h4, h1, m15 = (mtf.get(k, "NEUTRAL") for k in ("d1_bias", "h4_bias", "h1_bias", "m15_bias"))
        aligned = int(mtf.get("bull_count" if long else "bear_count", 0))
        same = "BULLISH" if long else "BEARISH"
        opposite = "BEARISH" if long else "BULLISH"
        sweep = bool(smc.get("bull_sweep" if long else "bear_sweep"))
        rejection = bool(smc.get("bull_rejection" if long else "bear_rejection"))
        mss_4h = bool(smc.get("bull_mss" if long else "bear_mss"))
        ob = smc.get("bull_ob" if long else "bear_ob")
        fvg = smc.get("bull_fvg" if long else "bear_fvg")
        momentum = bool(mom.get("bull_momentum" if long else "bear_momentum"))
        stack = bool(mom.get("ema_stack_bull" if long else "ema_stack_bear"))
        rvol = float(smc.get("rvol", 0))
        reasons, rejects, notes = [], [], []
        score = 0

        if d1 == same:
            score += 18
            reasons.append("اتجاه 1D متوافق")
        elif d1 == "NEUTRAL":
            score += 10
            reasons.append("اتجاه 1D محايد")
        else:
            notes.append("اتجاه 1D معاكس للصفقة")

        if h4 == same:
            score += 18
            reasons.append("اتجاه 4H متوافق")
        elif h4 == "NEUTRAL":
            score += 10
            reasons.append("4H محايد")
        elif not self.allow_counter_trend:
            rejects.append("اتجاه 4H معاكس — تم رفض الصفقة")
        else:
            score += 5
            reasons.append("دخول عكس 4H بحجم مخفض")

        structure_1h = False
        if df_1h is not None and len(df_1h) >= 12:
            h = df_1h.high.to_numpy(float)
            l = df_1h.low.to_numpy(float)
            c = df_1h.close.to_numpy(float)
            ref_hi = float(np.max(h[-9:-1]))
            ref_lo = float(np.min(l[-9:-1]))
            structure_1h = c[-1] > ref_hi if long else c[-1] < ref_lo
        if structure_1h:
            score += 18
            reasons.append("تأكيد كسر هيكل 1H")
        else:
            notes.append("لا يوجد BOS/CHoCH مؤكد على 1H")

        if sweep:
            score += 15
            reasons.append("سحب سيولة وإغلاق استردادي على 4H")
        elif mss_4h:
            score += 12
            reasons.append("كسر هيكل 4H")
        elif rejection:
            score += 8
            reasons.append("شمعة رفض عند مستوى")
        else:
            notes.append("لا يوجد Sweep أو كسر هيكل واضح على 4H")

        trigger_15m = False
        if df_15m is not None and len(df_15m) >= 10:
            h15, l15, c15, o15 = [df_15m[x].to_numpy(float) for x in ("high", "low", "close", "open")]
            rh = float(np.max(h15[-7:-1]))
            rl = float(np.min(l15[-7:-1]))
            trigger_15m = (
                (c15[-1] > o15[-1] and c15[-1] > c15[-2] and c15[-1] > rh * 0.999)
                if long
                else (c15[-1] < o15[-1] and c15[-1] < c15[-2] and c15[-1] < rl * 1.001)
            )
        if trigger_15m:
            score += 12
            reasons.append("تأكيد توقيت الدخول على 15M")
        else:
            notes.append("لا يوجد Trigger دخول مكتمل على 15M")

        if momentum or stack:
            score += 8
            reasons.append("الزخم والمتوسطات يدعمان الاتجاه")
        else:
            notes.append("الزخم غير مؤكد")

        if adx >= self.min_adx:
            score += 5
            reasons.append(f"ADX داعم ({adx:.1f})")
        else:
            notes.append(f"ADX ضعيف ({adx:.1f})")

        if rvol >= self.min_rvol:
            score += 6
            reasons.append(f"حجم نسبي داعم ({rvol:.2f}x)")
        else:
            notes.append(f"RVOL أقل من المطلوب ({rvol:.2f}x)")

        zone = ob or fvg
        has_zone = zone is not None
        if has_zone:
            score += 6
            reasons.append("وجود منطقة OB/FVG")
        if vp.get("near_poc_bull" if long else "near_poc_bear") or vp.get(
            "near_trend_bull" if long else "near_trend_bear"
        ):
            score += 6
            reasons.append("توافق مع PoC أو مستوى دعم/مقاومة")

        entry_ref = float(df_15m.close.iloc[-1]) if df_15m is not None and len(df_15m) else px
        if abs(entry_ref - px) / max(px, 1e-12) * 100 > 1.2:
            rejects.append("السعر تحرك بعيداً عن سعر التفعيل")
        if abs(float(mom.get("ret_pct", 0))) > 8.0:
            rejects.append("اندفاع سعري متأخر — ممنوع مطاردة الحركة")

        if volume_24h_usd is not None and float(volume_24h_usd) < self.min_volume_24h_usd:
            rejects.append("سيولة 24 ساعة أقل من الحد الأدنى")
        if funding_rate is not None:
            fr = float(funding_rate)
            if long and fr > self.max_funding_rate:
                rejects.append("Funding مرتفع ضد صفقة LONG")
            if not long and fr < self.min_funding_rate:
                rejects.append("Funding سلبي بشدة ضد صفقة SHORT")

        if zone:
            zlo, zhi = sorted((float(zone[0]), float(zone[1])))
            entry_low, entry_high = max(zlo, 1e-12), max(zhi, zlo * 1.0001)
        else:
            entry_low, entry_high = entry_ref - 0.15 * atr, entry_ref + 0.15 * atr
            entry_low = max(entry_low, 1e-12)
        entry = (entry_low + entry_high) / 2

        if long:
            anchors = [float(smc.get("recent_low", entry_low))]
            if zone:
                anchors.append(float(zone[0]))
            if df_15m is not None and len(df_15m) >= 8:
                anchors.append(float(df_15m.low.iloc[-8:].min()))
            sl = min(anchors) - 0.25 * atr
            if sl >= entry:
                sl = entry - 0.8 * atr
            risk_dist = entry - sl
            tp1, tp2, tp3 = entry + risk_dist, entry + 2 * risk_dist, entry + 3 * risk_dist
        else:
            anchors = [float(smc.get("recent_high", entry_high))]
            if zone:
                anchors.append(float(zone[1]))
            if df_15m is not None and len(df_15m) >= 8:
                anchors.append(float(df_15m.high.iloc[-8:].max()))
            sl = max(anchors) + 0.25 * atr
            if sl <= entry:
                sl = entry + 0.8 * atr
            risk_dist = sl - entry
            tp1, tp2, tp3 = entry - risk_dist, entry - 2 * risk_dist, entry - 3 * risk_dist

        risk_pct = risk_dist / max(entry, 1e-12) * 100
        rr2 = abs(tp2 - entry) / max(risk_dist, 1e-12)
        rr3 = abs(tp3 - entry) / max(risk_dist, 1e-12)
        if risk_pct > self.max_stop_pct:
            rejects.append(f"الوقف البنيوي واسع ({risk_pct:.2f}% > {self.max_stop_pct:.2f}%)")
        if risk_pct < 0.15:
            rejects.append("مسافة الوقف صغيرة بشكل غير واقعي")
        if rr2 < self.min_tp2_rr:
            rejects.append("العائد إلى المخاطرة أقل من 1:2")

        score = min(max(int(round(score)), 0), 100)
        if score < self.min_score:
            rejects.append(f"النتيجة أقل من الحد الأدنى ({score}/{self.min_score})")

        aligned_status = (
            "ALIGNED_4H"
            if h4 == same
            else ("COUNTER_4H" if h4 == opposite else "NEUTRAL_4H")
        )
        setup = self._detect_mtf_setup_type(long, mtf, smc, mom, vp)
        atr_pct = atr / max(entry, 1e-12) * 100
        candles = 4 if atr_pct >= 3.5 else 8 if atr_pct >= 2 else 14
        hours = round(candles * self._tf_hours_per_candle(tf_label), 2)
        combined_reasons = reasons + notes
        return {
            "direction": direction,
            "score": score,
            "setup_type": setup,
            "signal_label": self._signal_label(direction, score, aligned, setup),
            "entry_low": round(entry_low, 10),
            "entry_high": round(entry_high, 10),
            "entry_price": round(entry, 10),
            "poc_price": round(float(vp.get("poc_price", entry)), 10),
            "mtf_aligned_count": aligned,
            "mtf_summary": mtf.get("summary", ""),
            "entry_status": "OB_FVG_ZONE" if has_zone else "15M_PULLBACK_ZONE",
            "alignment_status": aligned_status,
            "stop_loss": round(sl, 10),
            "tp1": round(max(tp1, 1e-12), 10),
            "tp2": round(max(tp2, 1e-12), 10),
            "tp3": round(max(tp3, 1e-12), 10),
            "tp4": round(max(tp3, 1e-12), 10),
            "final_target": round(max(tp3, 1e-12), 10),
            "rr_ratio_num": round(rr3, 2),
            "rr_ratio": f"1 : {rr3:.2f}",
            "risk_pct": round(risk_pct, 2),
            "window_candles": candles,
            "window_hours": hours,
            "leverage_range": "2x - 4x" if atr_pct > 3 else "3x - 5x",
            "zone_source": "OB_FVG_4H" if has_zone else "15M_ATR_PULLBACK",
            "trend_counter": h4 == opposite,
            "filter_path": f"MTF_PRO_SWING[{setup}|{direction}|Score:{score}]",
            "chase_reasons": rejects,
            "reasons": combined_reasons,
            "breakdown": {
                "MTF_Align": 36,
                "Momentum": 8,
                "Structure": 27,
                "VP_Zone": 12,
                "ADX_RVOL": 11,
            },
        }

    def _quality_tier(self, score: int) -> str:
        if score >= 90:
            return "STRONG"
        if score >= 80:
            return "GOOD"
        if score >= 70:
            return "MODERATE"
        return "WEAK"

    # ------------------------------------------------------------------
    # Risk sizing and position monitoring
    # ------------------------------------------------------------------
    def calculate_risk_management(
        self,
        entry_price,
        stop_loss,
        risk_pct=None,
        regime="4H Neutral",
        halve_size=False,
    ) -> Dict[str, Any]:
        entry = max(float(entry_price or 0), 1e-12)
        sl = float(stop_loss or entry * 0.98)
        dist = abs(entry - sl)
        actual_risk_pct = dist / entry * 100
        req = self.default_risk_pct if risk_pct is None else float(risk_pct)
        if req > 1:
            req /= 100
        effective = min(max(req, 0.001), self.max_risk_cap_pct)
        if halve_size:
            effective *= 0.5
        risk_cash = self.capital * effective
        drag = self.fee_rate * 2 + self.slippage_rate + self.funding_buffer_rate
        units = risk_cash / max(dist + entry * drag, 1e-12)
        lev = "2x - 4x (حذر)" if "High Volatility" in str(regime) else "3x - 5x (معتدل)"
        return {
            "capital": self.capital,
            "effective_risk_budget_pct": round(effective * 100, 2),
            "risk_cash": round(risk_cash, 2),
            "risk_pct": round(actual_risk_pct, 2),
            "position_size_units": round(units, 6),
            "suggested_leverage": lev,
            "estimated_cost_drag_pct": round(drag * 100, 3),
        }

    def evaluate_open_position(
        self,
        direction,
        entry_price,
        stop_loss,
        take_profits,
        current_price,
        candles_15m=None,
    ) -> Dict[str, Any]:
        side = str(direction or "LONG").upper()
        entry, sl, cur = float(entry_price or 0), float(stop_loss or 0), float(current_price or 0)
        tps = list(take_profits or [])
        tp1 = float(tps[0]) if len(tps) > 0 and tps[0] is not None else 0.0
        tp2 = float(tps[1]) if len(tps) > 1 and tps[1] is not None else 0.0
        tp3 = float(tps[2]) if len(tps) > 2 and tps[2] is not None else 0.0
        hold = {"action": "HOLD", "new_stop_loss": sl, "r_result": 0.0, "message": ""}
        if entry <= 0 or cur <= 0:
            return hold
        risk = max(abs(entry - sl), entry * 0.001)
        if side == "LONG":
            r = (cur - entry) / risk
            if sl > 0 and cur <= sl:
                return {
                    "action": "STOP_HIT",
                    "new_stop_loss": sl,
                    "r_result": -1.0,
                    "message": "❌ تم ضرب وقف الخسارة وإغلاق الصفقة.",
                }
            if tp3 > 0 and cur >= tp3:
                return {
                    "action": "TP3_REACHED",
                    "new_stop_loss": max(sl, tp1 or entry),
                    "r_result": round(r, 2),
                    "message": "🚀 تحقق TP3.",
                }
            if tp2 > 0 and cur >= tp2:
                return {
                    "action": "TP2_REACHED",
                    "new_stop_loss": max(sl, tp1 or entry),
                    "r_result": round(r, 2),
                    "message": "🥇 تحقق TP2 — أمّن جزءاً من الربح.",
                }
            if tp1 > 0 and cur >= tp1:
                return {
                    "action": "TP1_REACHED",
                    "new_stop_loss": max(sl, entry),
                    "r_result": round(r, 2),
                    "message": "🏆 تحقق TP1 — انقل الوقف إلى التعادل.",
                }
        else:
            r = (entry - cur) / risk
            if sl > 0 and cur >= sl:
                return {
                    "action": "STOP_HIT",
                    "new_stop_loss": sl,
                    "r_result": -1.0,
                    "message": "❌ تم ضرب وقف الخسارة وإغلاق الصفقة.",
                }
            if tp3 > 0 and cur <= tp3:
                return {
                    "action": "TP3_REACHED",
                    "new_stop_loss": min(sl, tp1 or entry),
                    "r_result": round(r, 2),
                    "message": "🚀 تحقق TP3.",
                }
            if tp2 > 0 and cur <= tp2:
                return {
                    "action": "TP2_REACHED",
                    "new_stop_loss": min(sl, tp1 or entry),
                    "r_result": round(r, 2),
                    "message": "🥇 تحقق TP2 — أمّن جزءاً من الربح.",
                }
            if tp1 > 0 and cur <= tp1:
                return {
                    "action": "TP1_REACHED",
                    "new_stop_loss": min(sl, entry) if sl else entry,
                    "r_result": round(r, 2),
                    "message": "🏆 تحقق TP1 — انقل الوقف إلى التعادل.",
                }
        return hold

    # ------------------------------------------------------------------
    # Main public interface — signature and payload kept compatible.
    # ------------------------------------------------------------------
    def analyze_multi_timeframe(
        self,
        ohlcv_daily: Optional[List[Any]] = None,
        ohlcv_4h: Optional[List[Any]] = None,
        ohlcv_1h: Optional[List[Any]] = None,
        ohlcv_15m: Optional[List[Any]] = None,
        asset_type: str = "crypto",
        btc_bullish: Optional[bool] = True,
        btc_closes: Optional[List[float]] = None,
        funding_rate: Optional[float] = None,
        volume_24h_usd: Optional[float] = None,
    ) -> Tuple[str, float, Dict[str, Any]]:
        raw = {
            "1d": self.prepare_dataframe(ohlcv_daily),
            "4h": self.prepare_dataframe(ohlcv_4h),
            "1h": self.prepare_dataframe(ohlcv_1h),
            "15m": self.prepare_dataframe(ohlcv_15m),
        }
        frames = {k: self._closed_df(v) for k, v in raw.items()}
        d1, h4, h1, m15 = frames["1d"], frames["4h"], frames["1h"], frames["15m"]
        if len(h4) < 30 or len(h1) < 20 or len(m15) < 20:
            price = (
                float(raw["15m"].close.iloc[-1])
                if not raw["15m"].empty
                else (float(raw["1h"].close.iloc[-1]) if not raw["1h"].empty else 0.0)
            )
            return (
                "WAIT",
                price,
                {
                    "direction": "WAIT",
                    "score": 0,
                    "reason": "WAIT — NO TRADE (Need at least 30 closed 4H, 20 closed 1H and 20 closed 15M candles)",
                    "details": {
                        "quality": "WEAK",
                        "regime": "4H Neutral",
                        "best_candidate": "MTF-PRO-WAIT",
                        "diagnostics": {},
                    },
                },
            )
        daily_ok = len(d1) >= 20

        price = float(m15.close.iloc[-1])
        atr_s = self._calculate_atr(h4, 14)
        atr = float(atr_s.iloc[-1]) if not atr_s.empty else price * 0.01
        adx = self._calculate_adx(h4, 14)
        bias4 = self._trend_4h_bias(h4)
        mtf = self._mtf_alignment_summary(d1 if daily_ok else None, h4, h1, m15)
        if not daily_ok:
            mtf["d1_bias"] = "NEUTRAL"
            mtf["summary"] = mtf["summary"].replace("1D:NEUTRAL", "1D:INSUFFICIENT")
        regime = self._classify_regime(bias4, mtf, adx, atr / max(price, 1e-12) * 100, "4h")
        smc4 = self._detect_smc_concepts(h4)
        mom1 = self._momentum_metrics(h1)
        vp4 = self._volume_profile_poc(h4)
        long = self._evaluate_direction(
            "LONG",
            price,
            atr,
            adx,
            "4h",
            smc4,
            mom1,
            vp4,
            mtf,
            bias4,
            funding_rate,
            volume_24h_usd,
            h1,
            m15,
            h4,
        )
        short = self._evaluate_direction(
            "SHORT",
            price,
            atr,
            adx,
            "4h",
            smc4,
            mom1,
            vp4,
            mtf,
            bias4,
            funding_rate,
            volume_24h_usd,
            h1,
            m15,
            h4,
        )

        if btc_bullish is False and long["direction"] == "LONG":
            long["score"] = max(0, long["score"] - 3)
            long["reasons"].append("سياق BTC هابط — مراعاة الاتجاه العام")
        elif btc_bullish is True and short["direction"] == "SHORT":
            short["score"] = max(0, short["score"] - 3)
            short["reasons"].append("سياق BTC صاعد — مراعاة الاتجاه العام")

        candidates = [long, short]
        qualified = [x for x in candidates if x["score"] >= self.min_score and not x["chase_reasons"]]
        if qualified:
            best = max(qualified, key=lambda x: x["score"])
        else:
            best = max(candidates, key=lambda x: x["score"])
        chosen, score = best["direction"], int(best["score"])
        tier = self._quality_tier(score)
        is_crypto = str(asset_type or "crypto").lower() == "crypto"
        accepted = is_crypto and best in qualified

        risk = self.calculate_risk_management(
            best["entry_price"],
            best["stop_loss"],
            self.default_risk_pct,
            regime,
            bool(best["trend_counter"]),
        )
        rvol = float(smc4.get("rvol", 0))
        poc = float(vp4.get("poc_price", price))
        aligned = int(best["mtf_aligned_count"])
        evidence = " | ".join(best["reasons"][:5]) if best["reasons"] else best["filter_path"]
        details = {
            "quality": tier,
            "signal_label": best["signal_label"],
            "setup_type": best["setup_type"],
            "timeframe": "4h",
            "entry_low": best["entry_low"],
            "entry_high": best["entry_high"],
            "entry_status": best["entry_status"],
            "alignment_status": best["alignment_status"],
            "tf_alignment": f"TF:4h | {mtf['summary']} | RVOL {rvol:.2f}x | PoC {poc:.8g}",
            "regime": regime,
            "volume_label": f"RVOL {rvol:.2f}x | PoC {poc:.8g} | MTF {aligned}/3",
            "liquidity_zone_desc": f"Liquidity:{smc4['ref_low']:.8g}-{smc4['ref_high']:.8g}",
            "poc_price": poc,
            "mtf_aligned_count": aligned,
            "mtf_summary": mtf["summary"],
            "suggested_leverage": best["leverage_range"],
            "effective_risk_budget_pct": risk["effective_risk_budget_pct"],
            "position_size_units": risk["position_size_units"],
            "risk_pct": best["risk_pct"],
            "rvol": rvol,
            "adx": adx,
            "reasons": best["reasons"],
            "confirmation_evidence": evidence,
            "best_candidate": f"MTF-PRO-SWING-{chosen} ({score}% | MTF {aligned}/3)",
            "filter_path": best["filter_path"],
            "tp4": best["tp4"],
            "final_target": best["final_target"],
            "rr_ratio": best["rr_ratio"],
            "invalidation_level": best["stop_loss"],
            "window_candles": best["window_candles"],
            "window_hours": best["window_hours"],
            "time_window": f"خلال {best['window_hours']:.1f} ساعة ({best['window_candles']} شمعة 4h)",
            "score_breakdown": best["breakdown"],
            "news_filter": self.news_filter_status,
            "oi_status": self.oi_status,
            "diagnostics": {
                "long_score": long["score"],
                "short_score": short["score"],
                "long_rejections": long["chase_reasons"],
                "short_rejections": short["chase_reasons"],
            },
        }
        if accepted:
            reason = (
                f"{best['signal_label']} ({score}%) | MTF:{aligned}/3 | "
                f"RR:{best['rr_ratio']} | Risk:{best['risk_pct']:.2f}%"
            )
            payload = {
                "signal_id": uuid.uuid4().hex[:16],
                "direction": chosen,
                "score": score,
                "setup_type": best["setup_type"],
                "signal_label": best["signal_label"],
                "timeframe": "4h",
                "entry_low": best["entry_low"],
                "entry_high": best["entry_high"],
                "entry_price": best["entry_price"],
                "poc_price": poc,
                "mtf_aligned_count": aligned,
                "mtf_summary": mtf["summary"],
                "entry_status": best["entry_status"],
                "alignment_status": best["alignment_status"],
                "stop_loss": best["stop_loss"],
                "take_profits": [best["tp1"], best["tp2"], best["tp3"], best["tp4"]],
                "tp4": best["tp4"],
                "final_target": best["final_target"],
                "rr_ratio": best["rr_ratio"],
                "window_candles": best["window_candles"],
                "window_hours": best["window_hours"],
                "leverage_range": best["leverage_range"],
                "invalidation_level": best["stop_loss"],
                "signal_expiry": f"خلال {best['window_hours']:.1f} ساعة (4H)",
                "zone_source": best["zone_source"],
                "filter_path": best["filter_path"],
                "reasons": best["reasons"],
                "reason": reason,
                "details": details,
            }
            logger.info(
                "MTF-PRO SWING ACCEPTED %s score=%s risk=%.2f RR=%s",
                chosen,
                score,
                best["risk_pct"],
                best["rr_ratio"],
            )
            return chosen, price, payload

        if not is_crypto:
            block = "Non-crypto asset filtered out"
        elif best["chase_reasons"]:
            block = " | ".join(best["chase_reasons"])
        else:
            block = f"Score {score}/100 below {self.min_score}"
        wait = {
            "direction": "WAIT",
            "score": score,
            "setup_type": best["setup_type"],
            "signal_label": best["signal_label"],
            "timeframe": "4h",
            "entry_low": best["entry_low"],
            "entry_high": best["entry_high"],
            "entry_price": best["entry_price"],
            "stop_loss": best["stop_loss"],
            "take_profits": [best["tp1"], best["tp2"], best["tp3"], best["tp4"]],
            "rr_ratio": best["rr_ratio"],
            "window_candles": best["window_candles"],
            "window_hours": best["window_hours"],
            "leverage_range": best["leverage_range"],
            "reasons": best["reasons"],
            "reason": f"WAIT — NO TRADE ({block} | {regime})",
            "details": details,
        }
        return "WAIT", price, wait
