import logging
import math
import uuid
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

logger = logging.getLogger("SmcProsStrategyEngine")


class StrategyEngine:
    """
    تطبيق فعلي لمفاهيم المحترفين الخمسة (SMC):
    1) قمم/قيعان متساوية (EQH / EQL) وسحب السيولة منها
    2) شمعة الرفض (ذيل طويل يوضح رفض السعر للمستوى)
    3) تغير هيكل السوق (MSS)
    4) منطقة الدخول من Order Block أو FVG
    5) حساب وقف الخسارة (SL) و3 أهداف (TP1, TP2, TP3) وقوة القرار (0-100)
    """

    def __init__(
        self,
        capital: float = 10000.0,
        risk_per_trade: float = 0.015,
        min_score: int = 60,
        max_stop_pct: float = 5.0,
        auto_min_score: int = 60,
        max_auto_risk_pct: float = 2.0,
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
        self.min_score = max(int(min_score if min_score is not None else 60), 0)
        self.auto_min_score = max(
            int(auto_min_score if auto_min_score is not None else 60), 0
        )
        self.max_stop_pct = min(max(float(max_stop_pct or 5.0), 0.3), 12.0)
        self.max_funding_rate = 0.0015
        self.min_volume_24h_usd = 20_000_000.0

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

    def _trend_4h_bias(self, df_4h: pd.DataFrame) -> Dict[str, Any]:
        closes = df_4h["close"].astype(float)
        ema50 = float(self.calculate_ema(closes, min(50, len(closes))).iloc[-1])
        ema200 = float(self.calculate_ema(closes, min(200, len(closes))).iloc[-1])
        price_4h = float(closes.iloc[-1])
        if ema50 > ema200 and price_4h >= ema200 * 0.99:
            bias = "BULLISH"
        elif ema50 < ema200 and price_4h <= ema200 * 1.01:
            bias = "BEARISH"
        else:
            bias = "NEUTRAL"
        return {"bias": bias, "ema50": ema50, "ema200": ema200}

    def _detect_smc_concepts(self, df: pd.DataFrame) -> Dict[str, Any]:
        """
        يستخرج المفاهيم الخمسة من بيانات الشموع:
        - EQH / EQL: قمم وقيعان متساوية تقريباً (ضمن هامش 0.25%)
        - Liquidity Sweep: اختراق ذيلي لـ EQH أو EQL مع إغلاق عائد داخل النطاق
        - Rejection Candle: ذيل طويل يوضح رفض السعر للمستوى
        - MSS: تغير هيكل السوق (كسر قمة محلية بعد قاع/سحب للشراء، أو كسر قاع محلي بعد قمة/سحب للبيع)
        - Order Block & FVG: منطقة دخول (Entry Zone) من آخر شمعة عكسية قبل الحركة أو فجوة القيمة العادلة (3 شموع)
        """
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

        # 1) قمم وقيعان متساوية (EQH / EQL)
        look_slice_h = highs[max(0, n - 25) : max(1, n - 2)]
        look_slice_l = lows[max(0, n - 25) : max(1, n - 2)]
        eqh_level: Optional[float] = None
        eql_level: Optional[float] = None
        eqh_found = False
        eql_found = False

        for i in range(len(look_slice_h)):
            for j in range(i + 2, len(look_slice_h)):
                h1_v, h2_v = float(look_slice_h[i]), float(look_slice_h[j])
                if h1_v > 0 and abs(h1_v - h2_v) / h1_v <= 0.0025:
                    eqh_found = True
                    eqh_level = (h1_v + h2_v) / 2.0

        for i in range(len(look_slice_l)):
            for j in range(i + 2, len(look_slice_l)):
                l1_v, l2_v = float(look_slice_l[i]), float(look_slice_l[j])
                if l1_v > 0 and abs(l1_v - l2_v) / l1_v <= 0.0025:
                    eql_found = True
                    eql_level = (l1_v + l2_v) / 2.0

        ref_high = (
            eqh_level
            if eqh_level is not None
            else (float(np.max(look_slice_h)) if len(look_slice_h) > 0 else float(highs[-1]))
        )
        ref_low = (
            eql_level
            if eql_level is not None
            else (float(np.min(look_slice_l)) if len(look_slice_l) > 0 else float(lows[-1]))
        )

        # 2) شمعة الرفض (Rejection Candle) + سحب السيولة (Liquidity Sweep) في آخر 4 شموع
        bull_rejection = False
        bear_rejection = False
        bull_sweep = False
        bear_sweep = False

        for idx in range(max(1, n - 4), n):
            rng = max(float(highs[idx]) - float(lows[idx]), 1e-9)
            body = abs(float(closes[idx]) - float(opens[idx]))
            lower_wick = min(float(opens[idx]), float(closes[idx])) - float(lows[idx])
            upper_wick = float(highs[idx]) - max(float(opens[idx]), float(closes[idx]))

            if lower_wick >= 0.45 * rng and lower_wick >= max(body * 1.2, 1e-9):
                bull_rejection = True
            if upper_wick >= 0.45 * rng and upper_wick >= max(body * 1.2, 1e-9):
                bear_rejection = True

            if float(lows[idx]) < ref_low and float(closes[idx]) > ref_low:
                bull_sweep = True
            if float(highs[idx]) > ref_high and float(closes[idx]) < ref_high:
                bear_sweep = True

        # 3) تغير هيكل السوق (MSS)
        last_close = float(closes[-1])
        prev_high_swing = float(np.max(highs[max(0, n - 8) : max(1, n - 1)]))
        prev_low_swing = float(np.min(lows[max(0, n - 8) : max(1, n - 1)]))
        bull_mss = bool(last_close > prev_high_swing)
        bear_mss = bool(last_close < prev_low_swing)

        # 4) فجوة القيمة العادلة (FVG) والأوردر بلوك (Order Block)
        bull_fvg: Optional[Tuple[float, float]] = None
        bear_fvg: Optional[Tuple[float, float]] = None
        for idx in range(max(2, n - 8), n):
            # Bullish FVG: low[idx] > high[idx-2]
            if float(lows[idx]) > float(highs[idx - 2]):
                bull_fvg = (float(highs[idx - 2]), float(lows[idx]))
            # Bearish FVG: high[idx] < low[idx-2]
            if float(highs[idx]) < float(lows[idx - 2]):
                bear_fvg = (float(highs[idx]), float(lows[idx - 2]))

        bull_ob: Optional[Tuple[float, float]] = None
        bear_ob: Optional[Tuple[float, float]] = None
        for idx in range(max(1, n - 10), n - 1):
            if float(closes[idx]) < float(opens[idx]) and float(closes[idx + 1]) > float(highs[idx]):
                bull_ob = (float(lows[idx]), float(highs[idx]))
            if float(closes[idx]) > float(opens[idx]) and float(closes[idx + 1]) < float(lows[idx]):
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
        self, bias_4h: Dict[str, Any], adx: float, atr_pct: float
    ) -> str:
        bias = str(bias_4h.get("bias") or "NEUTRAL")
        if atr_pct >= 3.5:
            return f"High Volatility ({atr_pct:.2f}% ATR)"
        if bias == "BULLISH":
            return f"4H Bullish (ADX {adx:.1f})"
        if bias == "BEARISH":
            return f"4H Bearish (ADX {adx:.1f})"
        return f"4H Range / Liquidity (ADX {adx:.1f})"

    def _signal_label(self, direction: str, score: int) -> str:
        if direction == "LONG":
            if score >= 75:
                return "إشارة شراء قوية جداً 🚀"
            if score >= 62:
                return "إشارة شراء معتدلة 🟢"
            return "إشارة شراء حذرة"
        if direction == "SHORT":
            if score >= 75:
                return "إشارة بيع قوية جداً 🔻"
            if score >= 62:
                return "إشارة بيع تصحيحية/معتدلة 🔴"
            return "إشارة بيع حذرة"
        return "انتظار - عدم اكتمال شروط SMC"

    def _evaluate_direction(
        self,
        direction: str,
        live_price: float,
        atr_tf: float,
        smc: Dict[str, Any],
        bias_4h: Dict[str, Any],
        funding_rate: Optional[float] = None,
        volume_24h_usd: Optional[float] = None,
    ) -> Dict[str, Any]:
        is_long = direction == "LONG"
        price = max(float(live_price or 0.0), 1e-9)
        atr_val = max(float(atr_tf or 0.0), price * 0.003)
        atr_pct = (atr_val / price) * 100.0
        rvol = float(smc["rvol"])
        h4_bias = str(bias_4h.get("bias") or "NEUTRAL")

        reasons: List[str] = []
        reject_reasons: List[str] = []

        # توزيع النقاط (100 نقطة) على المفاهيم الخمسة + السيولة:
        # 1) سحب السيولة من EQH/EQL (25 نقطة)
        # 2) شمعة الرفض (20 نقطة)
        # 3) تغير هيكل السوق MSS (25 نقطة)
        # 4) توفر Order Block أو FVG (20 نقطة)
        # 5) الحجم النسبي وتوافق 4H (10 نقاط)
        sweep_pts = 0.0
        rej_pts = 0.0
        mss_pts = 0.0
        zone_pts = 0.0
        ctx_pts = 0.0

        if is_long:
            if smc["bull_sweep"] and smc["eql_found"]:
                sweep_pts = 25.0
                reasons.append("سحب سيولة من قيعان متساوية (EQL Sweep)")
            elif smc["bull_sweep"]:
                sweep_pts = 20.0
                reasons.append("سحب سيولة أسفل قاع واستعادة السعر (Liquidity Sweep)")
            elif smc["eql_found"]:
                sweep_pts = 10.0
                reasons.append("وجود قيعان متساوية (EQL) كمستوى سيولة")

            if smc["bull_rejection"]:
                rej_pts = 20.0
                reasons.append("شمعة رفض صاعدة بذيل سفلي واضح (Rejection Candle)")

            if smc["bull_mss"]:
                mss_pts = 25.0
                reasons.append("تغير هيكل السوق صعوداً (Bullish MSS)")

            zone_pair = smc["bull_ob"] or smc["bull_fvg"]
            if smc["bull_ob"] and smc["bull_fvg"]:
                zone_pts = 20.0
                reasons.append("تلاقي Order Block صاعد مع فجوة قيمة عادلة (FVG)")
            elif smc["bull_ob"]:
                zone_pts = 16.0
                reasons.append("منطقة دخول على Order Block صاعد")
            elif smc["bull_fvg"]:
                zone_pts = 15.0
                reasons.append("منطقة دخول على فجوة قيمة عادلة (Bullish FVG)")

            if h4_bias == "BULLISH":
                ctx_pts += 5.0
                reasons.append("دعم اتجاه 4H الصاعد")
            trend_counter = h4_bias == "BEARISH"
        else:
            if smc["bear_sweep"] and smc["eqh_found"]:
                sweep_pts = 25.0
                reasons.append("سحب سيولة من قمم متساوية (EQH Sweep)")
            elif smc["bear_sweep"]:
                sweep_pts = 20.0
                reasons.append("سحب سيولة أعلى قمة واستعادة السعر (Liquidity Sweep)")
            elif smc["eqh_found"]:
                sweep_pts = 10.0
                reasons.append("وجود قمم متساوية (EQH) كمستوى سيولة")

            if smc["bear_rejection"]:
                rej_pts = 20.0
                reasons.append("شمعة رفض هابطة بذيل علوي واضح (Rejection Candle)")

            if smc["bear_mss"]:
                mss_pts = 25.0
                reasons.append("تغير هيكل السوق هبوطاً (Bearish MSS)")

            zone_pair = smc["bear_ob"] or smc["bear_fvg"]
            if smc["bear_ob"] and smc["bear_fvg"]:
                zone_pts = 20.0
                reasons.append("تلاقي Order Block هابط مع فجوة قيمة عادلة (FVG)")
            elif smc["bear_ob"]:
                zone_pts = 16.0
                reasons.append("منطقة دخول على Order Block هابط")
            elif smc["bear_fvg"]:
                zone_pts = 15.0
                reasons.append("منطقة دخول على فجوة قيمة عادلة (Bearish FVG)")

            if h4_bias == "BEARISH":
                ctx_pts += 5.0
                reasons.append("دعم اتجاه 4H الهابط")
            trend_counter = h4_bias == "BULLISH"

        if rvol >= 1.2:
            ctx_pts += 5.0
            reasons.append(f"حجم تداول داعم ({rvol:.2f}x)")

        total_score = int(
            round(
                min(
                    max(sweep_pts + rej_pts + mss_pts + zone_pts + ctx_pts, 0.0),
                    100.0,
                )
            )
        )

        # تحديد نطاق الدخول (Entry Zone) من OB/FVG إن وجد، وإلا حول السعر بـ ATR
        if zone_pair is not None:
            z_low = min(float(zone_pair[0]), float(zone_pair[1]))
            z_high = max(float(zone_pair[0]), float(zone_pair[1]))
            if abs(z_high - z_low) < (0.15 * atr_val):
                z_low = min(z_low, price - 0.15 * atr_val)
                z_high = max(z_high, price + 0.15 * atr_val)
            entry_low = max(z_low, 1e-9)
            entry_high = max(z_high, entry_low * 1.0005)
        else:
            if is_long:
                entry_low = max(price - 0.30 * atr_val, 1e-9)
                entry_high = max(price + 0.10 * atr_val, entry_low * 1.0005)
            else:
                entry_low = max(price - 0.10 * atr_val, 1e-9)
                entry_high = max(price + 0.30 * atr_val, entry_low * 1.0005)

        entry_mid = (entry_low + entry_high) / 2.0

        if is_long:
            raw_sl = min(
                entry_low - (0.60 * atr_val),
                float(smc["recent_low"]) - (0.15 * atr_val),
            )
            max_sl_dist = entry_mid * (self.max_stop_pct / 100.0)
            if (entry_mid - raw_sl) > max_sl_dist:
                raw_sl = entry_mid - max_sl_dist
            stop_loss = max(min(raw_sl, entry_mid * 0.995), entry_mid * 0.80)

            risk_dist = max(entry_mid - stop_loss, entry_mid * 0.002)
            tp1 = entry_mid + (1.10 * risk_dist)
            tp2 = entry_mid + (1.85 * risk_dist)
            tp3 = entry_mid + (2.65 * risk_dist)
            tp4 = tp3
        else:
            raw_sl = max(
                entry_high + (0.60 * atr_val),
                float(smc["recent_high"]) + (0.15 * atr_val),
            )
            max_sl_dist = entry_mid * (self.max_stop_pct / 100.0)
            if (raw_sl - entry_mid) > max_sl_dist:
                raw_sl = entry_mid + max_sl_dist
            stop_loss = max(raw_sl, entry_mid * 1.005)

            risk_dist = max(stop_loss - entry_mid, entry_mid * 0.002)
            tp1 = max(entry_mid - (1.10 * risk_dist), 1e-9)
            tp2 = max(entry_mid - (1.85 * risk_dist), 1e-9)
            tp3 = max(entry_mid - (2.65 * risk_dist), 1e-9)
            tp4 = tp3

        risk_pct = (abs(entry_mid - stop_loss) / max(entry_mid, 1e-9)) * 100.0
        rr_val = round(abs(tp3 - entry_mid) / max(abs(entry_mid - stop_loss), 1e-9), 2)

        if atr_pct >= 3.5:
            window_candles = 4
        elif atr_pct >= 2.0:
            window_candles = 8
        else:
            window_candles = 16
        window_hours = float(window_candles)
        leverage_range = "3x - 7x" if atr_pct <= 3.2 else "2x - 5x"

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
            if (is_long and h4_bias == "BULLISH") or ((not is_long) and h4_bias == "BEARISH")
            else ("COUNTER_4H_HALF_SIZE" if trend_counter else "NEUTRAL_4H")
        )
        filter_path = (
            f"SMC[Sweep:{int(sweep_pts)}|Rej:{int(rej_pts)}|MSS:{int(mss_pts)}|Zone:{int(zone_pts)}]"
        )

        return {
            "direction": direction,
            "score": total_score,
            "signal_label": self._signal_label(direction, total_score),
            "entry_low": round(entry_low, 8),
            "entry_high": round(entry_high, 8),
            "entry_price": round(entry_mid, 8),
            "entry_status": "OB_FVG_ZONE" if zone_pair is not None else "ATR_ZONE",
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
            "zone_source": "OB_OR_FVG" if zone_pair is not None else "ATR_BAND",
            "trend_counter": trend_counter,
            "filter_path": filter_path,
            "chase_reasons": reject_reasons,
            "reasons": reasons,
            "breakdown": {
                "Sweep_EQ": round(sweep_pts, 1),
                "Rejection": round(rej_pts, 1),
                "MSS": round(mss_pts, 1),
                "OB_FVG": round(zone_pts, 1),
                "Context": round(ctx_pts, 1),
            },
        }

    def _quality_tier(self, score: int) -> str:
        if score >= 80:
            return "STRONG"
        if score >= 70:
            return "GOOD"
        if score >= 60:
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

        lev_txt = "3x - 7x (معتدل)" if "High Volatility" not in regime else "2x - 5x (حذر)"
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
        df_1h_raw = self.prepare_dataframe(ohlcv_1h)
        df_15m_raw = self.prepare_dataframe(ohlcv_15m)
        df_4h_raw = self.prepare_dataframe(ohlcv_4h)

        df_1h = self._closed_df(df_1h_raw) if len(df_1h_raw) >= 6 else None
        df_4h = self._closed_df(df_4h_raw)
        if len(df_4h) < 5 and df_1h is not None and len(df_1h) >= 6:
            df_4h = df_1h

        df_15m = self._closed_df(df_15m_raw) if len(df_15m_raw) >= 6 else None

        if df_1h is not None and len(df_1h) >= 6:
            exec_df = df_1h
            tf_label = "1h"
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
                        "best_candidate": "SMC-5-WAIT",
                        "diagnostics": {},
                    },
                },
            )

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

        adx = self._calculate_adx(df_4h, 14)
        bias_4h = self._trend_4h_bias(df_4h)
        regime = self._classify_regime(bias_4h, adx, atr_pct_raw)
        smc_info = self._detect_smc_concepts(exec_df)

        cand_long = self._evaluate_direction(
            "LONG",
            live_price,
            atr_tf,
            smc_info,
            bias_4h,
            funding_rate=funding_rate,
            volume_24h_usd=volume_24h_usd,
        )
        cand_short = self._evaluate_direction(
            "SHORT",
            live_price,
            atr_tf,
            smc_info,
            bias_4h,
            funding_rate=funding_rate,
            volume_24h_usd=volume_24h_usd,
        )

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
        vol_label = f"RVOL {rvol_val:.2f}x"
        eq_txt = (
            f"EQH/EQL:{smc_info['ref_low']:.6g}-{smc_info['ref_high']:.6g}"
        )
        evidence_str = " | ".join(best["reasons"][:4]) if best["reasons"] else best["filter_path"]

        details: Dict[str, Any] = {
            "quality": tier,
            "signal_label": best["signal_label"],
            "timeframe": tf_label,
            "entry_low": best["entry_low"],
            "entry_high": best["entry_high"],
            "entry_status": best["entry_status"],
            "alignment_status": best["alignment_status"],
            "tf_alignment": f"TF:{tf_label} | 4H:{bias_4h['bias']} | {vol_label}",
            "regime": regime,
            "volume_label": vol_label,
            "liquidity_zone_desc": eq_txt,
            "suggested_leverage": best["leverage_range"],
            "effective_risk_budget_pct": risk_rm["effective_risk_budget_pct"],
            "position_size_units": risk_rm["position_size_units"],
            "risk_pct": best["risk_pct"],
            "rvol": rvol_val,
            "reasons": best["reasons"],
            "confirmation_evidence": evidence_str,
            "best_candidate": f"SMC-{tf_label}-{chosen_dir} ({chosen_score}%)",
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
                f"Sweep/EQ:{best['breakdown']['Sweep_EQ']}/25, Rej:{best['breakdown']['Rejection']}/20, "
                f"MSS:{best['breakdown']['MSS']}/25, OB/FVG:{best['breakdown']['OB_FVG']}/20"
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
                "SMC-5 ACCEPTED %s score=%s/100 path=%s stop_pct=%.2f%%",
                chosen_dir,
                chosen_score,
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
