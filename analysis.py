import logging
import math
import uuid
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

logger = logging.getLogger("MtfAlignedHybridEngine")


class StrategyEngine:
    """
    استراتيجية MTF_ALIGNED_HYBRID:
    - فحص توافق الفريمات المتعددة (D1 / 4H / 1H) مع الاتجاه والزخم
    - دمج SMC (MSS / Sweep / Rejection / OB / FVG) مع Volume Profile (PoC) وADX وRVOL
    - تثبيت فريم التحليل الأساسي (1h المغلق) وضبط النافذة الزمنية بدقة
    """

    def __init__(
        self,
        capital: float = 10000.0,
        risk_per_trade: float = 0.015,
        min_score: int = 75,
        max_stop_pct: float = 3.5,
        auto_min_score: int = 75,
        max_auto_risk_pct: float = 2.0,
        allow_counter_trend: bool = False,
        min_adx: float = 18.0,
        min_rvol: float = 1.25,
    ) -> None:
        self.capital = max(float(capital or 10000.0), 100.0)
        raw_risk = float(risk_per_trade if risk_per_trade is not None else 0.015)
        if raw_risk > 1.0:
            raw_risk = raw_risk / 100.0
        self.default_risk_pct = min(max(raw_risk, 0.01), 0.02)
        self.max_risk_cap_pct = (
            min(max(float(max_auto_risk_pct or 2.0), 1.0), 2.0) / 100.0
        )
        self.risk_per_trade = self.default_risk_pct
        self.min_score = max(int(min_score if min_score is not None else 75), 0)
        self.auto_min_score = max(
            int(auto_min_score if auto_min_score is not None else 75), 0
        )
        self.max_stop_pct = min(max(float(max_stop_pct or 3.5), 0.3), 12.0)
        self.allow_counter_trend = bool(allow_counter_trend)
        self.min_adx = max(float(min_adx or 18.0), 0.0)
        self.min_rvol = max(float(min_rvol or 1.25), 0.5)

        self.max_funding_rate = 0.0012
        self.min_volume_24h_usd = 25_000_000.0

        self.fee_rate = 0.0006
        self.slippage_rate = 0.0005
        self.funding_buffer_rate = 0.0004
        self.news_filter_status = "UNAVAILABLE (No verified live news feed configured)"
        self.oi_status = "UNAVAILABLE (No verified live Open Interest feed configured)"

    def prepare_dataframe(self, bars: Optional[List[Any]]) -> pd.DataFrame:
        cols = ["ts", "open", "high", "low", "close", "volume"]
        if not bars or not isinstance(bars, list):
            return pd.DataFrame(columns=cols)
        clean_rows = []
        for b in bars:
            try:
                if not isinstance(b, (list, tuple)) or len(b) < 5:
                    continue
                ts = float(b[0])
                o = float(b[1])
                h = float(b[2])
                l = float(b[3])
                c = float(b[4])
                v = float(b[5]) if len(b) > 5 and b[5] is not None else 0.0
                if (
                    math.isnan(o)
                    or math.isnan(h)
                    or math.isnan(l)
                    or math.isnan(c)
                    or o <= 0
                    or h <= 0
                    or l <= 0
                    or c <= 0
                ):
                    continue
                true_high = max(h, o, c)
                true_low = min(l, o, c)
                if true_high < true_low:
                    continue
                clean_rows.append([ts, o, true_high, true_low, c, max(v, 0.0)])
            except Exception:
                continue
        if not clean_rows:
            return pd.DataFrame(columns=cols)
        df = pd.DataFrame(clean_rows, columns=cols)
        df = df.sort_values("ts").drop_duplicates(subset=["ts"], keep="last")
        return df.reset_index(drop=True)

    def _closed_df(self, df: Optional[pd.DataFrame]) -> pd.DataFrame:
        if df is None or df.empty:
            return pd.DataFrame(columns=["ts", "open", "high", "low", "close", "volume"])
        if len(df) >= 2:
            return df.iloc[:-1].copy().reset_index(drop=True)
        return df.copy().reset_index(drop=True)

    def calculate_ema(self, series: pd.Series, period: int) -> pd.Series:
        s = pd.to_numeric(series, errors="coerce").astype(float)
        p = max(int(period or 1), 1)
        return s.ewm(span=p, adjust=False, min_periods=1).mean()

    def _calculate_atr(self, df: pd.DataFrame, period: int = 14) -> pd.Series:
        if df is None or df.empty:
            return pd.Series(dtype=float)
        high = df["high"].astype(float)
        low = df["low"].astype(float)
        prev_close = df["close"].astype(float).shift(1).fillna(df["open"].astype(float))
        tr = pd.concat(
            [
                (high - low).abs(),
                (high - prev_close).abs(),
                (low - prev_close).abs(),
            ],
            axis=1,
        ).max(axis=1)
        p = max(int(period or 14), 1)
        return tr.ewm(span=p, adjust=False, min_periods=1).mean()

    def _calculate_adx(self, df: pd.DataFrame, period: int = 14) -> float:
        try:
            if df is None or len(df) < 6:
                return 0.0
            high = df["high"].astype(float)
            low = df["low"].astype(float)
            up_move = high.diff()
            down_move = -low.diff()
            plus_dm = pd.Series(
                np.where((up_move > down_move) & (up_move > 0), up_move, 0.0),
                index=df.index,
            )
            minus_dm = pd.Series(
                np.where((down_move > up_move) & (down_move > 0), down_move, 0.0),
                index=df.index,
            )
            atr = self._calculate_atr(df, period).replace(0.0, np.nan)
            p = max(int(period or 14), 1)
            plus_di = 100.0 * (
                plus_dm.ewm(span=p, adjust=False, min_periods=1).mean() / atr
            )
            minus_di = 100.0 * (
                minus_dm.ewm(span=p, adjust=False, min_periods=1).mean() / atr
            )
            denom = (plus_di + minus_di).replace(0.0, np.nan)
            dx = (100.0 * (plus_di - minus_di).abs() / denom).fillna(0.0)
            adx_val = float(dx.ewm(span=p, adjust=False, min_periods=1).mean().iloc[-1])
            return (
                round(max(min(adx_val, 100.0), 0.0), 2)
                if not math.isnan(adx_val)
                else 0.0
            )
        except Exception:
            return 0.0

    def _tf_bias(self, df: Optional[pd.DataFrame]) -> str:
        if df is None or len(df) < 5:
            return "NEUTRAL"
        closes = df["close"].astype(float)
        ema20 = float(self.calculate_ema(closes, min(20, len(closes))).iloc[-1])
        ema50 = float(self.calculate_ema(closes, min(50, len(closes))).iloc[-1])
        px = float(closes.iloc[-1])
        if px >= ema20 and ema20 >= ema50 * 0.995:
            return "BULLISH"
        if px <= ema20 and ema20 <= ema50 * 1.005:
            return "BEARISH"
        return "NEUTRAL"

    def _trend_4h_bias(self, df_4h: pd.DataFrame) -> Dict[str, Any]:
        closes = df_4h["close"].astype(float)
        ema20 = float(self.calculate_ema(closes, min(20, len(closes))).iloc[-1])
        ema50 = float(self.calculate_ema(closes, min(50, len(closes))).iloc[-1])
        ema200 = float(self.calculate_ema(closes, min(200, len(closes))).iloc[-1])
        price_4h = float(closes.iloc[-1])

        strong_bull = ema20 > ema50 > ema200 and price_4h >= ema50 * 0.995
        strong_bear = ema20 < ema50 < ema200 and price_4h <= ema50 * 1.005

        if ema50 > ema200 and price_4h >= ema200 * 0.99:
            bias = "BULLISH"
        elif ema50 < ema200 and price_4h <= ema200 * 1.01:
            bias = "BEARISH"
        else:
            bias = "NEUTRAL"

        return {
            "bias": bias,
            "strong_bull": strong_bull,
            "strong_bear": strong_bear,
            "ema20": ema20,
            "ema50": ema50,
            "ema200": ema200,
        }

    def _mtf_alignment_summary(
        self,
        df_daily: Optional[pd.DataFrame],
        df_4h: pd.DataFrame,
        df_1h: Optional[pd.DataFrame],
    ) -> Dict[str, Any]:
        d1_bias = self._tf_bias(df_daily)
        h4_bias = self._tf_bias(df_4h)
        h1_bias = self._tf_bias(df_1h)

        bull_aligned = sum(1 for b in (d1_bias, h4_bias, h1_bias) if b == "BULLISH")
        bear_aligned = sum(1 for b in (d1_bias, h4_bias, h1_bias) if b == "BEARISH")

        return {
            "d1_bias": d1_bias,
            "h4_bias": h4_bias,
            "h1_bias": h1_bias,
            "bull_count": bull_aligned,
            "bear_count": bear_aligned,
            "summary": f"D1:{d1_bias} | 4H:{h4_bias} | 1H:{h1_bias}",
        }

    def _momentum_metrics(self, df: pd.DataFrame) -> Dict[str, Any]:
        closes = df["close"].astype(float)
        opens = df["open"].astype(float)
        n = len(closes)
        ema21 = float(self.calculate_ema(closes, min(21, n)).iloc[-1])
        last_close = float(closes.iloc[-1])

        look = min(6, max(1, n - 1))
        ret_pct = (
            (last_close - float(closes.iloc[-1 - look]))
            / max(float(closes.iloc[-1 - look]), 1e-9)
        ) * 100.0

        recent_n = min(4, n)
        bull_candles = sum(
            1
            for i in range(n - recent_n, n)
            if float(closes.iloc[i]) > float(opens.iloc[i])
        )
        bear_candles = sum(
            1
            for i in range(n - recent_n, n)
            if float(closes.iloc[i]) < float(opens.iloc[i])
        )

        return {
            "ema21": ema21,
            "above_ema21": last_close >= ema21,
            "below_ema21": last_close <= ema21,
            "ret_pct": round(ret_pct, 2),
            "bull_momentum": ret_pct > 0.4 and last_close >= ema21 and bull_candles >= 2,
            "bear_momentum": ret_pct < -0.4 and last_close <= ema21 and bear_candles >= 2,
        }

    def _volume_profile_poc(self, df: pd.DataFrame, bins: int = 20) -> Dict[str, Any]:
        n = len(df)
        look_n = min(40, n)
        sub = df.iloc[-look_n:]
        highs = sub["high"].astype(float).values
        lows = sub["low"].astype(float).values
        closes = sub["close"].astype(float).values
        vols = sub["volume"].astype(float).values

        p_min = float(np.min(lows))
        p_max = float(np.max(highs))
        last_close = float(closes[-1])

        if p_max <= p_min or float(np.sum(vols)) <= 0:
            return {
                "poc_price": last_close,
                "near_poc_bull": False,
                "near_poc_bear": False,
                "trend_support": p_min,
                "trend_resistance": p_max,
                "near_trend_bull": False,
                "near_trend_bear": False,
            }

        edges = np.linspace(p_min, p_max, bins + 1)
        bin_vols = np.zeros(bins, dtype=float)

        for i in range(len(closes)):
            c_v = float(closes[i])
            v_v = max(float(vols[i]), 0.0)
            idx = int(np.searchsorted(edges, c_v, side="right")) - 1
            idx = max(0, min(bins - 1, idx))
            bin_vols[idx] += v_v

        poc_idx = int(np.argmax(bin_vols))
        poc_price = float((edges[poc_idx] + edges[poc_idx + 1]) / 2.0)
        tol = max((p_max - p_min) * 0.06, last_close * 0.004)

        recent_lows = lows[max(0, len(lows) - 10) :]
        recent_highs = highs[max(0, len(highs) - 10) :]
        trend_support = float(np.min(recent_lows))
        trend_resistance = float(np.max(recent_highs))

        near_poc_bull = abs(last_close - poc_price) <= tol and last_close >= poc_price * 0.992
        near_poc_bear = abs(last_close - poc_price) <= tol and last_close <= poc_price * 1.008
        near_trend_bull = abs(last_close - trend_support) <= tol * 1.25 and last_close >= trend_support * 0.99
        near_trend_bear = abs(last_close - trend_resistance) <= tol * 1.25 and last_close <= trend_resistance * 1.01

        return {
            "poc_price": poc_price,
            "near_poc_bull": near_poc_bull,
            "near_poc_bear": near_poc_bear,
            "trend_support": trend_support,
            "trend_resistance": trend_resistance,
            "near_trend_bull": near_trend_bull,
            "near_trend_bear": near_trend_bear,
        }

    def _detect_smc_concepts(self, df: pd.DataFrame) -> Dict[str, Any]:
        n = len(df)
        opens = df["open"].astype(float).values
        highs = df["high"].astype(float).values
        lows = df["low"].astype(float).values
        closes = df["close"].astype(float).values
        vols = df["volume"].astype(float).values

        win = min(20, max(1, n - 1))
        prev_vols = vols[-(win + 1) : -1] if n > win else vols[:-1]
        avg_vol = (
            float(np.mean(prev_vols))
            if len(prev_vols) > 0 and float(np.mean(prev_vols)) > 0
            else max(float(vols[-1]), 1.0)
        )
        rvol = float(vols[-1]) / max(avg_vol, 1e-9)

        look_slice_h = highs[max(0, n - 25) : max(1, n - 2)]
        look_slice_l = lows[max(0, n - 25) : max(1, n - 2)]
        eqh_level: Optional[float] = None
        eql_level: Optional[float] = None
        eqh_found = False
        eql_found = False

        for i in range(len(look_slice_h)):
            for j in range(i + 2, len(look_slice_h)):
                h1_v, h2_v = float(look_slice_h[i]), float(look_slice_h[j])
                if h1_v > 0 and abs(h1_v - h2_v) / h1_v <= 0.002:
                    eqh_found = True
                    eqh_level = (h1_v + h2_v) / 2.0

        for i in range(len(look_slice_l)):
            for j in range(i + 2, len(look_slice_l)):
                l1_v, l2_v = float(look_slice_l[i]), float(look_slice_l[j])
                if l1_v > 0 and abs(l1_v - l2_v) / l1_v <= 0.002:
                    eql_found = True
                    eql_level = (l1_v + l2_v) / 2.0

        ref_high = (
            eqh_level
            if eqh_level is not None
            else (
                float(np.max(look_slice_h))
                if len(look_slice_h) > 0
                else float(highs[-1])
            )
        )
        ref_low = (
            eql_level
            if eql_level is not None
            else (
                float(np.min(look_slice_l))
                if len(look_slice_l) > 0
                else float(lows[-1])
            )
        )

        bull_rejection = False
        bear_rejection = False
        bull_sweep = False
        bear_sweep = False

        for idx in range(max(1, n - 3), n):
            rng = max(float(highs[idx]) - float(lows[idx]), 1e-9)
            body = abs(float(closes[idx]) - float(opens[idx]))
            lower_wick = min(float(opens[idx]), float(closes[idx])) - float(lows[idx])
            upper_wick = float(highs[idx]) - max(float(opens[idx]), float(closes[idx]))

            if lower_wick >= 0.48 * rng and lower_wick >= max(body * 1.25, 1e-9):
                bull_rejection = True
            if upper_wick >= 0.48 * rng and upper_wick >= max(body * 1.25, 1e-9):
                bear_rejection = True

            if float(lows[idx]) < ref_low and float(closes[idx]) > ref_low:
                bull_sweep = True
            if float(highs[idx]) > ref_high and float(closes[idx]) < ref_high:
                bear_sweep = True

        last_close = float(closes[-1])
        prev_high_swing = float(np.max(highs[max(0, n - 10) : max(1, n - 1)]))
        prev_low_swing = float(np.min(lows[max(0, n - 10) : max(1, n - 1)]))
        bull_mss = bool(last_close > prev_high_swing)
        bear_mss = bool(last_close < prev_low_swing)

        bull_fvg: Optional[Tuple[float, float]] = None
        bear_fvg: Optional[Tuple[float, float]] = None
        for idx in range(max(2, n - 8), n):
            if float(lows[idx]) > float(highs[idx - 2]):
                bull_fvg = (float(highs[idx - 2]), float(lows[idx]))
            if float(highs[idx]) < float(lows[idx - 2]):
                bear_fvg = (float(highs[idx]), float(lows[idx - 2]))

        bull_ob: Optional[Tuple[float, float]] = None
        bear_ob: Optional[Tuple[float, float]] = None
        for idx in range(max(1, n - 10), n - 1):
            if float(closes[idx]) < float(opens[idx]) and float(closes[idx + 1]) > float(
                highs[idx]
            ):
                bull_ob = (float(lows[idx]), float(highs[idx]))
            if float(closes[idx]) > float(opens[idx]) and float(closes[idx + 1]) < float(
                lows[idx]
            ):
                bear_ob = (float(lows[idx]), float(highs[idx]))

        return {
            "rvol": round(rvol, 2),
            "eqh_found": eqh_found,
            "eql_found": eql_found,
            "ref_high": ref_high,
            "ref_low": ref_low,
            "recent_high": float(np.max(highs[max(0, n - 12) :])),
            "recent_low": float(np.min(lows[max(0, n - 12) :])),
            "bull_rejection": bull_rejection,
            "bear_rejection": bear_rejection,
            "bull_sweep": bull_sweep,
            "bear_sweep": bear_sweep,
            "bull_mss": bull_mss,
            "bear_mss": bear_mss,
            "bull_fvg": bull_fvg,
            "bear_fvg": bear_fvg,
            "bull_ob": bull_ob,
            "bear_ob": bear_ob,
        }

    def _classify_regime(
        self,
        bias_4h: Dict[str, Any],
        mtf: Dict[str, Any],
        adx: float,
        atr_pct: float,
        tf_label: str = "1h",
    ) -> str:
        bias = str(bias_4h.get("bias") or "NEUTRAL")
        tf_up = tf_label.upper()
        mtf_tag = f"MTF {max(mtf.get('bull_count', 0), mtf.get('bear_count', 0))}/3"
        if atr_pct >= 3.8:
            return f"High Volatility ({atr_pct:.2f}% ATR | {tf_up} ADX {adx:.1f} | {mtf_tag})"
        if bias == "BULLISH" and bias_4h.get("strong_bull"):
            return f"Strong 4H Bullish ({tf_up} ADX {adx:.1f} | {mtf_tag})"
        if bias == "BULLISH":
            return f"4H Bullish ({tf_up} ADX {adx:.1f} | {mtf_tag})"
        if bias == "BEARISH" and bias_4h.get("strong_bear"):
            return f"Strong 4H Bearish ({tf_up} ADX {adx:.1f} | {mtf_tag})"
        if bias == "BEARISH":
            return f"4H Bearish ({tf_up} ADX {adx:.1f} | {mtf_tag})"
        return f"4H Range / Liquidity ({tf_up} ADX {adx:.1f} | {mtf_tag})"

    def _tf_hours_per_candle(self, tf_label: str) -> float:
        tf = str(tf_label or "1h").lower().strip()
        if tf == "15m":
            return 0.25
        if tf == "4h":
            return 4.0
        if tf == "1d":
            return 24.0
        return 1.0

    def _signal_label(self, direction: str, score: int, aligned_count: int) -> str:
        if direction == "LONG":
            if score >= 85 and aligned_count >= 2:
                return "توافق فريمات وزخم قوي للشراء 🚀"
            return "شراء متوافق مع الفريمات والحجم 🟢"
        if direction == "SHORT":
            if score >= 85 and aligned_count >= 2:
                return "توافق فريمات وزخم قوي للبيع 🔻"
            return "بيع متوافق مع الفريمات والحجم 🔴"
        return "انتظار - عدم اكتمال الشروط"

    def _evaluate_direction(
        self,
        direction: str,
        live_price: float,
        atr_tf: float,
        adx: float,
        tf_label: str,
        smc: Dict[str, Any],
        mom: Dict[str, Any],
        vp: Dict[str, Any],
        mtf: Dict[str, Any],
        bias_4h: Dict[str, Any],
        funding_rate: Optional[float] = None,
        volume_24h_usd: Optional[float] = None,
    ) -> Dict[str, Any]:
        is_long = direction == "LONG"
        price = max(float(live_price or 0.0), 1e-9)
        atr_val = max(float(atr_tf or 0.0), price * 0.0025)
        atr_pct = (atr_val / price) * 100.0
        rvol = float(smc["rvol"])
        h4_bias = str(bias_4h.get("bias") or "NEUTRAL")

        reasons: List[str] = []
        reject_reasons: List[str] = []

        mtf_pts = 0.0
        mom_pts = 0.0
        struct_pts = 0.0
        zone_vp_pts = 0.0
        vol_pts = 0.0

        poc_val = float(vp.get("poc_price") or price)
        aligned_count = int(mtf.get("bull_count", 0) if is_long else mtf.get("bear_count", 0))

        if is_long:
            if aligned_count >= 3:
                mtf_pts = 25.0
                reasons.append("توافق كامل على D1 و4H و1H صعوداً (3/3)")
            elif aligned_count == 2 and h4_bias == "BULLISH":
                mtf_pts = 20.0
                reasons.append("توافق قوي على 4H و1H صعوداً (2/3)")
            elif h4_bias == "BULLISH":
                mtf_pts = 15.0
                reasons.append("توافق مع الاتجاه الصاعد على 4H")
            elif h4_bias == "NEUTRAL":
                mtf_pts = 8.0
                reasons.append("اتجاه 4H محايد مع متابعة الزخم")
            else:
                reject_reasons.append("اتجاه 4H هابط (معاكس للشراء)")

            if mom.get("bull_momentum"):
                mom_pts = 18.0
                reasons.append(f"زخم صاعد نشط ({mom.get('ret_pct', 0):+.2f}%) فوق EMA21")
            elif mom.get("above_ema21"):
                mom_pts = 11.0
                reasons.append("السعر أعلى متوسط الزخم EMA21")
            else:
                reject_reasons.append("الزخم الصاعد غير مكتمل")

            if smc["bull_mss"] and (smc["bull_sweep"] or smc["bull_rejection"]):
                struct_pts = 20.0
                reasons.append("تغير هيكل صاعد (MSS) مدعوم بسيولة/رفض")
            elif smc["bull_mss"]:
                struct_pts = 15.0
                reasons.append("كسر هيكل صاعد (Bullish MSS)")
            elif smc["bull_sweep"] or smc["bull_rejection"] or vp.get("near_trend_bull"):
                struct_pts = 14.0
                reasons.append("ارتداد/سيولة صاعدة عند مستوى دعم/ترند")
            else:
                reject_reasons.append("مطلوب MSS أو سحب سيولة/ارتداد صاعد")

            zone_pair = smc["bull_ob"] or smc["bull_fvg"]
            has_zone = zone_pair is not None
            has_vp = bool(vp.get("near_poc_bull"))

            if has_zone and has_vp:
                zone_vp_pts = 22.0
                reasons.append("تلاقي OB/FVG صاعد مع نقطة التحكم PoC")
            elif has_zone:
                zone_vp_pts = 15.0
                reasons.append("منطقة طلب/فجوة (OB/FVG) صاعدة")
            elif has_vp:
                zone_vp_pts = 14.0
                reasons.append("تمركز حجم قوي عند مستوى PoC")

            if adx >= self.min_adx:
                vol_pts += 7.5
                reasons.append(f"قوة اتجاه ADX جيدة ({adx:.1f})")
            else:
                reject_reasons.append(f"ADX ضعيف ({adx:.1f} < {self.min_adx:.1f})")

            if rvol >= self.min_rvol:
                vol_pts += 7.5
                reasons.append(f"حجم تداول داعم ({rvol:.2f}x)")
            else:
                reject_reasons.append(f"حجم التداول أقل من المطلوب ({rvol:.2f}x)")

            trend_counter = h4_bias == "BEARISH"
            if h4_bias == "BEARISH" and not self.allow_counter_trend:
                reject_reasons.append("ممنوع الدخول عكس الاتجاه الهابط على 4H")
        else:
            if aligned_count >= 3:
                mtf_pts = 25.0
                reasons.append("توافق كامل على D1 و4H و1H هبوطاً (3/3)")
            elif aligned_count == 2 and h4_bias == "BEARISH":
                mtf_pts = 20.0
                reasons.append("توافق قوي على 4H و1H هبوطاً (2/3)")
            elif h4_bias == "BEARISH":
                mtf_pts = 15.0
                reasons.append("توافق مع الاتجاه الهابط على 4H")
            elif h4_bias == "NEUTRAL":
                mtf_pts = 8.0
                reasons.append("اتجاه 4H محايد مع متابعة الزخم")
            else:
                reject_reasons.append("اتجاه 4H صاعد (معاكس للبيع)")

            if mom.get("bear_momentum"):
                mom_pts = 18.0
                reasons.append(f"زخم هابط نشط ({mom.get('ret_pct', 0):+.2f}%) أسفل EMA21")
            elif mom.get("below_ema21"):
                mom_pts = 11.0
                reasons.append("السعر أسفل متوسط الزخم EMA21")
            else:
                reject_reasons.append("الزخم الهابط غير مكتمل")

            if smc["bear_mss"] and (smc["bear_sweep"] or smc["bear_rejection"]):
                struct_pts = 20.0
                reasons.append("تغير هيكل هابط (MSS) مدعوم بسيولة/رفض")
            elif smc["bear_mss"]:
                struct_pts = 15.0
                reasons.append("كسر هيكل هابط (Bearish MSS)")
            elif smc["bear_sweep"] or smc["bear_rejection"] or vp.get("near_trend_bear"):
                struct_pts = 14.0
                reasons.append("ارتداد/سيولة هابطة عند مستوى مقاومة/ترند")
            else:
                reject_reasons.append("مطلوب MSS أو سحب سيولة/ارتداد هابط")

            zone_pair = smc["bear_ob"] or smc["bear_fvg"]
            has_zone = zone_pair is not None
            has_vp = bool(vp.get("near_poc_bear"))

            if has_zone and has_vp:
                zone_vp_pts = 22.0
                reasons.append("تلاقي OB/FVG هابط مع نقطة التحكم PoC")
            elif has_zone:
                zone_vp_pts = 15.0
                reasons.append("منطقة عرض/فجوة (OB/FVG) هابطة")
            elif has_vp:
                zone_vp_pts = 14.0
                reasons.append("تمركز حجم قوي عند مستوى PoC")

            if adx >= self.min_adx:
                vol_pts += 7.5
                reasons.append(f"قوة اتجاه ADX جيدة ({adx:.1f})")
            else:
                reject_reasons.append(f"ADX ضعيف ({adx:.1f} < {self.min_adx:.1f})")

            if rvol >= self.min_rvol:
                vol_pts += 7.5
                reasons.append(f"حجم تداول داعم ({rvol:.2f}x)")
            else:
                reject_reasons.append(f"حجم التداول أقل من المطلوب ({rvol:.2f}x)")

            trend_counter = h4_bias == "BULLISH"
            if h4_bias == "BULLISH" and not self.allow_counter_trend:
                reject_reasons.append("ممنوع الدخول عكس الاتجاه الصاعد على 4H")

        total_score = int(
            round(
                min(
                    max(mtf_pts + mom_pts + struct_pts + zone_vp_pts + vol_pts, 0.0),
                    100.0,
                )
            )
        )

        if zone_pair is not None:
            z_low = min(float(zone_pair[0]), float(zone_pair[1]))
            z_high = max(float(zone_pair[0]), float(zone_pair[1]))
            if abs(z_high - z_low) < (0.12 * atr_val):
                z_low = min(z_low, price - 0.12 * atr_val)
                z_high = max(z_high, price + 0.12 * atr_val)
            if abs(poc_val - ((z_low + z_high) / 2.0)) <= (1.2 * atr_val):
                z_low = min(z_low, poc_val - 0.08 * atr_val)
                z_high = max(z_high, poc_val + 0.08 * atr_val)
            entry_low = max(z_low, 1e-9)
            entry_high = max(z_high, entry_low * 1.0005)
        else:
            if is_long:
                entry_low = max(min(price - 0.20 * atr_val, poc_val), 1e-9)
                entry_high = max(price + 0.10 * atr_val, entry_low * 1.0005)
            else:
                entry_low = max(price - 0.10 * atr_val, 1e-9)
                entry_high = max(max(price + 0.20 * atr_val, poc_val), entry_low * 1.0005)

        entry_mid = (entry_low + entry_high) / 2.0
        max_sl_dist = entry_mid * (self.max_stop_pct / 100.0)

        if is_long:
            raw_sl = min(
                entry_low - (0.55 * atr_val),
                float(smc["recent_low"]) - (0.10 * atr_val),
            )
            if (entry_mid - raw_sl) > max_sl_dist:
                raw_sl = entry_mid - max_sl_dist
            stop_loss = max(min(raw_sl, entry_mid * 0.996), entry_mid * 0.85)

            risk_dist = max(entry_mid - stop_loss, entry_mid * 0.002)
            tp1 = entry_mid + (1.00 * risk_dist)
            tp2 = entry_mid + (1.80 * risk_dist)
            tp3 = entry_mid + (2.60 * risk_dist)
            tp4 = tp3
        else:
            raw_sl = max(
                entry_high + (0.55 * atr_val),
                float(smc["recent_high"]) + (0.10 * atr_val),
            )
            if (raw_sl - entry_mid) > max_sl_dist:
                raw_sl = entry_mid + max_sl_dist
            stop_loss = max(raw_sl, entry_mid * 1.004)

            risk_dist = max(stop_loss - entry_mid, entry_mid * 0.002)
            tp1 = max(entry_mid - (1.00 * risk_dist), 1e-9)
            tp2 = max(entry_mid - (1.80 * risk_dist), 1e-9)
            tp3 = max(entry_mid - (2.60 * risk_dist), 1e-9)
            tp4 = tp3

        risk_pct = (abs(entry_mid - stop_loss) / max(entry_mid, 1e-9)) * 100.0
        rr_val = round(
            abs(tp3 - entry_mid) / max(abs(entry_mid - stop_loss), 1e-9), 2
        )

        if atr_pct >= 3.5:
            window_candles = 4
        elif atr_pct >= 2.0:
            window_candles = 8
        else:
            window_candles = 14
        window_hours = round(window_candles * self._tf_hours_per_candle(tf_label), 2)
        leverage_range = "3x - 6x" if atr_pct <= 3.0 else "2x - 4x"

        if risk_pct > self.max_stop_pct:
            reject_reasons.append(f"Risk {risk_pct:.2f}% > {self.max_stop_pct:.2f}%")
        if funding_rate is not None and float(funding_rate) > self.max_funding_rate:
            reject_reasons.append(f"Funding > {self.max_funding_rate*100:.2f}%")
        if volume_24h_usd is not None and float(volume_24h_usd) < self.min_volume_24h_usd:
            reject_reasons.append("24h volume below threshold")
        if total_score < self.min_score:
            reject_reasons.append(f"Score below {self.min_score} ({total_score}/100)")

        alignment_status = (
            "ALIGNED_4H"
            if (is_long and h4_bias == "BULLISH")
            or ((not is_long) and h4_bias == "BEARISH")
            else ("COUNTER_4H" if trend_counter else "NEUTRAL_4H")
        )
        filter_path = (
            f"MTF_HYBRID[MTF:{aligned_count}/3|Mom:{int(mom_pts)}|St:{int(struct_pts)}|VPZn:{int(zone_vp_pts)}|Vol:{int(vol_pts)}]"
        )

        return {
            "direction": direction,
            "score": total_score,
            "signal_label": self._signal_label(direction, total_score, aligned_count),
            "entry_low": round(entry_low, 8),
            "entry_high": round(entry_high, 8),
            "entry_price": round(entry_mid, 8),
            "poc_price": round(poc_val, 8),
            "mtf_aligned_count": aligned_count,
            "mtf_summary": mtf.get("summary", ""),
            "entry_status": "OB_FVG_VP_ZONE" if (zone_pair is not None or has_vp) else "ATR_ZONE",
            "alignment_status": alignment_status,
            "stop_loss": round(stop_loss, 8),
            "tp1": round(tp1, 8),
            "tp2": round(tp2, 8),
            "tp3": round(tp3, 8),
            "tp4": round(tp4, 8),
            "final_target": round(tp3, 8),
            "rr_ratio_num": rr_val,
            "rr_ratio": f"1 : {rr_val:.2f}",
            "risk_pct": round(risk_pct, 2),
            "window_candles": window_candles,
            "window_hours": window_hours,
            "leverage_range": leverage_range,
            "zone_source": "OB_FVG_VP" if zone_pair is not None else ("VP_POC" if has_vp else "ATR_BAND"),
            "trend_counter": trend_counter,
            "filter_path": filter_path,
            "chase_reasons": reject_reasons,
            "reasons": reasons,
            "breakdown": {
                "MTF_Align": round(mtf_pts, 1),
                "Momentum": round(mom_pts, 1),
                "Structure": round(struct_pts, 1),
                "VP_Zone": round(zone_vp_pts, 1),
                "ADX_RVOL": round(vol_pts, 1),
            },
        }

    def _quality_tier(self, score: int) -> str:
        if score >= 85:
            return "STRONG"
        if score >= 75:
            return "GOOD"
        if score >= 65:
            return "MODERATE"
        return "WEAK"

    def calculate_risk_management(
        self,
        entry_price: float,
        stop_loss: float,
        risk_pct: Optional[float] = None,
        regime: str = "4H Neutral",
        halve_size: bool = False,
    ) -> Dict[str, Any]:
        entry = max(float(entry_price or 0.0), 1e-9)
        sl = float(stop_loss or entry * 0.98)
        dist = max(abs(entry - sl), entry * 0.001)
        risk_pct_val = (dist / entry) * 100.0

        req_risk = self.default_risk_pct if risk_pct is None else float(risk_pct)
        if req_risk > 1.0:
            req_risk = req_risk / 100.0
        eff_risk = min(max(req_risk, 0.01), self.max_risk_cap_pct)
        if halve_size:
            eff_risk = eff_risk * 0.5

        lev_txt = "3x - 6x (معتدل)" if "High Volatility" not in regime else "2x - 4x (حذر)"
        risk_cash = self.capital * eff_risk
        total_cost_factor = (
            (self.fee_rate * 2.0) + self.slippage_rate + self.funding_buffer_rate
        )
        effective_dist = dist + (entry * total_cost_factor)
        units = risk_cash / max(effective_dist, 1e-9)

        return {
            "capital": self.capital,
            "effective_risk_budget_pct": round(eff_risk * 100.0, 2),
            "risk_cash": round(risk_cash, 2),
            "risk_pct": round(risk_pct_val, 2),
            "position_size_units": round(units, 2),
            "suggested_leverage": lev_txt,
            "estimated_cost_drag_pct": round(total_cost_factor * 100.0, 3),
        }

    def evaluate_open_position(
        self,
        direction: str,
        entry_price: float,
        stop_loss: float,
        take_profits: List[float],
        current_price: float,
        candles_15m: Optional[List[Any]] = None,
    ) -> Dict[str, Any]:
        side = str(direction or "LONG").upper()
        entry = float(entry_price or 0.0)
        sl = float(stop_loss or 0.0)
        cur = float(current_price or 0.0)
        tps = list(take_profits or [])
        tp1 = float(tps[0]) if len(tps) > 0 and tps[0] is not None else 0.0
        tp2 = float(tps[1]) if len(tps) > 1 and tps[1] is not None else 0.0
        tp3 = float(tps[2]) if len(tps) > 2 and tps[2] is not None else 0.0

        if entry <= 0 or cur <= 0:
            return {
                "action": "HOLD",
                "new_stop_loss": sl,
                "r_result": 0.0,
                "message": "",
            }

        risk_per_unit = max(abs(entry - sl), entry * 0.001) if sl > 0 else entry * 0.01

        if side == "LONG":
            r_now = (cur - entry) / risk_per_unit
            if sl > 0 and cur <= sl:
                r_hit = -1.0 if sl < entry else round((sl - entry) / risk_per_unit, 2)
                return {
                    "action": "STOP_HIT",
                    "new_stop_loss": sl,
                    "r_result": r_hit,
                    "message": f"❌ تم ملامسة/كسر وقف الخسارة ({r_hit:+.2f}R) وإغلاق الصفقة.",
                }
            if tp3 > 0 and cur >= tp3:
                return {
                    "action": "TP3_REACHED",
                    "new_stop_loss": max(sl, tp1 if tp1 > 0 else entry),
                    "r_result": round(max(r_now, 2.0), 2),
                    "message": "🚀 تحقق الهدف الثالث (TP3) بالكامل!",
                }
            if tp2 > 0 and cur >= tp2:
                return {
                    "action": "TP2_REACHED",
                    "new_stop_loss": max(sl, tp1 if tp1 > 0 else entry),
                    "r_result": round(max(r_now, 1.5), 2),
                    "message": "🥇 تحقق الهدف الثاني (TP2) — يُنصح بتأمين جزء من الربح ونحو TP3.",
                }
            if tp1 > 0 and cur >= tp1:
                return {
                    "action": "TP1_REACHED",
                    "new_stop_loss": max(sl, entry),
                    "r_result": round(max(r_now, 1.0), 2),
                    "message": "🏆 تحقق الهدف الأول (TP1) — يُنصح بجني جزء من الصفقة ونقل الوقف للتعادل.",
                }
        else:
            r_now = (entry - cur) / risk_per_unit
            if sl > 0 and cur >= sl:
                r_hit = -1.0 if sl > entry else round((entry - sl) / risk_per_unit, 2)
                return {
                    "action": "STOP_HIT",
                    "new_stop_loss": sl,
                    "r_result": r_hit,
                    "message": f"❌ تم ملامسة/اختراق وقف الخسارة ({r_hit:+.2f}R) وإغلاق الصفقة.",
                }
            if tp3 > 0 and cur <= tp3:
                return {
                    "action": "TP3_REACHED",
                    "new_stop_loss": min(sl, tp1) if (sl > 0 and tp1 > 0) else entry,
                    "r_result": round(max(r_now, 2.0), 2),
                    "message": "🚀 تحقق الهدف الثالث (TP3) بالكامل!",
                }
            if tp2 > 0 and cur <= tp2:
                return {
                    "action": "TP2_REACHED",
                    "new_stop_loss": min(sl, tp1) if (sl > 0 and tp1 > 0) else entry,
                    "r_result": round(max(r_now, 1.5), 2),
                    "message": "🥇 تحقق الهدف الثاني (TP2) — يُنصح بتأمين جزء من الربح ونحو TP3.",
                }
            if tp1 > 0 and cur <= tp1:
                be_sl = entry if sl <= 0 or sl > entry else sl
                return {
                    "action": "TP1_REACHED",
                    "new_stop_loss": be_sl,
                    "r_result": round(max(r_now, 1.0), 2),
                    "message": "🏆 تحقق الهدف الأول (TP1) — يُنصح بجني جزء من الصفقة ونقل الوقف للتعادل.",
                }

        return {
            "action": "HOLD",
            "new_stop_loss": sl,
            "r_result": 0.0,
            "message": "",
        }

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
        df_daily_raw = self.prepare_dataframe(ohlcv_daily)
        df_1h_raw = self.prepare_dataframe(ohlcv_1h)
        df_15m_raw = self.prepare_dataframe(ohlcv_15m)
        df_4h_raw = self.prepare_dataframe(ohlcv_4h)

        df_daily = self._closed_df(df_daily_raw) if len(df_daily_raw) >= 5 else None
        df_1h = self._closed_df(df_1h_raw) if len(df_1h_raw) >= 6 else None
        df_4h = self._closed_df(df_4h_raw)
        df_15m = self._closed_df(df_15m_raw) if len(df_15m_raw) >= 6 else None

        if df_1h is not None and len(df_1h) >= 6:
            exec_df = df_1h
            tf_label = "1h"
        elif len(df_4h) >= 5:
            exec_df = df_4h
            tf_label = "4h"
        elif df_15m is not None and len(df_15m) >= 6:
            exec_df = df_15m
            tf_label = "15m"
        else:
            exec_df = df_4h
            tf_label = "4h"

        if len(df_4h) < 5 and len(exec_df) < 5:
            price = (
                float(df_1h_raw["close"].iloc[-1])
                if not df_1h_raw.empty
                else (
                    float(df_4h_raw["close"].iloc[-1])
                    if not df_4h_raw.empty
                    else 0.0
                )
            )
            return (
                "WAIT",
                price,
                {
                    "direction": "WAIT",
                    "score": 0,
                    "reason": "WAIT — NO TRADE (Insufficient OHLCV bars)",
                    "details": {
                        "quality": "WEAK",
                        "regime": "4H Neutral",
                        "best_candidate": "MTF-HYBRID-WAIT",
                        "diagnostics": {},
                    },
                },
            )

        if len(df_4h) < 5:
            df_4h = exec_df

        live_price = (
            float(df_15m_raw["close"].iloc[-1])
            if not df_15m_raw.empty
            else (
                float(df_1h_raw["close"].iloc[-1])
                if not df_1h_raw.empty
                else float(exec_df["close"].iloc[-1])
            )
        )
        closed_price = float(exec_df["close"].iloc[-1])

        atr_tf_s = self._calculate_atr(exec_df, 14)
        atr_tf = (
            float(atr_tf_s.iloc[-1])
            if not atr_tf_s.empty
            else max(closed_price * 0.008, 1e-8)
        )
        atr_pct_raw = (atr_tf / max(live_price, 1e-9)) * 100.0

        adx = self._calculate_adx(exec_df, 14)
        bias_4h = self._trend_4h_bias(df_4h)
        mtf_info = self._mtf_alignment_summary(df_daily, df_4h, df_1h)
        regime = self._classify_regime(
            bias_4h, mtf_info, adx, atr_pct_raw, tf_label=tf_label
        )
        smc_info = self._detect_smc_concepts(exec_df)
        mom_info = self._momentum_metrics(exec_df)
        vp_info = self._volume_profile_poc(exec_df, bins=20)

        cand_long = self._evaluate_direction(
            "LONG",
            live_price,
            atr_tf,
            adx,
            tf_label,
            smc_info,
            mom_info,
            vp_info,
            mtf_info,
            bias_4h,
            funding_rate=funding_rate,
            volume_24h_usd=volume_24h_usd,
        )
        cand_short = self._evaluate_direction(
            "SHORT",
            live_price,
            atr_tf,
            adx,
            tf_label,
            smc_info,
            mom_info,
            vp_info,
            mtf_info,
            bias_4h,
            funding_rate=funding_rate,
            volume_24h_usd=volume_24h_usd,
        )

        h4_bias = str(bias_4h.get("bias") or "NEUTRAL")
        if h4_bias == "BULLISH" and cand_long["score"] + 6 >= cand_short["score"]:
            best = cand_long
        elif mom_info.get("bull_momentum") and cand_long["score"] + 4 >= cand_short["score"]:
            best = cand_long
        else:
            best = cand_long if cand_long["score"] >= cand_short["score"] else cand_short

        chosen_dir = best["direction"]
        chosen_score = int(best["score"])
        tier = self._quality_tier(chosen_score)

        is_crypto_ok = str(asset_type or "crypto").lower() == "crypto"
        qualified = (
            is_crypto_ok
            and chosen_score >= self.min_score
            and len(best["chase_reasons"]) == 0
        )

        risk_rm = self.calculate_risk_management(
            entry_price=best["entry_price"],
            stop_loss=best["stop_loss"],
            risk_pct=self.default_risk_pct,
            regime=regime,
            halve_size=bool(best["trend_counter"]),
        )

        rvol_val = float(smc_info.get("rvol") or 1.0)
        poc_val = float(vp_info.get("poc_price") or closed_price)
        mtf_aligned = int(best.get("mtf_aligned_count") or 0)
        vol_label = f"RVOL {rvol_val:.2f}x | PoC {poc_val:.6g} | MTF {mtf_aligned}/3"
        eq_txt = f"EQH/EQL:{smc_info['ref_low']:.6g}-{smc_info['ref_high']:.6g}"
        evidence_str = (
            " | ".join(best["reasons"][:4]) if best["reasons"] else best["filter_path"]
        )

        details: Dict[str, Any] = {
            "quality": tier,
            "signal_label": best["signal_label"],
            "timeframe": tf_label,
            "entry_low": best["entry_low"],
            "entry_high": best["entry_high"],
            "entry_status": best["entry_status"],
            "alignment_status": best["alignment_status"],
            "tf_alignment": f"TF:{tf_label} | {mtf_info['summary']} | {vol_label}",
            "regime": regime,
            "volume_label": vol_label,
            "liquidity_zone_desc": eq_txt,
            "poc_price": poc_val,
            "mtf_aligned_count": mtf_aligned,
            "mtf_summary": mtf_info["summary"],
            "suggested_leverage": best["leverage_range"],
            "effective_risk_budget_pct": risk_rm["effective_risk_budget_pct"],
            "position_size_units": risk_rm["position_size_units"],
            "risk_pct": best["risk_pct"],
            "rvol": rvol_val,
            "adx": adx,
            "reasons": best["reasons"],
            "confirmation_evidence": evidence_str,
            "best_candidate": f"MTF-HYBRID-{tf_label}-{chosen_dir} ({chosen_score}% | MTF {mtf_aligned}/3)",
            "filter_path": best["filter_path"],
            "tp4": best["tp4"],
            "final_target": best["final_target"],
            "rr_ratio": best["rr_ratio"],
            "invalidation_level": best["stop_loss"],
            "window_candles": best["window_candles"],
            "window_hours": best["window_hours"],
            "time_window": f"خلال {best['window_hours']:.1f} ساعة ({best['window_candles']} شمعة {tf_label})",
            "score_breakdown": best["breakdown"],
            "news_filter": self.news_filter_status,
            "oi_status": self.oi_status,
            "diagnostics": {},
        }

        if qualified:
            reason_txt = (
                f"{best['signal_label']} ({chosen_score}%) | "
                f"MTF:{mtf_aligned}/3, Mom:{best['breakdown']['Momentum']}, "
                f"St:{best['breakdown']['Structure']}, VPZn:{best['breakdown']['VP_Zone']}"
            )
            signal_payload: Dict[str, Any] = {
                "signal_id": uuid.uuid4().hex[:16],
                "direction": chosen_dir,
                "score": chosen_score,
                "signal_label": best["signal_label"],
                "timeframe": tf_label,
                "entry_low": best["entry_low"],
                "entry_high": best["entry_high"],
                "entry_price": best["entry_price"],
                "poc_price": poc_val,
                "mtf_aligned_count": mtf_aligned,
                "mtf_summary": mtf_info["summary"],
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
                "signal_expiry": f"خلال {best['window_hours']:.1f} ساعة ({best['window_candles']} شمعة {tf_label})",
                "zone_source": best["zone_source"],
                "filter_path": best["filter_path"],
                "reasons": best["reasons"],
                "reason": reason_txt,
                "details": details,
            }
            logger.info(
                "MTF-HYBRID ACCEPTED %s score=%s/100 mtf=%s/3 path=%s stop_pct=%.2f%%",
                chosen_dir,
                chosen_score,
                mtf_aligned,
                best["filter_path"],
                best["risk_pct"],
            )
            return chosen_dir, closed_price, signal_payload

        block_note = (
            "Non-crypto asset filtered out"
            if not is_crypto_ok
            else (
                " | ".join(best["chase_reasons"])
                if best["chase_reasons"]
                else f"Score {chosen_score}/100 < {self.min_score}"
            )
        )
        wait_reason = f"WAIT — NO TRADE ({block_note} | {regime})"
        return (
            "WAIT",
            closed_price,
            {
                "direction": "WAIT",
                "score": chosen_score,
                "signal_label": best["signal_label"],
                "timeframe": tf_label,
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
                "reason": wait_reason,
                "details": details,
            },
        )
