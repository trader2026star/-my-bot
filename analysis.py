import logging
import math
import uuid
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

logger = logging.getLogger("AnalysisEngineV139")


class StrategyEngine:
    """
    MY EXPERT V139 — INSTITUTIONAL SWING TRADING ENGINE
    Multi-timeframe Smart Money / Liquidity / Structure / Harmonic / Volume / RS engine
    for BingX USDT Perpetual futures (LONG & SHORT, signal-only).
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

        self.fee_rate = 0.0006
        self.slippage_rate = 0.0005
        self.funding_buffer_rate = 0.0004
        self.news_filter_status = "UNAVAILABLE (No verified live news feed configured)"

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

    def _calculate_obv(self, df: pd.DataFrame) -> pd.Series:
        close = df["close"].astype(float)
        vol = df["volume"].astype(float)
        diff = close.diff().fillna(0.0)
        direction = np.where(diff > 0, 1.0, np.where(diff < 0, -1.0, 0.0))
        return (vol * direction).cumsum()

    # ------------------------------------------------------------------
    # Swing Structure, Strong/Weak Highs & Lows, BOS / CHoCH / MSS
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

    def _classify_strong_weak_extrema(
        self,
        df: pd.DataFrame,
        swing_highs: List[Tuple[int, float]],
        swing_lows: List[Tuple[int, float]],
    ) -> Dict[str, Any]:
        closes = df["close"].astype(float).values
        n = len(df)
        strong_high: Optional[float] = None
        weak_high: Optional[float] = None
        strong_low: Optional[float] = None
        weak_low: Optional[float] = None

        for idx, val in reversed(swing_highs):
            sub_closes = closes[idx + 1 :] if idx + 1 < n else np.array([])
            if len(sub_closes) > 0 and float(np.min(sub_closes)) < float(
                np.min(closes[max(0, idx - 3) : idx + 1])
            ):
                if strong_high is None:
                    strong_high = float(val)
            elif weak_high is None:
                weak_high = float(val)
            if strong_high is not None and weak_high is not None:
                break

        for idx, val in reversed(swing_lows):
            sub_closes = closes[idx + 1 :] if idx + 1 < n else np.array([])
            if len(sub_closes) > 0 and float(np.max(sub_closes)) > float(
                np.max(closes[max(0, idx - 3) : idx + 1])
            ):
                if strong_low is None:
                    strong_low = float(val)
            elif weak_low is None:
                weak_low = float(val)
            if strong_low is not None and weak_low is not None:
                break

        if strong_high is None and swing_highs:
            strong_high = float(max(v for _, v in swing_highs))
        if weak_low is None and swing_lows:
            weak_low = float(min(v for _, v in swing_lows))
        if strong_low is None and swing_lows:
            strong_low = float(min(v for _, v in swing_lows))
        if weak_high is None and swing_highs:
            weak_high = float(max(v for _, v in swing_highs))

        return {
            "strong_high": strong_high,
            "weak_high": weak_high,
            "strong_low": strong_low,
            "weak_low": weak_low,
        }

    def _analyze_structure(self, df: pd.DataFrame) -> Dict[str, Any]:
        swing_highs, swing_lows = self._find_swings(df, left=2, right=2)
        extrema = self._classify_strong_weak_extrema(df, swing_highs, swing_lows)
        last_close = float(df["close"].iloc[-1])
        prev_close = float(df["close"].iloc[-2]) if len(df) >= 2 else last_close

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

        if hh_hl or bos_bull:
            bias = "BULL"
        elif lh_ll or bos_bear:
            bias = "BEAR"
        else:
            bias = "NEUTRAL"

        range_high = max(sh_vals[-3:]) if sh_vals else float(df["high"].tail(20).max())
        range_low = min(sl_vals[-3:]) if sl_vals else float(df["low"].tail(20).min())
        eq_zone = (range_high + range_low) / 2.0
        is_discount = last_close <= eq_zone
        is_premium = last_close >= eq_zone

        return {
            "bias": bias,
            "hh_hl": hh_hl,
            "lh_ll": lh_ll,
            "prev_sh": prev_sh,
            "prior_sh": prior_sh,
            "prev_sl": prev_sl,
            "prior_sl": prior_sl,
            "bos_bull": bos_bull,
            "bos_bear": bos_bear,
            "choch_bull": choch_bull,
            "choch_bear": choch_bear,
            "mss_bull": mss_bull,
            "mss_bear": mss_bear,
            "swing_highs": swing_highs,
            "swing_lows": swing_lows,
            "strong_high": extrema["strong_high"],
            "weak_high": extrema["weak_high"],
            "strong_low": extrema["strong_low"],
            "weak_low": extrema["weak_low"],
            "range_high": range_high,
            "range_low": range_low,
            "eq_zone": eq_zone,
            "is_discount": is_discount,
            "is_premium": is_premium,
        }

    # ------------------------------------------------------------------
    # Harmonic Pattern Detector (Butterfly / Gartley / Bat / Crab + PRZ)
    # ------------------------------------------------------------------
    def _detect_harmonic_pattern(
        self,
        swing_highs: List[Tuple[int, float]],
        swing_lows: List[Tuple[int, float]],
        price: float,
    ) -> Dict[str, Any]:
        points: List[Tuple[int, float, str]] = []
        for idx, val in swing_highs:
            points.append((idx, val, "H"))
        for idx, val in swing_lows:
            points.append((idx, val, "L"))
        points.sort(key=lambda x: x[0])

        alternating: List[Tuple[int, float, str]] = []
        for pt in points:
            if not alternating or alternating[-1][2] != pt[2]:
                alternating.append(pt)
            else:
                prev_idx, prev_val, kind = alternating[-1]
                if kind == "H" and pt[1] >= prev_val:
                    alternating[-1] = pt
                elif kind == "L" and pt[1] <= prev_val:
                    alternating[-1] = pt

        if len(alternating) < 4 or price <= 0:
            return {"detected": False, "pattern": "NONE", "direction": "NONE", "prz_d": None}

        p_vals = [p[1] for p in alternating[-4:]]
        x, a, b, c = p_vals[0], p_vals[1], p_vals[2], p_vals[3]
        xa = abs(a - x)
        ab = abs(b - a)
        bc = abs(c - b)
        if xa <= 1e-9 or ab <= 1e-9 or bc <= 1e-9:
            return {"detected": False, "pattern": "NONE", "direction": "NONE", "prz_d": None}

        ab_xa = ab / xa
        bc_ab = bc / ab

        # Bullish structure: X(Low) -> A(High) -> B(Low) -> C(High) -> D(Low)
        if x < a and b < a and c > b:
            d_butterfly = a - xa * 1.272
            d_crab = a - xa * 1.618
            d_gartley = a - xa * 0.786
            d_bat = a - xa * 0.886

            candidates = [
                ("BULL_BUTTERFLY", d_butterfly, 0.25),
                ("BULL_CRAB", d_crab, 0.30),
                ("BULL_GARTLEY", d_gartley, 0.18),
                ("BULL_BAT", d_bat, 0.18),
            ]
            for name, d_lvl, tol_pct in candidates:
                if d_lvl > 0 and abs(price - d_lvl) / max(price, 1e-9) <= tol_pct:
                    return {
                        "detected": True,
                        "pattern": name,
                        "direction": "LONG",
                        "prz_d": round(d_lvl, 8),
                        "ab_xa": round(ab_xa, 3),
                        "bc_ab": round(bc_ab, 3),
                    }

        # Bearish structure: X(High) -> A(Low) -> B(High) -> C(Low) -> D(High)
        if x > a and b > a and c < b:
            d_butterfly = a + xa * 1.272
            d_crab = a + xa * 1.618
            d_gartley = a + xa * 0.786
            d_bat = a + xa * 0.886

            candidates = [
                ("BEAR_BUTTERFLY", d_butterfly, 0.25),
                ("BEAR_CRAB", d_crab, 0.30),
                ("BEAR_GARTLEY", d_gartley, 0.18),
                ("BEAR_BAT", d_bat, 0.18),
            ]
            for name, d_lvl, tol_pct in candidates:
                if d_lvl > 0 and abs(price - d_lvl) / max(price, 1e-9) <= tol_pct:
                    return {
                        "detected": True,
                        "pattern": name,
                        "direction": "SHORT",
                        "prz_d": round(d_lvl, 8),
                        "ab_xa": round(ab_xa, 3),
                        "bc_ab": round(bc_ab, 3),
                    }

        return {"detected": False, "pattern": "NONE", "direction": "NONE", "prz_d": None}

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

        look_slice = df.iloc[max(0, n - 8) :]
        ssl_sweep = False
        ssl_level = struct.get("weak_low") or struct.get(
            "prev_sl", float(df["low"].min())
        )
        ssl_rejection = False
        ssl_reclaim = False

        bsl_sweep = False
        bsl_level = struct.get("weak_high") or struct.get(
            "prev_sh", float(df["high"].max())
        )
        bsl_rejection = False
        bsl_reclaim = False

        for lvl in reversed(sl_vals[-4:] if sl_vals else [ssl_level]):
            for _, row in look_slice.iterrows():
                low_v = float(row["low"])
                open_v = float(row["open"])
                close_v = float(row["close"])
                high_v = float(row["high"])
                rng = max(high_v - low_v, 1e-9)
                lower_wick = min(open_v, close_v) - low_v
                if low_v < lvl and close_v > lvl:
                    ssl_sweep = True
                    ssl_level = float(lvl)
                    ssl_reclaim = True
                    if lower_wick >= rng * 0.35 or close_v > open_v:
                        ssl_rejection = True
                    break
            if ssl_sweep:
                break

        for lvl in reversed(sh_vals[-4:] if sh_vals else [bsl_level]):
            for _, row in look_slice.iterrows():
                high_v = float(row["high"])
                open_v = float(row["open"])
                close_v = float(row["close"])
                low_v = float(row["low"])
                rng = max(high_v - low_v, 1e-9)
                upper_wick = high_v - max(open_v, close_v)
                if high_v > lvl and close_v < lvl:
                    bsl_sweep = True
                    bsl_level = float(lvl)
                    bsl_reclaim = True
                    if upper_wick >= rng * 0.35 or close_v < open_v:
                        bsl_rejection = True
                    break
            if bsl_sweep:
                break

        last_row = df.iloc[-1]
        l_open, l_high, l_low, l_close = (
            float(last_row["open"]),
            float(last_row["high"]),
            float(last_row["low"]),
            float(last_row["close"]),
        )
        l_rng = max(l_high - l_low, 1e-9)
        if not ssl_sweep and l_low < ssl_level and l_close > ssl_level:
            ssl_sweep = True
            ssl_reclaim = True
            if (min(l_open, l_close) - l_low) >= l_rng * 0.30 or l_close > l_open:
                ssl_rejection = True

        if not bsl_sweep and l_high > bsl_level and l_close < bsl_level:
            bsl_sweep = True
            bsl_reclaim = True
            if (l_high - max(l_open, l_close)) >= l_rng * 0.30 or l_close < l_open:
                bsl_rejection = True

        strong_h = struct.get("strong_high")
        strong_l = struct.get("strong_low")

        bsl_pool = max(
            equal_highs[-1] if equal_highs else float(bsl_level),
            float(strong_h) if strong_h else float(df["high"].tail(20).max()),
        )
        ssl_pool = min(
            equal_lows[-1] if equal_lows else float(ssl_level),
            float(strong_l) if strong_l else float(df["low"].tail(20).min()),
        )

        return {
            "equal_highs": equal_highs,
            "equal_lows": equal_lows,
            "bsl_pool": float(bsl_pool),
            "ssl_pool": float(ssl_pool),
            "strong_high": float(strong_h) if strong_h else None,
            "strong_low": float(strong_l) if strong_l else None,
            "ssl_sweep": ssl_sweep,
            "ssl_level": float(ssl_level),
            "ssl_rejection": ssl_rejection,
            "ssl_reclaim": ssl_reclaim,
            "bsl_sweep": bsl_sweep,
            "bsl_level": float(bsl_level),
            "bsl_rejection": bsl_rejection,
            "bsl_reclaim": bsl_reclaim,
            "failed_breakout_short": bsl_sweep and bsl_reclaim,
            "failed_breakout_long": ssl_sweep and ssl_reclaim,
            "stop_hunt_bull": ssl_sweep and (ssl_rejection or struct.get("choch_bull")),
            "stop_hunt_bear": bsl_sweep and (bsl_rejection or struct.get("choch_bear")),
        }

    # ------------------------------------------------------------------
    # SMC / ICT Order Flow: OB, FVG, Imbalance, Displacement, Breaker, Mitigation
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
        disp_idx = max(0, n - 1)
        for i in range(max(1, n - 6), n):
            b_size = abs(closes[i] - opens[i])
            if closes[i] > opens[i] and (b_size >= max(avg_body * 1.5, atr * 0.9)):
                bull_disp = True
                disp_idx = i
            if closes[i] < opens[i] and (b_size >= max(avg_body * 1.5, atr * 0.9)):
                bear_disp = True
                disp_idx = i

        bull_obs: List[Tuple[float, float]] = []
        bear_obs: List[Tuple[float, float]] = []
        bull_fvgs: List[Tuple[float, float]] = []
        bear_fvgs: List[Tuple[float, float]] = []
        imbalance_zones: List[Tuple[float, float, str]] = []

        start_scan = max(1, n - 25)
        for i in range(start_scan, n):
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
                    if (gap_high - gap_low) >= atr * 0.08:
                        bull_fvgs.append((gap_low, gap_high))
                        imbalance_zones.append((gap_low, gap_high, "BULL_FVG"))
                if highs[i + 1] < lows[i - 1] and closes[i] < opens[i]:
                    gap_low = float(highs[i + 1])
                    gap_high = float(lows[i - 1])
                    if (gap_high - gap_low) >= atr * 0.08:
                        bear_fvgs.append((gap_low, gap_high))
                        imbalance_zones.append((gap_low, gap_high, "BEAR_FVG"))

        bull_ob = self._pick_nearest_zone(bull_obs, last_close)
        bear_ob = self._pick_nearest_zone(bear_obs, last_close)
        bull_fvg = self._pick_nearest_zone(bull_fvgs, last_close)
        bear_fvg = self._pick_nearest_zone(bear_fvgs, last_close)

        breaker_bull: Optional[Tuple[float, float]] = None
        breaker_bear: Optional[Tuple[float, float]] = None
        mitigation_bull: Optional[Tuple[float, float]] = None
        mitigation_bear: Optional[Tuple[float, float]] = None

        if bear_ob and last_close > bear_ob[1]:
            breaker_bull = bear_ob
        if bull_ob and last_close < bull_ob[0]:
            breaker_bear = bull_ob

        if bull_ob and bull_ob[0] <= last_close <= bull_ob[1] * 1.015:
            mitigation_bull = bull_ob
        if bear_ob and bear_ob[0] * 0.985 <= last_close <= bear_ob[1]:
            mitigation_bear = bear_ob

        return {
            "bull_disp": bull_disp,
            "bear_disp": bear_disp,
            "disp_idx": disp_idx,
            "bull_ob": bull_ob,
            "bear_ob": bear_ob,
            "bull_fvg": bull_fvg,
            "bear_fvg": bear_fvg,
            "imbalance_zones": imbalance_zones,
            "breaker_bull": breaker_bull,
            "breaker_bear": breaker_bear,
            "mitigation_bull": mitigation_bull,
            "mitigation_bear": mitigation_bear,
        }

    # ------------------------------------------------------------------
    # Volume, OBV, Accumulation/Distribution & Relative Strength Engine
    # ------------------------------------------------------------------
    def _analyze_volume_intelligence(self, df: pd.DataFrame) -> Dict[str, Any]:
        n = len(df)
        closes = df["close"].astype(float)
        vols = df["volume"].astype(float)
        obv = self._calculate_obv(df)

        win = min(20, max(1, n - 1))
        prev_vols = vols.iloc[-(win + 1) : -1] if n > win else vols.iloc[:-1]
        avg_vol_20 = (
            float(prev_vols.mean())
            if len(prev_vols) > 0 and float(prev_vols.mean()) > 0
            else max(float(vols.iloc[-1]), 1.0)
        )
        last_vol = float(vols.iloc[-1])
        rvol = last_vol / max(avg_vol_20, 1e-9)

        vol_spike = rvol >= 1.80
        recent_vol_trend = (
            float(vols.iloc[-3:].mean()) / max(avg_vol_20, 1e-9) if n >= 3 else rvol
        )

        obv_slope = float(obv.iloc[-1] - obv.iloc[-min(5, n)]) if n >= 2 else 0.0
        price_slope = float(closes.iloc[-1] - closes.iloc[-min(5, n)]) if n >= 2 else 0.0

        obv_bull_aligned = obv_slope > 0 and price_slope >= 0
        obv_bear_aligned = obv_slope < 0 and price_slope <= 0

        bear_vol_divergence = price_slope > 0 and obv_slope < 0
        bull_vol_divergence = price_slope < 0 and obv_slope > 0
        weak_bull_pump = price_slope > 0 and rvol < 0.85 and recent_vol_trend < 0.85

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
            abs(ret_10) <= 0.035
            and rng_10 <= 0.08
            and obv_slope > 0
            and recent_vol_trend >= 1.05
        ):
            flow_phase = "ACCUMULATION"
        elif (
            abs(ret_10) <= 0.035
            and rng_10 <= 0.08
            and obv_slope < 0
            and recent_vol_trend >= 1.05
        ):
            flow_phase = "DISTRIBUTION"
        elif obv_slope > 0:
            flow_phase = "OBV RISING"
        elif obv_slope < 0:
            flow_phase = "OBV FALLING"
        else:
            flow_phase = "OBV FLAT"

        if rvol >= 2.0:
            vol_label = f"RVOL {rvol:.2f}x (Spike)"
        elif rvol >= 1.0:
            vol_label = f"RVOL {rvol:.2f}x (Confirmed)"
        else:
            vol_label = f"RVOL {rvol:.2f}x (Low)"

        return {
            "rvol": round(float(rvol), 2),
            "avg_vol_20": avg_vol_20,
            "vol_spike": vol_spike,
            "recent_vol_trend": round(float(recent_vol_trend), 2),
            "obv_slope": obv_slope,
            "obv_bull_aligned": obv_bull_aligned,
            "obv_bear_aligned": obv_bear_aligned,
            "bear_vol_divergence": bear_vol_divergence,
            "bull_vol_divergence": bull_vol_divergence,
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
        btc_1h_bias = btc_4h_bias
        btc_drop_pct = 0.0
        btc_surge_pct = 0.0
        btc_crash = False
        btc_strong_reversal_up = False

        valid_btc = [
            float(x) for x in (btc_closes or []) if x is not None and float(x) > 0
        ]
        if len(valid_btc) >= 6:
            c_arr = np.array(valid_btc, dtype=float)
            peak_6 = float(np.max(c_arr[-6:]))
            trough_6 = float(np.min(c_arr[-6:]))
            btc_drop_pct = (c_arr[-1] - peak_6) / max(peak_6, 1e-9)
            btc_surge_pct = (c_arr[-1] - trough_6) / max(trough_6, 1e-9)
            if btc_drop_pct <= -0.06:
                btc_crash = True
                btc_4h_bias = "BEAR"
            if btc_surge_pct >= 0.06 and c_arr[-1] > c_arr[-2] > c_arr[-3]:
                btc_strong_reversal_up = True
                btc_4h_bias = "BULL"

        if df_1h is not None and len(df_1h) >= 6:
            s_1h = self._analyze_structure(df_1h)
            btc_1h_bias = s_1h.get("bias", btc_4h_bias)

        corr = 0.5
        asset_ret = 0.0
        btc_ret = 0.0
        n = len(df_4h)
        if n >= 7 and len(valid_btc) >= 7:
            look = min(6, n - 1, len(valid_btc) - 1)
            a_closes = df_4h["close"].astype(float).iloc[-(look + 1) :].values
            b_closes = np.array(valid_btc[-(look + 1) :], dtype=float)
            if np.all(a_closes > 0) and np.all(b_closes > 0):
                asset_ret = float((a_closes[-1] / a_closes[0]) - 1.0)
                btc_ret = float((b_closes[-1] / b_closes[0]) - 1.0)
                a_rets = np.diff(a_closes) / np.maximum(a_closes[:-1], 1e-9)
                b_rets = np.diff(b_closes) / np.maximum(b_closes[:-1], 1e-9)
                denom = float(np.std(a_rets) * np.std(b_rets))
                if denom > 1e-12 and len(a_rets) >= 3:
                    corr_val = float(np.corrcoef(a_rets, b_rets)[0, 1])
                    if not math.isnan(corr_val):
                        corr = float(np.clip(corr_val, -1.0, 1.0))

        rel_strength_pct = float(
            np.clip((asset_ret - btc_ret) * 100.0, -99.0, 99.0)
        )
        coiled_before_breakout = False
        overextended_after_rally = False
        if n >= 12:
            c_tail = df_4h["close"].astype(float).tail(12)
            last_p = max(float(c_tail.iloc[-1]), 1e-9)
            first_p = max(float(c_tail.iloc[0]), 1e-9)
            rng_6 = (
                float(c_tail.tail(6).max()) - float(c_tail.tail(6).min())
            ) / last_p
            gain_12 = (last_p - first_p) / first_p
            if rng_6 < 0.045 and abs(gain_12) < 0.04:
                coiled_before_breakout = True
            if gain_12 > 0.22:
                overextended_after_rally = True

        return {
            "btc_4h_bias": btc_4h_bias,
            "btc_1h_bias": btc_1h_bias,
            "btc_crash": btc_crash,
            "btc_strong_reversal_up": btc_strong_reversal_up,
            "btc_drop_pct": round(btc_drop_pct * 100.0, 2),
            "btc_surge_pct": round(btc_surge_pct * 100.0, 2),
            "correlation": round(corr, 2),
            "rel_strength": round(rel_strength_pct, 2),
            "outperforming_btc": rel_strength_pct > 1.5,
            "underperforming_btc": rel_strength_pct < -1.5,
            "coiled_before_breakout": coiled_before_breakout,
            "overextended_after_rally": overextended_after_rally,
        }

    # ------------------------------------------------------------------
    # 15M Entry Confirmation Engine (Closed candles only)
    # ------------------------------------------------------------------
    def _check_15m_confirmation(
        self, df_15m: Optional[pd.DataFrame], direction: str
    ) -> Dict[str, Any]:
        if df_15m is None or len(df_15m) < 5:
            return {
                "confirmed": False,
                "score_pts": 0.0,
                "label": "15M:NO_DATA",
                "summary": "Insufficient 15M closed bars",
            }
        n = len(df_15m)
        o = df_15m["open"].astype(float).values
        h = df_15m["high"].astype(float).values
        l = df_15m["low"].astype(float).values
        c = df_15m["close"].astype(float).values
        v = df_15m["volume"].astype(float).values

        avg_v20 = (
            float(np.mean(v[max(0, n - 21) : -1]))
            if n >= 2
            else max(float(v[-1]), 1.0)
        )
        vol_ok = float(v[-1]) >= avg_v20 * 0.90

        prev_o, prev_c = o[-2], c[-2]
        curr_o, curr_h, curr_l, curr_c = o[-1], h[-1], l[-1], c[-1]
        rng = max(curr_h - curr_l, 1e-9)

        struct_15m = self._analyze_structure(df_15m)
        pts = 0.0
        reasons: List[str] = []

        if direction == "LONG":
            bull_engulf = (
                curr_c > curr_o
                and prev_c < prev_o
                and curr_c >= max(prev_o, prev_c)
                and curr_o <= min(prev_o, prev_c)
            )
            lower_wick = min(curr_o, curr_c) - curr_l
            bull_rej = (lower_wick / rng) >= 0.35 and curr_c >= curr_o * 0.998
            reclaim_ok = curr_c > float(np.min(l[-4:-1])) and curr_c > curr_o
            bos_mss_ok = bool(
                struct_15m.get("bos_bull")
                or struct_15m.get("mss_bull")
                or struct_15m.get("choch_bull")
            )

            if bull_engulf:
                pts += 3.5
                reasons.append("BullEngulf")
            if bull_rej:
                pts += 2.5
                reasons.append("BullRej")
            if reclaim_ok:
                pts += 2.0
                reasons.append("Reclaim")
            if bos_mss_ok:
                pts += 2.0
                reasons.append("15M_BOS/MSS")
            if vol_ok:
                pts += 2.0
                reasons.append("15M_Vol>=20MA")

            confirmed = (pts >= 5.0) and (bull_engulf or bull_rej or bos_mss_ok)
            label = f"15M:LONG_{'OK' if confirmed else 'WAIT'}"
        else:
            bear_engulf = (
                curr_c < curr_o
                and prev_c > prev_o
                and curr_c <= min(prev_o, prev_c)
                and curr_o >= max(prev_o, prev_c)
            )
            upper_wick = curr_h - max(curr_o, curr_c)
            bear_rej = (upper_wick / rng) >= 0.35 and curr_c <= curr_o * 1.002
            reclaim_ok = curr_c < float(np.max(h[-4:-1])) and curr_c < curr_o
            bos_mss_ok = bool(
                struct_15m.get("bos_bear")
                or struct_15m.get("mss_bear")
                or struct_15m.get("choch_bear")
            )

            if bear_engulf:
                pts += 3.5
                reasons.append("BearEngulf")
            if bear_rej:
                pts += 2.5
                reasons.append("BearRej")
            if reclaim_ok:
                pts += 2.0
                reasons.append("Reclaim")
            if bos_mss_ok:
                pts += 2.0
                reasons.append("15M_BOS/MSS")
            if vol_ok:
                pts += 2.0
                reasons.append("15M_Vol>=20MA")

            confirmed = (pts >= 5.0) and (bear_engulf or bear_rej or bos_mss_ok)
            label = f"15M:SHORT_{'OK' if confirmed else 'WAIT'}"

        return {
            "confirmed": confirmed,
            "score_pts": round(min(pts, 10.0), 2),
            "label": label,
            "summary": ", ".join(reasons)
            if reasons
            else "No 15M price action confirmation",
        }

    # ------------------------------------------------------------------
    # Market Regime Classification (6 V139 Regimes)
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

        if atr_pct >= 6.5:
            return "High Volatility"
        if atr_pct <= 1.1:
            return "Low Volatility"
        if struct_4h.get("choch_bull") or struct_4h.get("choch_bear"):
            return "Trend Reversal"
        if adx >= 24.0 and last_c > ema50 and ema50 >= ema200 * 0.98:
            return "Strong Bullish Trend"
        if adx >= 24.0 and last_c < ema50 and ema50 <= ema200 * 1.02:
            return "Strong Bearish Trend"
        return "Sideways Market"

    # ------------------------------------------------------------------
    # Score Engine (100 Points + Harmonic Confluence) & 4 Targets
    # ------------------------------------------------------------------
    def _score_direction(
        self,
        direction: str,
        price: float,
        atr: float,
        adx: float,
        regime: str,
        struct_4h: Dict[str, Any],
        struct_1h: Optional[Dict[str, Any]],
        liq_4h: Dict[str, Any],
        liq_1h: Optional[Dict[str, Any]],
        of_4h: Dict[str, Any],
        of_1h: Optional[Dict[str, Any]],
        vol_info: Dict[str, Any],
        btc_ctx: Dict[str, Any],
        conf_15m: Dict[str, Any],
        harmonic: Dict[str, Any],
    ) -> Dict[str, Any]:
        is_long = direction == "LONG"
        s1h = struct_1h or struct_4h
        l1h = liq_1h or liq_4h
        o1h = of_1h or of_4h

        # 1. 4H Trend (15 pts)
        if is_long:
            if regime == "Strong Bullish Trend" and struct_4h["bias"] == "BULL":
                p_4h_trend = 15.0
            elif struct_4h["bias"] == "BULL" or (
                regime == "Trend Reversal" and struct_4h.get("choch_bull")
            ):
                p_4h_trend = 11.0
            elif regime == "Sideways Market":
                p_4h_trend = 5.0
            else:
                p_4h_trend = 2.0
        else:
            if regime == "Strong Bearish Trend" and struct_4h["bias"] == "BEAR":
                p_4h_trend = 15.0
            elif struct_4h["bias"] == "BEAR" or (
                regime == "Trend Reversal" and struct_4h.get("choch_bear")
            ):
                p_4h_trend = 11.0
            elif regime == "Sideways Market":
                p_4h_trend = 5.0
            else:
                p_4h_trend = 2.0

        # 2. Market Structure (15 pts)
        if is_long:
            p_struct = (
                15.0
                if struct_4h.get("hh_hl")
                else (11.0 if s1h.get("hh_hl") or struct_4h["bias"] == "BULL" else 4.0)
            )
        else:
            p_struct = (
                15.0
                if struct_4h.get("lh_ll")
                else (11.0 if s1h.get("lh_ll") or struct_4h["bias"] == "BEAR" else 4.0)
            )

        # 3. Liquidity Sweep + EQL/EQH Confluence (15 pts)
        if is_long:
            sweep_ok = bool(
                (liq_4h.get("ssl_sweep") and liq_4h.get("ssl_reclaim"))
                or (l1h.get("ssl_sweep") and l1h.get("ssl_reclaim"))
            )
            rej_ok = bool(liq_4h.get("ssl_rejection") or l1h.get("ssl_rejection"))
            eq_pool_ok = bool(liq_4h.get("equal_lows"))
        else:
            sweep_ok = bool(
                (liq_4h.get("bsl_sweep") and liq_4h.get("bsl_reclaim"))
                or (l1h.get("bsl_sweep") and l1h.get("bsl_reclaim"))
            )
            rej_ok = bool(liq_4h.get("bsl_rejection") or l1h.get("bsl_rejection"))
            eq_pool_ok = bool(liq_4h.get("equal_highs"))

        if sweep_ok and rej_ok:
            p_liq = 15.0
        elif sweep_ok:
            p_liq = 12.0 if eq_pool_ok else 11.0
        elif eq_pool_ok and (
            (is_long and struct_4h.get("is_discount"))
            or ((not is_long) and struct_4h.get("is_premium"))
        ):
            p_liq = 8.0
        elif (is_long and struct_4h.get("is_discount")) or (
            (not is_long) and struct_4h.get("is_premium")
        ):
            p_liq = 6.0
        else:
            p_liq = 2.0

        # 4. MSS / BOS (15 pts)
        if is_long:
            has_mss = bool(struct_4h.get("mss_bull") or s1h.get("mss_bull"))
            has_bos = bool(struct_4h.get("bos_bull") or s1h.get("bos_bull"))
            has_choch = bool(struct_4h.get("choch_bull") or s1h.get("choch_bull"))
        else:
            has_mss = bool(struct_4h.get("mss_bear") or s1h.get("mss_bear"))
            has_bos = bool(struct_4h.get("bos_bear") or s1h.get("bos_bear"))
            has_choch = bool(struct_4h.get("choch_bear") or s1h.get("choch_bear"))

        if has_mss:
            p_mss_bos = 15.0
        elif has_bos:
            p_mss_bos = 12.0
        elif has_choch:
            p_mss_bos = 9.0
        else:
            p_mss_bos = 3.0

        # 5. Order Block / FVG + Displacement (10 pts)
        if is_long:
            disp_ok = bool(of_4h.get("bull_disp") or o1h.get("bull_disp"))
            zone = (
                of_4h.get("bull_ob")
                or of_4h.get("bull_fvg")
                or of_4h.get("breaker_bull")
                or o1h.get("bull_ob")
                or o1h.get("bull_fvg")
            )
            zone_src = (
                "BULL_OB+FVG"
                if (of_4h.get("bull_ob") and of_4h.get("bull_fvg"))
                else (
                    "BULL_OB"
                    if (of_4h.get("bull_ob") or o1h.get("bull_ob"))
                    else (
                        "BULL_FVG"
                        if (of_4h.get("bull_fvg") or o1h.get("bull_fvg"))
                        else (
                            "BULL_BREAKER"
                            if of_4h.get("breaker_bull")
                            else "DISCOUNT_ZONE"
                        )
                    )
                )
            )
        else:
            disp_ok = bool(of_4h.get("bear_disp") or o1h.get("bear_disp"))
            zone = (
                of_4h.get("bear_ob")
                or of_4h.get("bear_fvg")
                or of_4h.get("breaker_bear")
                or o1h.get("bear_ob")
                or o1h.get("bear_fvg")
            )
            zone_src = (
                "BEAR_OB+FVG"
                if (of_4h.get("bear_ob") and of_4h.get("bear_fvg"))
                else (
                    "BEAR_OB"
                    if (of_4h.get("bear_ob") or o1h.get("bear_ob"))
                    else (
                        "BEAR_FVG"
                        if (of_4h.get("bear_fvg") or o1h.get("bear_fvg"))
                        else (
                            "BEAR_BREAKER"
                            if of_4h.get("breaker_bear")
                            else "PREMIUM_ZONE"
                        )
                    )
                )
            )

        if zone and disp_ok:
            p_of = 10.0
        elif zone or disp_ok:
            p_of = 6.5
        else:
            p_of = 2.0

        # 6. Volume Confirmation (10 pts)
        rvol = float(vol_info.get("rvol") or 0.0)
        obv_aligned = bool(
            vol_info.get("obv_bull_aligned")
            if is_long
            else vol_info.get("obv_bear_aligned")
        )
        if rvol >= 1.2 and obv_aligned:
            p_vol = 10.0
        elif rvol >= 1.0 or obv_aligned:
            p_vol = 7.0
        elif rvol >= 0.75:
            p_vol = 4.0
        else:
            p_vol = 1.5

        # 7. BTC Context (5 pts)
        if is_long:
            if btc_ctx.get("btc_crash"):
                p_btc = 0.0
            elif (
                btc_ctx.get("btc_4h_bias") == "BULL"
                and btc_ctx.get("btc_1h_bias") == "BULL"
            ):
                p_btc = 5.0
            elif btc_ctx.get("btc_4h_bias") == "BULL":
                p_btc = 3.5
            else:
                p_btc = 1.5
        else:
            if btc_ctx.get("btc_strong_reversal_up"):
                p_btc = 0.0
            elif (
                btc_ctx.get("btc_4h_bias") == "BEAR"
                and btc_ctx.get("btc_1h_bias") == "BEAR"
            ):
                p_btc = 5.0
            elif btc_ctx.get("btc_4h_bias") == "BEAR":
                p_btc = 3.5
            else:
                p_btc = 1.5

        # 8. Relative Strength (5 pts)
        if is_long:
            p_rs = (
                5.0
                if btc_ctx.get("outperforming_btc")
                else (3.5 if not btc_ctx.get("underperforming_btc") else 1.0)
            )
        else:
            p_rs = (
                5.0
                if btc_ctx.get("underperforming_btc")
                else (3.5 if not btc_ctx.get("outperforming_btc") else 1.0)
            )

        # 9. 15M Entry Confirmation (10 pts)
        p_15m = float(conf_15m.get("score_pts") or 0.0)

        # Harmonic Confluence Bonus (up to +5 pts within 100 cap)
        harmonic_match = (
            harmonic.get("detected") and harmonic.get("direction") == direction
        )
        p_harm = 5.0 if harmonic_match else 0.0
        if harmonic_match:
            zone_src = f"{zone_src}+{harmonic.get('pattern')}"

        total_score = int(
            round(
                min(
                    max(
                        p_4h_trend
                        + p_struct
                        + p_liq
                        + p_mss_bos
                        + p_of
                        + p_vol
                        + p_btc
                        + p_rs
                        + p_15m
                        + p_harm,
                        0.0,
                    ),
                    100.0,
                )
            )
        )

        # Entry Zone & Stop Loss calculation (incorporating Harmonic PRZ & Strong/Weak levels)
        prz_d = harmonic.get("prz_d") if harmonic_match else None
        if zone and len(zone) == 2 and float(zone[1]) > float(zone[0]) > 0:
            z_low, z_high = float(zone[0]), float(zone[1])
            if prz_d and float(prz_d) > 0:
                if is_long:
                    z_low = min(z_low, float(prz_d))
                else:
                    z_high = max(z_high, float(prz_d))
            if is_long:
                entry_low = max(z_low, price * 0.97)
                entry_high = min(max(z_high, price), price * 1.005)
                if entry_high < entry_low:
                    entry_low, entry_high = price * 0.992, price
                entry_mid = (entry_low + entry_high) / 2.0
                struct_sl = min(
                    float(liq_4h.get("ssl_level") or entry_mid - atr * 1.5), entry_mid
                )
                sl_candidate = min(entry_low - atr * 0.85, struct_sl - atr * 0.35)
                stop_loss = min(sl_candidate, entry_mid * 0.992)
            else:
                entry_low = max(min(z_low, price), price * 0.995)
                entry_high = min(z_high, price * 1.03)
                if entry_high < entry_low:
                    entry_low, entry_high = price, price * 1.008
                entry_mid = (entry_low + entry_high) / 2.0
                struct_sl = max(
                    float(liq_4h.get("bsl_level") or entry_mid + atr * 1.5), entry_mid
                )
                sl_candidate = max(entry_high + atr * 0.85, struct_sl + atr * 0.35)
                stop_loss = max(sl_candidate, entry_mid * 1.008)
        else:
            buf = max(atr * 0.45, price * 0.005)
            if is_long:
                entry_low = price - buf
                entry_high = price
                entry_mid = (entry_low + entry_high) / 2.0
                stop_loss = min(
                    entry_low - atr * 1.1,
                    float(liq_4h.get("ssl_level") or entry_mid - atr * 1.4),
                )
            else:
                entry_low = price
                entry_high = price + buf
                entry_mid = (entry_low + entry_high) / 2.0
                stop_loss = max(
                    entry_high + atr * 1.1,
                    float(liq_4h.get("bsl_level") or entry_mid + atr * 1.4),
                )

        risk_dist = max(abs(entry_mid - stop_loss), entry_mid * 0.002)
        risk_pct = (risk_dist / max(entry_mid, 1e-9)) * 100.0

        # 4 Targets: TP1=1.5R, TP2=2.0R, TP3=3.0R, TP4/Final Target=Strong High/Low or Liquidity Pool
        if is_long:
            tp1 = entry_mid + risk_dist * 1.5
            tp2 = entry_mid + risk_dist * 2.0
            tp3 = entry_mid + risk_dist * 3.0
            strong_h = liq_4h.get("strong_high")
            liq_pool = float(liq_4h.get("bsl_pool") or (entry_mid + risk_dist * 3.6))
            struct_target = float(strong_h) if (strong_h and float(strong_h) > tp3) else 0.0
            tp4 = max(tp3 * 1.08, struct_target, liq_pool if liq_pool > tp3 else 0.0)
            final_target = tp4
        else:
            tp1 = max(entry_mid - risk_dist * 1.5, 1e-9)
            tp2 = max(entry_mid - risk_dist * 2.0, 1e-9)
            tp3 = max(entry_mid - risk_dist * 3.0, 1e-9)
            strong_l = liq_4h.get("strong_low")
            liq_pool = float(
                liq_4h.get("ssl_pool") or max(entry_mid - risk_dist * 3.6, 1e-9)
            )
            struct_target = (
                float(strong_l) if (strong_l and 0 < float(strong_l) < tp3) else 0.0
            )
            candidates_down = [x for x in (tp3 * 0.92, struct_target, liq_pool) if x > 0]
            tp4 = max(min(candidates_down) if candidates_down else tp3 * 0.92, 1e-9)
            final_target = tp4

        tp2_rr = abs(tp2 - entry_mid) / max(risk_dist, 1e-9)

        chase_reasons: List[str] = []
        if is_long:
            if price > entry_high + atr * 1.2:
                chase_reasons.append("Price extended above entry zone")
            if (
                btc_ctx.get("overextended_after_rally")
                and not of_4h.get("bull_ob")
                and not of_4h.get("bull_fvg")
                and not harmonic_match
            ):
                chase_reasons.append("Overextended rally without OB/FVG/Harmonic pullback")
            if vol_info.get("weak_bull_pump"):
                chase_reasons.append("Weak volume rally (pump without volume)")
            if btc_ctx.get("btc_crash"):
                chase_reasons.append("BTC sharp selloff")
        else:
            if price < entry_low - atr * 1.2:
                chase_reasons.append("Price extended below entry zone")
            if btc_ctx.get("btc_strong_reversal_up"):
                chase_reasons.append("BTC strong bullish reversal")

        if risk_pct > self.max_stop_pct:
            chase_reasons.append(
                f"Stop too wide ({risk_pct:.2f}% > {self.max_stop_pct:.2f}%)"
            )
        if tp2_rr < 1.5:
            chase_reasons.append(f"TP2 R:R too low ({tp2_rr:.2f})")
        if total_score < self.min_score:
            chase_reasons.append(f"Score below {self.min_score} ({total_score}/100)")

        return {
            "direction": direction,
            "score": total_score,
            "entry_low": round(entry_low, 8),
            "entry_high": round(entry_high, 8),
            "entry_price": round(entry_mid, 8),
            "stop_loss": round(stop_loss, 8),
            "tp1": round(tp1, 8),
            "tp2": round(tp2, 8),
            "tp3": round(tp3, 8),
            "tp4": round(tp4, 8),
            "final_target": round(final_target, 8),
            "tp2_rr": round(tp2_rr, 2),
            "risk_pct": round(risk_pct, 2),
            "zone_source": zone_src,
            "sweep_ok": sweep_ok,
            "obv_aligned": obv_aligned,
            "harmonic_pattern": harmonic.get("pattern", "NONE")
            if harmonic_match
            else "NONE",
            "chase_reasons": chase_reasons,
            "breakdown": {
                "4H_Trend": p_4h_trend,
                "Structure": p_struct,
                "Liquidity": p_liq,
                "MSS_BOS": p_mss_bos,
                "OB_FVG": p_of,
                "Volume": p_vol,
                "BTC": p_btc,
                "RS": p_rs,
                "15M": p_15m,
                "Harmonic": p_harm,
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
            return "INCOMPLETE"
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
                    "message": "🏆 تحقق الهدف الرابع (TP4 / Strong High) بالكامل.",
                }
            if tp3 > 0 and cur >= tp3:
                return {
                    "action": "TP3_REACHED",
                    "new_stop_loss": max(sl, tp2 if tp2 > 0 else entry),
                    "message": "🏁 تحقق الهدف الثالث (TP3 / 3R) وتأمين الوقف عند TP2.",
                }
            if tp2 > 0 and cur >= tp2:
                trail_sl = max(sl, tp1 if tp1 > 0 else entry)
                return {
                    "action": "TP2_REACHED",
                    "new_stop_loss": trail_sl,
                    "message": "🥈 تحقق الهدف الثاني (TP2) وتأمين الوقف عند TP1.",
                }
            if tp1 > 0 and cur >= tp1:
                be_sl = max(sl, entry)
                return {
                    "action": "TP1_REACHED",
                    "new_stop_loss": be_sl,
                    "message": "🥇 تحقق الهدف الأول (TP1 / 1.5R) — يُنصح بتأمين جزء من الربح ونقل الوقف إلى نقطة الدخول.",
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
                    "new_stop_loss": min(sl, tp3) if (sl > 0 and tp3 > 0) else (tp3 if tp3 > 0 else entry),
                    "message": "🏆 تحقق الهدف الرابع (TP4 / Strong Low) بالكامل.",
                }
            if tp3 > 0 and cur <= tp3:
                trail_sl = (
                    min(sl, tp2) if (sl > 0 and tp2 > 0) else (tp2 if tp2 > 0 else entry)
                )
                return {
                    "action": "TP3_REACHED",
                    "new_stop_loss": trail_sl,
                    "message": "🏁 تحقق الهدف الثالث (TP3 / 3R) وتأمين الوقف عند TP2.",
                }
            if tp2 > 0 and cur <= tp2:
                if tp1 > 0 and sl > 0:
                    trail_sl = min(sl, tp1) if sl > entry else tp1
                elif tp1 > 0:
                    trail_sl = tp1
                else:
                    trail_sl = entry
                return {
                    "action": "TP2_REACHED",
                    "new_stop_loss": trail_sl,
                    "message": "🥈 تحقق الهدف الثاني (TP2) وتأمين الوقف عند TP1.",
                }
            if tp1 > 0 and cur <= tp1:
                be_sl = entry if sl <= 0 or sl > entry else sl
                return {
                    "action": "TP1_REACHED",
                    "new_stop_loss": be_sl,
                    "message": "🥇 تحقق الهدف الأول (TP1 / 1.5R) — يُنصح بتأمين جزء من الربح ونقل الوقف إلى نقطة الدخول.",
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

        df_1h = self._closed_df(df_1h_raw) if len(df_1h_raw) >= 5 else None
        df_15m = self._closed_df(df_15m_raw) if len(df_15m_raw) >= 5 else None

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
                        "best_candidate": "V139-SWING",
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

        struct_4h = self._analyze_structure(df_4h)
        struct_1h = self._analyze_structure(df_1h) if df_1h is not None else None
        liq_4h = self._detect_liquidity(df_4h, struct_4h, atr)
        liq_1h = (
            self._detect_liquidity(df_1h, struct_1h, atr)
            if df_1h is not None
            else None
        )
        of_4h = self._detect_order_flow(df_4h, struct_4h, atr)
        of_1h = (
            self._detect_order_flow(df_1h, struct_1h, atr)
            if df_1h is not None
            else None
        )
        vol_info = self._analyze_volume_intelligence(df_4h)
        btc_ctx = self._analyze_btc_context(df_4h, df_1h, btc_bullish, btc_closes)
        regime = self._classify_regime(df_4h, struct_4h, adx, atr)
        harmonic = self._detect_harmonic_pattern(
            struct_4h.get("swing_highs", []),
            struct_4h.get("swing_lows", []),
            price,
        )

        conf_long_15m = self._check_15m_confirmation(df_15m, "LONG")
        conf_short_15m = self._check_15m_confirmation(df_15m, "SHORT")

        cand_long = self._score_direction(
            "LONG",
            price,
            atr,
            adx,
            regime,
            struct_4h,
            struct_1h,
            liq_4h,
            liq_1h,
            of_4h,
            of_1h,
            vol_info,
            btc_ctx,
            conf_long_15m,
            harmonic,
        )
        cand_short = self._score_direction(
            "SHORT",
            price,
            atr,
            adx,
            regime,
            struct_4h,
            struct_1h,
            liq_4h,
            liq_1h,
            of_4h,
            of_1h,
            vol_info,
            btc_ctx,
            conf_short_15m,
            harmonic,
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
            f"4H:{struct_4h['bias']} | 1H:{(struct_1h or struct_4h)['bias']} | "
            f"{(conf_long_15m if chosen_dir == 'LONG' else conf_short_15m)['label']}"
        )
        liq_desc = (
            f"BSL @ {liq_4h['bsl_pool']:.6g} | SSL @ {liq_4h['ssl_pool']:.6g} "
            f"({'Sweep' if best['sweep_ok'] else 'Pool'})"
        )
        risk_rm = self.calculate_risk_management(
            entry_price=best["entry_price"],
            stop_loss=best["stop_loss"],
            risk_pct=self.default_risk_pct,
            regime=regime,
        )

        evidence_parts = []
        if best["sweep_ok"]:
            evidence_parts.append("LiquiditySweep")
        if (
            struct_4h.get("mss_bull")
            or struct_4h.get("mss_bear")
            or struct_4h.get("bos_bull")
            or struct_4h.get("bos_bear")
        ):
            evidence_parts.append("BOS/MSS")
        evidence_parts.append(best["zone_source"])
        evidence_parts.append(vol_info["flow_phase"])
        evidence_parts.append(
            (conf_long_15m if chosen_dir == "LONG" else conf_short_15m)["summary"]
        )
        evidence_str = " + ".join(evidence_parts)

        diagnostics = {
            "LONG": {
                "1m": f"Regime: {regime} | ADX: {adx:.1f} | NewsFilter: {self.news_filter_status}",
                "1w": f"4H:{struct_4h['bias']} | 1H:{(struct_1h or struct_4h)['bias']} | BTC:{btc_ctx['btc_4h_bias']}",
                "1d": f"{vol_info['vol_label']} | {vol_info['flow_phase']} | RS:{btc_ctx['rel_strength']:+.1f}%",
                "15m": f"{conf_long_15m['label']} ({conf_long_15m['summary']}) | LongScore:{cand_long['score']}/100 | Harm:{cand_long['harmonic_pattern']}",
            },
            "SHORT": {
                "1m": f"Regime: {regime} | ADX: {adx:.1f} | NewsFilter: {self.news_filter_status}",
                "1w": f"4H:{struct_4h['bias']} | 1H:{(struct_1h or struct_4h)['bias']} | BTC:{btc_ctx['btc_4h_bias']}",
                "1d": f"{vol_info['vol_label']} | {vol_info['flow_phase']} | RS:{btc_ctx['rel_strength']:+.1f}%",
                "15m": f"{conf_short_15m['label']} ({conf_short_15m['summary']}) | ShortScore:{cand_short['score']}/100 | Harm:{cand_short['harmonic_pattern']}",
            },
        }

        details: Dict[str, Any] = {
            "quality": tier,
            "tf_alignment": tf_align,
            "regime": regime,
            "volume_label": vol_info["vol_label"],
            "liquidity_zone_desc": liq_desc,
            "suggested_leverage": risk_rm["suggested_leverage"],
            "effective_risk_budget_pct": risk_rm["effective_risk_budget_pct"],
            "position_size_units": risk_rm["position_size_units"],
            "risk_pct": best["risk_pct"],
            "rvol": vol_info["rvol"],
            "obv_aligned": best["obv_aligned"],
            "harmonic_pattern": best["harmonic_pattern"],
            "ignition_ready": bool(
                vol_info["vol_spike"]
                and best["sweep_ok"]
                and len(best["chase_reasons"]) == 0
            ),
            "confirmation_evidence": evidence_str,
            "best_candidate": f"V139-{chosen_dir} ({chosen_score}/100)",
            "tp4": best["tp4"],
            "final_target": best["final_target"],
            "rr_ratio": f"1 : {best['tp2_rr']:.2f}",
            "invalidation_level": best["stop_loss"],
            "time_window": "حد أقصى 7 أيام (أو إلغاء فوري عند تغير الهيكل)",
            "score_breakdown": best["breakdown"],
            "news_filter": self.news_filter_status,
            "diagnostics": diagnostics,
        }

        if qualified:
            reason_txt = (
                f"V139 {chosen_dir} [{tier}] in {regime} | Zone:{best['zone_source']} | "
                f"4H:{best['breakdown']['4H_Trend']:.0f}/15, Str:{best['breakdown']['Structure']:.0f}/15, "
                f"Liq:{best['breakdown']['Liquidity']:.0f}/15, MSS/BOS:{best['breakdown']['MSS_BOS']:.0f}/15, "
                f"Zone:{best['breakdown']['OB_FVG']:.0f}/10, Vol:{best['breakdown']['Volume']:.0f}/10, "
                f"BTC:{best['breakdown']['BTC']:.0f}/5, RS:{best['breakdown']['RS']:.0f}/5, "
                f"15M:{best['breakdown']['15M']:.0f}/10, Harm:{best['breakdown']['Harmonic']:.0f}/5"
            )
            signal_payload: Dict[str, Any] = {
                "signal_id": uuid.uuid4().hex[:16],
                "direction": chosen_dir,
                "score": chosen_score,
                "entry_low": best["entry_low"],
                "entry_high": best["entry_high"],
                "entry_price": best["entry_price"],
                "stop_loss": best["stop_loss"],
                "take_profits": [best["tp1"], best["tp2"], best["tp3"], best["tp4"]],
                "tp4": best["tp4"],
                "final_target": best["final_target"],
                "rr_ratio": f"1 : {best['tp2_rr']:.2f}",
                "invalidation_level": best["stop_loss"],
                "signal_expiry": "حد أقصى 7 أيام (أو إلغاء فوري عند تغير الهيكل)",
                "zone_source": best["zone_source"],
                "reason": reason_txt,
                "details": details,
            }
            logger.info(
                "V139 ACCEPTED %s score=%s/100 regime=%s rvol=%.2fx rr=%.2f harm=%s",
                chosen_dir,
                chosen_score,
                regime,
                vol_info["rvol"],
                best["tp2_rr"],
                best["harmonic_pattern"],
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
            "V139 REJECTED candidate=%s score=%s/100 reason=%s",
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
