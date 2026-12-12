import logging
import math
import uuid
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

logger = logging.getLogger("Crt1h15mEngine")


class StrategyEngine:
    """
    MY EXPERT - 1H CRT RANGE + 15M LIQUIDITY GRAB + 50% LEVEL ENGINE (Crypto Swing)
    - 1H Reference Candle Range (High, Low, 50% Midpoint)
    - 15M Mandatory Liquidity Grab (Sweep of 1H Low/High) & Reclaim/Shift
    - 50% Equilibrium Entry/Confirmation & 4 Ordered Targets (TP1..TP4, min 2:1 R:R)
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
        if not bars or isinstance(bars, list) is False:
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

    def _crt_1h_range(self, df_1h: Optional[pd.DataFrame], df_4h: pd.DataFrame) -> Dict[str, Any]:
        src = df_1h if (df_1h is not None and len(df_1h) >= 3) else df_4h
        ref = src.iloc[-2] if len(src) >= 2 else src.iloc[-1]
        cur = src.iloc[-1]

        crt_high = float(ref["high"])
        crt_low = float(ref["low"])
        if crt_high <= crt_low:
            crt_high = max(crt_low * 1.015, crt_low + 1e-8)
        crt_50 = (crt_high + crt_low) / 2.0
        crt_range = crt_high - crt_low

        # Reclaim tighter check: close must recover inside or very close to the 1H CRT boundary
        sweep_low_1h = bool(float(cur["low"]) < crt_low and float(cur["close"]) >= crt_low * 0.999)
        sweep_high_1h = bool(float(cur["high"]) > crt_high and float(cur["close"]) <= crt_high * 1.001)

        return {
            "crt_high": round(crt_high, 8),
            "crt_low": round(crt_low, 8),
            "crt_50": round(crt_50, 8),
            "crt_range": round(crt_range, 8),
            "sweep_low_1h": sweep_low_1h,
            "sweep_high_1h": sweep_high_1h,
        }

    def _analyze_15m_crt_grab(
        self,
        df_15m: Optional[pd.DataFrame],
        df_1h_or_4h: pd.DataFrame,
        crt_1h: Dict[str, Any],
    ) -> Dict[str, Any]:
        src = df_15m if (df_15m is not None and len(df_15m) >= 8) else df_1h_or_4h
        n = len(src)
        opens = src["open"].astype(float).values
        highs = src["high"].astype(float).values
        lows = src["low"].astype(float).values
        closes = src["close"].astype(float).values
        vols = src["volume"].astype(float).values

        atr_s = self._calculate_atr(src, 14)
        atr_15m = float(atr_s.iloc[-1]) if not atr_s.empty else max(float(closes[-1]) * 0.008, 1e-8)

        win = min(20, max(1, n - 1))
        prev_vols = vols[-(win + 1) : -1] if n > win else vols[:-1]
        avg_vol = (
            float(np.mean(prev_vols))
            if len(prev_vols) > 0 and float(np.mean(prev_vols)) > 0
            else max(float(vols[-1]), 1.0)
        )
        rvol = float(vols[-1]) / max(avg_vol, 1e-9)

        crt_low = float(crt_1h["crt_low"])
        crt_high = float(crt_1h["crt_high"])
        crt_50 = float(crt_1h["crt_50"])

        lookback_bars = min(6, n)
        recent_15m_low = float(np.min(lows[n - lookback_bars :]))
        recent_15m_high = float(np.max(highs[n - lookback_bars :]))
        last_c = float(closes[-1])
        prev_c = float(closes[-2]) if n >= 2 else last_c
        prev_h = float(highs[-2]) if n >= 2 else float(highs[-1])
        prev_l = float(lows[-2]) if n >= 2 else float(lows[-1])

        # Tighter reclaim confirmation after sweeping 1H CRT Low/High
        grab_low_15m = bool(
            (recent_15m_low < crt_low or bool(crt_1h.get("sweep_low_1h")))
            and (last_c >= crt_low * 0.999 or prev_c >= crt_low * 0.999)
        )
        grab_high_15m = bool(
            (recent_15m_high > crt_high or bool(crt_1h.get("sweep_high_1h")))
            and (last_c <= crt_high * 1.001 or prev_c <= crt_high * 1.001)
        )

        # Bullish/Bearish 15m structural shift with strong close
        shift_bull_15m = bool(last_c > prev_h and last_c > opens[-1])
        shift_bear_15m = bool(last_c < prev_l and last_c < opens[-1])

        at_or_above_50 = bool(last_c >= crt_50 * 0.994)
        at_or_below_50 = bool(last_c <= crt_50 * 1.006)

        # Normalized CVD slope (dimensionless across low & high priced coins)
        hl_span = (pd.Series(highs) - pd.Series(lows)).replace(0.0, np.nan)
        clv = ((pd.Series(closes) - pd.Series(lows)) - (pd.Series(highs) - pd.Series(closes))) / hl_span
        norm_vols = pd.Series(vols) / max(avg_vol, 1e-9)
        cvd_norm = (norm_vols * clv.fillna(0.0)).cumsum()
        cvd_slope = (
            float(cvd_norm.iloc[-1] - cvd_norm.iloc[-min(5, len(cvd_norm))])
            if len(cvd_norm) >= 2
            else 0.0
        )

        return {
            "rvol": round(rvol, 2),
            "vol_spike": rvol >= 1.25,
            "recent_15m_low": recent_15m_low,
            "recent_15m_high": recent_15m_high,
            "grab_low_15m": grab_low_15m,
            "grab_high_15m": grab_high_15m,
            "shift_bull_15m": shift_bull_15m,
            "shift_bear_15m": shift_bear_15m,
            "at_or_above_50": at_or_above_50,
            "at_or_below_50": at_or_below_50,
            "cvd_slope": round(cvd_slope, 3),
            "atr_15m": atr_15m,
        }

    def _classify_regime(self, df_4h: pd.DataFrame, adx: float, atr: float) -> str:
        closes = df_4h["close"].astype(float)
        last_c = float(closes.iloc[-1])
        atr_pct = (atr / max(last_c, 1e-9)) * 100.0
        ema50 = float(self.calculate_ema(closes, min(50, len(closes))).iloc[-1])

        if atr_pct >= 7.5:
            return "High Volatility"
        if atr_pct <= 1.0:
            return "Low Volatility"
        if adx >= 22.0 and last_c > ema50:
            return "Strong Bullish Trend"
        if adx >= 22.0 and last_c < ema50:
            return "Strong Bearish Trend"
        return "Sideways Market"

    def _build_ordered_targets(
        self,
        is_long: bool,
        entry_mid: float,
        risk_dist: float,
        raw_candidates: List[float],
    ) -> Tuple[float, float, float, float]:
        min_step = max(risk_dist * 0.5, entry_mid * 0.004)
        if is_long:
            valid = sorted(
                {
                    float(x)
                    for x in raw_candidates
                    if x is not None and float(x) > entry_mid + (risk_dist * 0.8)
                }
            )
            tp1 = valid[0] if len(valid) >= 1 else (entry_mid + risk_dist * 1.35)
            cand2 = next((v for v in valid if v >= tp1 + min_step), 0.0)
            tp2 = max(tp1 + min_step, entry_mid + risk_dist * 2.05, cand2)
            cand3 = next((v for v in valid if v >= tp2 + min_step), 0.0)
            tp3 = max(tp2 + min_step, entry_mid + risk_dist * 3.05, cand3)
            cand4 = next((v for v in valid if v >= tp3 + min_step), 0.0)
            tp4 = max(tp3 + min_step, entry_mid + risk_dist * 4.10, cand4)
            return tp1, tp2, tp3, tp4
        else:
            valid = sorted(
                {
                    float(x)
                    for x in raw_candidates
                    if x is not None and 0 < float(x) < entry_mid - (risk_dist * 0.8)
                },
                reverse=True,
            )
            tp1 = (
                valid[0]
                if len(valid) >= 1
                else max(entry_mid - risk_dist * 1.35, 1e-9)
            )
            cands_tp2 = [v for v in valid if v <= tp1 - min_step]
            tp2_base = min(max(tp1 - min_step, 1e-9), max(entry_mid - risk_dist * 2.05, 1e-9))
            tp2 = min(tp2_base, cands_tp2[0]) if cands_tp2 else tp2_base

            cands_tp3 = [v for v in valid if v <= tp2 - min_step]
            tp3_base = min(max(tp2 - min_step, 1e-9), max(entry_mid - risk_dist * 3.05, 1e-9))
            tp3 = min(tp3_base, cands_tp3[0]) if cands_tp3 else tp3_base

            cands_tp4 = [v for v in valid if v <= tp3 - min_step]
            tp4_base = min(max(tp3 - min_step, 1e-9), max(entry_mid - risk_dist * 4.10, 1e-9))
            tp4 = min(tp4_base, cands_tp4[0]) if cands_tp4 else tp4_base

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
        crt_1h: Dict[str, Any],
        exec_15m: Dict[str, Any],
        btc_bullish: Optional[bool],
    ) -> Dict[str, Any]:
        is_long = direction == "LONG"
        crt_high = float(crt_1h["crt_high"])
        crt_low = float(crt_1h["crt_low"])
        crt_50 = float(crt_1h["crt_50"])
        crt_range = float(crt_1h["crt_range"])
        rvol = float(exec_15m.get("rvol") or 1.0)
        cvd_slope = float(exec_15m.get("cvd_slope") or 0.0)
        atr_15m = float(exec_15m.get("atr_15m") or atr * 0.25)

        if is_long:
            grab_ok = bool(exec_15m.get("grab_low_15m") or crt_1h.get("sweep_low_1h"))
            shift_ok = bool(exec_15m.get("shift_bull_15m"))
            lvl50_ok = bool(exec_15m.get("at_or_above_50"))

            p_range = 22.0 if (crt_low * 0.985 <= price <= crt_high * 1.02) else 10.0
            p_grab = 28.0 if grab_ok else 0.0
            p_50 = 24.0 if (lvl50_ok and shift_ok) else (16.0 if shift_ok else 0.0)
            p_flow = (
                16.0
                if (cvd_slope > 0 and rvol >= 0.85)
                else (11.0 if (cvd_slope >= 0 or rvol >= 0.85) else 5.0)
            )
            p_btc = 10.0 if btc_bullish is not False else 4.0

            anchor_low = min(crt_50, price)
            anchor_high = max(crt_50, price)
            entry_low = max(min(anchor_low, price * 0.996), min(crt_low, price * 0.985))
            entry_high = min(max(anchor_high, price * 0.999), max(crt_50 * 1.005, price * 1.004))
            if entry_high <= entry_low:
                entry_low = price * 0.996
                entry_high = price

            entry_mid = (entry_low + entry_high) / 2.0
            lowest_grab = min(crt_low, float(exec_15m.get("recent_15m_low") or crt_low))
            stop_loss = min(
                lowest_grab - max(atr_15m * 1.05, atr * 0.22),
                entry_mid * 0.990,
            )

            if price <= stop_loss:
                entry_status = "EXTENDED_STOP_RISK"
            elif entry_low * 0.990 <= price <= entry_high * 1.010:
                entry_status = "IN_ZONE"
            else:
                entry_status = "PULLBACK"

            flow_conflict = bool(cvd_slope < -0.15 and rvol >= 0.85)
            ext_127 = crt_high + max(crt_range * 0.272, entry_mid * 0.035)
            ext_161 = crt_high + max(crt_range * 0.618, entry_mid * 0.07)
            raw_cands = [crt_50, crt_high, ext_127, ext_161, entry_mid * 1.15]
            zone_src = "1H_CRT_LOW_GRAB + 15M_SHIFT + 50%_LEVEL"
        else:
            grab_ok = bool(exec_15m.get("grab_high_15m") or crt_1h.get("sweep_high_1h"))
            shift_ok = bool(exec_15m.get("shift_bear_15m"))
            lvl50_ok = bool(exec_15m.get("at_or_below_50"))

            p_range = 22.0 if (crt_low * 0.98 <= price <= crt_high * 1.015) else 10.0
            p_grab = 28.0 if grab_ok else 0.0
            p_50 = 24.0 if (lvl50_ok and shift_ok) else (16.0 if shift_ok else 0.0)
            p_flow = (
                16.0
                if (cvd_slope < 0 and rvol >= 0.85)
                else (11.0 if (cvd_slope <= 0 or rvol >= 0.85) else 5.0)
            )
            p_btc = 10.0 if btc_bullish is False else 5.0

            anchor_low = min(crt_50, price)
            anchor_high = max(crt_50, price)
            entry_low = max(min(anchor_low, price * 1.001), min(crt_50 * 0.995, price * 0.996))
            entry_high = min(max(anchor_high, price * 1.004), max(crt_high, price * 1.015))
            if entry_high <= entry_low:
                entry_low = price
                entry_high = price * 1.004

            entry_mid = (entry_low + entry_high) / 2.0
            highest_grab = max(crt_high, float(exec_15m.get("recent_15m_high") or crt_high))
            stop_loss = max(
                highest_grab + max(atr_15m * 1.05, atr * 0.22),
                entry_mid * 1.010,
            )

            if price >= stop_loss:
                entry_status = "EXTENDED_STOP_RISK"
            elif entry_low * 0.990 <= price <= entry_high * 1.010:
                entry_status = "IN_ZONE"
            else:
                entry_status = "PULLBACK"

            flow_conflict = bool(cvd_slope > 0.15 and rvol >= 0.85)
            ext_127 = max(crt_low - max(crt_range * 0.272, entry_mid * 0.035), 1e-9)
            ext_161 = max(crt_low - max(crt_range * 0.618, entry_mid * 0.07), 1e-9)
            raw_cands = [crt_50, crt_low, ext_127, ext_161, max(entry_mid * 0.85, 1e-9)]
            zone_src = "1H_CRT_HIGH_GRAB + 15M_SHIFT + 50%_LEVEL"

        alignment_status = "MIXED_FLOW" if flow_conflict else "ALIGNED"
        flow_adj = -5.0 if flow_conflict else 0.0

        total_score = int(
            round(
                min(
                    max(p_range + p_grab + p_50 + p_flow + p_btc + flow_adj, 0.0),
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

        # Mandatory Gatekeepers: Grab + Shift + Valid Zone
        block_reasons: List[str] = []
        if not grab_ok:
            block_reasons.append("No 15M/1H Liquidity Grab")
        if not shift_ok:
            block_reasons.append("No 15M Structural Shift")
        if entry_status == "EXTENDED_STOP_RISK":
            block_reasons.append("Price past stop/invalidation level")
        elif entry_status == "PULLBACK":
            block_reasons.append("Price outside entry zone (awaiting retest)")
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
            "grab_ok": grab_ok,
            "shift_ok": shift_ok,
            "lvl50_ok": lvl50_ok,
            "flow_ok": not flow_conflict,
            "chase_reasons": block_reasons,
            "breakdown": {
                "CRT_1H": p_range,
                "Grab_15M": p_grab,
                "Level_50": p_50,
                "Flow_Vol": p_flow,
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
                cand_sl = tp3 if tp3 > 0 else entry
                new_sl = min(sl, cand_sl) if sl > 0 else cand_sl
                return {
                    "action": "TP4_REACHED",
                    "new_stop_loss": new_sl,
                    "message": "🏆 تحقق هدف السيولة الرابع (TP4) بالكامل.",
                }
            if tp3 > 0 and cur <= tp3:
                cand_sl = tp2 if tp2 > 0 else entry
                new_sl = min(sl, cand_sl) if sl > 0 else cand_sl
                return {
                    "action": "TP3_REACHED",
                    "new_stop_loss": new_sl,
                    "message": "🏁 تحقق الهدف الثالث (TP3) وتأمين الوقف عند TP2.",
                }
            if tp2 > 0 and cur <= tp2:
                cand_sl = tp1 if tp1 > 0 else entry
                new_sl = min(sl, cand_sl) if sl > 0 else cand_sl
                return {
                    "action": "TP2_REACHED",
                    "new_stop_loss": new_sl,
                    "message": "🥈 تحقق الهدف الثاني (TP2 / 2R) وتأمين الوقف عند TP1.",
                }
            if tp1 > 0 and cur <= tp1:
                new_sl = min(sl, entry) if sl > 0 else entry
                return {
                    "action": "TP1_REACHED",
                    "new_stop_loss": new_sl,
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
        df_1h_raw = self.prepare_dataframe(ohlcv_1h)
        df_15m_raw = self.prepare_dataframe(ohlcv_15m)
        df_4h_raw = self.prepare_dataframe(ohlcv_4h)

        df_1h = self._closed_df(df_1h_raw) if len(df_1h_raw) >= 4 else None
        df_4h = self._closed_df(df_4h_raw)
        if len(df_4h) < 5 and df_1h is not None and len(df_1h) >= 6:
            df_4h = df_1h

        df_15m = self._closed_df(df_15m_raw) if len(df_15m_raw) >= 6 else None

        if len(df_4h) < 5 and (df_1h is None or len(df_1h) < 5):
            price = (
                float(df_1h_raw["close"].iloc[-1])
                if not df_1h_raw.empty
                else (float(df_4h_raw["close"].iloc[-1]) if not df_4h_raw.empty else 0.0)
            )
            return (
                "WAIT",
                price,
                {
                    "direction": "WAIT",
                    "score": 0,
                    "reason": "WAIT — NO TRADE (Insufficient closed OHLCV bars)",
                    "details": {
                        "quality": "REJECTED",
                        "regime": "Sideways Market",
                        "best_candidate": "1H-CRT-15M-GRAB-50",
                        "diagnostics": {
                            "LONG": {
                                "1m": "NO_DATA",
                                "1w": "Insufficient bars",
                                "1d": "N/A",
                                "15m": "N/A",
                            },
                            "SHORT": {
                                "1m": "NO_DATA",
                                "1w": "Insufficient bars",
                                "1d": "N/A",
                                "15m": "N/A",
                            },
                        },
                    },
                },
            )

        ref_price_df = df_15m if (df_15m is not None and not df_15m.empty) else (df_1h if df_1h is not None else df_4h)
        price = float(ref_price_df["close"].iloc[-1])

        atr_4h_s = self._calculate_atr(df_4h, 14)
        atr = (
            float(atr_4h_s.iloc[-1])
            if not atr_4h_s.empty
            else max(price * 0.015, 1e-8)
        )
        adx = self._calculate_adx(df_4h, 14)
        regime = self._classify_regime(df_4h, adx, atr)
        crt_1h = self._crt_1h_range(df_1h, df_4h)
        exec_15m = self._analyze_15m_crt_grab(
            df_15m, df_1h if df_1h is not None else df_4h, crt_1h
        )

        cand_long = self._evaluate_direction(
            "LONG", price, atr, regime, crt_1h, exec_15m, btc_bullish
        )
        cand_short = self._evaluate_direction(
            "SHORT", price, atr, regime, crt_1h, exec_15m, btc_bullish
        )

        # Prefer valid candidate with zero block reasons first, then highest score
        long_valid = len(cand_long["chase_reasons"]) == 0
        short_valid = len(cand_short["chase_reasons"]) == 0
        if long_valid and not short_valid:
            best = cand_long
        elif short_valid and not long_valid:
            best = cand_short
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

        rvol_val = float(exec_15m.get("rvol") or 1.0)
        vol_label = (
            f"RVOL {rvol_val:.2f}x (Spike)"
            if rvol_val >= 2.0
            else (f"RVOL {rvol_val:.2f}x (Confirmed)" if rvol_val >= 0.85 else f"RVOL {rvol_val:.2f}x (Low)")
        )
        tf_align = (
            f"1H CRT Range | 15M Grab:{'YES' if best['grab_ok'] else 'NO'} | "
            f"Shift:{'YES' if best['shift_ok'] else 'NO'} | 50%:{crt_1h['crt_50']:.6g}"
        )
        liq_desc = (
            f"1H High @ {crt_1h['crt_high']:.6g} | 50% @ {crt_1h['crt_50']:.6g} | 1H Low @ {crt_1h['crt_low']:.6g}"
        )
        risk_rm = self.calculate_risk_management(
            entry_price=best["entry_price"],
            stop_loss=best["stop_loss"],
            risk_pct=self.default_risk_pct,
            regime=regime,
        )

        evidence_str = f"{best['zone_source']} + {vol_label}"

        diagnostics = {
            "LONG": {
                "1m": f"Regime: {regime} | ADX: {adx:.1f}",
                "1w": f"1H Low:{crt_1h['crt_low']:.6g} | 50%:{crt_1h['crt_50']:.6g} | 1H High:{crt_1h['crt_high']:.6g}",
                "1d": f"{vol_label} | NormCVD:{exec_15m['cvd_slope']:.2f}",
                "15m": f"GrabLow:{exec_15m['grab_low_15m']} | Shift:{exec_15m['shift_bull_15m']} | LongScore:{cand_long['score']}/100",
            },
            "SHORT": {
                "1m": f"Regime: {regime} | ADX: {adx:.1f}",
                "1w": f"1H Low:{crt_1h['crt_low']:.6g} | 50%:{crt_1h['crt_50']:.6g} | 1H High:{crt_1h['crt_high']:.6g}",
                "1d": f"{vol_label} | NormCVD:{exec_15m['cvd_slope']:.2f}",
                "15m": f"GrabHigh:{exec_15m['grab_high_15m']} | Shift:{exec_15m['shift_bear_15m']} | ShortScore:{cand_short['score']}/100",
            },
        }

        details: Dict[str, Any] = {
            "quality": tier,
            "entry_status": best["entry_status"],
            "alignment_status": best["alignment_status"],
            "tf_alignment": tf_align,
            "regime": regime,
            "volume_label": vol_label,
            "liquidity_zone_desc": liq_desc,
            "suggested_leverage": risk_rm["suggested_leverage"],
            "effective_risk_budget_pct": risk_rm["effective_risk_budget_pct"],
            "position_size_units": risk_rm["position_size_units"],
            "risk_pct": best["risk_pct"],
            "rvol": rvol_val,
            "obv_aligned": best["flow_ok"],
            "ignition_ready": bool(
                exec_15m.get("vol_spike")
                and best["grab_ok"]
                and best["shift_ok"]
                and len(best["chase_reasons"]) == 0
            ),
            "confirmation_evidence": evidence_str,
            "best_candidate": f"1H-CRT-15M-GRAB-50-{chosen_dir} ({chosen_score}/100)",
            "tp4": best["tp4"],
            "final_target": best["final_target"],
            "rr_ratio": f"1 : {best['tp2_rr']:.2f}",
            "invalidation_level": best["stop_loss"],
            "time_window": "Swing / Intraday CRT (أو إلغاء فوري عند كسر مستوى الإبطال)",
            "score_breakdown": best["breakdown"],
            "news_filter": self.news_filter_status,
            "oi_status": self.oi_status,
            "diagnostics": diagnostics,
        }

        if qualified:
            reason_txt = (
                f"1H-CRT-15M-GRAB-50 {chosen_dir} [{tier}] [{best['entry_status']}/{best['alignment_status']}] in {regime} | "
                f"CRT_1H:{best['breakdown']['CRT_1H']:.0f}/22, Grab_15M:{best['breakdown']['Grab_15M']:.0f}/28, "
                f"50%_Lvl:{best['breakdown']['Level_50']:.0f}/24, Flow:{best['breakdown']['Flow_Vol']:.0f}/16, "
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
                "signal_expiry": "Swing / Intraday CRT (أو إلغاء فوري عند كسر مستوى الإبطال)",
                "zone_source": best["zone_source"],
                "reason": reason_txt,
                "details": details,
            }
            logger.info(
                "1H-CRT-15M-GRAB-50 ACCEPTED %s score=%s/100 entry=%s align=%s regime=%s rvol=%.2fx rr=%.2f",
                chosen_dir,
                chosen_score,
                best["entry_status"],
                best["alignment_status"],
                regime,
                rvol_val,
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
            "1H-CRT-15M-GRAB-50 REJECTED candidate=%s score=%s/100 reason=%s",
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
