import logging
import math
import uuid
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

logger = logging.getLogger("CompositePredictiveStrategyEngine")


class StrategyEngine:
    """
    محرك تحليل مركب (1H رئيسي + 4H فلتر اتجاه):
    - يحسب قوة القرار (0-100) من بيانات السوق الفعلية:
      1) الاتجاه والمتوسطات + SuperTrend (حتى 30 نقطة)
      2) الزخم RSI + MACD (حتى 25 نقطة)
      3) الحجم والسيولة النسبية RVOL (حتى 20 نقطة)
      4) الهيكل السعري والاختراق/الارتداد (حتى 25 نقطة)
    - يخرج نطاق دخول (Entry Zone)، وقف خسارة (SL)، و3 أهداف (TP1, TP2, TP3)،
      مع نسبة العائد للمخاطرة (R:R)، النافذة الزمنية، والرافعة المقترحة.
    """

    def __init__(
        self,
        capital: float = 10000.0,
        risk_per_trade: float = 0.015,
        min_score: int = 60,
        max_stop_pct: float = 4.5,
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
        self.max_stop_pct = min(max(float(max_stop_pct or 4.5), 0.3), 12.0)
        self.max_funding_rate = 0.0015  # 0.15% per 8h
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

    def _calculate_rsi(self, series: pd.Series, period: int = 14) -> pd.Series:
        s = pd.to_numeric(series, errors="coerce").astype(float)
        if len(s) < 2:
            return pd.Series([50.0] * len(s), index=s.index)
        delta = s.diff()
        gain = delta.clip(lower=0.0)
        loss = -delta.clip(upper=0.0)
        p = max(int(period or 14), 1)
        avg_gain = gain.ewm(alpha=1.0 / p, min_periods=1, adjust=False).mean()
        avg_loss = loss.ewm(alpha=1.0 / p, min_periods=1, adjust=False).mean()
        rs = avg_gain / avg_loss.replace(0.0, np.nan)
        rsi = 100.0 - (100.0 / (1.0 + rs))
        return rsi.fillna(50.0)

    def _calculate_macd(
        self, series: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9
    ) -> Tuple[pd.Series, pd.Series, pd.Series]:
        s = pd.to_numeric(series, errors="coerce").astype(float)
        macd_line = self.calculate_ema(s, fast) - self.calculate_ema(s, slow)
        signal_line = self.calculate_ema(macd_line, signal)
        hist = macd_line - signal_line
        return macd_line, signal_line, hist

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

    def _calculate_supertrend(
        self, df: pd.DataFrame, period: int = 10, multiplier: float = 3.0
    ) -> Tuple[pd.Series, pd.Series]:
        if df is None or df.empty:
            return pd.Series(dtype=float), pd.Series(dtype=int)
        high = df["high"].astype(float)
        low = df["low"].astype(float)
        close = df["close"].astype(float)
        atr = self._calculate_atr(df, period)
        hl2 = (high + low) / 2.0

        upper_basic = hl2 + (multiplier * atr)
        lower_basic = hl2 - (multiplier * atr)
        upper_band = upper_basic.copy()
        lower_band = lower_basic.copy()
        direction = pd.Series(1, index=df.index, dtype=int)

        for i in range(1, len(df)):
            if close.iloc[i - 1] <= upper_band.iloc[i - 1]:
                upper_band.iloc[i] = min(upper_basic.iloc[i], upper_band.iloc[i - 1])
            else:
                upper_band.iloc[i] = upper_basic.iloc[i]

            if close.iloc[i - 1] >= lower_band.iloc[i - 1]:
                lower_band.iloc[i] = max(lower_basic.iloc[i], lower_band.iloc[i - 1])
            else:
                lower_band.iloc[i] = lower_basic.iloc[i]

            if close.iloc[i] > upper_band.iloc[i - 1]:
                direction.iloc[i] = 1
            elif close.iloc[i] < lower_band.iloc[i - 1]:
                direction.iloc[i] = -1
            else:
                direction.iloc[i] = direction.iloc[i - 1]

        st_line = np.where(direction == 1, lower_band, upper_band)
        return pd.Series(st_line, index=df.index), direction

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
        ema20 = float(self.calculate_ema(closes, min(20, len(closes))).iloc[-1])
        price_4h = float(closes.iloc[-1])

        if ema50 > ema200 and price_4h >= ema200 * 0.99:
            bias = "BULLISH"
        elif ema50 < ema200 and price_4h <= ema200 * 1.01:
            bias = "BEARISH"
        else:
            bias = "NEUTRAL"
        return {
            "bias": bias,
            "ema50": ema50,
            "ema200": ema200,
            "ema20": ema20,
        }

    def _detect_structure_and_volume(self, df: pd.DataFrame) -> Dict[str, Any]:
        n = len(df)
        highs = df["high"].astype(float).values
        lows = df["low"].astype(float).values
        closes = df["close"].astype(float).values
        vols = df["volume"].astype(float).values

        ema7 = float(self.calculate_ema(df["close"], min(7, n)).iloc[-1])
        ema20 = float(self.calculate_ema(df["close"], min(20, n)).iloc[-1])
        ema25 = float(self.calculate_ema(df["close"], min(25, n)).iloc[-1])
        ema99 = float(
            self.calculate_ema(
                df["close"], min(99 if n >= 99 else 50, n)
            ).iloc[-1]
        )

        rsi_s = self._calculate_rsi(df["close"], 14)
        rsi_val = float(rsi_s.iloc[-1])
        prev_rsi = float(rsi_s.iloc[-2]) if n > 1 else rsi_val

        _, _, hist_s = self._calculate_macd(df["close"], 12, 26, 9)
        hist_val = float(hist_s.iloc[-1])
        prev_hist = float(hist_s.iloc[-2]) if n > 1 else hist_val

        _, st_dir_s = self._calculate_supertrend(df, period=10, multiplier=3.0)
        st_bull = bool(int(st_dir_s.iloc[-1]) == 1) if len(st_dir_s) > 0 else True

        win = min(20, max(1, n - 1))
        prev_vols = vols[-(win + 1) : -1] if n > win else vols[:-1]
        avg_vol = (
            float(np.mean(prev_vols))
            if len(prev_vols) > 0 and float(np.mean(prev_vols)) > 0
            else max(float(vols[-1]), 1.0)
        )
        rvol = float(vols[-1]) / max(avg_vol, 1e-9)

        lb = min(15, max(3, n - 2))
        ref_high = float(np.max(highs[-lb - 1 : -1])) if n > lb + 1 else float(np.max(highs))
        ref_low = float(np.min(lows[-lb - 1 : -1])) if n > lb + 1 else float(np.min(lows))
        last_close = float(closes[-1])
        prev_close = float(closes[-2]) if n > 1 else last_close

        bull_bos = bool(last_close > ref_high and prev_close <= ref_high)
        bear_bos = bool(last_close < ref_low and prev_close >= ref_low)

        sweep_low = False
        sweep_high = False
        for i in range(max(1, n - 4), n):
            if float(lows[i]) < ref_low and float(closes[i]) > ref_low:
                sweep_low = True
            if float(highs[i]) > ref_high and float(closes[i]) < ref_high:
                sweep_high = True

        recent_high = float(np.max(highs[max(0, n - 12) :]))
        recent_low = float(np.min(lows[max(0, n - 12) :]))

        return {
            "ema7": ema7,
            "ema20": ema20,
            "ema25": ema25,
            "ema99": ema99,
            "rsi": rsi_val,
            "prev_rsi": prev_rsi,
            "macd_hist": hist_val,
            "prev_macd_hist": prev_hist,
            "st_bull": st_bull,
            "rvol": round(rvol, 2),
            "vol_spike": rvol >= 1.25,
            "recent_high": recent_high,
            "recent_low": recent_low,
            "ref_high": ref_high,
            "ref_low": ref_low,
            "bull_bos": bull_bos,
            "bear_bos": bear_bos,
            "sweep_low": sweep_low,
            "sweep_high": sweep_high,
        }

    def _classify_regime(
        self, bias_4h: Dict[str, Any], adx: float, atr_pct: float
    ) -> str:
        bias = str(bias_4h.get("bias") or "NEUTRAL")
        if atr_pct >= 3.5:
            return f"High Volatility ({atr_pct:.2f}% ATR)"
        if bias == "BULLISH":
            return f"4H Bullish Trend (ADX {adx:.1f})"
        if bias == "BEARISH":
            return f"4H Bearish Trend (ADX {adx:.1f})"
        return f"4H Range / Neutral (ADX {adx:.1f})"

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
        return "انتظار - عدم وضوح الاتجاه"

    def _evaluate_direction(
        self,
        direction: str,
        live_price: float,
        atr_tf: float,
        struct_info: Dict[str, Any],
        bias_4h: Dict[str, Any],
        btc_bullish: Optional[bool],
        funding_rate: Optional[float] = None,
        volume_24h_usd: Optional[float] = None,
    ) -> Dict[str, Any]:
        is_long = direction == "LONG"
        price = max(float(live_price or 0.0), 1e-9)
        atr_val = max(float(atr_tf or 0.0), price * 0.003)
        atr_pct = (atr_val / price) * 100.0

        ema7 = float(struct_info["ema7"])
        ema25 = float(struct_info["ema25"])
        ema99 = float(struct_info["ema99"])
        rsi_val = float(struct_info["rsi"])
        prev_rsi = float(struct_info["prev_rsi"])
        hist_val = float(struct_info["macd_hist"])
        prev_hist = float(struct_info["prev_macd_hist"])
        st_bull = bool(struct_info["st_bull"])
        rvol = float(struct_info["rvol"])
        h4_bias = str(bias_4h.get("bias") or "NEUTRAL")

        reasons: List[str] = []
        reject_reasons: List[str] = []

        # 1) الاتجاه والمتوسطات وSuperTrend (حتى 30 نقطة)
        trend_pts = 0.0
        if is_long:
            if price > ema7 and ema7 >= ema25:
                trend_pts += 12.0
                reasons.append("ترتيب متوسطات صاعد (السعر > EMA7 ≥ EMA25)")
            elif price > ema25:
                trend_pts += 7.0
                reasons.append("السعر أعلى EMA25")
            if price >= ema99:
                trend_pts += 6.0
            if st_bull:
                trend_pts += 8.0
                reasons.append("SuperTrend إيجابي صاعد")
            if h4_bias == "BULLISH":
                trend_pts += 4.0
                reasons.append("توافق فريم 4H الصاعد")
            trend_aligned = h4_bias == "BULLISH"
            trend_counter = h4_bias == "BEARISH"
        else:
            if price < ema7 and ema7 <= ema25:
                trend_pts += 12.0
                reasons.append("ترتيب متوسطات هابط (السعر < EMA7 ≤ EMA25)")
            elif price < ema25:
                trend_pts += 7.0
                reasons.append("السعر أسفل EMA25")
            if price <= ema99:
                trend_pts += 6.0
            if not st_bull:
                trend_pts += 8.0
                reasons.append("SuperTrend سلبي هابط")
            if h4_bias == "BEARISH":
                trend_pts += 4.0
                reasons.append("توافق فريم 4H الهابط")
            trend_aligned = h4_bias == "BEARISH"
            trend_counter = h4_bias == "BULLISH"

        trend_pts = min(30.0, trend_pts)

        # 2) الزخم RSI + MACD (حتى 25 نقطة)
        mom_pts = 0.0
        if is_long:
            if 48.0 <= rsi_val <= 74.0 and rsi_val >= prev_rsi:
                mom_pts += 13.0
                reasons.append(f"زخم شراء صحي (RSI={rsi_val:.1f})")
            elif 35.0 <= rsi_val < 48.0 and rsi_val > prev_rsi:
                mom_pts += 8.0
                reasons.append(f"ارتداد زخم من مناطق منخفضة (RSI={rsi_val:.1f})")
            elif rsi_val > 74.0:
                mom_pts += 5.0
                reasons.append(f"زخم مرتفع/تشبع شرائي (RSI={rsi_val:.1f})")

            if hist_val > 0 and hist_val >= prev_hist:
                mom_pts += 12.0
                reasons.append("تسارع إيجابي في MACD")
            elif hist_val > prev_hist:
                mom_pts += 7.0
        else:
            if 26.0 <= rsi_val <= 52.0 and rsi_val <= prev_rsi:
                mom_pts += 13.0
                reasons.append(f"زخم بيع نشط (RSI={rsi_val:.1f})")
            elif 52.0 < rsi_val <= 68.0 and rsi_val < prev_rsi:
                mom_pts += 8.0
                reasons.append(f"تراجع زخم بعد قمة مؤقتة (RSI={rsi_val:.1f})")
            elif rsi_val < 26.0:
                mom_pts += 5.0
                reasons.append(f"زخم هابط قوي/تشبع بيعي (RSI={rsi_val:.1f})")

            if hist_val < 0 and hist_val <= prev_hist:
                mom_pts += 12.0
                reasons.append("تسارع سلبي في MACD")
            elif hist_val < prev_hist:
                mom_pts += 7.0

        mom_pts = min(25.0, mom_pts)

        # 3) السيولة والحجم النسبي RVOL (حتى 20 نقطة)
        if rvol >= 1.8:
            vol_pts = 20.0
            reasons.append(f"حجم تداول مرتفع جداً ({rvol:.2f}x)")
        elif rvol >= 1.25:
            vol_pts = 15.0
            reasons.append(f"حجم تداول داعم ({rvol:.2f}x)")
        elif rvol >= 0.85:
            vol_pts = 10.0
        else:
            vol_pts = 5.0

        # 4) الهيكل السعري والاختراق/الارتداد (حتى 25 نقطة)
        struct_pts = 10.0
        struct_tag = "TREND_PULLBACK"
        if is_long:
            if struct_info["bull_bos"]:
                struct_pts = 25.0
                struct_tag = "BULL_BOS"
                reasons.append("كسر هيكل صاعد (Bullish BOS)")
            elif struct_info["sweep_low"]:
                struct_pts = 22.0
                struct_tag = "SWEEP_RECLAIM"
                reasons.append("سحب سيولة أسفل قاع واستعادة السعر")
            elif abs(price - ema25) <= 0.75 * atr_val:
                struct_pts = 16.0
                struct_tag = "ZONE_RETEST"
                reasons.append("إعادة اختبار منطقة طلب/متوسط قريبة")
        else:
            if struct_info["bear_bos"]:
                struct_pts = 25.0
                struct_tag = "BEAR_BOS"
                reasons.append("كسر هيكل هابط (Bearish BOS)")
            elif struct_info["sweep_high"]:
                struct_pts = 22.0
                struct_tag = "SWEEP_RECLAIM"
                reasons.append("سحب سيولة أعلى قمة واستعادة السعر")
            elif abs(price - ema25) <= 0.75 * atr_val:
                struct_pts = 16.0
                struct_tag = "ZONE_RETEST"
                reasons.append("إعادة اختبار منطقة عرض/متوسط قريبة")

        # دعم بسيط لتوافق BTC
        btc_pts = 0.0
        if btc_bullish is not None:
            if (is_long and btc_bullish) or ((not is_long) and (not btc_bullish)):
                btc_pts = 2.0

        total_score = int(
            round(
                min(
                    max(trend_pts + mom_pts + vol_pts + struct_pts + btc_pts, 0.0),
                    100.0,
                )
            )
        )

        # حساب نطاق الدخول (Entry Zone)، وقف الخسارة (SL)، و3 أهداف (TP1, TP2, TP3)
        if is_long:
            entry_low = max(price - (0.30 * atr_val), 1e-9)
            entry_high = max(price + (0.15 * atr_val), entry_low * 1.0005)
            entry_mid = (entry_low + entry_high) / 2.0

            raw_sl = min(
                entry_mid - (1.35 * atr_val),
                float(struct_info["recent_low"]) - (0.15 * atr_val),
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
            entry_low = max(price - (0.15 * atr_val), 1e-9)
            entry_high = max(price + (0.30 * atr_val), entry_low * 1.0005)
            entry_mid = (entry_low + entry_high) / 2.0

            raw_sl = max(
                entry_mid + (1.35 * atr_val),
                float(struct_info["recent_high"]) + (0.15 * atr_val),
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
            if trend_aligned
            else ("COUNTER_4H_HALF_SIZE" if trend_counter else "NEUTRAL_4H")
        )
        filter_path = f"1H_COMPOSITE[{struct_tag}] -> 4H:{h4_bias} | RVOL:{rvol:.2f}x"

        return {
            "direction": direction,
            "score": total_score,
            "signal_label": self._signal_label(direction, total_score),
            "entry_low": round(entry_low, 8),
            "entry_high": round(entry_high, 8),
            "entry_price": round(entry_mid, 8),
            "entry_status": "ENTRY_ZONE_ACTIVE",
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
            "zone_source": f"COMPOSITE_1H_{struct_tag}",
            "struct_tag": struct_tag,
            "trend_aligned": trend_aligned,
            "trend_counter": trend_counter,
            "filter_path": filter_path,
            "chase_reasons": reject_reasons,
            "reasons": reasons,
            "breakdown": {
                "Trend_ST": round(trend_pts, 1),
                "Momentum": round(mom_pts, 1),
                "Volume": round(vol_pts, 1),
                "Structure": round(struct_pts, 1),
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
                        "best_candidate": "COMPOSITE-1H-WAIT",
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
        struct_info = self._detect_structure_and_volume(exec_df)

        cand_long = self._evaluate_direction(
            "LONG",
            live_price,
            atr_tf,
            struct_info,
            bias_4h,
            btc_bullish,
            funding_rate=funding_rate,
            volume_24h_usd=volume_24h_usd,
        )
        cand_short = self._evaluate_direction(
            "SHORT",
            live_price,
            atr_tf,
            struct_info,
            bias_4h,
            btc_bullish,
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

        rvol_val = float(struct_info.get("rvol") or 1.0)
        vol_label = f"RVOL {rvol_val:.2f}x"
        tf_align = (
            f"TF:{tf_label} | 4H:{bias_4h['bias']} | RSI:{struct_info['rsi']:.1f} | {vol_label}"
        )
        liq_desc = (
            f"Range [{struct_info['ref_low']:.6g} - {struct_info['ref_high']:.6g}] | "
            f"ST:{'BULL' if struct_info['st_bull'] else 'BEAR'}"
        )
        evidence_str = " | ".join(best["reasons"][:4]) if best["reasons"] else best["filter_path"]

        diagnostics = {
            "LONG": {
                "1m": f"Regime: {regime} | 4H: {bias_4h['bias']}",
                "1w": f"EMA7:{struct_info['ema7']:.6g} | EMA25:{struct_info['ema25']:.6g}",
                "1d": f"{vol_label} | RSI:{struct_info['rsi']:.1f} | MACD:{struct_info['macd_hist']:.4g}",
                "15m": f"Score:{cand_long['score']}/100 | RR:1:{cand_long['rr_ratio_num']:.2f}",
            },
            "SHORT": {
                "1m": f"Regime: {regime} | 4H: {bias_4h['bias']}",
                "1w": f"EMA7:{struct_info['ema7']:.6g} | EMA25:{struct_info['ema25']:.6g}",
                "1d": f"{vol_label} | RSI:{struct_info['rsi']:.1f} | MACD:{struct_info['macd_hist']:.4g}",
                "15m": f"Score:{cand_short['score']}/100 | RR:1:{cand_short['rr_ratio_num']:.2f}",
            },
        }

        details: Dict[str, Any] = {
            "quality": tier,
            "signal_label": best["signal_label"],
            "timeframe": tf_label,
            "entry_low": best["entry_low"],
            "entry_high": best["entry_high"],
            "entry_status": best["entry_status"],
            "alignment_status": best["alignment_status"],
            "tf_alignment": tf_align,
            "regime": regime,
            "volume_label": vol_label,
            "liquidity_zone_desc": liq_desc,
            "suggested_leverage": best["leverage_range"],
            "effective_risk_budget_pct": risk_rm["effective_risk_budget_pct"],
            "position_size_units": risk_rm["position_size_units"],
            "risk_pct": best["risk_pct"],
            "rvol": rvol_val,
            "reasons": best["reasons"],
            "confirmation_evidence": evidence_str,
            "best_candidate": f"COMPOSITE-{tf_label}-{chosen_dir} ({chosen_score}%)",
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
            "diagnostics": diagnostics,
        }

        if qualified:
            reason_txt = (
                f"{best['signal_label']} ({chosen_score}%) | "
                f"Trend/ST:{best['breakdown']['Trend_ST']}/30, Mom:{best['breakdown']['Momentum']}/25, "
                f"Vol:{best['breakdown']['Volume']}/20, Struct:{best['breakdown']['Structure']}/25"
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
                "COMPOSITE ACCEPTED %s score=%s/100 path=%s stop_pct=%.2f%%",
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
