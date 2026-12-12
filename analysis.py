import logging
import math
import uuid
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

logger = logging.getLogger("SweepMssFvgEngine")


class StrategyEngine:
    """
    MY EXPERT - 4H WICK + 15M SWEEP + MSS/BOS + FVG ENGINE (Crypto Swing)
    - 4H Wick / Liquidity Zone Context
    - 15M Liquidity Sweep + MSS/BOS + FVG Entry Zone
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

    def _4h_wick_context(self, df_4h: pd.DataFrame) -> Dict[str, Any]:
        last = df_4h.iloc[-1]
        prev = df_4h.iloc[-2] if len(df_4h) >= 2 else last
        o_p, h_p, l_p, c_p = (
            float(prev["open"]),
            float(prev["high"]),
            float(prev["low"]),
            float(prev["close"]),
        )
        lower_wick_low = min(l_p, float(df_4h["low"].tail(8).min()))
        lower_wick_high = min(o_p, c_p)
        upper_wick_low = max(o_p, c_p)
        upper_wick_high = max(h_p, float(df_4h["high"].tail(8).max()))

        bsl_ref = max(
            float(df_4h["high"].tail(20).max()),
            float(last["high"]),
        )
        ssl_ref = min(
            float(df_4h["low"].tail(20).min()),
            float(last["low"]),
        )

        return {
            "lower_wick_zone": (
                min(lower_wick_low, lower_wick_high),
                max(lower_wick_low, lower_wick_high),
            ),
            "upper_wick_zone": (
                min(upper_wick_low, upper_wick_high),
                max(upper_wick_low, upper_wick_high),
            ),
            "bsl_ref": round(bsl_ref, 8),
            "ssl_ref": round(ssl_ref, 8),
        }

    def _analyze_15m_sweep_mss_fvg(
        self,
        df_15m: Optional[pd.DataFrame],
        df_4h: pd.DataFrame,
        atr_4h: float,
    ) -> Dict[str, Any]:
        src = df_15m if (df_15m is not None and len(df_15m) >= 10) else df_4h
        n = len(src)
        opens = src["open"].astype(float).values
        highs = src["high"].astype(float).values
        lows = src["low"].astype(float).values
        closes = src["close"].astype(float).values
        vols = src["volume"].astype(float).values

        atr_s = self._calculate_atr(src, 14)
        atr_exec = float(atr_s.iloc[-1]) if not atr_s.empty else max(atr_4h * 0.25, 1e-8)

        win = min(20, max(1, n - 1))
        prev_vols = vols[-(win + 1) : -1] if n > win else vols[:-1]
        avg_vol = (
            float(np.mean(prev_vols))
            if len(prev_vols) > 0 and float(np.mean(prev_vols)) > 0
            else max(float(vols[-1]), 1.0)
        )
        rvol = float(vols[-1]) / max(avg_vol, 1e-9)

        recent_lows = lows[max(0, n - 18) : max(1, n - 1)]
        recent_highs = highs[max(0, n - 18) : max(1, n - 1)]
        swing_low = float(np.min(recent_lows)) if len(recent_lows) > 0 else float(lows[-1])
        swing_high = float(np.max(recent_highs)) if len(recent_highs) > 0 else float(highs[-1])

        sweep_bull = bool(
            float(np.min(lows[max(0, n - 6) :])) < swing_low
            and float(closes[-1]) >= swing_low * 0.998
        )
        sweep_bear = bool(
            float(np.max(highs[max(0, n - 6) :])) > swing_high
            and float(closes[-1]) <= swing_high * 1.002
        )

        prev_sh = float(np.max(highs[max(0, n - 10) : max(1, n - 2)])) if n >= 3 else swing_high
        prev_sl = float(np.min(lows[max(0, n - 10) : max(1, n - 2)])) if n >= 3 else swing_low

        mss_bull = bool(float(closes[-1]) > prev_sh)
        mss_bear = bool(float(closes[-1]) < prev_sl)

        bull_fvgs: List[Tuple[float, float]] = []
        bear_fvgs: List[Tuple[float, float]] = []
        for i in range(max(1, n - 15), n - 1):
            if lows[i + 1] > highs[i - 1] and closes[i] > opens[i]:
                g_lo, g_hi = float(highs[i - 1]), float(lows[i + 1])
                if g_hi > g_lo and (g_hi - g_lo) >= atr_exec * 0.05:
                    bull_fvgs.append((g_lo, g_hi))
            if highs[i + 1] < lows[i - 1] and closes[i] < opens[i]:
                g_lo, g_hi = float(highs[i + 1]), float(lows[i - 1])
                if g_hi > g_lo and (g_hi - g_lo) >= atr_exec * 0.05:
                    bear_fvgs.append((g_lo, g_hi))

        last_c = float(closes[-1])
        bull_fvg = (
            min(bull_fvgs, key=lambda z: abs(((z[0] + z[1]) / 2.0) - last_c))
            if bull_fvgs
            else None
        )
        bear_fvg = (
            min(bear_fvgs, key=lambda z: abs(((z[0] + z[1]) / 2.0) - last_c))
            if bear_fvgs
            else None
        )

        clv = ((pd.Series(closes) - pd.Series(lows)) - (pd.Series(highs) - pd.Series(closes))) / (
            pd.Series(highs) - pd.Series(lows)
        ).replace(0.0, np.nan)
        cvd = (pd.Series(vols) * clv.fillna(0.0)).cumsum()
        cvd_slope = float(cvd.iloc[-1] - cvd.iloc[-min(5, len(cvd))]) if len(cvd) >= 2 else 0.0

        return {
            "rvol": round(rvol, 2),
            "vol_spike": rvol >= 1.30,
            "swing_low": swing_low,
            "swing_high": swing_high,
            "sweep_bull": sweep_bull,
            "sweep_bear": sweep_bear,
            "mss_bull": mss_bull,
            "mss_bear": mss_bear,
            "bull_fvg": bull_fvg,
            "bear_fvg": bear_fvg,
            "cvd_slope": cvd_slope,
            "atr_exec": atr_exec,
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
        wick_ctx: Dict[str, Any],
        exec_15m: Dict[str, Any],
        btc_bullish: Optional[bool],
    ) -> Dict[str, Any]:
        is_long = direction == "LONG"
        rvol = float(exec_15m.get("rvol") or 1.0)
        cvd_slope = float(exec_15m.get("cvd_slope") or 0.0)
        atr_exec = float(exec_15m.get("atr_exec") or atr * 0.25)

        if is_long:
            sweep_ok = bool(exec_15m.get("sweep_bull"))
            mss_ok = bool(exec_15m.get("mss_bull"))
            fvg = exec_15m.get("bull_fvg")
            wick_z = wick_ctx["lower_wick_zone"]

            p_wick = 24.0 if (wick_z[0] * 0.97 <= price <= wick_z[1] * 1.04) else 16.0
            p_sweep = 26.0 if sweep_ok else 12.0
            p_mss = 24.0 if (mss_ok and fvg) else (19.0 if (mss_ok or fvg) else 10.0)
            p_flow = (
                16.0
                if (cvd_slope >= 0 and rvol >= 0.85)
                else (12.0 if (cvd_slope >= 0 or rvol >= 0.85) else 7.0)
            )
            p_btc = 10.0 if btc_bullish is not False else 5.0

            if fvg and float(fvg[1]) > float(fvg[0]) > 0:
                entry_low = max(float(fvg[0]), price * 0.975)
                entry_high = min(max(float(fvg[1]), price * 0.999), price * 1.005)
                if entry_high <= entry_low:
                    entry_low, entry_high = price * 0.995, price
                zone_src = "4H_WICK + 15M_SWEEP + MSS/BOS + FVG"
            else:
                buf = max(atr_exec * 1.2, price * 0.004)
                entry_low = price - buf
                entry_high = price
                zone_src = "4H_WICK + 15M_SWEEP + MSS/BOS"

            entry_mid = (entry_low + entry_high) / 2.0
            stop_loss = min(
                entry_low - max(atr_exec * 1.5, atr * 0.35),
                min(float(exec_15m.get("swing_low") or entry_low), wick_z[0]) - atr * 0.25,
            )
            stop_loss = min(stop_loss, entry_mid * 0.990)

            if price <= stop_loss:
                entry_status = "EXTENDED_STOP_RISK"
            elif entry_low * 0.985 <= price <= entry_high * 1.015:
                entry_status = "IN_ZONE"
            else:
                entry_status = "PULLBACK"

            flow_conflict = bool(cvd_slope < 0 and rvol >= 0.85)
            raw_cands = [
                wick_ctx["bsl_ref"],
                entry_mid * 1.07,
                entry_mid * 1.15,
                entry_mid * 1.25,
            ]
        else:
            sweep_ok = bool(exec_15m.get("sweep_bear"))
            mss_ok = bool(exec_15m.get("mss_bear"))
            fvg = exec_15m.get("bear_fvg")
            wick_z = wick_ctx["upper_wick_zone"]

            p_wick = 24.0 if (wick_z[0] * 0.96 <= price <= wick_z[1] * 1.03) else 16.0
            p_sweep = 26.0 if sweep_ok else 12.0
            p_mss = 24.0 if (mss_ok and fvg) else (19.0 if (mss_ok or fvg) else 10.0)
            p_flow = (
                16.0
                if (cvd_slope <= 0 and rvol >= 0.85)
                else (12.0 if (cvd_slope <= 0 or rvol >= 0.85) else 7.0)
            )
            p_btc = 10.0 if btc_bullish is False else 6.0

            if fvg and float(fvg[1]) > float(fvg[0]) > 0:
                entry_low = max(min(float(fvg[0]), price * 1.001), price * 0.995)
                entry_high = min(float(fvg[1]), price * 1.025)
                if entry_high <= entry_low:
                    entry_low, entry_high = price, price * 1.005
                zone_src = "4H_WICK + 15M_SWEEP + MSS/BOS + FVG"
            else:
                buf = max(atr_exec * 1.2, price * 0.004)
                entry_low = price
                entry_high = price + buf
                zone_src = "4H_WICK + 15M_SWEEP + MSS/BOS"

            entry_mid = (entry_low + entry_high) / 2.0
            stop_loss = max(
                entry_high + max(atr_exec * 1.5, atr * 0.35),
                max(float(exec_15m.get("swing_high") or entry_high), wick_z[1]) + atr * 0.25,
            )
            stop_loss = max(stop_loss, entry_mid * 1.010)

            if price >= stop_loss:
                entry_status = "EXTENDED_STOP_RISK"
            elif entry_low * 0.985 <= price <= entry_high * 1.015:
                entry_status = "IN_ZONE"
            else:
                entry_status = "PULLBACK"

            flow_conflict = bool(cvd_slope > 0 and rvol >= 0.85)
            raw_cands = [
                wick_ctx["ssl_ref"],
                entry_mid * 0.93,
                entry_mid * 0.85,
                entry_mid * 0.75,
            ]

        alignment_status = "MIXED_FLOW" if flow_conflict else "ALIGNED"
        flow_adj = -4.0 if flow_conflict else 0.0

        total_score = int(
            round(
                min(
                    max(p_wick + p_sweep + p_mss + p_flow + p_btc + flow_adj, 0.0),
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
        if entry_status == "EXTENDED_STOP_RISK":
            block_reasons.append("Price past stop/invalidation level")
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
            "sweep_ok": sweep_ok,
            "mss_ok": mss_ok,
            "flow_ok": not flow_conflict,
            "chase_reasons": block_reasons,
            "breakdown": {
                "Wick_4H": p_wick,
                "Sweep_15M": p_sweep,
                "MSS_BOS_FVG": p_mss,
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
        df_15m_raw = self.prepare_dataframe(ohlcv_15m)
        df_d_raw = self.prepare_dataframe(ohlcv_daily)

        df_4h = self._closed_df(df_4h_raw)
        if len(df_4h) < 8 and len(df_d_raw) >= 8:
            df_4h = self._closed_df(df_d_raw)

        df_15m = self._closed_df(df_15m_raw) if len(df_15m_raw) >= 10 else None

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
                        "best_candidate": "4H-15M-SWEEP-MSS-FVG",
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
        regime = self._classify_regime(df_4h, adx, atr)
        wick_ctx = self._4h_wick_context(df_4h)
        exec_15m = self._analyze_15m_sweep_mss_fvg(df_15m, df_4h, atr)

        cand_long = self._evaluate_direction(
            "LONG", price, atr, regime, wick_ctx, exec_15m, btc_bullish
        )
        cand_short = self._evaluate_direction(
            "SHORT", price, atr, regime, wick_ctx, exec_15m, btc_bullish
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

        rvol_val = float(exec_15m.get("rvol") or 1.0)
        vol_label = (
            f"RVOL {rvol_val:.2f}x (Spike)"
            if rvol_val >= 2.0
            else (f"RVOL {rvol_val:.2f}x (Confirmed)" if rvol_val >= 0.85 else f"RVOL {rvol_val:.2f}x (Low)")
        )
        tf_align = (
            f"4H Wick Zone | 15M Sweep:{'YES' if best['sweep_ok'] else 'NO'} | "
            f"MSS/BOS:{'YES' if best['mss_ok'] else 'NO'}"
        )
        liq_desc = (
            f"BSL @ {wick_ctx['bsl_ref']:.6g} | SSL @ {wick_ctx['ssl_ref']:.6g}"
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
                "1w": f"4H WickLow:{wick_ctx['lower_wick_zone'][0]:.6g} | BSL:{wick_ctx['bsl_ref']:.6g}",
                "1d": f"{vol_label} | CVD Slope:{exec_15m['cvd_slope']:.1f}",
                "15m": f"Sweep:{exec_15m['sweep_bull']} | MSS:{exec_15m['mss_bull']} | LongScore:{cand_long['score']}/100",
            },
            "SHORT": {
                "1m": f"Regime: {regime} | ADX: {adx:.1f}",
                "1w": f"4H WickHigh:{wick_ctx['upper_wick_zone'][1]:.6g} | SSL:{wick_ctx['ssl_ref']:.6g}",
                "1d": f"{vol_label} | CVD Slope:{exec_15m['cvd_slope']:.1f}",
                "15m": f"Sweep:{exec_15m['sweep_bear']} | MSS:{exec_15m['mss_bear']} | ShortScore:{cand_short['score']}/100",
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
                and best["sweep_ok"]
                and len(best["chase_reasons"]) == 0
            ),
            "confirmation_evidence": evidence_str,
            "best_candidate": f"4H-15M-SWEEP-MSS-FVG-{chosen_dir} ({chosen_score}/100)",
            "tp4": best["tp4"],
            "final_target": best["final_target"],
            "rr_ratio": f"1 : {best['tp2_rr']:.2f}",
            "invalidation_level": best["stop_loss"],
            "time_window": "Swing (1-7 أيام — أو إلغاء فوري عند كسر مستوى الإبطال)",
            "score_breakdown": best["breakdown"],
            "news_filter": self.news_filter_status,
            "oi_status": self.oi_status,
            "diagnostics": diagnostics,
        }

        if qualified:
            reason_txt = (
                f"4H-15M-SWEEP-MSS-FVG {chosen_dir} [{tier}] [{best['entry_status']}/{best['alignment_status']}] in {regime} | "
                f"4H_Wick:{best['breakdown']['Wick_4H']:.0f}/24, 15M_Sweep:{best['breakdown']['Sweep_15M']:.0f}/26, "
                f"MSS/FVG:{best['breakdown']['MSS_BOS_FVG']:.0f}/24, Flow:{best['breakdown']['Flow_Vol']:.0f}/16, "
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
                "signal_expiry": "Swing (1-7 أيام — أو إلغاء فوري عند كسر مستوى الإبطال)",
                "zone_source": best["zone_source"],
                "reason": reason_txt,
                "details": details,
            }
            logger.info(
                "4H-15M-SWEEP-MSS-FVG ACCEPTED %s score=%s/100 entry=%s align=%s regime=%s rvol=%.2fx rr=%.2f",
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
            "4H-15M-SWEEP-MSS-FVG REJECTED candidate=%s score=%s/100 reason=%s",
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
