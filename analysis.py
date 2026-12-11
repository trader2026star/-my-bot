import logging
import math
import uuid
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

logger = logging.getLogger("WhaleIntelligenceV1")


class StrategyEngine:
    """
    MY EXPERT - WHALE INTELLIGENCE V1 (Swing + Harmonic/Fib Extension)
    Multi-timeframe Swing Engine (1D + 4H + 15M):
    - Direction: 1D + 4H
    - Accumulation / Distribution: Volume + CVD
    - Liquidity Sweep & Reclaim: SSL / BSL Sweep + Close Reclaim
    - Harmonic / Fib Extension & Swing Reversal Support (1D / 4H)
    - Institutional Confirmation: Order Flow + Displacement + OI status
    - Entry: 15M BOS + Retest / FVG or Swing Zone + Entry Zone & Flow Alignment Check
    - Targets: 4 Ordered Liquidity/Harmonic Targets (TP1..TP4) with minimum 2:1 R:R
    - Protection: ATR + Structure Stop
    """

    def __init__(
        self,
        capital: float = 10000.0,
        risk_per_trade: float = 0.005,
        min_score: int = 80,
        max_stop_pct: float = 6.5,
        auto_min_score: int = 80,
        max_auto_risk_pct: float = 1.0,
    ) -> None:
        self.capital = max(float(capital or 10000.0), 100.0)
        raw_risk = float(risk_per_trade if risk_per_trade is not None else 0.005)
        if raw_risk > 1.0:
            raw_risk = raw_risk / 100.0
        self.default_risk_pct = min(max(raw_risk, 0.001), 0.01)
        self.max_risk_cap_pct = min(
            max(float(max_auto_risk_pct or 1.0), 0.1), 1.0
        )
        self.risk_per_trade = self.default_risk_pct
        self.min_score = max(int(min_score if min_score is not None else 80), 0)
        self.auto_min_score = max(
            int(auto_min_score if auto_min_score is not None else 80), 0
        )
        self.max_stop_pct = max(float(max_stop_pct or 6.5), 0.5)
        self.min_rr_ratio = 2.0

        self.fee_rate = 0.0006
        self.slippage_rate = 0.0005
        self.funding_buffer_rate = 0.0004
        self.news_filter_status = "UNAVAILABLE (No verified live news feed configured)"
        self.oi_status = "UNAVAILABLE (No verified live Open Interest feed configured)"

    # ------------------------------------------------------------------
    # DataFrame & Indicator Helpers (Closed candles only)
    # ------------------------------------------------------------------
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

    def _calculate_cvd(self, df: pd.DataFrame) -> pd.Series:
        opens = df["open"].astype(float)
        highs = df["high"].astype(float)
        lows = df["low"].astype(float)
        closes = df["close"].astype(float)
        vols = df["volume"].astype(float)

        rng = (highs - lows).replace(0.0, np.nan)
        clv = ((closes - lows) - (highs - closes)) / rng
        fallback_arr = np.where(
            closes > opens, 0.6, np.where(closes < opens, -0.6, 0.0)
        )
        fallback_series = pd.Series(fallback_arr, index=df.index, dtype=float)
        clv = clv.fillna(fallback_series).fillna(0.0)
        delta = vols * clv
        return delta.cumsum()

    # ------------------------------------------------------------------
    # Swing Structure, BOS / CHoCH / MSS & Strong High/Low
    # ------------------------------------------------------------------
    def _find_swings(
        self, df: pd.DataFrame, left: int = 2, right: int = 2
    ) -> Tuple[List[Tuple[int, float]], List[Tuple[int, float]]]:
        swing_highs: List[Tuple[int, float]] = []
        swing_lows: List[Tuple[int, float]] = []
        n = len(df)
        if n < 5:
            return swing_highs, swing_lows
        l_w = max(1, min(left, max(1, n // 4)))
        r_w = max(1, min(right, max(1, n // 4)))
        highs = df["high"].astype(float).values
        lows = df["low"].astype(float).values

        for i in range(l_w, n - r_w):
            h_win = highs[i - l_w : i + r_w + 1]
            l_win = lows[i - l_w : i + r_w + 1]
            if highs[i] >= float(np.max(h_win)) and float(np.sum(h_win == highs[i])) <= 2:
                if not swing_highs or i - swing_highs[-1][0] >= 1:
                    swing_highs.append((i, float(highs[i])))
            if lows[i] <= float(np.min(l_win)) and float(np.sum(l_win == lows[i])) <= 2:
                if not swing_lows or i - swing_lows[-1][0] >= 1:
                    swing_lows.append((i, float(lows[i])))

        if not swing_highs:
            idx_h = int(np.argmax(highs))
            swing_highs.append((idx_h, float(highs[idx_h])))
        if not swing_lows:
            idx_l = int(np.argmin(lows))
            swing_lows.append((idx_l, float(lows[idx_l])))
        return swing_highs, swing_lows

    def _analyze_structure(self, df: pd.DataFrame) -> Dict[str, Any]:
        swing_highs, swing_lows = self._find_swings(df, left=2, right=2)
        last_close = float(df["close"].iloc[-1])
        prev_close = float(df["close"].iloc[-2]) if len(df) >= 2 else last_close
        ema21 = float(self.calculate_ema(df["close"], min(21, len(df))).iloc[-1])
        ema50 = float(self.calculate_ema(df["close"], min(50, len(df))).iloc[-1])

        sh_vals = [v for _, v in swing_highs]
        sl_vals = [v for _, v in swing_lows]

        hh_hl = (
            len(sh_vals) >= 2
            and len(sl_vals) >= 2
            and sh_vals[-1] > sh_vals[-2]
            and sl_vals[-1] > sl_vals[-2]
        )
        lh_ll = (
            len(sh_vals) >= 2
            and len(sl_vals) >= 2
            and sh_vals[-1] < sh_vals[-2]
            and sl_vals[-1] < sl_vals[-2]
        )

        prev_sh = sh_vals[-1] if sh_vals else float(df["high"].max())
        prior_sh = sh_vals[-2] if len(sh_vals) >= 2 else prev_sh
        prev_sl = sl_vals[-1] if sl_vals else float(df["low"].min())
        prior_sl = sl_vals[-2] if len(sl_vals) >= 2 else prev_sl

        bos_bull = last_close > prev_sh
        bos_bear = last_close < prev_sl

        choch_bull = (lh_ll and last_close > prev_sh) or (
            prev_close <= prev_sh and last_close > prev_sh
        )
        choch_bear = (hh_hl and last_close < prev_sl) or (
            prev_close >= prev_sl and last_close < prev_sl
        )
        mss_bull = choch_bull and (last_close > prior_sh or bos_bull)
        mss_bear = choch_bear and (last_close < prior_sl or bos_bear)

        if hh_hl or bos_bull or (last_close > ema21 and ema21 >= ema50 * 0.99):
            bias = "BULL"
        elif lh_ll or bos_bear or (last_close < ema21 and ema21 <= ema50 * 1.01):
            bias = "BEAR"
        else:
            bias = "NEUTRAL"

        strong_high = max(sh_vals[-5:]) if sh_vals else float(df["high"].tail(30).max())
        strong_low = min(sl_vals[-5:]) if sl_vals else float(df["low"].tail(30).min())
        range_high = max(sh_vals[-3:]) if sh_vals else float(df["high"].tail(20).max())
        range_low = min(sl_vals[-3:]) if sl_vals else float(df["low"].tail(20).min())
        eq_zone = (range_high + range_low) / 2.0

        return {
            "bias": bias,
            "hh_hl": hh_hl,
            "lh_ll": lh_ll,
            "prev_sh": prev_sh,
            "prior_sh": prior_sh,
            "prev_sl": prev_sl,
            "prior_sl": prior_sl,
            "strong_high": strong_high,
            "strong_low": strong_low,
            "bos_bull": bos_bull,
            "bos_bear": bos_bear,
            "choch_bull": choch_bull,
            "choch_bear": choch_bear,
            "mss_bull": mss_bull,
            "mss_bear": mss_bear,
            "swing_highs": swing_highs,
            "swing_lows": swing_lows,
            "range_high": range_high,
            "range_low": range_low,
            "eq_zone": eq_zone,
            "is_discount": last_close <= eq_zone,
            "is_premium": last_close >= eq_zone,
        }

    # ------------------------------------------------------------------
    # Harmonic / Fibonacci Swing Wave Extension Analysis
    # ------------------------------------------------------------------
    def _analyze_harmonic_fib(
        self, df_4h: pd.DataFrame, df_d: Optional[pd.DataFrame], price: float
    ) -> Dict[str, Any]:
        src_df = df_d if (df_d is not None and len(df_d) >= 12) else df_4h
        highs = src_df["high"].astype(float).values
        lows = src_df["low"].astype(float).values
        closes = src_df["close"].astype(float).values
        last_c = float(closes[-1])

        recent_h = float(np.max(highs[-min(25, len(highs)) :]))
        recent_l = float(np.min(lows[-min(25, len(lows)) :]))
        leg_h = max(recent_h - recent_l, last_c * 0.02)

        fib_1618_down = max(recent_h - leg_h * 1.618, 1e-9)
        fib_2048_down = max(recent_h - leg_h * 2.048, 1e-9)
        bull_harmonic_active = bool(
            last_c <= recent_l * 1.06 and closes[-1] >= closes[-2]
        )
        bull_targets = [
            round(max(last_c * 1.08, recent_l + leg_h * 0.382), 8),
            round(max(last_c * 1.18, recent_l + leg_h * 0.618), 8),
            round(max(last_c * 1.32, recent_l + leg_h * 1.0), 8),
            round(max(last_c * 1.50, recent_h), 8),
        ]

        bear_harmonic_active = bool(
            last_c >= recent_h * 0.94 and closes[-1] <= closes[-2]
        )
        bear_targets = [
            round(max(recent_h - leg_h * 0.382, 1e-9), 8),
            round(max(recent_h - leg_h * 0.618, 1e-9), 8),
            round(max(recent_h - leg_h * 1.0, 1e-9), 8),
            round(max(recent_l, 1e-9), 8),
        ]

        return {
            "bull_harmonic_active": bull_harmonic_active,
            "bear_harmonic_active": bear_harmonic_active,
            "bull_targets": sorted(bull_targets),
            "bear_targets": sorted(bear_targets, reverse=True),
            "fib_low_ref": round(min(fib_1618_down, fib_2048_down, recent_l), 8),
            "fib_high_ref": round(recent_h, 8),
            "label": "Harmonic/Fib Swing",
        }

    # ------------------------------------------------------------------
    # Stage 3: Liquidity Sweep & Close Reclaim Detection
    # ------------------------------------------------------------------
    def _detect_liquidity(
        self, df: pd.DataFrame, struct: Dict[str, Any], atr: float
    ) -> Dict[str, Any]:
        n = len(df)
        tol = max(atr * 0.12, float(df["close"].iloc[-1]) * 0.0012)
        sh_vals = [v for _, v in struct.get("swing_highs", [])]
        sl_vals = [v for _, v in struct.get("swing_lows", [])]

        equal_highs: List[float] = []
        for i in range(len(sh_vals)):
            for j in range(i + 1, len(sh_vals)):
                if abs(sh_vals[i] - sh_vals[j]) <= tol:
                    equal_highs.append((sh_vals[i] + sh_vals[j]) / 2.0)

        equal_lows: List[float] = []
        for i in range(len(sl_vals)):
            for j in range(i + 1, len(sl_vals)):
                if abs(sl_vals[i] - sl_vals[j]) <= tol:
                    equal_lows.append((sl_vals[i] + sl_vals[j]) / 2.0)

        look_slice = df.iloc[max(0, n - 10) :]
        ssl_sweep = False
        ssl_level = float(struct.get("prev_sl", float(df["low"].min())))
        ssl_rejection = False
        ssl_reclaim = False

        bsl_sweep = False
        bsl_level = float(struct.get("prev_sh", float(df["high"].max())))
        bsl_rejection = False
        bsl_reclaim = False

        for lvl in reversed(sl_vals[-5:] if sl_vals else [ssl_level]):
            for _, row in look_slice.iterrows():
                low_v = float(row["low"])
                open_v = float(row["open"])
                close_v = float(row["close"])
                high_v = float(row["high"])
                rng = max(high_v - low_v, 1e-9)
                lower_wick = min(open_v, close_v) - low_v
                if low_v < lvl and close_v >= lvl * 0.998:
                    ssl_sweep = True
                    ssl_level = float(lvl)
                    ssl_reclaim = True
                    if lower_wick >= rng * 0.25 or close_v > open_v:
                        ssl_rejection = True
                    break
            if ssl_sweep:
                break

        for lvl in reversed(sh_vals[-5:] if sh_vals else [bsl_level]):
            for _, row in look_slice.iterrows():
                high_v = float(row["high"])
                open_v = float(row["open"])
                close_v = float(row["close"])
                low_v = float(row["low"])
                rng = max(high_v - low_v, 1e-9)
                upper_wick = high_v - max(open_v, close_v)
                if high_v > lvl and close_v <= lvl * 1.002:
                    bsl_sweep = True
                    bsl_level = float(lvl)
                    bsl_reclaim = True
                    if upper_wick >= rng * 0.25 or close_v < open_v:
                        bsl_rejection = True
                    break
            if bsl_sweep:
                break

        recent_highs = [float(x) for x in df["high"].tail(30).tolist()]
        recent_lows = [float(x) for x in df["low"].tail(30).tolist()]
        bsl_targets = sorted(
            {
                round(v, 8)
                for v in (
                    sh_vals
                    + equal_highs
                    + [struct.get("strong_high", max(recent_highs)), max(recent_highs)]
                )
                if float(v) > float(df["close"].iloc[-1])
            }
        )
        ssl_targets = sorted(
            {
                round(v, 8)
                for v in (
                    sl_vals
                    + equal_lows
                    + [struct.get("strong_low", min(recent_lows)), min(recent_lows)]
                )
                if 0 < float(v) < float(df["close"].iloc[-1])
            },
            reverse=True,
        )

        return {
            "equal_highs": equal_highs,
            "equal_lows": equal_lows,
            "bsl_pool": float(bsl_targets[-1] if bsl_targets else max(recent_highs)),
            "ssl_pool": float(ssl_targets[-1] if ssl_targets else min(recent_lows)),
            "strong_high": float(struct.get("strong_high", max(recent_highs))),
            "strong_low": float(struct.get("strong_low", min(recent_lows))),
            "bsl_targets": bsl_targets,
            "ssl_targets": ssl_targets,
            "ssl_sweep": ssl_sweep,
            "ssl_level": float(ssl_level),
            "ssl_rejection": ssl_rejection,
            "ssl_reclaim": ssl_reclaim,
            "bsl_sweep": bsl_sweep,
            "bsl_level": float(bsl_level),
            "bsl_rejection": bsl_rejection,
            "bsl_reclaim": bsl_reclaim,
        }

    # ------------------------------------------------------------------
    # Stage 4 & 5: Order Flow, Displacement, FVG & Retest Zone
    # ------------------------------------------------------------------
    def _pick_nearest_zone(
        self, zones: List[Tuple[float, float]], price: float
    ) -> Optional[Tuple[float, float]]:
        if not zones or price <= 0:
            return None
        valid = [
            (float(z[0]), float(z[1]))
            for z in zones
            if z and len(z) == 2 and float(z[1]) > float(z[0]) > 0
        ]
        if not valid:
            return None
        return min(
            valid,
            key=lambda z: abs(((z[0] + z[1]) / 2.0) - price) / max(price, 1e-9),
        )

    def _detect_order_flow(
        self, df: pd.DataFrame, struct: Dict[str, Any], atr: float
    ) -> Dict[str, Any]:
        n = len(df)
        opens = df["open"].astype(float).values
        highs = df["high"].astype(float).values
        lows = df["low"].astype(float).values
        closes = df["close"].astype(float).values
        last_close = float(closes[-1])
        bodies = np.abs(closes - opens)
        avg_body = float(np.mean(bodies[max(0, n - 20) :])) if n >= 2 else 0.0

        bull_disp = False
        bear_disp = False
        for i in range(max(1, n - 6), n):
            b_size = abs(closes[i] - opens[i])
            if closes[i] > opens[i] and (b_size >= max(avg_body * 1.35, atr * 0.75)):
                bull_disp = True
            if closes[i] < opens[i] and (b_size >= max(avg_body * 1.35, atr * 0.75)):
                bear_disp = True

        bull_obs: List[Tuple[float, float]] = []
        bear_obs: List[Tuple[float, float]] = []
        bull_fvgs: List[Tuple[float, float]] = []
        bear_fvgs: List[Tuple[float, float]] = []

        for i in range(max(1, n - 25), n):
            if closes[i] > opens[i]:
                for k in range(i - 1, max(-1, i - 6), -1):
                    if k >= 0 and closes[k] < opens[k]:
                        bull_obs.append((float(lows[k]), float(highs[k])))
                        break
            if closes[i] < opens[i]:
                for k in range(i - 1, max(-1, i - 6), -1):
                    if k >= 0 and closes[k] > opens[k]:
                        bear_obs.append((float(lows[k]), float(highs[k])))
                        break

            if i + 1 < n and i - 1 >= 0:
                if lows[i + 1] > highs[i - 1] and closes[i] > opens[i]:
                    gap_low = float(highs[i - 1])
                    gap_high = float(lows[i + 1])
                    if (gap_high - gap_low) >= atr * 0.06:
                        bull_fvgs.append((gap_low, gap_high))
                if highs[i + 1] < lows[i - 1] and closes[i] < opens[i]:
                    gap_low = float(highs[i + 1])
                    gap_high = float(lows[i - 1])
                    if (gap_high - gap_low) >= atr * 0.06:
                        bear_fvgs.append((gap_low, gap_high))

        bull_ob = self._pick_nearest_zone(bull_obs, last_close)
        bear_ob = self._pick_nearest_zone(bear_obs, last_close)
        bull_fvg = self._pick_nearest_zone(bull_fvgs, last_close)
        bear_fvg = self._pick_nearest_zone(bear_fvgs, last_close)

        retest_bull = False
        retest_bear = False
        for z in [bull_fvg, bull_ob]:
            if z and z[0] * 0.990 <= last_close <= z[1] * 1.018:
                retest_bull = True
                break
        for z in [bear_fvg, bear_ob]:
            if z and z[0] * 0.982 <= last_close <= z[1] * 1.010:
                retest_bear = True
                break

        return {
            "bull_disp": bull_disp,
            "bear_disp": bear_disp,
            "bull_ob": bull_ob,
            "bear_ob": bear_ob,
            "bull_fvg": bull_fvg,
            "bear_fvg": bear_fvg,
            "retest_bull": retest_bull,
            "retest_bear": retest_bear,
        }

    # ------------------------------------------------------------------
    # Stage 2: Volume + CVD (Accumulation / Distribution / Pressure)
    # ------------------------------------------------------------------
    def _analyze_volume_cvd(self, df: pd.DataFrame) -> Dict[str, Any]:
        n = len(df)
        closes = df["close"].astype(float)
        opens = df["open"].astype(float)
        vols = df["volume"].astype(float)
        cvd = self._calculate_cvd(df)

        win = min(20, max(1, n - 1))
        prev_vols = vols.iloc[-(win + 1) : -1] if n > win else vols.iloc[:-1]
        avg_vol_20 = (
            float(prev_vols.mean())
            if len(prev_vols) > 0 and float(prev_vols.mean()) > 0
            else max(float(vols.iloc[-1]), 1.0)
        )
        last_vol = float(vols.iloc[-1])
        rvol = last_vol / max(avg_vol_20, 1e-9)
        recent_vol_trend = (
            float(vols.iloc[-3:].mean()) / max(avg_vol_20, 1e-9) if n >= 3 else rvol
        )

        cvd_slope = float(cvd.iloc[-1] - cvd.iloc[-min(5, n)]) if n >= 2 else 0.0
        price_slope = float(closes.iloc[-1] - closes.iloc[-min(5, n)]) if n >= 2 else 0.0

        last_green = float(closes.iloc[-1]) > float(opens.iloc[-1])
        last_red = float(closes.iloc[-1]) < float(opens.iloc[-1])

        cvd_bull_aligned = cvd_slope > 0 and (price_slope >= 0 or last_green)
        cvd_bear_aligned = cvd_slope < 0 and (price_slope <= 0 or last_red)
        weak_bull_pump = price_slope > 0 and rvol < 0.70 and recent_vol_trend < 0.70

        ret_10 = (
            (float(closes.iloc[-1]) - float(closes.iloc[-min(11, n)]))
            / max(float(closes.iloc[-min(11, n)]), 1e-9)
            if n >= 2
            else 0.0
        )
        rng_10 = (
            float(df["high"].tail(10).max()) - float(df["low"].tail(10).min())
        ) / max(float(closes.iloc[-1]), 1e-9)

        if (
            abs(ret_10) <= 0.045
            and rng_10 <= 0.095
            and cvd_slope > 0
            and recent_vol_trend >= 0.90
        ):
            flow_phase = "ACCUMULATION (Vol+CVD)"
        elif (
            abs(ret_10) <= 0.045
            and rng_10 <= 0.095
            and cvd_slope < 0
            and recent_vol_trend >= 0.90
        ):
            flow_phase = "DISTRIBUTION (Vol+CVD)"
        elif cvd_slope > 0:
            flow_phase = "CVD RISING (Buy Flow)"
        elif cvd_slope < 0:
            flow_phase = "CVD FALLING (Sell Flow)"
        else:
            flow_phase = "CVD FLAT"

        if rvol >= 2.0:
            vol_label = f"RVOL {rvol:.2f}x (Spike)"
        elif rvol >= 0.85:
            vol_label = f"RVOL {rvol:.2f}x (Confirmed)"
        else:
            vol_label = f"RVOL {rvol:.2f}x (Low)"

        return {
            "rvol": round(float(rvol), 2),
            "vol_spike": rvol >= 1.6,
            "cvd_slope": cvd_slope,
            "cvd_bull_aligned": cvd_bull_aligned,
            "cvd_bear_aligned": cvd_bear_aligned,
            "real_buy_pressure": bool(cvd_slope > 0 or last_green or rvol >= 0.9),
            "real_sell_pressure": bool(cvd_slope < 0 or last_red or rvol >= 0.9),
            "weak_bull_pump": weak_bull_pump,
            "flow_phase": flow_phase,
            "vol_label": vol_label,
        }

    def _analyze_btc_context(
        self,
        df_4h: pd.DataFrame,
        df_1h: Optional[pd.DataFrame],
        btc_bullish: Optional[bool],
        btc_closes: Optional[List[float]],
    ) -> Dict[str, Any]:
        btc_4h_bias = "BULL" if (btc_bullish is not False) else "BEAR"
        btc_crash = False
        btc_strong_reversal_up = False
        valid_btc = [
            float(x) for x in (btc_closes or []) if x is not None and float(x) > 0
        ]
        if len(valid_btc) >= 6:
            c_arr = np.array(valid_btc, dtype=float)
            peak_6 = float(np.max(c_arr[-6:]))
            trough_6 = float(np.min(c_arr[-6:]))
            if (c_arr[-1] - peak_6) / max(peak_6, 1e-9) <= -0.075:
                btc_crash = True
                btc_4h_bias = "BEAR"
            if (c_arr[-1] - trough_6) / max(trough_6, 1e-9) >= 0.075 and c_arr[-1] > c_arr[-2]:
                btc_strong_reversal_up = True
                btc_4h_bias = "BULL"

        return {
            "btc_4h_bias": btc_4h_bias,
            "btc_crash": btc_crash,
            "btc_strong_reversal_up": btc_strong_reversal_up,
        }

    # ------------------------------------------------------------------
    # Stage 5: 15M BOS + Retest Confirmation (Swing Friendly)
    # ------------------------------------------------------------------
    def _check_15m_bos_retest(
        self,
        df_15m: Optional[pd.DataFrame],
        direction: str,
        of_4h: Dict[str, Any],
    ) -> Dict[str, Any]:
        if df_15m is None or len(df_15m) < 6:
            return {
                "confirmed": True,
                "bos_ok": False,
                "retest_ok": False,
                "score_pts": 6.0,
                "label": "15M:SWING_FALLBACK",
                "summary": "Swing 1D/4H mode (15M optional)",
            }
        struct_15m = self._analyze_structure(df_15m)
        of_15m = self._detect_order_flow(
            df_15m, struct_15m, float(self._calculate_atr(df_15m, 14).iloc[-1])
        )
        n = len(df_15m)
        o = df_15m["open"].astype(float).values
        c = df_15m["close"].astype(float).values
        v = df_15m["volume"].astype(float).values
        avg_v20 = (
            float(np.mean(v[max(0, n - 21) : -1]))
            if n >= 2
            else max(float(v[-1]), 1.0)
        )
        vol_ok = float(v[-1]) >= avg_v20 * 0.80

        pts = 5.0
        parts: List[str] = []

        if direction == "LONG":
            bos_ok = bool(struct_15m.get("bos_bull") or struct_15m.get("mss_bull"))
            retest_ok = bool(
                of_15m.get("retest_bull")
                or of_4h.get("retest_bull")
                or (c[-1] > o[-1] and c[-2] < o[-2] and c[-1] >= o[-2])
            )
            if bos_ok:
                pts += 4.0
                parts.append("15M_BOS")
            if retest_ok:
                pts += 4.0
                parts.append("Retest/FVG")
            if vol_ok:
                pts += 2.0
                parts.append("15M_Vol")
            confirmed = bool(bos_ok or retest_ok or of_4h.get("bull_disp") or vol_ok)
            label = f"15M:LONG_{'SWING_OK' if confirmed else 'WAIT'}"
        else:
            bos_ok = bool(struct_15m.get("bos_bear") or struct_15m.get("mss_bear"))
            retest_ok = bool(
                of_15m.get("retest_bear")
                or of_4h.get("retest_bear")
                or (c[-1] < o[-1] and c[-2] > o[-2] and c[-1] <= o[-2])
            )
            if bos_ok:
                pts += 4.0
                parts.append("15M_BOS")
            if retest_ok:
                pts += 4.0
                parts.append("Retest/FVG")
            if vol_ok:
                pts += 2.0
                parts.append("15M_Vol")
            confirmed = bool(bos_ok or retest_ok or of_4h.get("bear_disp") or vol_ok)
            label = f"15M:SHORT_{'SWING_OK' if confirmed else 'WAIT'}"

        return {
            "confirmed": confirmed,
            "bos_ok": bos_ok,
            "retest_ok": retest_ok,
            "score_pts": round(min(pts, 13.0), 2),
            "label": label,
            "summary": " + ".join(parts) if parts else "Swing Structure Active",
        }

    # ------------------------------------------------------------------
    # Regime Classification
    # ------------------------------------------------------------------
    def _classify_regime(
        self,
        df_4h: pd.DataFrame,
        struct_4h: Dict[str, Any],
        adx: float,
        atr: float,
    ) -> str:
        closes = df_4h["close"].astype(float)
        last_c = float(closes.iloc[-1])
        atr_pct = (atr / max(last_c, 1e-9)) * 100.0
        ema50 = float(self.calculate_ema(closes, min(50, len(closes))).iloc[-1])
        ema200 = float(self.calculate_ema(closes, min(200, len(closes))).iloc[-1])

        if atr_pct >= 7.5:
            return "High Volatility"
        if atr_pct <= 1.0:
            return "Low Volatility"
        if struct_4h.get("choch_bull") or struct_4h.get("choch_bear"):
            return "Trend Reversal"
        if adx >= 22.0 and last_c > ema50 and ema50 >= ema200 * 0.97:
            return "Strong Bullish Trend"
        if adx >= 22.0 and last_c < ema50 and ema50 <= ema200 * 1.03:
            return "Strong Bearish Trend"
        return "Sideways Market"

    # ------------------------------------------------------------------
    # Ordered Target Builder (TP1 -> TP4)
    # ------------------------------------------------------------------
    def _build_ordered_targets(
        self,
        is_long: bool,
        entry_mid: float,
        risk_dist: float,
        raw_candidates: List[float],
    ) -> Tuple[float, float, float, float]:
        min_step = max(risk_dist * 0.45, entry_mid * 0.004)
        if is_long:
            valid = sorted(
                {
                    float(x)
                    for x in raw_candidates
                    if x is not None and float(x) > entry_mid + (risk_dist * 0.5)
                }
            )
            tp1 = valid[0] if len(valid) >= 1 else (entry_mid + risk_dist * 1.4)
            tp2 = max(
                tp1 + min_step,
                entry_mid + risk_dist * 2.0,
                next((v for v in valid if v > tp1 + min_step), 0.0),
            )
            tp3 = max(
                tp2 + min_step,
                entry_mid + risk_dist * 2.8,
                next((v for v in valid if v > tp2 + min_step), 0.0),
            )
            tp4 = max(
                tp3 + min_step,
                entry_mid + risk_dist * 3.8,
                next((v for v in valid if v > tp3 + min_step), 0.0),
            )
            return tp1, tp2, tp3, tp4
        else:
            valid = sorted(
                {
                    float(x)
                    for x in raw_candidates
                    if x is not None and 0 < float(x) < entry_mid - (risk_dist * 0.5)
                },
                reverse=True,
            )
            tp1 = (
                valid[0]
                if len(valid) >= 1
                else max(entry_mid - risk_dist * 1.4, 1e-9)
            )
            tp2 = min(
                max(tp1 - min_step, 1e-9),
                max(entry_mid - risk_dist * 2.0, 1e-9),
            )
            cands_tp3 = [v for v in valid if v < tp2 - (min_step * 0.5)]
            tp3 = min(
                max(tp2 - min_step, 1e-9),
                max(entry_mid - risk_dist * 2.8, 1e-9),
                cands_tp3[0] if cands_tp3 else 0.0,
            )
            cands_tp4 = [v for v in valid if v < tp3 - (min_step * 0.5)]
            tp4 = min(
                max(tp3 - min_step, 1e-9),
                max(entry_mid - risk_dist * 3.8, 1e-9),
                cands_tp4[0] if cands_tp4 else 0.0,
            )
            tp1 = max(tp1, 1e-9)
            tp2 = min(max(tp2, 1e-9), tp1)
            tp3 = min(max(tp3, 1e-9), tp2)
            tp4 = min(max(tp4, 1e-9), tp3)
            return tp1, tp2, tp3, tp4

    # ------------------------------------------------------------------
    # Entry Zone Proximity & Flow Alignment Helpers
    # ------------------------------------------------------------------
    def _assess_entry_and_alignment(
        self,
        is_long: bool,
        price: float,
        entry_low: float,
        entry_high: float,
        stop_loss: float,
        d_bias: str,
        h4_bias: str,
        vol_cvd: Dict[str, Any],
    ) -> Tuple[str, str, float]:
        if is_long:
            if price <= stop_loss:
                entry_status = "EXTENDED_STOP_RISK"
            elif entry_low * 0.985 <= price <= entry_high * 1.015:
                entry_status = "IN_ZONE"
            else:
                entry_status = "PULLBACK"

            tf_aligned = (d_bias == "BULL" and h4_bias == "BULL") or (
                h4_bias == "BULL" and d_bias != "BEAR"
            )
            flow_conflict = bool(
                vol_cvd.get("cvd_slope", 0.0) < 0 and vol_cvd.get("rvol", 0.0) >= 0.85
            )
        else:
            if price >= stop_loss:
                entry_status = "EXTENDED_STOP_RISK"
            elif entry_low * 0.985 <= price <= entry_high * 1.015:
                entry_status = "IN_ZONE"
            else:
                entry_status = "PULLBACK"

            tf_aligned = (d_bias == "BEAR" and h4_bias == "BEAR") or (
                h4_bias == "BEAR" and d_bias != "BULL"
            )
            flow_conflict = bool(
                vol_cvd.get("cvd_slope", 0.0) > 0 and vol_cvd.get("rvol", 0.0) >= 0.85
            )

        if tf_aligned and not flow_conflict:
            alignment_status = "ALIGNED"
            adj = 2.0
        elif flow_conflict:
            alignment_status = "MIXED_FLOW"
            adj = -4.0
        else:
            alignment_status = "PARTIAL_ALIGN"
            adj = 0.0

        return entry_status, alignment_status, adj

    # ------------------------------------------------------------------
    # Candidate Evaluation (Whale Intelligence V1 + Harmonic Swing)
    # ------------------------------------------------------------------
    def _evaluate_direction(
        self,
        direction: str,
        price: float,
        atr: float,
        regime: str,
        struct_d: Dict[str, Any],
        struct_4h: Dict[str, Any],
        liq_4h: Dict[str, Any],
        of_4h: Dict[str, Any],
        vol_cvd: Dict[str, Any],
        btc_ctx: Dict[str, Any],
        conf_15m: Dict[str, Any],
        harm: Dict[str, Any],
    ) -> Dict[str, Any]:
        is_long = direction == "LONG"

        d_bias = struct_d.get("bias", "NEUTRAL")
        h4_bias = struct_4h.get("bias", "NEUTRAL")
        harm_active = bool(
            harm.get("bull_harmonic_active") if is_long else harm.get("bear_harmonic_active")
        )

        if is_long:
            trend_ok = (
                h4_bias in ("BULL", "NEUTRAL")
                or d_bias == "BULL"
                or struct_4h.get("choch_bull")
                or harm_active
            )
            if d_bias == "BULL" and h4_bias == "BULL":
                p_trend = 20.0
            elif h4_bias == "BULL" or d_bias == "BULL" or struct_4h.get("choch_bull"):
                p_trend = 16.0
            elif harm_active or trend_ok:
                p_trend = 13.0
            else:
                p_trend = 6.0
        else:
            trend_ok = (
                h4_bias in ("BEAR", "NEUTRAL")
                or d_bias == "BEAR"
                or struct_4h.get("choch_bear")
                or harm_active
            )
            if d_bias == "BEAR" and h4_bias == "BEAR":
                p_trend = 20.0
            elif h4_bias == "BEAR" or d_bias == "BEAR" or struct_4h.get("choch_bear"):
                p_trend = 16.0
            elif harm_active or trend_ok:
                p_trend = 13.0
            else:
                p_trend = 6.0

        if is_long:
            sweep_done = bool(
                (liq_4h.get("ssl_sweep") and liq_4h.get("ssl_reclaim")) or harm_active
            )
            rej_ok = bool(liq_4h.get("ssl_rejection") or harm_active)
            liq_lvl = float(
                liq_4h.get("ssl_level") or struct_4h.get("prev_sl") or price * 0.96
            )
        else:
            sweep_done = bool(
                (liq_4h.get("bsl_sweep") and liq_4h.get("bsl_reclaim")) or harm_active
            )
            rej_ok = bool(liq_4h.get("bsl_rejection") or harm_active)
            liq_lvl = float(
                liq_4h.get("bsl_level") or struct_4h.get("prev_sh") or price * 1.04
            )

        if sweep_done and rej_ok:
            p_liq = 22.0
        elif sweep_done:
            p_liq = 17.0
        else:
            p_liq = 9.0

        if is_long:
            flow_ok = bool(
                vol_cvd.get("cvd_bull_aligned")
                or vol_cvd.get("real_buy_pressure")
                or harm_active
            )
            p_vol_cvd = (
                20.0
                if (
                    vol_cvd.get("cvd_bull_aligned")
                    and vol_cvd.get("rvol", 0.0) >= 0.85
                )
                else (16.0 if flow_ok else 8.0)
            )
        else:
            flow_ok = bool(
                vol_cvd.get("cvd_bear_aligned")
                or vol_cvd.get("real_sell_pressure")
                or harm_active
            )
            p_vol_cvd = (
                20.0
                if (
                    vol_cvd.get("cvd_bear_aligned")
                    and vol_cvd.get("rvol", 0.0) >= 0.85
                )
                else (16.0 if flow_ok else 8.0)
            )

        if is_long:
            fvg_zone = of_4h.get("bull_fvg") or of_4h.get("bull_ob")
            disp_ok = bool(of_4h.get("bull_disp"))
            zone_src = (
                "HARMONIC_FIB+BULL_FVG"
                if (harm_active and of_4h.get("bull_fvg"))
                else (
                    "HARMONIC_FIB_SWING"
                    if harm_active
                    else (
                        "BULL_FVG+RETEST"
                        if of_4h.get("bull_fvg")
                        else ("BULL_OB+RETEST" if of_4h.get("bull_ob") else "SWING_ZONE")
                    )
                )
            )
        else:
            fvg_zone = of_4h.get("bear_fvg") or of_4h.get("bear_ob")
            disp_ok = bool(of_4h.get("bear_disp"))
            zone_src = (
                "HARMONIC_FIB+BEAR_FVG"
                if (harm_active and of_4h.get("bear_fvg"))
                else (
                    "HARMONIC_FIB_SWING"
                    if harm_active
                    else (
                        "BEAR_FVG+RETEST"
                        if of_4h.get("bear_fvg")
                        else ("BEAR_OB+RETEST" if of_4h.get("bear_ob") else "SWING_ZONE")
                    )
                )
            )

        if fvg_zone and (disp_ok or harm_active):
            p_of = 15.0
        elif fvg_zone or disp_ok or harm_active:
            p_of = 12.0
        else:
            p_of = 7.0

        p_15m = float(conf_15m.get("score_pts") or 0.0)
        if is_long:
            p_btc = (
                2.0
                if btc_ctx.get("btc_crash")
                else (10.0 if btc_ctx.get("btc_4h_bias") == "BULL" else 7.0)
            )
        else:
            p_btc = (
                2.0
                if btc_ctx.get("btc_strong_reversal_up")
                else (10.0 if btc_ctx.get("btc_4h_bias") == "BEAR" else 7.0)
            )

        if fvg_zone and len(fvg_zone) == 2 and float(fvg_zone[1]) > float(fvg_zone[0]) > 0:
            z_low, z_high = float(fvg_zone[0]), float(fvg_zone[1])
            if is_long:
                entry_low = max(z_low, price * 0.965)
                entry_high = min(max(z_high, price * 0.998), price * 1.005)
                if entry_high < entry_low:
                    entry_low, entry_high = price * 0.992, price
                entry_mid = (entry_low + entry_high) / 2.0
                stop_loss = min(liq_lvl - atr * 0.35, entry_low - atr * 0.90)
                stop_loss = min(stop_loss, entry_mid * 0.990)
            else:
                entry_low = max(min(z_low, price * 1.002), price * 0.995)
                entry_high = min(z_high, price * 1.035)
                if entry_high < entry_low:
                    entry_low, entry_high = price, price * 1.008
                entry_mid = (entry_low + entry_high) / 2.0
                stop_loss = max(liq_lvl + atr * 0.35, entry_high + atr * 0.90)
                stop_loss = max(stop_loss, entry_mid * 1.010)
        else:
            buf = max(atr * 0.45, price * 0.004)
            if is_long:
                entry_low = price - buf
                entry_high = price
                entry_mid = (entry_low + entry_high) / 2.0
                stop_loss = min(liq_lvl - atr * 0.35, entry_low - atr * 0.95)
            else:
                entry_low = price
                entry_high = price + buf
                entry_mid = (entry_low + entry_high) / 2.0
                stop_loss = max(liq_lvl + atr * 0.35, entry_high + atr * 0.95)

        entry_status, alignment_status, align_adj = self._assess_entry_and_alignment(
            is_long=is_long,
            price=price,
            entry_low=entry_low,
            entry_high=entry_high,
            stop_loss=stop_loss,
            d_bias=d_bias,
            h4_bias=h4_bias,
            vol_cvd=vol_cvd,
        )

        total_score = int(
            round(
                min(
                    max(
                        p_trend + p_liq + p_vol_cvd + p_of + p_15m + p_btc + align_adj,
                        0.0,
                    ),
                    100.0,
                )
            )
        )

        risk_dist = max(abs(entry_mid - stop_loss), entry_mid * 0.002)
        risk_pct = (risk_dist / max(entry_mid, 1e-9)) * 100.0

        if is_long:
            raw_cands = list(harm.get("bull_targets") or []) + list(
                liq_4h.get("bsl_targets") or []
            )
            raw_cands.append(liq_4h.get("strong_high"))
        else:
            raw_cands = list(harm.get("bear_targets") or []) + list(
                liq_4h.get("ssl_targets") or []
            )
            raw_cands.append(liq_4h.get("strong_low"))

        tp1, tp2, tp3, tp4 = self._build_ordered_targets(
            is_long=is_long,
            entry_mid=entry_mid,
            risk_dist=risk_dist,
            raw_candidates=raw_cands,
        )
        final_target = tp4
        tp2_rr = abs(tp2 - entry_mid) / max(risk_dist, 1e-9)

        block_reasons: List[str] = []
        if not trend_ok:
            block_reasons.append("1D/4H bias misaligned")
        if entry_status == "EXTENDED_STOP_RISK":
            block_reasons.append("Price past stop/invalidation level")
        if is_long and vol_cvd.get("weak_bull_pump"):
            block_reasons.append("Weak volume on bullish move")
        if risk_pct > self.max_stop_pct:
            block_reasons.append(
                f"Stop too wide ({risk_pct:.2f}% > {self.max_stop_pct:.2f}%)"
            )
        if tp2_rr < self.min_rr_ratio:
            block_reasons.append(f"R:R below 2:1 ({tp2_rr:.2f})")
        if total_score < self.min_score:
            block_reasons.append(f"Score below {self.min_score} ({total_score}/100)")

        return {
            "direction": direction,
            "score": total_score,
            "entry_low": round(entry_low, 8),
            "entry_high": round(entry_high, 8),
            "entry_price": round(entry_mid, 8),
            "entry_status": entry_status,
            "alignment_status": alignment_status,
            "stop_loss": round(stop_loss, 8),
            "tp1": round(tp1, 8),
            "tp2": round(tp2, 8),
            "tp3": round(tp3, 8),
            "tp4": round(tp4, 8),
            "final_target": round(final_target, 8),
            "tp2_rr": round(tp2_rr, 2),
            "risk_pct": round(risk_pct, 2),
            "zone_source": zone_src,
            "sweep_ok": sweep_done,
            "obv_aligned": flow_ok,
            "chase_reasons": block_reasons,
            "breakdown": {
                "1D_4H_Trend": p_trend,
                "Liquidity_Sweep": p_liq,
                "Vol_CVD": p_vol_cvd,
                "OrderFlow_FVG": p_of,
                "15M_Swing": p_15m,
                "BTC_Context": p_btc,
            },
        }

    def _quality_tier(self, score: int) -> str:
        if score >= 90:
            return "EXCELLENT"
        if score >= 85:
            return "STRONG"
        if score >= 80:
            return "GOOD"
        if score >= 75:
            return "SWING_READY"
        if score >= 65:
            return "WATCH"
        return "REJECTED"

    # ------------------------------------------------------------------
    # Public Risk Management & Open Position Monitoring APIs
    # ------------------------------------------------------------------
    def calculate_risk_management(
        self,
        entry_price: float,
        stop_loss: float,
        risk_pct: Optional[float] = None,
        regime: str = "Sideways Market",
    ) -> Dict[str, Any]:
        entry = max(float(entry_price or 0.0), 1e-9)
        sl = float(stop_loss or entry * 0.98)
        dist = max(abs(entry - sl), entry * 0.002)
        risk_pct_val = (dist / entry) * 100.0

        req_risk = self.default_risk_pct if risk_pct is None else float(risk_pct)
        if req_risk > 1.0:
            req_risk = req_risk / 100.0
        eff_risk = min(max(req_risk, 0.001), self.max_risk_cap_pct)

        if regime == "High Volatility":
            eff_risk = min(eff_risk, 0.005)
            lev_txt = "2x (متحفظة — تقلب مرتفع)"
        elif regime in ("Strong Bullish Trend", "Strong Bearish Trend"):
            lev_txt = "3x (معتدلة — اتجاه قوي)"
        else:
            lev_txt = "2x (معتدلة)"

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
        tp4 = float(tps[3]) if len(tps) > 3 and tps[3] is not None else tp3

        if entry <= 0 or cur <= 0:
            return {"action": "HOLD", "new_stop_loss": sl, "message": ""}

        if side == "LONG":
            if sl > 0 and cur <= sl:
                return {
                    "action": "STOP_HIT",
                    "new_stop_loss": sl,
                    "message": "❌ تم ملامسة/كسر وقف الخسارة وإبطال الصفقة.",
                }
            if tp4 > 0 and cur >= tp4:
                return {
                    "action": "TP4_REACHED",
                    "new_stop_loss": max(sl, tp3 if tp3 > 0 else entry),
                    "message": "🏆 تحقق هدف السيولة الرابع (TP4) بالكامل.",
                }
            if tp3 > 0 and cur >= tp3:
                return {
                    "action": "TP3_REACHED",
                    "new_stop_loss": max(sl, tp2 if tp2 > 0 else entry),
                    "message": "🏁 تحقق الهدف الثالث (TP3) وتأمين الوقف عند TP2.",
                }
            if tp2 > 0 and cur >= tp2:
                return {
                    "action": "TP2_REACHED",
                    "new_stop_loss": max(sl, tp1 if tp1 > 0 else entry),
                    "message": "🥈 تحقق الهدف الثاني (TP2 / 2R) وتأمين الوقف عند TP1.",
                }
            if tp1 > 0 and cur >= tp1:
                return {
                    "action": "TP1_REACHED",
                    "new_stop_loss": max(sl, entry),
                    "message": "🥇 تحقق الهدف الأول (TP1) — يُنصح بتأمين جزء من الربح ونقل الوقف إلى الدخول.",
                }
        else:
            if sl > 0 and cur >= sl:
                return {
                    "action": "STOP_HIT",
                    "new_stop_loss": sl,
                    "message": "❌ تم ملامسة/اختراق وقف الخسارة وإبطال الصفقة.",
                }
            if tp4 > 0 and cur <= tp4:
                return {
                    "action": "TP4_REACHED",
                    "new_stop_loss": min(sl, tp3)
                    if (sl > 0 and tp3 > 0)
                    else (tp3 if tp3 > 0 else entry),
                    "message": "🏆 تحقق هدف السيولة الرابع (TP4) بالكامل.",
                }
            if tp3 > 0 and cur <= tp3:
                return {
                    "action": "TP3_REACHED",
                    "new_stop_loss": min(sl, tp2)
                    if (sl > 0 and tp2 > 0)
                    else (tp2 if tp2 > 0 else entry),
                    "message": "🏁 تحقق الهدف الثالث (TP3) وتأمين الوقف عند TP2.",
                }
            if tp2 > 0 and cur <= tp2:
                trail_sl = (
                    min(sl, tp1)
                    if (sl > 0 and tp1 > 0 and sl > entry)
                    else (tp1 if tp1 > 0 else entry)
                )
                return {
                    "action": "TP2_REACHED",
                    "new_stop_loss": trail_sl,
                    "message": "🥈 تحقق الهدف الثاني (TP2 / 2R) وتأمين الوقف عند TP1.",
                }
            if tp1 > 0 and cur <= tp1:
                be_sl = entry if sl <= 0 or sl > entry else sl
                return {
                    "action": "TP1_REACHED",
                    "new_stop_loss": be_sl,
                    "message": "🥇 تحقق الهدف الأول (TP1) — يُنصح بتأمين جزء من الربح ونقل الوقف إلى الدخول.",
                }

        return {"action": "HOLD", "new_stop_loss": sl, "message": ""}

    # ------------------------------------------------------------------
    # Main Multi-Timeframe Swing Evaluation Entrypoint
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
    ) -> Tuple[str, float, Dict[str, Any]]:
        df_4h_raw = self.prepare_dataframe(ohlcv_4h)
        df_1h_raw = self.prepare_dataframe(ohlcv_1h)
        df_15m_raw = self.prepare_dataframe(ohlcv_15m)
        df_d_raw = self.prepare_dataframe(ohlcv_daily)

        df_4h = self._closed_df(df_4h_raw)
        if len(df_4h) < 8 and len(df_d_raw) >= 8:
            df_4h = self._closed_df(df_d_raw)

        df_d = self._closed_df(df_d_raw) if len(df_d_raw) >= 6 else None
        df_1h = self._closed_df(df_1h_raw) if len(df_1h_raw) >= 5 else None
        df_15m = self._closed_df(df_15m_raw) if len(df_15m_raw) >= 6 else None

        if len(df_4h) < 5:
            price = (
                float(df_4h_raw["close"].iloc[-1]) if not df_4h_raw.empty else 0.0
            )
            return (
                "WAIT",
                price,
                {
                    "direction": "WAIT",
                    "score": 0,
                    "reason": "WAIT — NO TRADE (Insufficient closed 4H OHLCV bars)",
                    "details": {
                        "quality": "REJECTED",
                        "regime": "Sideways Market",
                        "best_candidate": "WHALE-V1",
                        "diagnostics": {
                            "LONG": {
                                "1m": "NO_DATA",
                                "1w": "4H bars < 5",
                                "1d": "N/A",
                                "15m": "N/A",
                            },
                            "SHORT": {
                                "1m": "NO_DATA",
                                "1w": "4H bars < 5",
                                "1d": "N/A",
                                "15m": "N/A",
                            },
                        },
                    },
                },
            )

        price = float(df_4h["close"].iloc[-1])
        atr_series = self._calculate_atr(df_4h, 14)
        atr = (
            float(atr_series.iloc[-1])
            if not atr_series.empty
            else max(price * 0.015, 1e-8)
        )
        adx = self._calculate_adx(df_4h, 14)

        struct_d = (
            self._analyze_structure(df_d)
            if df_d is not None
            else self._analyze_structure(df_4h)
        )
        struct_4h = self._analyze_structure(df_4h)
        liq_4h = self._detect_liquidity(df_4h, struct_4h, atr)
        of_4h = self._detect_order_flow(df_4h, struct_4h, atr)
        vol_cvd = self._analyze_volume_cvd(df_4h)
        btc_ctx = self._analyze_btc_context(df_4h, df_1h, btc_bullish, btc_closes)
        harm = self._analyze_harmonic_fib(df_4h, df_d, price)
        regime = self._classify_regime(df_4h, struct_4h, adx, atr)

        conf_long_15m = self._check_15m_bos_retest(df_15m, "LONG", of_4h)
        conf_short_15m = self._check_15m_bos_retest(df_15m, "SHORT", of_4h)

        cand_long = self._evaluate_direction(
            "LONG",
            price,
            atr,
            regime,
            struct_d,
            struct_4h,
            liq_4h,
            of_4h,
            vol_cvd,
            btc_ctx,
            conf_long_15m,
            harm,
        )
        cand_short = self._evaluate_direction(
            "SHORT",
            price,
            atr,
            regime,
            struct_d,
            struct_4h,
            liq_4h,
            of_4h,
            vol_cvd,
            btc_ctx,
            conf_short_15m,
            harm,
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

        tf_align = (
            f"1D:{struct_d['bias']} | 4H:{struct_4h['bias']} | "
            f"{(conf_long_15m if chosen_dir == 'LONG' else conf_short_15m)['label']}"
        )
        liq_desc = (
            f"StrongHigh @ {liq_4h['strong_high']:.6g} | StrongLow @ {liq_4h['strong_low']:.6g} "
            f"({'Sweep+Reclaim' if best['sweep_ok'] else 'Swing'})"
        )
        risk_rm = self.calculate_risk_management(
            entry_price=best["entry_price"],
            stop_loss=best["stop_loss"],
            risk_pct=self.default_risk_pct,
            regime=regime,
        )

        evidence_parts = []
        if best["sweep_ok"]:
            evidence_parts.append("LiquiditySweep+Reclaim")
        evidence_parts.append(harm["label"])
        evidence_parts.append(vol_cvd["flow_phase"])
        evidence_parts.append(best["zone_source"])
        evidence_str = " + ".join(evidence_parts)

        diagnostics = {
            "LONG": {
                "1m": f"Regime: {regime} | ADX: {adx:.1f} | OI: {self.oi_status}",
                "1w": f"1D:{struct_d['bias']} | 4H:{struct_4h['bias']} | BTC:{btc_ctx['btc_4h_bias']}",
                "1d": f"{vol_cvd['vol_label']} | {vol_cvd['flow_phase']}",
                "15m": f"{conf_long_15m['label']} ({conf_long_15m['summary']}) | LongScore:{cand_long['score']}/100",
            },
            "SHORT": {
                "1m": f"Regime: {regime} | ADX: {adx:.1f} | OI: {self.oi_status}",
                "1w": f"1D:{struct_d['bias']} | 4H:{struct_4h['bias']} | BTC:{btc_ctx['btc_4h_bias']}",
                "1d": f"{vol_cvd['vol_label']} | {vol_cvd['flow_phase']}",
                "15m": f"{conf_short_15m['label']} ({conf_short_15m['summary']}) | ShortScore:{cand_short['score']}/100",
            },
        }

        details: Dict[str, Any] = {
            "quality": tier,
            "entry_status": best["entry_status"],
            "alignment_status": best["alignment_status"],
            "tf_alignment": tf_align,
            "regime": regime,
            "volume_label": vol_cvd["vol_label"],
            "liquidity_zone_desc": liq_desc,
            "suggested_leverage": risk_rm["suggested_leverage"],
            "effective_risk_budget_pct": risk_rm["effective_risk_budget_pct"],
            "position_size_units": risk_rm["position_size_units"],
            "risk_pct": best["risk_pct"],
            "rvol": vol_cvd["rvol"],
            "obv_aligned": best["obv_aligned"],
            "ignition_ready": bool(
                vol_cvd["vol_spike"]
                and best["sweep_ok"]
                and len(best["chase_reasons"]) == 0
            ),
            "confirmation_evidence": evidence_str,
            "best_candidate": f"WHALE-V1-{chosen_dir} ({chosen_score}/100)",
            "tp4": best["tp4"],
            "final_target": best["final_target"],
            "rr_ratio": f"1 : {best['tp2_rr']:.2f}",
            "invalidation_level": best["stop_loss"],
            "time_window": "Swing (1-7 أيام — أو إلغاء فوري عند تغير الهيكل)",
            "score_breakdown": best["breakdown"],
            "news_filter": self.news_filter_status,
            "oi_status": self.oi_status,
            "diagnostics": diagnostics,
        }

        if qualified:
            reason_txt = (
                f"WHALE-V1 {chosen_dir} [{tier}] [{best['entry_status']}/{best['alignment_status']}] in {regime} | "
                f"{best['zone_source']} | 1D/4H:{best['breakdown']['1D_4H_Trend']:.0f}/20, "
                f"Sweep:{best['breakdown']['Liquidity_Sweep']:.0f}/22, Vol/CVD:{best['breakdown']['Vol_CVD']:.0f}/20, "
                f"OF/FVG:{best['breakdown']['OrderFlow_FVG']:.0f}/15, Swing:{best['breakdown']['15M_Swing']:.0f}/13, "
                f"BTC:{best['breakdown']['BTC_Context']:.0f}/10"
            )
            signal_payload: Dict[str, Any] = {
                "signal_id": uuid.uuid4().hex[:16],
                "direction": chosen_dir,
                "score": chosen_score,
                "entry_low": best["entry_low"],
                "entry_high": best["entry_high"],
                "entry_price": best["entry_price"],
                "entry_status": best["entry_status"],
                "alignment_status": best["alignment_status"],
                "stop_loss": best["stop_loss"],
                "take_profits": [best["tp1"], best["tp2"], best["tp3"], best["tp4"]],
                "tp4": best["tp4"],
                "final_target": best["final_target"],
                "rr_ratio": f"1 : {best['tp2_rr']:.2f}",
                "invalidation_level": best["stop_loss"],
                "signal_expiry": "Swing (1-7 أيام — أو إلغاء فوري عند تغير الهيكل)",
                "zone_source": best["zone_source"],
                "reason": reason_txt,
                "details": details,
            }
            logger.info(
                "WHALE-V1 ACCEPTED %s score=%s/100 entry=%s align=%s regime=%s rvol=%.2fx rr=%.2f",
                chosen_dir,
                chosen_score,
                best["entry_status"],
                best["alignment_status"],
                regime,
                vol_cvd["rvol"],
                best["tp2_rr"],
            )
            return chosen_dir, price, signal_payload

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
        logger.debug(
            "WHALE-V1 REJECTED candidate=%s score=%s/100 reason=%s",
            best["direction"],
            chosen_score,
            block_note,
        )
        return (
            "WAIT",
            price,
            {
                "direction": "WAIT",
                "score": chosen_score,
                "reason": wait_reason,
                "details": details,
            },
        )
