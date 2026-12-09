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
    Multi-timeframe Smart Money / Liquidity / Structure / Volume / RS engine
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
        self.min_score = max(int(min_score or 80), 0)
        self.auto_min_score = max(int(auto_min_score or 80), 80)
        self.max_stop_pct = max(float(max_stop_pct or 6.5), 0.5)

        # Trading cost assumptions (taker/maker fees + slippage + funding buffer)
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
    # Swing Structure, BOS / CHoCH / MSS & Liquidity Engine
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
            "range_high": range_high,
            "range_low": range_low,
            "eq_zone": eq_zone,
            "is_discount": is_discount,
            "is_premium": is_premium,
        }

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
        ssl_level = struct.get("prev_sl", float(df["low"].min()))
        ssl_rejection = False
        ssl_reclaim = False

        bsl_sweep = False
        bsl_level = struct.get("prev_sh", float(df["high"].max()))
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

        bsl_pool = max(
            equal_highs[-1] if equal_highs else bsl_level,
            float(df["high"].tail(20).max()),
        )
        ssl_pool = min(
            equal_lows[-1] if equal_lows else ssl_level,
            float(df["low"].tail(20).min()),
        )

        return {
            "equal_highs": equal_highs,
            "equal_lows": equal_lows,
            "bsl_pool": float(bsl_pool),
            "ssl_pool": float(ssl_pool),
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
    def _detect_order_flow(
        self, df: pd.DataFrame, struct: Dict[str, Any], atr: float
    ) -> Dict[str, Any]:
        n = len(df)
        opens = df["open"].astype(float).values
        highs = df["high"].astype(float).values
        lows = df["low"].astype(float).values
        closes = df["close"].astype(float).values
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

        bull_ob: Optional[Tuple[float, float]] = None
        bear_ob: Optional[Tuple[float, float]] = None
        bull_fvg: Optional[Tuple[float, float]] = None
        bear_fvg: Optional[Tuple[float, float]] = None
        imbalance_zones: List[Tuple[float, float, str]] = []

        start_scan = max(1, n - 25)
        for i in range(start_scan, n):
            if closes[i] > opens[i]:
                for k in range(i - 1, max(-1, i - 6), -1):
                    if k >= 0 and closes[k] < opens[k]:
                        bull_ob = (float(lows[k]), float(highs[k]))
                        break
            if closes[i] < opens[i]:
                for k in range(i - 1, max(-1, i - 6), -1):
                    if k >= 0 and closes[k] > opens[k]:
                        bear_ob = (float(lows[k]), float(highs[k]))
                        break

            if i + 1 < n and i - 1 >= 0:
                if lows[i + 1] > highs[i - 1] and closes[i] > opens[i]:
                    gap_low = float(highs[i - 1])
                    gap_high = float(lows[i + 1])
                    if (gap_high - gap_low) >= atr * 0.08:
                        bull_fvg = (gap_low, gap_high)
                        imbalance_zones.append((gap_low, gap_high, "BULL_FVG"))
                if highs[i + 1] < lows[i - 1] and closes[i] < opens[i]:
                    gap_low = float(highs[i + 1])
                    gap_high = float(lows[i - 1])
                    if (gap_high - gap_low) >= atr * 0.08:
                        bear_fvg = (gap_low, gap_high)
                        imbalance_zones.append((gap_low, gap_high, "BEAR_FVG"))

        last_close = float(closes[-1])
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
    # Score Engine (100 Points) & Risk / Trade Management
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

        # 3. Liquidity Sweep (15 pts)
        if is_long:
            sweep_ok = bool(
                (liq_4h.get("ssl_sweep") and liq_4h.get("ssl_reclaim"))
                or (l1h.get("ssl_sweep") and l1h.get("ssl_reclaim"))
            )
            rej_ok = bool(liq_4h.get("ssl_rejection") or l1h.get("ssl_rejection"))
        else:
            sweep_ok = bool(
                (liq_4h.get("bsl_sweep") and liq_4h.get("bsl_reclaim"))
                or (l1h.get("bsl_sweep") and l1h.get("bsl_reclaim"))
            )
            rej_ok = bool(liq_4h.get("bsl_rejection") or l1h.get("bsl_rejection"))

        if sweep_ok and rej_ok:
            p_liq = 15.0
        elif sweep_ok:
            p_liq = 11.0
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
                        + p_15m,
                        0.0,
                    ),
                    100.0,
                )
            )
        )

        # Entry Zone & Stop Loss calculation
        if zone and len(zone) == 2 and float(zone[1]) > float(zone[0]) > 0:
            z_low, z_high = float(zone[0]), float(zone[1])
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

        risk_dist = abs(entry_mid - stop_loss)
        risk_pct = (risk_dist / max(entry_mid, 1e-9)) * 100.0

        # Targets: TP1=1.5R, TP2>=2.0R, TP3=3.0R, Final Target=Liquidity pool beyond TP3
        if is_long:
            tp1 = entry_mid + risk_dist * 1.5
            tp2 = entry_mid + risk_dist * 2.0
            tp3 = entry_mid + risk_dist * 3.0
            liq_pool = float(liq_4h.get("bsl_pool") or (entry_mid + risk_dist * 3.6))
            final_target = (
                max(tp3, liq_pool) if liq_pool > tp3 else (entry_mid + risk_dist * 3.5)
            )
        else:
            tp1 = max(entry_mid - risk_dist * 1.5, 1e-9)
            tp2 = max(entry_mid - risk_dist * 2.0, 1e-9)
            tp3 = max(entry_mid - risk_dist * 3.0, 1e-9)
            liq_pool = float(
                liq_4h.get("ssl_pool") or max(entry_mid - risk_dist * 3.6, 1e-9)
            )
            final_target = (
                min(tp3, liq_pool)
                if (0 < liq_pool < tp3)
                else max(entry_mid - risk_dist * 3.5, 1e-9)
            )

        tp2_rr = abs(tp2 - entry_mid) / max(risk_dist, 1e-9)

        # Anti-chase & structural gate checks
        chase_reasons: List[str] = []
        if is_long:
            if price > entry_high + atr * 0.9:
                chase_reasons.append("Price extended above entry zone")
            if (
                btc_ctx.get("overextended_after_rally")
                and not of_4h.get("bull_ob")
                and not of_4h.get("bull_fvg")
            ):
                chase_reasons.append("Overextended rally without OB/FVG pullback")
            if vol_info.get("weak_bull_pump"):
                chase_reasons.append("Weak volume rally (pump without volume)")
            if btc_ctx.get("btc_crash"):
                chase_reasons.append("BTC sharp selloff")
        else:
            if price < entry_low - atr * 0.9:
                chase_reasons.append("Price extended below entry zone")
            if btc_ctx.get("btc_strong_reversal_up"):
                chase_reasons.append("BTC strong bullish reversal")

        if risk_pct > self.max_stop_pct:
            chase_reasons.append(
                f"Stop too wide ({risk_pct:.2f}% > {self.max_stop_pct:.2f}%)"
            )
        if tp2_rr < 2.0:
            chase_reasons.append(f"TP2 R:R below 2:1 ({tp2_rr:.2f})")
        if not sweep_ok:
            chase_reasons.append("No confirmed liquidity sweep")
        if not conf_15m.get("confirmed"):
            chase_reasons.append("Missing 15M entry confirmation")
        if total_score < 80:
            chase_reasons.append(f"Score below 80 ({total_score}/100)")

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
            "final_target": round(final_target, 8),
            "tp2_rr": round(tp2_rr, 2),
            "risk_pct": round(risk_pct, 2),
            "zone_source": zone_src,
            "sweep_ok": sweep_ok,
            "obv_aligned": obv_aligned,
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
        cur
