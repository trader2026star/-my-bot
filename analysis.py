import logging
import math
import uuid
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

logger = logging.getLogger("SweepStructureAtrEngine")


class StrategyEngine:
    """
    MY EXPERT - LIQUIDITY SWEEP + STRUCTURE CONFIRMATION (SMC + ATR)
    1. Filter 1: Liquidity Sweep of swing high/low with close back inside level (reject true breakouts).
    2. Filter 2: BOS / CHoCH confirmation within 3 candles after reclaim.
    3. Filter 3: 4H EMA50 vs EMA200 bias (halves position size on counter-trend if allowed).
    4. Execution & Risk: Stop = 2*ATR (<= 3.0% of entry), Limit Entry = 0.5*ATR from current price (4h expiry),
       +1R half-close & Breakeven, Final Target 2R-3R or EMA20 close, risk 1%-2%.
    """

    def __init__(
        self,
        capital: float = 10000.0,
        risk_per_trade: float = 0.015,
        min_score: int = 75,
        max_stop_pct: float = 3.0,
        auto_min_score: int = 75,
        max_auto_risk_pct: float = 2.0,
    ) -> None:
        self.capital = max(float(capital or 10000.0), 100.0)
        raw_risk = float(risk_per_trade if risk_per_trade is not None else 0.015)
        if raw_risk > 1.0:
            raw_risk = raw_risk / 100.0
        self.default_risk_pct = min(max(raw_risk, 0.01), 0.02)
        self.max_risk_cap_pct = min(
            max(float(max_auto_risk_pct or 2.0), 1.0), 2.0
        ) / 100.0
        self.risk_per_trade = self.default_risk_pct
        self.min_score = max(int(min_score if min_score is not None else 75), 0)
        self.auto_min_score = max(
            int(auto_min_score if auto_min_score is not None else 75), 0
        )
        self.max_stop_pct = min(max(float(max_stop_pct or 3.0), 0.2), 3.0)
        self.max_funding_rate = 0.001  # 0.1% per 8h
        self.min_volume_24h_usd = 50_000_000.0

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
        ema20 = float(self.calculate_ema(closes, min(20, len(closes))).iloc[-1])
        if ema50 > ema200:
            bias = "BULLISH"
        elif ema50 < ema200:
            bias = "BEARISH"
        else:
            bias = "NEUTRAL"
        return {
            "bias": bias,
            "ema50": ema50,
            "ema200": ema200,
            "ema20": ema20,
        }

    def _detect_sweep_and_structure(self, df: pd.DataFrame) -> Dict[str, Any]:
        """
        Detects:
        - Filter 1: Liquidity Sweep of prior structural swing low/high with close back inside level.
          Rejects true breakouts that close outside the swept level on the sweep candle.
        - Filter 2: BOS / CHoCH confirmation within 3 candles after reclaim.
        """
        n = len(df)
        highs = df["high"].astype(float).values
        lows = df["low"].astype(float).values
        closes = df["close"].astype(float).values
        vols = df["volume"].astype(float).values

        ema20 = float(self.calculate_ema(df["close"], min(20, n)).iloc[-1])

        win = min(20, max(1, n - 1))
        prev_vols = vols[-(win + 1) : -1] if n > win else vols[:-1]
        avg_vol = (
            float(np.mean(prev_vols))
            if len(prev_vols) > 0 and float(np.mean(prev_vols)) > 0
            else max(float(vols[-1]), 1.0)
        )
        rvol = float(vols[-1]) / max(avg_vol, 1e-9)

        # Bullish sweep: look back up to 6 candles for a sweep of prior swing low with close >= level
        bull_sweep_idx: Optional[int] = None
        bull_level: Optional[float] = None
        bull_true_break = False

        look_start = max(5, n - 6)
        for idx in range(look_start, n):
            ref_slice_low = lows[max(0, idx - 12) : idx - 1]
            if len(ref_slice_low) < 2:
                continue
            struct_low = float(np.min(ref_slice_low))
            # Check if candle idx pierced below struct_low
            if lows[idx] < struct_low:
                if closes[idx] >= struct_low:
                    # Closed back inside level -> valid sweep reclaim
                    bull_sweep_idx = idx
                    bull_level = struct_low
                    bull_true_break = False
                else:
                    # Closed outside level -> true breakdown
                    bull_true_break = True

        # Bearish sweep: look back up to 6 candles for a sweep of prior swing high with close <= level
        bear_sweep_idx: Optional[int] = None
        bear_level: Optional[float] = None
        bear_true_break = False

        for idx in range(look_start, n):
            ref_slice_high = highs[max(0, idx - 12) : idx - 1]
            if len(ref_slice_high) < 2:
                continue
            struct_high = float(np.max(ref_slice_high))
            if highs[idx] > struct_high:
                if closes[idx] <= struct_high:
                    bear_sweep_idx = idx
                    bear_level = struct_high
                    bear_true_break = False
                else:
                    bear_true_break = True

        # Filter 2: BOS / CHoCH within 3 candles from sweep reclaim
        bull_confirmed = False
        bull_struct_type = "NONE"
        bull_within_3 = False
        if bull_sweep_idx is not None and bull_level is not None:
            candles_since = (n - 1) - bull_sweep_idx
            bull_within_3 = 0 <= candles_since <= 3
            if bull_within_3:
                start_c = max(1, bull_sweep_idx)
                for c_idx in range(start_c, n):
                    prev_swing_high = float(np.max(highs[max(0, c_idx - 5) : c_idx]))
                    prev_swing_low = float(np.min(lows[max(0, c_idx - 5) : c_idx]))
                    if closes[c_idx] > prev_swing_high:
                        bull_confirmed = True
                        if closes[bull_sweep_idx] < prev_swing_low:
                            bull_struct_type = "CHoCH"
                        else:
                            bull_struct_type = "BOS"
                        break

        bear_confirmed = False
        bear_struct_type = "NONE"
        bear_within_3 = False
        if bear_sweep_idx is not None and bear_level is not None:
            candles_since = (n - 1) - bear_sweep_idx
            bear_within_3 = 0 <= candles_since <= 3
            if bear_within_3:
                start_c = max(1, bear_sweep_idx)
                for c_idx in range(start_c, n):
                    prev_swing_low = float(np.min(lows[max(0, c_idx - 5) : c_idx]))
                    prev_swing_high = float(np.max(highs[max(0, c_idx - 5) : c_idx]))
                    if closes[c_idx] < prev_swing_low:
                        bear_confirmed = True
                        if closes[bear_sweep_idx] > prev_swing_high:
                            bear_struct_type = "CHoCH"
                        else:
                            bear_struct_type = "BOS"
                        break

        recent_high = float(np.max(highs[max(0, n - 12) :]))
        recent_low = float(np.min(lows[max(0, n - 12) :]))

        return {
            "rvol": round(rvol, 2),
            "vol_spike": rvol >= 1.2,
            "ema20": ema20,
            "recent_high": recent_high,
            "recent_low": recent_low,
            "bull_sweep_ok": bull_sweep_idx is not None and not bull_true_break,
            "bull_true_break": bull_true_break,
            "bull_level": bull_level if bull_level is not None else recent_low,
            "bull_confirmed": bull_confirmed,
            "bull_within_3": bull_within_3,
            "bull_struct_type": bull_struct_type,
            "bear_sweep_ok": bear_sweep_idx is not None and not bear_true_break,
            "bear_true_break": bear_true_break,
            "bear_level": bear_level if bear_level is not None else recent_high,
            "bear_confirmed": bear_confirmed,
            "bear_within_3": bear_within_3,
            "bear_struct_type": bear_struct_type,
        }

    def _classify_regime(self, df_4h: pd.DataFrame, adx: float, atr: float) -> str:
        closes = df_4h["close"].astype(float)
        last_c = float(closes.iloc[-1])
        atr_pct = (atr / max(last_c, 1e-9)) * 100.0
        ema50 = float(self.calculate_ema(closes, min(50, len(closes))).iloc[-1])

        if atr_pct >= 5.0:
            return "High Volatility"
        if atr_pct <= 0.8:
            return "Low Volatility"
        if adx >= 22.0 and last_c > ema50:
            return "Strong Bullish Trend"
        if adx >= 22.0 and last_c < ema50:
            return "Strong Bearish Trend"
        return "Sideways Market"

    def _evaluate_direction(
        self,
        direction: str,
        live_price: float,
        atr_tf: float,
        regime: str,
        struct_info: Dict[str, Any],
        bias_4h: Dict[str, Any],
        btc_bullish: Optional[bool],
        funding_rate: Optional[float] = None,
        volume_24h_usd: Optional[float] = None,
    ) -> Dict[str, Any]:
        is_long = direction == "LONG"
        atr_val = max(float(atr_tf or 0.0), live_price * 0.002)
        rvol = float(struct_info.get("rvol") or 1.0)
        h4_bias = str(bias_4h.get("bias") or "NEUTRAL")

        if is_long:
            sweep_ok = bool(struct_info.get("bull_sweep_ok"))
            true_break = bool(struct_info.get("bull_true_break"))
            struct_ok = bool(struct_info.get("bull_confirmed"))
            within_3 = bool(struct_info.get("bull_within_3"))
            struct_type = str(struct_info.get("bull_struct_type") or "NONE")
            swept_level = float(struct_info.get("bull_level") or struct_info["recent_low"])
            trend_aligned = h4_bias == "BULLISH"
            trend_counter = h4_bias == "BEARISH"
        else:
            sweep_ok = bool(struct_info.get("bear_sweep_ok"))
            true_break = bool(struct_info.get("bear_true_break"))
            struct_ok = bool(struct_info.get("bear_confirmed"))
            within_3 = bool(struct_info.get("bear_within_3"))
            struct_type = str(struct_info.get("bear_struct_type") or "NONE")
            swept_level = float(struct_info.get("bear_level") or struct_info["recent_high"])
            trend_aligned = h4_bias == "BEARISH"
            trend_counter = h4_bias == "BULLISH"

        # Limit order at 0.5 * ATR from current price
        limit_offset = 0.5 * atr_val
        if is_long:
            limit_entry = max(live_price - limit_offset, 1e-9)
            entry_low = min(limit_entry, live_price)
            entry_high = max(limit_entry, live_price)
            stop_loss = max(limit_entry - (2.0 * atr_val), 1e-9)
            risk_dist = max(limit_entry - stop_loss, limit_entry * 0.001)
            tp1 = limit_entry + (1.0 * risk_dist)   # +1R: half position + Breakeven
            tp2 = limit_entry + (2.0 * risk_dist)   # 2R
            tp3 = limit_entry + (2.5 * risk_dist)   # 2.5R
            tp4 = limit_entry + (3.0 * risk_dist)   # 3R
            zone_src = f"LIMIT 0.5*ATR + SWEEP + {struct_type if struct_ok else 'PENDING_STRUCT'}"
        else:
            limit_entry = max(live_price + limit_offset, 1e-9)
            entry_low = min(live_price, limit_entry)
            entry_high = max(live_price, limit_entry)
            stop_loss = limit_entry + (2.0 * atr_val)
            risk_dist = max(stop_loss - limit_entry, limit_entry * 0.001)
            tp1 = max(limit_entry - (1.0 * risk_dist), 1e-9)
            tp2 = max(limit_entry - (2.0 * risk_dist), 1e-9)
            tp3 = max(limit_entry - (2.5 * risk_dist), 1e-9)
            tp4 = max(limit_entry - (3.0 * risk_dist), 1e-9)
            zone_src = f"LIMIT 0.5*ATR + SWEEP + {struct_type if struct_ok else 'PENDING_STRUCT'}"

        # Stop distance is 2*ATR from entry
        stop_dist_2atr = 2.0 * atr_val
        risk_pct = (stop_dist_2atr / max(limit_entry, 1e-9)) * 100.0
        tp2_rr = abs(tp2 - limit_entry) / max(risk_dist, 1e-9)

        # Scoring (0..100)
        p_sweep = 35.0 if sweep_ok else 0.0
        p_struct = 35.0 if struct_ok else (10.0 if within_3 else 0.0)
        p_trend = 15.0 if trend_aligned else (5.0 if h4_bias == "NEUTRAL" else 0.0)
        p_vol = 10.0 if rvol >= 1.0 else 5.0
        p_btc = 5.0 if (btc_bullish is not False if is_long else btc_bullish is False) else 2.0

        total_score = int(
            round(min(max(p_sweep + p_struct + p_trend + p_vol + p_btc, 0.0), 100.0))
        )

        # Strict rejection rules
        reject_reasons: List[str] = []
        if true_break and not sweep_ok:
            reject_reasons.append("True breakout closed outside level (rejected)")
        if not sweep_ok:
            reject_reasons.append("No valid Liquidity Sweep reclaim")
        if not within_3:
            reject_reasons.append("BOS/CHoCH window (>3 candles since reclaim) expired")
        elif not struct_ok:
            reject_reasons.append("Waiting for BOS/CHoCH confirmation within 3 candles")
        if risk_pct > self.max_stop_pct:
            reject_reasons.append(f"2*ATR stop > {self.max_stop_pct:.2f}% ({risk_pct:.2f}%)")
        if funding_rate is not None and float(funding_rate) > self.max_funding_rate:
            reject_reasons.append(f"Funding rate > 0.1% ({float(funding_rate)*100:.3f}%)")
        if volume_24h_usd is not None and float(volume_24h_usd) < self.min_volume_24h_usd:
            reject_reasons.append("24h volume < $50M")
        if total_score < self.min_score:
            reject_reasons.append(f"Score below {self.min_score} ({total_score}/100)")

        entry_status = "LIMIT_0.5ATR" if (sweep_ok and struct_ok) else "WAIT_CONFIRM"
        alignment_status = (
            "ALIGNED_4H"
            if trend_aligned
            else ("COUNTER_4H_HALF_RISK" if trend_counter else "NEUTRAL_4H")
        )
        filter_path = (
            f"Sweep({'OK' if sweep_ok else 'NO'}) -> Reclaim -> {struct_type if struct_ok else 'NO_BOS_CHOCH'} -> 4H:{h4_bias}"
        )

        return {
            "direction": direction,
            "score": total_score,
            "entry_low": round(entry_low, 8),
            "entry_high": round(entry_high, 8),
            "entry_price": round(limit_entry, 8),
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
            "struct_ok": struct_ok,
            "within_3": within_3,
            "struct_type": struct_type,
            "swept_level": swept_level,
            "trend_aligned": trend_aligned,
            "trend_counter": trend_counter,
            "filter_path": filter_path,
            "chase_reasons": reject_reasons,
            "breakdown": {
                "Sweep": p_sweep,
                "BOS_CHoCH": p_struct,
                "Trend_4H": p_trend,
                "Volume": p_vol,
                "BTC": p_btc,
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
            return "QUALIFIED"
        if score >= 60:
            return "WATCH"
        return "REJECTED"

    def calculate_risk_management(
        self,
        entry_price: float,
        stop_loss: float,
        risk_pct: Optional[float] = None,
        regime: str = "Sideways Market",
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

        if regime == "High Volatility":
            lev_txt = "2x (حذر — تقلب مرتفع)"
        elif regime in ("Strong Bullish Trend", "Strong Bearish Trend"):
            lev_txt = "3x (معتدل — اتجاه قوي)"
        else:
            lev_txt = "2x (معتدل)"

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
        """
        At +1R (TP1): close half position, move stop to Breakeven.
        Final target: 2R-3R (TP2..TP4) or exit on close below/above EMA20.
        """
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
            return {"action": "HOLD", "new_stop_loss": sl, "r_result": 0.0, "message": ""}

        risk_per_unit = max(abs(entry - sl), entry * 0.001) if sl > 0 else entry * 0.01

        ema20_breach = False
        if candles_15m:
            df_c = self._closed_df(self.prepare_dataframe(candles_15m))
            if len(df_c) >= 5:
                ema20_val = float(self.calculate_ema(df_c["close"], min(20, len(df_c))).iloc[-1])
                last_close = float(df_c["close"].iloc[-1])
                if side == "LONG" and last_close < ema20_val:
                    ema20_breach = True
                elif side == "SHORT" and last_close > ema20_val:
                    ema20_breach = True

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
            if tp4 > 0 and cur >= tp4:
                return {
                    "action": "TP4_REACHED",
                    "new_stop_loss": max(sl, tp2 if tp2 > 0 else entry),
                    "r_result": 3.0,
                    "message": "🏆 تحقق الهدف النهائي (3R / TP4) بالكامل.",
                }
            if tp3 > 0 and cur >= tp3:
                return {
                    "action": "TP3_REACHED",
                    "new_stop_loss": max(sl, tp1 if tp1 > 0 else entry),
                    "r_result": 2.5,
                    "message": "🥉 تحقق هدف (2.5R / TP3) — استمر نحو 3R أو راقب EMA20.",
                }
            if tp2 > 0 and cur >= tp2:
                return {
                    "action": "TP2_REACHED",
                    "new_stop_loss": max(sl, tp1 if tp1 > 0 else entry),
                    "r_result": 2.0,
                    "message": "🥈 تحقق هدف (2R / TP2) — يمكن جني الربح أو المتابعة حتى 3R / كسر EMA20.",
                }
            if ema20_breach and cur > entry:
                return {
                    "action": "EMA20_EXIT",
                    "new_stop_loss": cur,
                    "r_result": round(max(r_now, 0.0), 2),
                    "message": f"📉 إغلاق أسفل EMA20 — خروج تأميني بعائد ({r_now:+.2f}R).",
                }
            if tp1 > 0 and cur >= tp1:
                return {
                    "action": "TP1_REACHED",
                    "new_stop_loss": max(sl, entry),
                    "r_result": 1.0,
                    "message": "🥇 تحقق (+1R): أغلق نصف المركز وانقل وقف الخسارة إلى نقطة التعادل (Breakeven).",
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
            if tp4 > 0 and cur <= tp4:
                return {
                    "action": "TP4_REACHED",
                    "new_stop_loss": min(sl, tp2) if (sl > 0 and tp2 > 0) else entry,
                    "r_result": 3.0,
                    "message": "🏆 تحقق الهدف النهائي (3R / TP4) بالكامل.",
                }
            if tp3 > 0 and cur <= tp3:
                return {
                    "action": "TP3_REACHED",
                    "new_stop_loss": min(sl, tp1) if (sl > 0 and tp1 > 0) else entry,
                    "r_result": 2.5,
                    "message": "🥉 تحقق هدف (2.5R / TP3) — استمر نحو 3R أو راقب EMA20.",
                }
            if tp2 > 0 and cur <= tp2:
                return {
                    "action": "TP2_REACHED",
                    "new_stop_loss": min(sl, tp1) if (sl > 0 and tp1 > 0) else entry,
                    "r_result": 2.0,
                    "message": "🥈 تحقق هدف (2R / TP2) — يمكن جني الربح أو المتابعة حتى 3R / اختراق EMA20.",
                }
            if ema20_breach and cur < entry:
                return {
                    "action": "EMA20_EXIT",
                    "new_stop_loss": cur,
                    "r_result": round(max(r_now, 0.0), 2),
                    "message": f"📈 إغلاق أعلى EMA20 — خروج تأميني بعائد ({r_now:+.2f}R).",
                }
            if tp1 > 0 and cur <= tp1:
                be_sl = entry if sl <= 0 or sl > entry else sl
                return {
                    "action": "TP1_REACHED",
                    "new_stop_loss": be_sl,
                    "r_result": 1.0,
                    "message": "🥇 تحقق (+1R): أغلق نصف المركز وانقل وقف الخسارة إلى نقطة التعادل (Breakeven).",
                }

        return {"action": "HOLD", "new_stop_loss": sl, "r_result": 0.0, "message": ""}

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

        # Primary signal timeframe: 1H if available, else 15M, else 4H
        if df_1h is not None and len(df_1h) >= 6:
            exec_df = df_1h
            tf_label = "1H"
        elif df_15m is not None and len(df_15m) >= 6:
            exec_df = df_15m
            tf_label = "15M"
        else:
            exec_df = df_4h
            tf_label = "4H"

        if len(df_4h) < 5 and len(exec_df) < 5:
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
                        "best_candidate": "SWEEP-BOS-CHOCH-ATR",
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

        atr_4h_s = self._calculate_atr(df_4h, 14)
        atr_4h = float(atr_4h_s.iloc[-1]) if not atr_4h_s.empty else max(closed_price * 0.01, 1e-8)

        atr_tf_s = self._calculate_atr(exec_df, 14)
        atr_tf = float(atr_tf_s.iloc[-1]) if not atr_tf_s.empty else atr_4h

        adx = self._calculate_adx(df_4h, 14)
        regime = self._classify_regime(df_4h, adx, atr_4h)
        bias_4h = self._trend_4h_bias(df_4h)
        struct_info = self._detect_sweep_and_structure(exec_df)

        cand_long = self._evaluate_direction(
            "LONG",
            live_price,
            atr_tf,
            regime,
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
            regime,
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
            and best["sweep_ok"]
            and best["struct_ok"]
            and best["within_3"]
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
            f"TF:{tf_label} | ATR({tf_label}):{atr_tf:.6g} | "
            f"Sweep:{'YES' if best['sweep_ok'] else 'NO'} | Struct:{best['struct_type']}"
        )
        liq_desc = (
            f"Swept Level @ {best['swept_level']:.6g} | 4H {bias_4h['bias']} (EMA50/200)"
        )
        evidence_str = f"{best['filter_path']} | Limit 0.5*ATR & Stop 2*ATR ({tf_label})"

        diagnostics = {
            "LONG": {
                "1m": f"Regime: {regime} | ADX: {adx:.1f} | 4H Bias: {bias_4h['bias']}",
                "1w": f"SweptLow:{struct_info['bull_level']:.6g} | SwingHigh:{struct_info['recent_high']:.6g}",
                "1d": f"{vol_label} | ATR({tf_label}):{atr_tf:.6g} | Stop2ATR:{cand_long['risk_pct']:.2f}%",
                "15m": f"Sweep:{cand_long['sweep_ok']} | Struct:{cand_long['struct_ok']}({cand_long['struct_type']}) | Score:{cand_long['score']}/100",
            },
            "SHORT": {
                "1m": f"Regime: {regime} | ADX: {adx:.1f} | 4H Bias: {bias_4h['bias']}",
                "1w": f"SweptHigh:{struct_info['bear_level']:.6g} | SwingLow:{struct_info['recent_low']:.6g}",
                "1d": f"{vol_label} | ATR({tf_label}):{atr_tf:.6g} | Stop2ATR:{cand_short['risk_pct']:.2f}%",
                "15m": f"Sweep:{cand_short['sweep_ok']} | Struct:{cand_short['struct_ok']}({cand_short['struct_type']}) | Score:{cand_short['score']}/100",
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
            "obv_aligned": bool(best["sweep_ok"] and best["struct_ok"]),
            "ignition_ready": bool(best["sweep_ok"] and best["struct_ok"] and best["trend_aligned"]),
            "confirmation_evidence": evidence_str,
            "best_candidate": f"SWEEP-RECLAIM-{best['struct_type']}-{chosen_dir} ({chosen_score}/100)",
            "filter_path": best["filter_path"],
            "tp4": best["tp4"],
            "final_target": best["final_target"],
            "rr_ratio": f"1 : {best['tp2_rr']:.2f}",
            "invalidation_level": best["stop_loss"],
            "time_window": "Limit 0.5*ATR (إلغاء الأمر إذا لم يُنفذ خلال 4 ساعات) | +1R نصف المركز ووقف تعادل",
            "score_breakdown": best["breakdown"],
            "news_filter": self.news_filter_status,
            "oi_status": self.oi_status,
            "diagnostics": diagnostics,
        }

        if qualified:
            reason_txt = (
                f"SWEEP+RECLAIM+{best['struct_type']} {chosen_dir} [{tier}] [{best['alignment_status']}] | "
                f"Sweep:{best['breakdown']['Sweep']:.0f}/35, Struct:{best['breakdown']['BOS_CHoCH']:.0f}/35, "
                f"4H:{best['breakdown']['Trend_4H']:.0f}/15, Vol:{best['breakdown']['Volume']:.0f}/10, BTC:{best['breakdown']['BTC']:.0f}/5"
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
                "signal_expiry": "Limit 0.5*ATR (إلغاء الأمر إذا لم يُنفذ خلال 4 ساعات)",
                "zone_source": best["zone_source"],
                "filter_path": best["filter_path"],
                "reason": reason_txt,
                "details": details,
            }
            logger.info(
                "SWEEP-STRUCT-ATR ACCEPTED %s score=%s/100 path=%s stop_pct=%.2f%%",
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
                "reason": wait_reason,
                "details": details,
            },
        )
