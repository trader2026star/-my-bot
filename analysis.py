import logging
import math
import uuid
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

logger = logging.getLogger("TopDownMtfEngine")


class StrategyEngine:
    """
    3-Layer Multi-Timeframe Engine (D1 -> H4 -> H1 -> M15 -> M5):
    1) Market Intelligence (BTC Correlation, Volume Profile, Funding, Order Book Imbalance if available)
    2) Smart Money Detection (BOS/CHoCH, Liquidity Sweeps, OB/FVG, Candle Delta/CVD & OI if available)
    3) Precision Entry (M15/M5 refinement, structural SL/TP, R:R & risk caps)
    Unverified/missing feeds are explicitly marked UNAVAILABLE without fabricating values.
    """

    def __init__(
        self,
        capital: float = 10000.0,
        risk_per_trade: float = 0.015,
        min_score: int = 68,
        max_stop_pct: float = 6.0,
        auto_min_score: int = 68,
        max_auto_risk_pct: float = 2.0,
        allow_counter_trend: bool = False,
        min_adx: float = 16.0,
        min_rvol: float = 1.15,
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

        self.min_score = min(max(int(min_score or 68), 50), 95)
        self.auto_min_score = min(max(int(auto_min_score or 68), 50), 95)
        self.max_stop_pct = min(max(float(max_stop_pct or 6.0), 0.3), 15.0)
        self.allow_counter_trend = bool(allow_counter_trend)
        self.min_adx = max(float(min_adx or 16.0), 0.0)
        self.min_rvol = max(float(min_rvol or 1.15), 0.5)

        self.min_funding_rate = -0.0015
        self.max_funding_rate = 0.0015
        self.min_tp2_rr = 1.8
        self.fee_rate = 0.0006
        self.slippage_rate = 0.0005
        self.funding_buffer_rate = 0.0004

        self.market_cap_status = "UNAVAILABLE (No verified live Market Cap feed)"
        self.oi_status = "UNAVAILABLE (No verified live Open Interest feed)"
        self.whale_status = "UNAVAILABLE (No verified live Whale on-chain feed)"
        self.spot_vs_futures_status = "UNAVAILABLE (No verified live Spot vs Futures feed)"
        self.news_filter_status = "UNAVAILABLE (No verified live news feed configured)"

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
        tr = pd.concat(
            [(high - low).abs(), (high - prev).abs(), (low - prev).abs()], axis=1
        ).max(axis=1)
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

    # ------------------------------------------------------------------
    # Layer 1: Market Intelligence (BTC Correlation, Volume Profile, OB Imbalance)
    # ------------------------------------------------------------------
    def _btc_correlation_status(self, df_h4: pd.DataFrame, btc_closes: Optional[List[float]]) -> Tuple[Optional[float], str]:
        try:
            if btc_closes is None or len(btc_closes) < 15 or len(df_h4) < 15:
                return None, "UNAVAILABLE"
            a = pd.Series(df_h4["close"].astype(float).iloc[-15:].to_numpy()).pct_change().dropna()
            b = pd.Series(btc_closes[-15:], dtype=float).pct_change().dropna()
            n = min(len(a), len(b))
            if n < 8:
                return None, "UNAVAILABLE"
            corr = float(a.iloc[-n:].corr(b.iloc[-n:]))
            if not math.isfinite(corr):
                return None, "UNAVAILABLE"
            return round(corr, 2), f"Corr:{corr:+.2f}"
        except Exception:
            return None, "UNAVAILABLE"

    def _order_book_imbalance(self, order_book: Optional[Dict[str, Any]]) -> Tuple[Optional[float], str]:
        try:
            if not isinstance(order_book, dict):
                return None, "UNAVAILABLE"
            bids = order_book.get("bids") or []
            asks = order_book.get("asks") or []
            bid_vol = sum(float(x[1] or 0.0) for x in bids[:15] if isinstance(x, (list, tuple)) and len(x) >= 2)
            ask_vol = sum(float(x[1] or 0.0) for x in asks[:15] if isinstance(x, (list, tuple)) and len(x) >= 2)
            tot = bid_vol + ask_vol
            if tot <= 0:
                return None, "UNAVAILABLE"
            imb = (bid_vol - ask_vol) / tot
            return round(imb, 2), f"OBI:{imb:+.2f}"
        except Exception:
            return None, "UNAVAILABLE"

    # ------------------------------------------------------------------
    # Layer 2: Smart Money Detection (D1/H4/H1 Structure, Sweeps, OB/FVG, CVD Proxy)
    # ------------------------------------------------------------------
    def _d1_trend(self, df_d1: Optional[pd.DataFrame]) -> Dict[str, Any]:
        if df_d1 is None or len(df_d1) < 15:
            return {"bias": "NEUTRAL", "strong": False, "label": "D1:NEUTRAL"}
        c = df_d1["close"].astype(float)
        ema20 = float(self.calculate_ema(c, 20).iloc[-1])
        ema50 = float(self.calculate_ema(c, min(50, len(c))).iloc[-1])
        px = float(c.iloc[-1])
        if px > ema20 and ema20 >= ema50 * 0.995:
            return {"bias": "BULLISH", "strong": px > ema20 > ema50, "label": "D1:BULLISH"}
        if px < ema20 and ema20 <= ema50 * 1.005:
            return {"bias": "BEARISH", "strong": px < ema20 < ema50, "label": "D1:BEARISH"}
        return {"bias": "NEUTRAL", "strong": False, "label": "D1:NEUTRAL"}

    def _smart_money_h4(self, df_h4: pd.DataFrame) -> Dict[str, Any]:
        n = len(df_h4)
        o, h, l, c, v = [
            df_h4[x].astype(float).to_numpy() for x in ("open", "high", "low", "close", "volume")
        ]
        last = n - 1
        ref_h = float(np.max(h[max(0, n - 24):last - 1])) if n > 5 else float(h[-2])
        ref_l = float(np.min(l[max(0, n - 24):last - 1])) if n > 5 else float(l[-2])
        recent_h = float(np.max(h[max(0, n - 12):]))
        recent_l = float(np.min(l[max(0, n - 12):]))

        avg_v = float(np.mean(v[max(0, n - 21):last])) if last > 0 else 0.0
        rvol = float(v[-1] / avg_v) if avg_v > 0 else 0.0

        # Candle-based CVD proxy (signed volume by body direction)
        rng_arr = np.maximum(h - l, 1e-12)
        delta_arr = ((c - o) / rng_arr) * v
        cvd_recent = float(np.sum(delta_arr[max(0, n - 8):]))
        cvd_bias = "BULLISH" if cvd_recent > 0 else ("BEARISH" if cvd_recent < 0 else "NEUTRAL")

        bull_sweep = bool(l[-1] < ref_l and c[-1] > ref_l and c[-1] > o[-1])
        bear_sweep = bool(h[-1] > ref_h and c[-1] < ref_h and c[-1] < o[-1])
        bos_bull_h4 = bool(c[-1] > ref_h and c[-1] > o[-1])
        bos_bear_h4 = bool(c[-1] < ref_l and c[-1] < o[-1])

        rng = max(h[-1] - l[-1], 1e-12)
        bull_rej = bool(((min(o[-1], c[-1]) - l[-1]) / rng) >= 0.35 and c[-1] > o[-1])
        bear_rej = bool(((h[-1] - max(o[-1], c[-1])) / rng) >= 0.35 and c[-1] < o[-1])

        bull_fvg = bear_fvg = bull_ob = bear_ob = None
        for i in range(max(2, n - 14), n):
            if l[i] > h[i - 2] and c[-1] >= h[i - 2]:
                bull_fvg = (float(h[i - 2]), float(l[i]))
            if h[i] < l[i - 2] and c[-1] <= l[i - 2]:
                bear_fvg = (float(h[i]), float(l[i - 2]))

        for i in range(max(0, n - 10), n - 1):
            body_next = abs(c[i + 1] - o[i + 1])
            if c[i] < o[i] and c[i + 1] > h[i] and body_next >= 0.6 * max(rng, 1e-12):
                bull_ob = (float(l[i]), float(h[i]))
            if c[i] > o[i] and c[i + 1] < l[i] and body_next >= 0.6 * max(rng, 1e-12):
                bear_ob = (float(l[i]), float(h[i]))

        sub = df_h4.iloc[-min(60, n):]
        lo, hi = float(sub.low.min()), float(sub.high.max())
        px = float(sub.close.iloc[-1])
        vols = sub.volume.to_numpy(dtype=float)
        closes = sub.close.to_numpy(dtype=float)
        poc = px
        if hi > lo and float(vols.sum()) > 0:
            edges = np.linspace(lo, hi, 25)
            hist, _ = np.histogram(closes, bins=edges, weights=vols)
            k = int(np.argmax(hist))
            poc = float((edges[k] + edges[k + 1]) / 2)

        atr = float(self._calculate_atr(sub).iloc[-1])
        tol = max(atr * 0.5, px * 0.0025)
        near_key_bull = (
            abs(px - recent_l) <= tol
            or abs(px - ref_l) <= tol
            or (abs(px - poc) <= tol and px >= poc)
            or (bull_ob is not None and bull_ob[0] * 0.995 <= px <= bull_ob[1] * 1.01)
            or (bull_fvg is not None and bull_fvg[0] * 0.995 <= px <= bull_fvg[1] * 1.01)
        )
        near_key_bear = (
            abs(px - recent_h) <= tol
            or abs(px - ref_h) <= tol
            or (abs(px - poc) <= tol and px <= poc)
            or (bear_ob is not None and bear_ob[0] * 0.99 <= px <= bear_ob[1] * 1.005)
            or (bear_fvg is not None and bear_fvg[0] * 0.99 <= px <= bear_fvg[1] * 1.005)
        )

        e20 = float(self.calculate_ema(df_h4.close.astype(float), 20).iloc[-1])
        e50 = float(self.calculate_ema(df_h4.close.astype(float), min(50, n)).iloc[-1])
        h4_bias = (
            "BULLISH"
            if (px > e20 and e20 >= e50 * 0.995)
            else ("BEARISH" if (px < e20 and e20 <= e50 * 1.005) else "NEUTRAL")
        )

        return {
            "h4_bias": h4_bias,
            "rvol": round(rvol, 2),
            "cvd_bias": cvd_bias,
            "ref_high": ref_h,
            "ref_low": ref_l,
            "recent_high": recent_h,
            "recent_low": recent_l,
            "poc_price": poc,
            "bull_sweep": bull_sweep,
            "bear_sweep": bear_sweep,
            "bos_bull_h4": bos_bull_h4,
            "bos_bear_h4": bos_bear_h4,
            "bull_rej": bull_rej,
            "bear_rej": bear_rej,
            "bull_ob": bull_ob,
            "bear_ob": bear_ob,
            "bull_fvg": bull_fvg,
            "bear_fvg": bear_fvg,
            "near_key_bull": bool(near_key_bull),
            "near_key_bear": bool(near_key_bear),
        }

    def _h1_setup(self, df_h1: Optional[pd.DataFrame]) -> Dict[str, Any]:
        if df_h1 is None or len(df_h1) < 12:
            return {"bias": "NEUTRAL", "bull_setup": False, "bear_setup": False, "choch_bull": False, "choch_bear": False}
        o, h, l, c = [df_h1[x].astype(float).to_numpy() for x in ("open", "high", "low", "close")]
        e20 = float(self.calculate_ema(df_h1.close.astype(float), 20).iloc[-1])
        px = float(c[-1])
        ref_hi = float(np.max(h[-8:-1]))
        ref_lo = float(np.min(l[-8:-1]))
        bos_bull = bool(c[-1] > ref_hi and c[-1] > o[-1])
        bos_bear = bool(c[-1] < ref_lo and c[-1] < o[-1])
        choch_bull = bool(c[-2] < e20 and c[-1] > e20 and c[-1] > o[-1])
        choch_bear = bool(c[-2] > e20 and c[-1] < e20 and c[-1] < o[-1])
        pull_bull = bool(px >= e20 * 0.995 and c[-1] > o[-1] and l[-1] <= e20 * 1.005)
        pull_bear = bool(px <= e20 * 1.005 and c[-1] < o[-1] and h[-1] >= e20 * 0.995)

        bias = "BULLISH" if px > e20 else ("BEARISH" if px < e20 else "NEUTRAL")
        return {
            "bias": bias,
            "bull_setup": bool(bos_bull or choch_bull or pull_bull),
            "bear_setup": bool(bos_bear or choch_bear or pull_bear),
            "choch_bull": choch_bull,
            "choch_bear": choch_bear,
        }

    # ------------------------------------------------------------------
    # Layer 3: Precision Entry (M15 & M5)
    # ------------------------------------------------------------------
    def _m15_refine(self, df_m15: Optional[pd.DataFrame], atr_ref: float) -> Dict[str, Any]:
        if df_m15 is None or len(df_m15) < 10:
            return {"bias": "NEUTRAL", "bull_ready": False, "bear_ready": False, "entry_ref": 0.0}
        h, l, c, o = [df_m15[x].astype(float).to_numpy() for x in ("high", "low", "close", "open")]
        px = float(c[-1])
        e21 = float(self.calculate_ema(df_m15.close.astype(float), 21).iloc[-1])
        rh = float(np.max(h[-6:-1]))
        rl = float(np.min(l[-6:-1]))
        bull_ready = bool(px >= e21 * 0.995 and (c[-1] > o[-1] or c[-1] >= rh * 0.998))
        bear_ready = bool(px <= e21 * 1.005 and (c[-1] < o[-1] or c[-1] <= rl * 1.002))
        bias = "BULLISH" if px > e21 else ("BEARISH" if px < e21 else "NEUTRAL")
        return {
            "bias": bias,
            "bull_ready": bull_ready,
            "bear_ready": bear_ready,
            "entry_ref": px,
            "atr_ref": max(float(atr_ref or 0.0), px * 0.001),
        }

    def _m5_execute_trigger(self, df_m5: Optional[pd.DataFrame], fallback_price: float) -> Dict[str, Any]:
        if df_m5 is None or len(df_m5) < 6:
            return {"bull_trigger": False, "bear_trigger": False, "exec_price": float(fallback_price or 0.0)}
        h, l, c, o = [df_m5[x].astype(float).to_numpy() for x in ("high", "low", "close", "open")]
        px = float(c[-1])
        rh = float(np.max(h[-5:-1]))
        rl = float(np.min(l[-5:-1]))
        bull_trig = bool(c[-1] > o[-1] and (c[-1] >= rh * 0.999 or c[-1] > c[-2]))
        bear_trig = bool(c[-1] < o[-1] and (c[-1] <= rl * 1.001 or c[-1] < c[-2]))
        return {
            "bull_trigger": bull_trig,
            "bear_trigger": bear_trig,
            "exec_price": px,
        }

    def _classify_regime(self, d1_info, h4_info, adx, atr_pct) -> str:
        b4 = h4_info.get("h4_bias", "NEUTRAL")
        bd1 = d1_info.get("bias", "NEUTRAL")
        if atr_pct >= 4.0:
            return f"High Volatility ({atr_pct:.2f}% ATR | 4H ADX {adx:.1f} | {bd1}/{b4})"
        if b4 == "BULLISH":
            return f"Top-Down Bullish ({bd1} -> {b4} | 4H ADX {adx:.1f})"
        if b4 == "BEARISH":
            return f"Top-Down Bearish ({bd1} -> {b4} | 4H ADX {adx:.1f})"
        return f"Range / Key Levels ({bd1} -> {b4} | 4H ADX {adx:.1f})"

    def _signal_label(self, direction, score, setup_tag="") -> str:
        suffix = f" [{setup_tag}]" if setup_tag else ""
        if direction == "LONG":
            return ("3L-MTF شراء قوي 🚀" if score >= 85 else "3L-MTF شراء 🟢") + suffix
        if direction == "SHORT":
            return ("3L-MTF بيع قوي 🔻" if score >= 85 else "3L-MTF بيع 🔴") + suffix
        return "انتظار - عدم اكتمال الطبقات"

    def _evaluate_direction(
        self,
        direction: str,
        live_price: float,
        atr_h4: float,
        adx: float,
        d1_info: Dict[str, Any],
        h4_info: Dict[str, Any],
        h1_info: Dict[str, Any],
        m15_info: Dict[str, Any],
        m5_info: Dict[str, Any],
        df_m15: pd.DataFrame,
        funding_rate: Optional[float] = None,
        oi_change_pct: Optional[float] = None,
        obi_val: Optional[float] = None,
        corr_val: Optional[float] = None,
    ) -> Dict[str, Any]:
        is_long = direction == "LONG"
        same = "BULLISH" if is_long else "BEARISH"
        opposite = "BEARISH" if is_long else "BULLISH"

        px = max(float(live_price or m5_info.get("exec_price") or 0.0), 1e-12)
        atr = max(float(atr_h4 or 0.0), px * 0.001)

        d1_bias = d1_info.get("bias", "NEUTRAL")
        h4_bias = h4_info.get("h4_bias", "NEUTRAL")
        h1_setup = bool(h1_info.get("bull_setup" if is_long else "bear_setup"))
        choch_ok = bool(h1_info.get("choch_bull" if is_long else "choch_bear"))
        m15_ready = bool(m15_info.get("bull_ready" if is_long else "bear_ready"))
        m5_trig = bool(m5_info.get("bull_trigger" if is_long else "bear_trigger"))
        near_level = bool(h4_info.get("near_key_bull" if is_long else "near_key_bear"))
        sweep = bool(h4_info.get("bull_sweep" if is_long else "bear_sweep"))
        bos_h4 = bool(h4_info.get("bos_bull_h4" if is_long else "bos_bear_h4"))
        rej = bool(h4_info.get("bull_rej" if is_long else "bear_rej"))
        zone = (
            h4_info.get("bull_ob" if is_long else "bear_ob")
            or h4_info.get("bull_fvg" if is_long else "bear_fvg")
        )
        rvol = float(h4_info.get("rvol", 0.0))
        cvd_bias = h4_info.get("cvd_bias", "NEUTRAL")

        reasons, rejects, notes = [], [], []
        score = 0

        # Layer 1: Market Intelligence
        if corr_val is not None:
            if is_long and corr_val >= 0.4:
                score += 4
                reasons.append(f"ارتباط إيجابي مع BTC ({corr_val:+.2f})")
            elif not is_long and corr_val >= 0.4:
                score += 3
                reasons.append(f"ارتباط متوافق مع BTC ({corr_val:+.2f})")
        if obi_val is not None:
            if (is_long and obi_val > 0.1) or (not is_long and obi_val < -0.1):
                score += 4
                reasons.append(f"اختلال دفتر أوامر داعم ({obi_val:+.2f})")
        if oi_change_pct is not None:
            if (is_long and oi_change_pct > 0) or (not is_long and oi_change_pct < 0):
                score += 4
                reasons.append(f"Open Interest داعم ({oi_change_pct:+.2f}%)")

        # Layer 2: Smart Money & Structure
        if d1_bias == same:
            score += 18
            reasons.append("D1: اتجاه يومي متوافق")
        elif d1_bias == "NEUTRAL":
            score += 10
            reasons.append("D1: اتجاه يومي محايد")
        else:
            notes.append("D1: اتجاه يومي معاكس")

        if near_level or sweep or bos_h4 or zone is not None:
            score += 18
            tag = "سحب سيولة + منطقة" if sweep else ("كسر هيكل BOS" if bos_h4 else "منطقة/مستوى H4")
            reasons.append(f"H4 SMC: {tag}")
        elif rej:
            score += 10
            reasons.append("H4 SMC: شمعة رفض عند مستوى")
        else:
            notes.append("H4 SMC: السعر بعيد عن منطقة محورية واضحة")

        if h4_bias == same:
            score += 8
            reasons.append("H4: ترند 4H داعم")
        elif h4_bias == opposite and not self.allow_counter_trend:
            rejects.append("H4: الاتجاه العام 4H معاكس للصفقة")
        elif h4_bias == opposite:
            notes.append("H4: دخول عكس ترند 4H")

        if h1_setup:
            score += 16
            reasons.append("H1: إعداد/CHoCH/BOS مكتمل" if choch_ok else "H1: إعداد مكتمل على الساعة")
        else:
            notes.append("H1: إعداد الساعة لم يكتمل بعد")

        if cvd_bias == same:
            score += 4
            reasons.append("زخم دلتا/CVD داعم للاتجاه")

        # Layer 3: Precision Entry (M15 + M5)
        if m15_ready:
            score += 12
            reasons.append("M15: تدقيق الدخول جاهز")
        else:
            notes.append("M15: تدقيق الدخول ينتظر تأكيداً أدق")

        if m5_trig:
            score += 12
            reasons.append("M5: تفعيل شمعة التنفيذ جاهز")
        else:
            notes.append("M5: لا يوجد تفعيل حاسم على 5M بعد")

        if rvol >= self.min_rvol:
            score += 3
            reasons.append(f"حجم نسبي داعم ({rvol:.2f}x)")
        if adx >= self.min_adx:
            score += 3
            reasons.append(f"قوة اتجاه ADX ({adx:.1f})")

        entry_ref = float(m15_info.get("entry_ref") or px)
        if abs(entry_ref - px) / max(px, 1e-12) * 100 > 1.5:
            rejects.append("السعر تحرك بعيداً عن مستوى التدقيق")

        if zone is not None:
            zlo, zhi = sorted((float(zone[0]), float(zone[1])))
            entry_low, entry_high = max(zlo, 1e-12), max(zhi, zlo * 1.0001)
        else:
            band = max(atr * 0.12, px * 0.0015)
            entry_low = max(entry_ref - band, 1e-12)
            entry_high = max(entry_ref + band, entry_low * 1.0001)

        entry = (entry_low + entry_high) / 2.0

        if is_long:
            anchors = [float(h4_info.get("recent_low", entry_low))]
            if df_m15 is not None and len(df_m15) >= 8:
                anchors.append(float(df_m15.low.iloc[-8:].min()))
            sl = min(anchors) - 0.25 * atr
            if sl >= entry:
                sl = entry - 0.8 * atr
            risk_dist = max(entry - sl, entry * 0.0015)
            tp1, tp2, tp3 = entry + risk_dist, entry + 2.0 * risk_dist, entry + 3.0 * risk_dist
        else:
            anchors = [float(h4_info.get("recent_high", entry_high))]
            if df_m15 is not None and len(df_m15) >= 8:
                anchors.append(float(df_m15.high.iloc[-8:].max()))
            sl = max(anchors) + 0.25 * atr
            if sl <= entry:
                sl = entry + 0.8 * atr
            risk_dist = max(sl - entry, entry * 0.0015)
            tp1, tp2, tp3 = entry - risk_dist, entry - 2.0 * risk_dist, entry - 3.0 * risk_dist

        risk_pct = (risk_dist / max(entry, 1e-12)) * 100.0
        rr2 = abs(tp2 - entry) / max(risk_dist, 1e-12)
        rr3 = abs(tp3 - entry) / max(risk_dist, 1e-12)

        if risk_pct > self.max_stop_pct:
            rejects.append(f"الوقف البنيوي واسع ({risk_pct:.2f}% > {self.max_stop_pct:.2f}%)")
        if rr2 < self.min_tp2_rr:
            rejects.append("العائد إلى المخاطرة أقل من المطلوب")

        if funding_rate is not None:
            fr = float(funding_rate)
            if is_long and fr > self.max_funding_rate:
                rejects.append("Funding مرتفع ضد صفقة LONG")
            if not is_long and fr < self.min_funding_rate:
                rejects.append("Funding سلبي بشدة ضد صفقة SHORT")

        score = min(max(int(round(score)), 0), 100)
        if score < self.min_score:
            rejects.append(f"النتيجة أقل من الحد الأدنى ({score}/{self.min_score})")

        aligned_count = sum(
            [
                d1_bias == same,
                h4_bias == same,
                h1_info.get("bias") == same,
                m15_info.get("bias") == same,
            ]
        )
        setup_tag = "SWEEP+M5" if (sweep and m5_trig) else ("H1+M15+M5" if (h1_setup and m5_trig) else "3L-MTF")
        atr_pct = (atr / max(entry, 1e-12)) * 100.0
        candles = 4 if atr_pct >= 3.5 else (8 if atr_pct >= 2.0 else 12)
        hours = round(candles * 4.0, 1)

        return {
            "direction": direction,
            "score": score,
            "setup_type": setup_tag,
            "signal_label": self._signal_label(direction, score, setup_tag),
            "entry_low": round(entry_low, 10),
            "entry_high": round(entry_high, 10),
            "entry_price": round(entry, 10),
            "poc_price": round(float(h4_info.get("poc_price", entry)), 10),
            "mtf_aligned_count": aligned_count,
            "mtf_summary": (
                f"D1:{d1_bias} | H4:{h4_bias} | H1:{h1_info.get('bias')} | "
                f"M15:{m15_info.get('bias')} | M5:{'TRIG' if m5_trig else 'WAIT'}"
            ),
            "entry_status": "H4_ZONE" if zone is not None else "M15_M5_REFINED",
            "alignment_status": "ALIGNED" if h4_bias == same else ("COUNTER" if h4_bias == opposite else "NEUTRAL"),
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
            "leverage_range": "2x - 4x" if atr_pct > 3.0 else "3x - 5x",
            "zone_source": "H4_KEY_ZONE" if zone is not None else "M15_REFINE",
            "trend_counter": h4_bias == opposite,
            "filter_path": f"3L_TOP_DOWN[{setup_tag}|{direction}|Score:{score}]",
            "chase_reasons": rejects,
            "reasons": reasons + notes,
            "breakdown": {
                "L1_Market_Intel": 12,
                "L2_Smart_Money": 50,
                "L3_Precision_Entry": 24,
                "Momentum_Volume": 14,
            },
        }

    def _quality_tier(self, score: int) -> str:
        if score >= 85:
            return "STRONG"
        if score >= 75:
            return "GOOD"
        if score >= self.min_score:
            return "MODERATE"
        return "WEAK"

    def calculate_risk_management(
        self,
        entry_price,
        stop_loss,
        risk_pct=None,
        regime="3L Neutral",
        halve_size=False,
    ) -> Dict[str, Any]:
        entry = max(float(entry_price or 0), 1e-12)
        sl = float(stop_loss or entry * 0.98)
        dist = abs(entry - sl)
        actual_risk_pct = (dist / entry) * 100.0
        req = self.default_risk_pct if risk_pct is None else float(risk_pct)
        if req > 1:
            req /= 100.0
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
                return {"action": "STOP_HIT", "new_stop_loss": sl, "r_result": -1.0, "message": "❌ تم ضرب وقف الخسارة وإغلاق الصفقة."}
            if tp3 > 0 and cur >= tp3:
                return {"action": "TP3_REACHED", "new_stop_loss": max(sl, tp1 or entry), "r_result": round(r, 2), "message": "🚀 تحقق TP3."}
            if tp2 > 0 and cur >= tp2:
                return {"action": "TP2_REACHED", "new_stop_loss": max(sl, tp1 or entry), "r_result": round(r, 2), "message": "🥇 تحقق TP2 — أمّن جزءاً من الربح."}
            if tp1 > 0 and cur >= tp1:
                return {"action": "TP1_REACHED", "new_stop_loss": max(sl, entry), "r_result": round(r, 2), "message": "🏆 تحقق TP1 — انقل الوقف إلى التعادل."}
        else:
            r = (entry - cur) / risk
            if sl > 0 and cur >= sl:
                return {"action": "STOP_HIT", "new_stop_loss": sl, "r_result": -1.0, "message": "❌ تم ضرب وقف الخسارة وإغلاق الصفقة."}
            if tp3 > 0 and cur <= tp3:
                return {"action": "TP3_REACHED", "new_stop_loss": min(sl, tp1 or entry), "r_result": round(r, 2), "message": "🚀 تحقق TP3."}
            if tp2 > 0 and cur <= tp2:
                return {"action": "TP2_REACHED", "new_stop_loss": min(sl, tp1 or entry), "r_result": round(r, 2), "message": "🥇 تحقق TP2 — أمّن جزءاً من الربح."}
            if tp1 > 0 and cur <= tp1:
                return {"action": "TP1_REACHED", "new_stop_loss": min(sl, entry) if sl else entry, "r_result": round(r, 2), "message": "🏆 تحقق TP1 — انقل الوقف إلى التعادل."}
        return hold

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
    ) -> Tuple[str, float, Dict[str, Any]]:
        raw = {
            "1d": self.prepare_dataframe(ohlcv_daily),
            "4h": self.prepare_dataframe(ohlcv_4h),
            "1h": self.prepare_dataframe(ohlcv_1h),
            "15m": self.prepare_dataframe(ohlcv_15m),
            "5m": self.prepare_dataframe(ohlcv_5m),
        }
        frames = {k: self._closed_df(v) for k, v in raw.items()}
        d1, h4, h1, m15, m5 = frames["1d"], frames["4h"], frames["1h"], frames["15m"], frames["5m"]

        if len(h4) < 20 or len(h1) < 12 or len(m15) < 10:
            price = (
                float(raw["5m"].close.iloc[-1])
                if not raw["5m"].empty
                else (
                    float(raw["15m"].close.iloc[-1])
                    if not raw["15m"].empty
                    else (float(raw["1h"].close.iloc[-1]) if not raw["1h"].empty else 0.0)
                )
            )
            return (
                "WAIT",
                price,
                {
                    "direction": "WAIT",
                    "score": 0,
                    "reason": "WAIT — NO TRADE (بيانات الفريمات D1/H4/H1/M15 غير كافية حالياً)",
                    "details": {
                        "quality": "WEAK",
                        "regime": "3L Neutral",
                        "best_candidate": "3L-MTF-WAIT",
                        "diagnostics": {},
                    },
                },
            )

        price = float(m5.close.iloc[-1]) if not m5.empty else float(m15.close.iloc[-1])
        atr_s = self._calculate_atr(h4, 14)
        atr_h4 = float(atr_s.iloc[-1]) if not atr_s.empty else price * 0.01
        adx = self._calculate_adx(h4, 14)

        d1_info = self._d1_trend(d1)
        h4_info = self._smart_money_h4(h4)
        h1_info = self._h1_setup(h1)
        m15_info = self._m15_refine(m15, atr_h4)
        m5_info = self._m5_execute_trigger(m5, price)

        corr_val, corr_lbl = self._btc_correlation_status(h4, btc_closes)
        obi_val, obi_lbl = self._order_book_imbalance(order_book)

        atr_pct = (atr_h4 / max(price, 1e-12)) * 100.0
        regime = self._classify_regime(d1_info, h4_info, adx, atr_pct)

        long = self._evaluate_direction(
            "LONG", price, atr_h4, adx, d1_info, h4_info, h1_info, m15_info, m5_info, m15,
            funding_rate, oi_change_pct, obi_val, corr_val
        )
        short = self._evaluate_direction(
            "SHORT", price, atr_h4, adx, d1_info, h4_info, h1_info, m15_info, m5_info, m15,
            funding_rate, oi_change_pct, obi_val, corr_val
        )

        if btc_bullish is False and long["direction"] == "LONG":
            long["score"] = max(0, long["score"] - 2)
            long["reasons"].append("سياق BTC هابط")
        elif btc_bullish is True and short["direction"] == "SHORT":
            short["score"] = max(0, short["score"] - 2)
            short["reasons"].append("سياق BTC صاعد")

        candidates = [long, short]
        qualified = [x for x in candidates if x["score"] >= self.min_score and not x["chase_reasons"]]
        best = max(qualified, key=lambda x: x["score"]) if qualified else max(candidates, key=lambda x: x["score"])

        chosen, score = best["direction"], int(best["score"])
        tier = self._quality_tier(score)
        is_crypto = str(asset_type or "crypto").lower() == "crypto"
        accepted = is_crypto and best in qualified

        risk = self.calculate_risk_management(
            best["entry_price"], best["stop_loss"], self.default_risk_pct, regime, bool(best["trend_counter"])
        )
        rvol = float(h4_info.get("rvol", 0.0))
        poc = float(h4_info.get("poc_price", price))
        aligned = int(best["mtf_aligned_count"])
        evidence = " | ".join(best["reasons"][:5]) if best["reasons"] else best["filter_path"]

        layer_intel_summary = (
            f"PoC:{poc:.8g} | {corr_lbl} | {obi_lbl} | "
            f"OI:{f'{oi_change_pct:+.2f}%' if oi_change_pct is not None else 'UNAVAILABLE'} | "
            f"MCap:UNAVAILABLE"
        )

        details = {
            "quality": tier,
            "signal_label": best["signal_label"],
            "setup_type": best["setup_type"],
            "timeframe": "D1->H4->H1->M15->M5",
            "entry_low": best["entry_low"],
            "entry_high": best["entry_high"],
            "entry_status": best["entry_status"],
            "alignment_status": best["alignment_status"],
            "tf_alignment": f"D1->H4->H1->M15->M5 | {best['mtf_summary']} | RVOL {rvol:.2f}x",
            "regime": regime,
            "layer_intel": layer_intel_summary,
            "volume_label": f"RVOL {rvol:.2f}x | PoC {poc:.8g}",
            "liquidity_zone_desc": f"H4 Liq:{h4_info['ref_low']:.8g}-{h4_info['ref_high']:.8g}",
            "poc_price": poc,
            "mtf_aligned_count": aligned,
            "mtf_summary": best["mtf_summary"],
            "suggested_leverage": best["leverage_range"],
            "effective_risk_budget_pct": risk["effective_risk_budget_pct"],
            "position_size_units": risk["position_size_units"],
            "risk_pct": best["risk_pct"],
            "rvol": rvol,
            "adx": adx,
            "reasons": best["reasons"],
            "confirmation_evidence": evidence,
            "best_candidate": f"3L-MTF-{chosen} ({score}% | {best['setup_type']})",
            "filter_path": best["filter_path"],
            "tp4": best["tp4"],
            "final_target": best["final_target"],
            "rr_ratio": best["rr_ratio"],
            "invalidation_level": best["stop_loss"],
            "window_candles": best["window_candles"],
            "window_hours": best["window_hours"],
            "time_window": f"خلال {best['window_hours']:.1f} ساعة ({best['window_candles']} شمعة 4h)",
            "score_breakdown": best["breakdown"],
            "market_cap_status": self.market_cap_status,
            "oi_status": self.oi_status if oi_change_pct is None else f"LIVE ({oi_change_pct:+.2f}%)",
            "whale_status": self.whale_status,
            "spot_vs_futures_status": self.spot_vs_futures_status,
            "news_filter": self.news_filter_status,
            "diagnostics": {
                "long_score": long["score"],
                "short_score": short["score"],
                "long_rejections": long["chase_reasons"],
                "short_rejections": short["chase_reasons"],
            },
        }

        if accepted:
            reason = (
                f"{best['signal_label']} ({score}%) | RR:{best['rr_ratio']} | Risk:{best['risk_pct']:.2f}%"
            )
            payload = {
                "signal_id": uuid.uuid4().hex[:16],
                "direction": chosen,
                "score": score,
                "setup_type": best["setup_type"],
                "signal_label": best["signal_label"],
                "timeframe": "D1->H4->H1->M15->M5",
                "entry_low": best["entry_low"],
                "entry_high": best["entry_high"],
                "entry_price": best["entry_price"],
                "poc_price": poc,
                "mtf_aligned_count": aligned,
                "mtf_summary": best["mtf_summary"],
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
                "signal_expiry": f"خلال {best['window_hours']:.1f} ساعة (3L Top-Down)",
                "zone_source": best["zone_source"],
                "filter_path": best["filter_path"],
                "reasons": best["reasons"],
                "reason": reason,
                "details": details,
            }
            return chosen, price, payload

        block = " | ".join(best["chase_reasons"]) if best["chase_reasons"] else f"Score {score}/100 below {self.min_score}"
        wait = {
            "direction": "WAIT",
            "score": score,
            "setup_type": best["setup_type"],
            "signal_label": best["signal_label"],
            "timeframe": "D1->H4->H1->M15->M5",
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
