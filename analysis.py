import logging
import math
import uuid
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

logger = logging.getLogger("ProfileEngulfingVWAP")


class StrategyEngine:
    """
    MY EXPERT - PROFILE + ENGULFING + VWAP ENGINE (Crypto Swing)
    - Market Profile (Rolling Value Area: VAL, POC, VAH)
    - Engulfing Candle Confirmation + Volume Spike
    - VWAP + CVD Trend/Flow Alignment
    - 4 Ordered Targets (TP1..TP4) with minimum 2:1 R:R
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

    def _calculate_vwap(self, df: pd.DataFrame, window: int = 42) -> float:
        try:
            if df is None or df.empty:
                return 0.0
            sub = df.tail(min(len(df), max(int(window or 42), 5)))
            typical = (
                sub["high"].astype(float)
                + sub["low"].astype(float)
                + sub["close"].astype(float)
            ) / 3.0
            vols = sub["volume"].astype(float)
            tot_vol = float(vols.sum())
            if tot_vol > 0:
                return float((typical * vols).sum() / tot_vol)
            return float(typical.mean())
        except Exception:
            return float(df["close"].iloc[-1]) if df is not None and not df.empty else 0.0

    def _calculate_market_profile(
        self, df: pd.DataFrame, lookback: int = 60, bins: int = 24
    ) -> Dict[str, Any]:
        sub = df.tail(min(len(df), max(lookback, 10)))
        low_min = float(sub["low"].min())
        high_max = float(sub["high"].max())
        last_c = float(sub["close"].iloc[-1])

        if high_max <= low_min:
            return {
                "val": round(last_c * 0.985, 8),
                "poc": round(last_c, 8),
                "vah": round(last_c * 1.015, 8),
                "high_max": round(last_c * 1.03, 8),
                "low_min": round(last_c * 0.97, 8),
            }

        edges = np.linspace(low_min, high_max, bins + 1)
        vol_profile = np.zeros(bins, dtype=float)

        for _, row in sub.iterrows():
            lo = float(row["low"])
            hi = float(row["high"])
            vol = float(row["volume"])
            if vol <= 0.0:
                vol = 1.0
            if hi <= lo:
                idx = min(max(int(np.searchsorted(edges, lo, side="right")) - 1, 0), bins - 1)
                vol_profile[idx] += vol
                continue
            overlap_mask = (edges[:-1] < hi) & (edges[1:] > lo)
            overlap_lens = np.maximum(
                0.0,
                np.minimum(edges[1:], hi) - np.maximum(edges[:-1], lo),
            )
            total_ov = float(np.sum(overlap_lens))
            if total_ov > 0:
                vol_profile += vol * (overlap_lens / total_ov)
            else:
                idx = min(max(int(np.searchsorted(edges, float(row["close"]), side="right")) - 1, 0), bins - 1)
                vol_profile[idx] += vol

        poc_idx = int(np.argmax(vol_profile))
        poc_price = float((edges[poc_idx] + edges[poc_idx + 1]) / 2.0)

        total_vp = float(np.sum(vol_profile))
        target_vp = total_vp * 0.70
        acc_vol = float(vol_profile[poc_idx])
        lo_idx = poc_idx
        hi_idx = poc_idx

        while acc_vol < target_vp and (lo_idx > 0 or hi_idx < bins - 1):
            can_lo = lo_idx > 0
            can_hi = hi_idx < bins - 1
            next_lo_vol = float(vol_profile[lo_idx - 1]) if can_lo else -1.0
            next_hi_vol = float(vol_profile[hi_idx + 1]) if can_hi else -1.0

            if next_lo_vol >= next_hi_vol and can_lo:
                lo_idx -= 1
                acc_vol += next_lo_vol
            elif can_hi:
                hi_idx += 1
                acc_vol += next_hi_vol
            elif can_lo:
                lo_idx -= 1
                acc_vol += next_lo_vol
            else:
                break

        val_price = float(edges[lo_idx])
        vah_price = float(edges[hi_idx + 1])

        return {
            "val": round(max(val_price, 1e-9), 8),
            "poc": round(max(poc_price, 1e-9), 8),
            "vah": round(max(vah_price, 1e-9), 8),
            "high_max": round(high_max, 8),
            "low_min": round(low_min, 8),
        }

    def _detect_engulfing_and_volume(self, df: pd.DataFrame) -> Dict[str, Any]:
        n = len(df)
        opens = df["open"].astype(float)
        highs = df["high"].astype(float)
        lows = df["low"].astype(float)
        closes = df["close"].astype(float)
        vols = df["volume"].astype(float)

        win = min(20, max(1, n - 1))
        prev_vols = vols.iloc[-(win + 1) : -1] if n > win else vols.iloc[:-1]
        avg_vol_20 = (
            float(prev_vols.mean())
            if len(prev_vols) > 0 and float(prev_vols.mean()) > 0
            else max(float(vols.iloc[-1]), 1.0)
        )
        last_vol = float(vols.iloc[-1])
        rvol = last_vol / max(avg_vol_20, 1e-9)
        vol_spike = rvol >= 1.35

        bull_engulf = False
        bear_engulf = False

        if n >= 2:
            o1, c1 = float(opens.iloc[-2]), float(closes.iloc[-2])
            o2, c2 = float(opens.iloc[-1]), float(closes.iloc[-1])
            body1 = abs(c1 - o1)
            body2 = abs(c2 - o2)

            if c1 < o1 and c2 > o2:
                if c2 >= max(o1, c1) and o2 <= min(o1, c1) * 1.002 and body2 >= body1 * 0.9:
                    bull_engulf = True
            if c1 > o1 and c2 < o2:
                if c2 <= min(o1, c1) and o2 >= max(o1, c1) * 0.998 and body2 >= body1 * 0.9:
                    bear_engulf = True

        clv = ((closes - lows) - (highs - closes)) / (highs - lows).replace(0.0, np.nan)
        fallback_clv = pd.Series(
            np.where(closes > opens, 0.6, np.where(closes < opens, -0.6, 0.0)),
            index=df.index,
            dtype=float,
        )
        cvd = (vols * clv.fillna(fallback_clv).fillna(0.0)).cumsum()
        cvd_slope = float(cvd.iloc[-1] - cvd.iloc[-min(5, n)]) if n >= 2 else 0.0
        price_slope = float(closes.iloc[-1] - closes.iloc[-min(5, n)]) if n >= 2 else 0.0

        last_green = float(closes.iloc[-1]) > float(opens.iloc[-1])
        last_red = float(closes.iloc[-1]) < float(opens.iloc[-1])

        if rvol >= 2.0:
            vol_label = f"RVOL {rvol:.2f}x (Spike)"
        elif rvol >= 0.85:
            vol_label = f"RVOL {rvol:.2f}x (Confirmed)"
        else:
            vol_label = f"RVOL {rvol:.2f}x (Low)"

        flow_phase = (
            "BULL ENGULF + CVD UP"
            if (bull_engulf and cvd_slope > 0)
            else (
                "BEAR ENGULF + CVD DOWN"
                if (bear_engulf and cvd_slope < 0)
                else ("CVD RISING" if cvd_slope > 0 else "CVD FALLING")
            )
        )

        return {
            "rvol": round(float(rvol), 2),
            "vol_spike": vol_spike,
            "bull_engulf": bull_engulf,
            "bear_engulf": bear_engulf,
            "cvd_slope": cvd_slope,
            "cvd_bull_aligned": cvd_slope > 0 and (price_slope >= 0 or last_green),
            "cvd_bear_aligned": cvd_slope < 0 and (price_slope <= 0 or last_red),
            "real_buy_pressure": bool(cvd_slope > 0 or last_green or rvol >= 0.9),
            "real_sell_pressure": bool(cvd_slope < 0 or last_red or rvol >= 0.9),
            "weak_bull_pump": bool(price_slope > 0 and rvol < 0.70),
            "vol_label": vol_label,
            "flow_phase": flow_phase,
        }

    def _trend_bias(self, df: Optional[pd.DataFrame], vwap_val: float) -> str:
        if df is None or len(df) < 5:
            return "NEUTRAL"
        c = float(df["close"].iloc[-1])
        ema21 = float(self.calculate_ema(df["close"], min(21, len(df))).iloc[-1])
        ema50 = float(self.calculate_ema(df["close"], min(50, len(df))).iloc[-1])
        if c > ema21 and ema21 >= ema50 * 0.992 and (vwap_val <= 0 or c >= vwap_val * 0.992):
            return "BULL"
        if c < ema21 and ema21 <= ema50 * 1.008 and (vwap_val <= 0 or c <= vwap_val * 1.008):
            return "BEAR"
        return "NEUTRAL"

    def _classify_regime(
        self, df_4h: pd.DataFrame, adx: float, atr: float, vwap_4h: float
    ) -> str:
        closes = df_4h["close"].astype(float)
        last_c = float(closes.iloc[-1])
        atr_pct = (atr / max(last_c, 1e-9)) * 100.0
        ema50 = float(self.calculate_ema(closes, min(50, len(closes))).iloc[-1])

        if atr_pct >= 7.5:
            return "High Volatility"
        if atr_pct <= 1.0:
            return "Low Volatility"
        if adx >= 22.0 and last_c > ema50 and last_c >= vwap_4h * 0.99:
            return "Strong Bullish Trend"
        if adx >= 22.0 and last_c < ema50 and last_c <= vwap_4h * 1.01:
            return "Strong Bearish Trend"
        return "Sideways Market"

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
                entry_mid + risk_dist * 3.0,
                next((v for v in valid if v > tp2 + min_step), 0.0),
            )
            tp4 = max(
                tp3 + min_step,
                entry_mid + risk_dist * 4.0,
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
                max(entry_mid - risk_dist * 3.0, 1e-9),
                cands_tp3[0] if cands_tp3 else 0.0,
            )
            cands_tp4 = [v for v in valid if v < tp3 - (min_step * 0.5)]
            tp4 = min(
                max(tp3 - min_step, 1e-9),
                max(entry_mid - risk_dist * 4.0, 1e-9),
                cands_tp4[0] if cands_tp4 else 0.0,
            )
            tp1 = max(tp1, 1e-9)
            tp2 = min(max(tp2, 1e-9), tp1)
            tp3 = min(max(tp3, 1e-9), tp2)
            tp4 = min(max(tp4, 1e-9), tp3)
            return tp1, tp2, tp3, tp4

    def _evaluate_direction(
        self,
        direction: str,
        price: float,
        atr: float,
        regime: str,
        d_bias: str,
        h4_bias: str,
        vwap_4h: float,
        vp: Dict[str, Any],
        eng_vol: Dict[str, Any],
        btc_bullish: Optional[bool],
    ) -> Dict[str, Any]:
        is_long = direction == "LONG"
        val_p = float(vp["val"])
        poc_p = float(vp["poc"])
        vah_p = float(vp["vah"])
        hi_max = float(vp["high_max"])
        lo_min = float(vp["low_min"])

        if is_long:
            trend_ok = h4_bias in ("BULL", "NEUTRAL") or d_bias == "BULL"
            p_trend = (
                22.0
                if (d_bias == "BULL" and h4_bias == "BULL")
                else (17.0 if trend_ok else 8.0)
            )

            near_val_or_poc = (
                abs(price - val_p) / max(price, 1e-9) <= 0.035
                or abs(price - poc_p) / max(price, 1e-9) <= 0.035
                or price <= poc_p
            )
            p_profile = (
                22.0
                if (near_val_or_poc and price >= val_p * 0.97)
                else (16.0 if near_val_or_poc else 10.0)
            )

            eng_ok = bool(eng_vol.get("bull_engulf"))
            spike_ok = bool(eng_vol.get("vol_spike"))
            p_eng = (
                22.0
                if (eng_ok and spike_ok)
                else (17.0 if (eng_ok or spike_ok) else 10.0)
            )

            above_vwap = price >= vwap_4h * 0.992
            cvd_ok = bool(eng_vol.get("cvd_bull_aligned") or eng_vol.get("real_buy_pressure"))
            p_vwap = (
                22.0
                if (above_vwap and cvd_ok)
                else (17.0 if (above_vwap or cvd_ok) else 9.0)
            )

            btc_ok = btc_bullish is not False
            p_btc = 12.0 if btc_ok else 6.0

            zone_low = min(val_p, poc_p) if abs(price - val_p) <= abs(price - poc_p) else min(poc_p, price)
            zone_high = max(val_p, poc_p) if abs(price - val_p) <= abs(price - poc_p) else max(poc_p, price)
            entry_low = max(min(zone_low, price * 0.996), price * 0.975)
            entry_high = min(max(zone_high, price * 0.999), price * 1.005)
            if entry_high <= entry_low:
                entry_low = price * 0.995
                entry_high = price
            entry_mid = (entry_low + entry_high) / 2.0
            stop_loss = min(
                entry_low - atr * 0.95,
                min(val_p, lo_min) - atr * 0.35,
            )
            stop_loss = min(stop_loss, entry_mid * 0.990)

            raw_cands = [poc_p, vah_p, hi_max, entry_mid * 1.08, entry_mid * 1.16]
            zone_src = "MP_VAL_POC + BULL_ENGULF + VWAP"
        else:
            trend_ok = h4_bias in ("BEAR", "NEUTRAL") or d_bias == "BEAR"
            p_trend = (
                22.0
                if (d_bias == "BEAR" and h4_bias == "BEAR")
                else (17.0 if trend_ok else 8.0)
            )

            near_vah_or_poc = (
                abs(price - vah_p) / max(price, 1e-9) <= 0.035
                or abs(price - poc_p) / max(price, 1e-9) <= 0.035
                or price >= poc_p
            )
            p_profile = (
                22.0
                if (near_vah_or_poc and price <= vah_p * 1.03)
                else (16.0 if near_vah_or_poc else 10.0)
            )

            eng_ok = bool(eng_vol.get("bear_engulf"))
            spike_ok = bool(eng_vol.get("vol_spike"))
            p_eng = (
                22.0
                if (eng_ok and spike_ok)
                else (17.0 if (eng_ok or spike_ok) else 10.0)
            )

            below_vwap = price <= vwap_4h * 1.008
            cvd_ok = bool(eng_vol.get("cvd_bear_aligned") or eng_vol.get("real_sell_pressure"))
            p_vwap = (
                22.0
                if (below_vwap and cvd_ok)
                else (17.0 if (below_vwap or cvd_ok) else 9.0)
            )

            btc_ok = btc_bullish is False
            p_btc = 12.0 if btc_ok else 7.0

            zone_low = min(vah_p, poc_p) if abs(price - vah_p) <= abs(price - poc_p) else min(poc_p, price)
            zone_high = max(vah_p, poc_p) if abs(price - vah_p) <= abs(price - poc_p) else max(poc_p, price)
            entry_low = max(min(zone_low, price * 1.001), price * 0.995)
            entry_high = min(max(zone_high, price * 1.004), price * 1.025)
            if entry_high <= entry_low:
                entry_low = price
                entry_high = price * 1.005
            entry_mid = (entry_low + entry_high) / 2.0
            stop_loss = max(
                entry_high + atr * 0.95,
                max(vah_p, hi_max) + atr * 0.35,
            )
            stop_loss = max(stop_loss, entry_mid * 1.010)

            raw_cands = [poc_p, val_p, lo_min, entry_mid * 0.92, entry_mid * 0.84]
            zone_src = "MP_VAH_POC + BEAR_ENGULF + VWAP"

        if is_long:
            if price <= stop_loss:
                entry_status = "EXTENDED_STOP_RISK"
            elif entry_low * 0.985 <= price <= entry_high * 1.015:
                entry_status = "IN_ZONE"
            else:
                entry_status = "PULLBACK"
            flow_conflict = bool(eng_vol.get("cvd_slope", 0.0) < 0 and eng_vol.get("rvol", 0.0) >= 0.85)
        else:
            if price >= stop_loss:
                entry_status = "EXTENDED_STOP_RISK"
            elif entry_low * 0.985 <= price <= entry_high * 1.015:
                entry_status = "IN_ZONE"
            else:
                entry_status = "PULLBACK"
            flow_conflict = bool(eng_vol.get("cvd_slope", 0.0) > 0 and eng_vol.get("rvol", 0.0) >= 0.85)

        alignment_status = "MIXED_FLOW" if flow_conflict else "ALIGNED"
        flow_adj = -4.0 if flow_conflict else 0.0

        total_score = int(
            round(
                min(
                    max(p_trend + p_profile + p_eng + p_vwap + p_btc + flow_adj, 0.0),
                    100.0,
                )
            )
        )

        risk_dist = max(abs(entry_mid - stop_loss), entry_mid * 0.002)
        risk_pct = (risk_dist / max(entry_mid, 1e-9)) * 100.0
        tp1, tp2, tp3, tp4 = self._build_ordered_targets(
            is_long=is_long,
            entry_mid=entry_mid,
            risk_dist=risk_dist,
            raw_candidates=raw_cands,
        )
        tp2_rr = abs(tp2 - entry_mid) / max(risk_dist, 1e-9)

        block_reasons: List[str] = []
        if not trend_ok:
            block_reasons.append("1D/4H trend misaligned")
        if entry_status == "EXTENDED_STOP_RISK":
            block_reasons.append("Price past stop/invalidation level")
        if is_long and eng_vol.get("weak_bull_pump"):
            block_reasons.append("Weak volume on bullish move")
        if risk_pct > self.max_stop_pct:
            block_reasons.append(f"Stop too wide ({risk_pct:.2f}% > {self.max_stop_pct:.2f}%)")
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
            "final_target": round(tp4, 8),
            "tp2_rr": round(tp2_rr, 2),
            "risk_pct": round(risk_pct, 2),
            "zone_source": zone_src,
            "engulf_ok": eng_ok,
            "cvd_ok": cvd_ok,
            "chase_reasons": block_reasons,
            "breakdown": {
                "Trend": p_trend,
                "MarketProfile": p_profile,
                "Engulfing_Vol": p_eng,
                "VWAP_CVD": p_vwap,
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
                    "message": "🏆 تحقق الهدف الرابع (TP4) بالكامل.",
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
                    "message": "🏆 تحقق الهدف الرابع (TP4) بالكامل.",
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
        df_d_raw = self.prepare_dataframe(ohlcv_daily)

        df_4h = self._closed_df(df_4h_raw)
        if len(df_4h) < 8 and len(df_d_raw) >= 8:
            df_4h = self._closed_df(df_d_raw)

        df_d = self._closed_df(df_d_raw) if len(df_d_raw) >= 6 else None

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
                        "best_candidate": "MP-ENGULF-VWAP",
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
        vwap_4h = self._calculate_vwap(df_4h, window=42)
        vwap_d = self._calculate_vwap(df_d, window=30) if df_d is not None else vwap_4h

        d_bias = self._trend_bias(df_d if df_d is not None else df_4h, vwap_d)
        h4_bias = self._trend_bias(df_4h, vwap_4h)
        vp = self._calculate_market_profile(df_4h, lookback=60, bins=24)
        eng_vol = self._detect_engulfing_and_volume(df_4h)
        regime = self._classify_regime(df_4h, adx, atr, vwap_4h)

        cand_long = self._evaluate_direction(
            "LONG", price, atr, regime, d_bias, h4_bias, vwap_4h, vp, eng_vol, btc_bullish
        )
        cand_short = self._evaluate_direction(
            "SHORT", price, atr, regime, d_bias, h4_bias, vwap_4h, vp, eng_vol, btc_bullish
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

        tf_align = f"1D:{d_bias} | 4H:{h4_bias} | VWAP:{vwap_4h:.6g}"
        liq_desc = (
            f"VAH @ {vp['vah']:.6g} | POC @ {vp['poc']:.6g} | VAL @ {vp['val']:.6g}"
        )
        risk_rm = self.calculate_risk_management(
            entry_price=best["entry_price"],
            stop_loss=best["stop_loss"],
            risk_pct=self.default_risk_pct,
            regime=regime,
        )

        evidence_parts = [best["zone_source"], eng_vol["flow_phase"], eng_vol["vol_label"]]
        evidence_str = " + ".join(evidence_parts)

        diagnostics = {
            "LONG": {
                "1m": f"Regime: {regime} | ADX: {adx:.1f} | VWAP: {vwap_4h:.6g}",
                "1w": f"1D:{d_bias} | 4H:{h4_bias} | POC:{vp['poc']:.6g}",
                "1d": f"{eng_vol['vol_label']} | {eng_vol['flow_phase']}",
                "15m": f"VAL:{vp['val']:.6g} / VAH:{vp['vah']:.6g} | LongScore:{cand_long['score']}/100",
            },
            "SHORT": {
                "1m": f"Regime: {regime} | ADX: {adx:.1f} | VWAP: {vwap_4h:.6g}",
                "1w": f"1D:{d_bias} | 4H:{h4_bias} | POC:{vp['poc']:.6g}",
                "1d": f"{eng_vol['vol_label']} | {eng_vol['flow_phase']}",
                "15m": f"VAL:{vp['val']:.6g} / VAH:{vp['vah']:.6g} | ShortScore:{cand_short['score']}/100",
            },
        }

        details: Dict[str, Any] = {
            "quality": tier,
            "entry_status": best["entry_status"],
            "alignment_status": best["alignment_status"],
            "tf_alignment": tf_align,
            "regime": regime,
            "volume_label": eng_vol["vol_label"],
            "liquidity_zone_desc": liq_desc,
            "suggested_leverage": risk_rm["suggested_leverage"],
            "effective_risk_budget_pct": risk_rm["effective_risk_budget_pct"],
            "position_size_units": risk_rm["position_size_units"],
            "risk_pct": best["risk_pct"],
            "rvol": eng_vol["rvol"],
            "obv_aligned": best["cvd_ok"],
            "ignition_ready": bool(
                eng_vol["vol_spike"]
                and best["engulf_ok"]
                and len(best["chase_reasons"]) == 0
            ),
            "confirmation_evidence": evidence_str,
            "best_candidate": f"MP-ENGULF-VWAP-{chosen_dir} ({chosen_score}/100)",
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
                f"MP-ENGULF-VWAP {chosen_dir} [{tier}] [{best['entry_status']}/{best['alignment_status']}] in {regime} | "
                f"Trend:{best['breakdown']['Trend']:.0f}/22, MP:{best['breakdown']['MarketProfile']:.0f}/22, "
                f"Engulf/Vol:{best['breakdown']['Engulfing_Vol']:.0f}/22, VWAP/CVD:{best['breakdown']['VWAP_CVD']:.0f}/22, "
                f"BTC:{best['breakdown']['BTC_Context']:.0f}/12"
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
                "MP-ENGULF-VWAP ACCEPTED %s score=%s/100 entry=%s align=%s regime=%s rvol=%.2fx rr=%.2f",
                chosen_dir,
                chosen_score,
                best["entry_status"],
                best["alignment_status"],
                regime,
                eng_vol["rvol"],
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
            "MP-ENGULF-VWAP REJECTED candidate=%s score=%s/100 reason=%s",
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
