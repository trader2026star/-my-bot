import logging
import uuid
from datetime import datetime, timezone
import numpy as np
import pandas as pd

logger = logging.getLogger("StrategyEngine")

SIGNAL_EXPIRY_SECONDS = 86400 * 7
MIN_SCORE_DEFAULT = 75
MIN_TP2_RR = 1.25


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def _new_signal_id():
    return uuid.uuid4().hex[:16]


def build_signal(
    direction,
    entry_low,
    entry_high,
    stop_loss,
    take_profits,
    score,
    rsi,
    atr,
    reason,
    details=None,
):
    return {
        "signal_id": _new_signal_id(),
        "created_at": _now_iso(),
        "expires_at_seconds": SIGNAL_EXPIRY_SECONDS,
        "direction": direction,
        "entry_low": float(entry_low),
        "entry_high": float(entry_high),
        "stop_loss": float(stop_loss),
        "take_profits": [float(tp) for tp in take_profits],
        "score": int(score),
        "rsi": float(rsi),
        "atr": float(atr),
        "reason": str(reason),
        "details": details or {},
    }


class StrategyEngine:
    """LONG_ZONE_PULLBACK engine:
    - Macro & Daily bullish bias (1M / 1W / 1D)
    - Anti-Chase pullback entry zone below or at current price
    - 1H Bullish FVG + Bullish Order Block + 15m Liquidity Sweep + 15m CHoCH/BOS confirmation
    - Main SL, Wide SL, TP1/TP2/TP3, RSI, ATR, PoC, and post-TP momentum guard
    """

    def __init__(self, capital=10000.0, risk_per_trade=0.01, min_score=MIN_SCORE_DEFAULT):
        self.capital = max(1.0, float(capital))
        self.risk_per_trade = min(0.02, max(0.005, float(risk_per_trade)))
        self.min_score = int(min_score)

    def calculate_rsi(self, series, period=14):
        s = pd.to_numeric(series, errors="coerce")
        delta = s.diff()
        gain = delta.clip(lower=0)
        loss = -delta.clip(upper=0)
        avg_gain = gain.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
        avg_loss = loss.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
        rs = avg_gain / avg_loss.replace(0, 1e-10)
        return (100 - (100 / (1 + rs))).replace([np.inf, -np.inf], np.nan).fillna(50)

    def calculate_atr(self, df, period=14):
        h = pd.to_numeric(df["high"], errors="coerce")
        l = pd.to_numeric(df["low"], errors="coerce")
        c = pd.to_numeric(df["close"], errors="coerce")
        tr = pd.concat(
            [h - l, (h - c.shift()).abs(), (l - c.shift()).abs()],
            axis=1,
        ).max(axis=1)
        return (
            tr.ewm(alpha=1.0 / period, min_periods=period, adjust=False)
            .mean()
            .replace([np.inf, -np.inf], np.nan)
            .fillna(0)
        )

    def calculate_ema(self, series, period):
        s = pd.to_numeric(series, errors="coerce")
        eff_period = min(period, max(2, len(s)))
        return s.ewm(span=eff_period, adjust=False, min_periods=1).mean()

    def calculate_adx(self, df, period=14):
        try:
            if df is None or len(df) < 8:
                return pd.Series(
                    [25.0] * (len(df) if df is not None else 1),
                    index=df.index if df is not None else None,
                )
            eff = min(period, max(3, len(df) - 2))
            h = pd.to_numeric(df["high"], errors="coerce")
            l = pd.to_numeric(df["low"], errors="coerce")
            c = pd.to_numeric(df["close"], errors="coerce")
            plus_dm_raw = h.diff()
            minus_dm_raw = -l.diff()
            plus_dm = pd.Series(
                np.where(
                    (plus_dm_raw > minus_dm_raw) & (plus_dm_raw > 0),
                    plus_dm_raw,
                    0.0,
                ),
                index=df.index,
            )
            minus_dm = pd.Series(
                np.where(
                    (minus_dm_raw > plus_dm_raw) & (minus_dm_raw > 0),
                    minus_dm_raw,
                    0.0,
                ),
                index=df.index,
            )
            tr = pd.concat(
                [h - l, (h - c.shift()).abs(), (l - c.shift()).abs()],
                axis=1,
            ).max(axis=1)
            atr = tr.ewm(alpha=1.0 / eff, min_periods=1, adjust=False).mean()
            plus_di = (
                100
                * plus_dm.ewm(alpha=1.0 / eff, min_periods=1, adjust=False).mean()
                / atr.replace(0, 1e-10)
            )
            minus_di = (
                100
                * minus_dm.ewm(alpha=1.0 / eff, min_periods=1, adjust=False).mean()
                / atr.replace(0, 1e-10)
            )
            dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, 1e-10)
            adx = dx.ewm(alpha=1.0 / eff, min_periods=1, adjust=False).mean()
            return adx.replace([np.inf, -np.inf], np.nan).fillna(25.0)
        except Exception:
            return pd.Series([25.0] * len(df), index=df.index)

    def calculate_macd(self, series, fast=12, slow=26, signal=9):
        s = pd.to_numeric(series, errors="coerce")
        f_p = min(fast, max(2, len(s) // 2))
        s_p = min(slow, max(f_p + 2, len(s)))
        sig_p = min(signal, max(2, f_p))
        exp1 = s.ewm(span=f_p, adjust=False).mean()
        exp2 = s.ewm(span=s_p, adjust=False).mean()
        macd_line = exp1 - exp2
        signal_line = macd_line.ewm(span=sig_p, adjust=False).mean()
        hist = macd_line - signal_line
        return macd_line, signal_line, hist

    def calculate_poc(self, df_1h, df_daily, fallback_price):
        """Approximates Point of Control (PoC) from volume-weighted price buckets."""
        try:
            src = df_1h if (df_1h is not None and len(df_1h) >= 20) else df_daily
            if src is None or len(src) < 10:
                return float(fallback_price)
            sub = src.tail(60).copy()
            typical = (sub["high"] + sub["low"] + sub["close"]) / 3.0
            vol = (
                pd.to_numeric(sub["volume"], errors="coerce")
                .fillna(1.0)
                .clip(lower=1e-6)
            )
            bins = 24
            min_p = float(typical.min())
            max_p = float(typical.max())
            if max_p <= min_p:
                return float(fallback_price)
            edges = np.linspace(min_p, max_p, bins + 1)
            bucket_vol = np.zeros(bins, dtype=float)
            for p_val, v_val in zip(
                typical.to_numpy(dtype=float), vol.to_numpy(dtype=float)
            ):
                idx = int(np.searchsorted(edges, p_val, side="right")) - 1
                idx = min(max(idx, 0), bins - 1)
                bucket_vol[idx] += v_val
            best_idx = int(np.argmax(bucket_vol))
            poc = 0.5 * (edges[best_idx] + edges[best_idx + 1])
            return float(poc) if poc > 0 else float(fallback_price)
        except Exception:
            return float(fallback_price)

    def _detect_1h_fvg(self, df_1h, price):
        """Detects recent, unmitigated bullish FVG (candle[i-2].high < candle[i].low) on 1H."""
        closed_1h = self._closed_slice(df_1h, keep_min_bars=6)
        if closed_1h is None or len(closed_1h) < 5:
            return {"found": False, "low": None, "high": None, "near": False}
        sub = closed_1h.tail(36).reset_index(drop=True)
        highs = sub["high"].to_numpy(dtype=float)
        lows = sub["low"].to_numpy(dtype=float)
        for i in range(len(sub) - 1, 1, -1):
            gap_low = highs[i - 2]
            gap_high = lows[i]
            if gap_high > gap_low and ((gap_high - gap_low) / max(price, 1e-12)) >= 0.0015:
                subsequent_lows = lows[i + 1 :] if (i + 1) < len(sub) else np.array([])
                mitigated = (
                    len(subsequent_lows) > 0
                    and float(np.min(subsequent_lows))
                    <= gap_low + (gap_high - gap_low) * 0.25
                )
                if mitigated:
                    continue
                near_zone = (gap_low * 0.985) <= price <= (gap_high * 1.025)
                return {
                    "found": True,
                    "low": float(gap_low),
                    "high": float(gap_high),
                    "near": bool(near_zone),
                }
        return {"found": False, "low": None, "high": None, "near": False}

    def _detect_1h_order_block(self, df_1h, price):
        """Detects a recent bullish Order Block (last bearish candle before a bullish impulse)."""
        closed_1h = self._closed_slice(df_1h, keep_min_bars=6)
        if closed_1h is None or len(closed_1h) < 6:
            return {"found": False, "low": None, "high": None, "near": False}
        sub = closed_1h.tail(36).reset_index(drop=True)
        opens = sub["open"].to_numpy(dtype=float)
        highs = sub["high"].to_numpy(dtype=float)
        lows = sub["low"].to_numpy(dtype=float)
        closes = sub["close"].to_numpy(dtype=float)

        for i in range(len(sub) - 2, 0, -1):
            is_bearish = closes[i] < opens[i]
            if not is_bearish:
                continue
            impulse_window = closes[i + 1 : min(len(sub), i + 4)]
            if len(impulse_window) == 0:
                continue
            broke_ob_high = float(np.max(impulse_window)) > highs[i]
            if not broke_ob_high:
                continue
            later_lows = lows[i + 2 :] if (i + 2) < len(sub) else np.array([])
            invalidated = len(later_lows) > 0 and float(np.min(later_lows)) < lows[i]
            if invalidated:
                continue
            ob_low = float(lows[i])
            ob_high = float(highs[i])
            near_ob = (ob_low * 0.985) <= price <= (ob_high * 1.03)
            return {
                "found": True,
                "low": ob_low,
                "high": ob_high,
                "near": bool(near_ob),
            }
        return {"found": False, "low": None, "high": None, "near": False}

    def _detect_liquidity_sweep_15m(self, df_15m):
        """Checks for bullish liquidity sweep (wick below recent swing low with closed reclaim) on 15m."""
        closed_15m = self._closed_slice(df_15m, keep_min_bars=12)
        if closed_15m is None or len(closed_15m) < 12:
            return {"swept": False, "sweep_low": None}
        lows = closed_15m["low"].to_numpy(dtype=float)
        closes = closed_15m["close"].to_numpy(dtype=float)
        recent_swing_low = float(np.min(lows[-10:-1]))
        last_low = float(lows[-1])
        last_close = float(closes[-1])
        swept = (last_low < recent_swing_low) and (last_close > recent_swing_low)
        return {"swept": bool(swept), "sweep_low": last_low if swept else None}

    def _detect_15m_choch_bos(self, df_15m):
        """Detects bullish CHoCH or BOS on closed 15m candles (close breaking recent swing high)."""
        closed_15m = self._closed_slice(df_15m, keep_min_bars=14)
        if closed_15m is None or len(closed_15m) < 14:
            return {"confirmed": False, "tag": "NONE"}
        highs, lows = self._swings(closed_15m.tail(36).reset_index(drop=True), left=2, right=2)
        if len(highs) < 1:
            return {"confirmed": False, "tag": "NONE"}
        last_swing_high = float(highs[-1][1])
        last_close = float(closed_15m["close"].iloc[-1])
        prev_close = float(closed_15m["close"].iloc[-2]) if len(closed_15m) > 1 else last_close

        if last_close > last_swing_high and prev_close <= last_swing_high:
            if len(lows) >= 2 and lows[-1][1] > lows[-2][1]:
                return {"confirmed": True, "tag": "15m BOS"}
            return {"confirmed": True, "tag": "15m CHoCH"}
        return {"confirmed": False, "tag": "NONE"}

    def prepare_dataframe(self, candles):
        if candles is None or len(candles) == 0:
            return pd.DataFrame()
        try:
            df = pd.DataFrame(
                candles, columns=["timestamp", "open", "high", "low", "close", "volume"]
            )
            for col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")
            df = (
                df.dropna()
                .drop_duplicates(subset=["timestamp"])
                .sort_values("timestamp")
                .reset_index(drop=True)
            )
            return df
        except Exception as exc:
            logger.error("prepare_dataframe error: %s", exc)
            return pd.DataFrame()

    def _closed_slice(self, df, keep_min_bars=4):
        if df is None or df.empty:
            return pd.DataFrame()
        if len(df) > keep_min_bars:
            return df.iloc[:-1].reset_index(drop=True)
        return df.reset_index(drop=True)

    def _check_volume_ok(self, df_w, df_daily, price, asset_type):
        try:
            if asset_type != "crypto":
                return True, True
            if df_w is None or len(df_w) < 3:
                return False, False
            vol_series = pd.to_numeric(df_w["volume"], errors="coerce").dropna()
            if len(vol_series) < 2:
                return False, False
            avg_vol_w = float(vol_series.tail(6).mean())
            if avg_vol_w <= 0:
                return False, False
            est_weekly_usd = avg_vol_w * float(price)
            if est_weekly_usd < 500000:
                return False, False
            if df_daily is not None and len(df_daily) >= 10:
                avg_vol_d = float(
                    pd.to_numeric(df_daily["volume"], errors="coerce").tail(14).mean()
                )
                if avg_vol_d * float(price) < 100000:
                    return False, False
            last_vol = float(vol_series.iloc[-1])
            prev_avg = (
                float(vol_series.iloc[:-1].tail(8).mean())
                if len(vol_series) > 1
                else avg_vol_w
            )
            vol_expanded = (prev_avg > 0) and (last_vol >= prev_avg * 1.10)
            return True, vol_expanded
        except Exception:
            return True, False

    def _swings(self, df, left=2, right=2):
        if df is None or len(df) < left + right + 3:
            return [], []
        highs, lows = [], []
        h = df["high"].to_numpy(dtype=float)
        l = df["low"].to_numpy(dtype=float)
        last_confirmed = len(df) - right - 1
        for i in range(left, last_confirmed + 1):
            is_high = (h[i] > np.max(h[i - left : i])) and (
                h[i] >= np.max(h[i + 1 : i + right + 1])
            )
            is_low = (l[i] < np.min(l[i - left : i])) and (
                l[i] <= np.min(l[i + 1 : i + right + 1])
            )
            if is_high:
                highs.append((i, h[i]))
            if is_low:
                lows.append((i, l[i]))
        return highs, lows

    def _macro_long_structure(self, closed_df, label, boost_without_monthly=False):
        min_bars = 4 if label == "1M" else 5
        if closed_df is None or len(closed_df) < min_bars:
            return {
                "ok": False,
                "score": 0,
                "rsi": 50.0,
                "adx": 20.0,
                "reason": f"{label} closed data insufficient",
            }
        close = float(closed_df["close"].iloc[-1])
        op = float(closed_df["open"].iloc[-1])
        fast_p = 8 if label == "1W" else 4
        slow_p = 20 if label == "1W" else 10
        ema_fast = float(self.calculate_ema(closed_df["close"], fast_p).iloc[-1])
        ema_slow = float(self.calculate_ema(closed_df["close"], slow_p).iloc[-1])
        rsi_series = self.calculate_rsi(closed_df["close"])
        rsi = float(rsi_series.iloc[-1])
        rsi_prev = float(rsi_series.iloc[-2]) if len(rsi_series) > 1 else rsi
        adx = float(self.calculate_adx(closed_df).iloc[-1])
        _, _, macd_hist = self.calculate_macd(closed_df["close"])
        hist = float(macd_hist.iloc[-1]) if not macd_hist.empty else 0.0
        hist_prev = float(macd_hist.iloc[-2]) if len(macd_hist) > 1 else hist
        highs, lows = self._swings(
            closed_df, left=2, right=1 if len(closed_df) < 15 else 2
        )

        struct_ok = False
        struct_tag = ""
        if len(highs) >= 2 and len(lows) >= 2:
            prev_h, last_h = highs[-2][1], highs[-1][1]
            prev_l, last_l = lows[-2][1], lows[-1][1]
            if last_h >= prev_h * 0.99 and last_l >= prev_l * 0.985:
                struct_ok = True
                struct_tag = "HH/HL (Closed)"
            elif close > prev_h:
                struct_ok = True
                struct_tag = "Bullish BOS (Closed)"

        mult = 1.35 if (label == "1W" and boost_without_monthly) else 1.0
        score = 0
        reasons = []

        if close >= ema_fast * 0.97:
            score += 11 * mult
            reasons.append(f"{label} closed > EMA{fast_p}")
        if ema_fast >= ema_slow * 0.97:
            score += 9 * mult
            reasons.append(f"EMA{fast_p}>=EMA{slow_p}")
        if hist >= 0:
            score += 7 * mult
            reasons.append("MACD+")
        if struct_ok:
            score += 11 * mult
            reasons.append(struct_tag)

        overextended = (close - ema_fast) > (
            ema_fast * (0.28 if label == "1W" else 0.35)
        )
        if overextended:
            score -= 8
            reasons.append("Extended")

        rebound_confirmed = (close >= op) or (rsi > rsi_prev) or (hist > hist_prev)
        if 45.0 <= rsi <= 66.0:
            score += 6 * mult
            reasons.append(f"RSI({rsi:.1f}) Ideal")
        elif 35.0 <= rsi < 45.0:
            if rebound_confirmed:
                score += 4 * mult
                reasons.append(f"RSI({rsi:.1f}) Rebound OK")
            else:
                score += 1 * mult
                reasons.append(f"RSI({rsi:.1f}) Weak Rebound")
        elif 66.0 < rsi <= 68.0:
            score += 2 * mult
            reasons.append(f"RSI({rsi:.1f})")
        elif rsi > 68.0:
            score -= 10
            reasons.append(f"RSI({rsi:.1f}) Late")
        else:
            reasons.append(f"RSI({rsi:.1f})")

        adx_ok = True
        if label == "1W":
            if adx >= 22.0:
                score += 5 * mult
                reasons.append(f"ADX({adx:.1f}) Strong")
            elif adx >= 20.0:
                score += 2 * mult
                reasons.append(f"ADX({adx:.1f}) OK")
            else:
                adx_ok = False
                score -= 6
                reasons.append(f"ADX({adx:.1f}) Weak")

        min_rsi_floor = 34.0 if label == "1M" else 36.0
        ok = (
            (close >= ema_fast * 0.96)
            and (struct_ok or (ema_fast >= ema_slow * 0.97 and hist >= 0))
            and (rsi >= min_rsi_floor)
            and (rsi <= 68.0)
            and (not overextended)
            and (adx_ok if label == "1W" else True)
        )

        return {
            "ok": ok,
            "score": round(score, 2),
            "rsi": rsi,
            "adx": adx,
            "ema_fast": ema_fast,
            "ema_slow": ema_slow,
            "reason": "، ".join(reasons),
        }

    def _daily_long_timing(self, df_daily):
        closed_d = self._closed_slice(df_daily, keep_min_bars=15)
        if closed_d is None or len(closed_d) < 15:
            return {"ok": False, "score": 0, "reason": "1D closed data insufficient"}
        close = float(closed_d["close"].iloc[-1])
        op = float(closed_d["open"].iloc[-1])
        ema20 = float(self.calculate_ema(closed_d["close"], 20).iloc[-1])
        atr_d = float(self.calculate_atr(closed_d).iloc[-1])
        rsi_d = float(self.calculate_rsi(closed_d["close"]).iloc[-1])

        score = 0
        reasons = []
        bull_d = close >= op * 0.995
        not_chasing = (close - ema20) <= max(2.0 * atr_d, close * 0.065) and rsi_d <= 66.0

        if bull_d:
            score += 9
            reasons.append("1D closed bullish")
        if close >= ema20 * 0.97:
            score += 7
            reasons.append("1D near/above EMA20")
        if 45.0 <= rsi_d <= 66.0:
            score += 5
            reasons.append(f"1D RSI({rsi_d:.1f}) 45-66")
        if not_chasing:
            score += 6
            reasons.append("1D timing OK")
        else:
            score -= 14
            reasons.append(f"1D extended/RSI({rsi_d:.1f})")

        ok = not_chasing and (bull_d or close >= ema20 * 0.97)
        return {
            "ok": ok,
            "score": score,
            "rsi": rsi_d,
            "atr": atr_d,
            "reason": "، ".join(reasons),
        }

    def _micro_15m_timing(self, df_15m, df_1h=None):
        """Closed-candle 15m timing + CHoCH/BOS + liquidity sweep + 1H FVG & OB check."""
        if df_15m is None or len(df_15m) < 25:
            return {
                "ok": True,
                "score": 0,
                "rsi": 50.0,
                "atr_15m": 0.0,
                "closed_confirmed": True,
                "sweep_ok": False,
                "struct_15m": {"confirmed": False, "tag": "NONE"},
                "fvg_1h": {"found": False, "low": None, "high": None, "near": False},
                "ob_1h": {"found": False, "low": None, "high": None, "near": False},
                "reason": "15m N/A",
            }
        closed_15m = self._closed_slice(df_15m, keep_min_bars=20)
        if len(closed_15m) < 20:
            return {
                "ok": True,
                "score": 0,
                "rsi": 50.0,
                "atr_15m": 0.0,
                "closed_confirmed": True,
                "sweep_ok": False,
                "struct_15m": {"confirmed": False, "tag": "NONE"},
                "fvg_1h": {"found": False, "low": None, "high": None, "near": False},
                "ob_1h": {"found": False, "low": None, "high": None, "near": False},
                "reason": "15m short",
            }

        close = float(closed_15m["close"].iloc[-1])
        op = float(closed_15m["open"].iloc[-1])
        high_15m = float(closed_15m["high"].iloc[-1])
        low_15m = float(closed_15m["low"].iloc[-1])

        ema20 = float(self.calculate_ema(closed_15m["close"], 20).iloc[-1])
        ema50 = float(self.calculate_ema(closed_15m["close"], 50).iloc[-1])
        atr_15m = float(self.calculate_atr(closed_15m).iloc[-1])
        rsi_s = self.calculate_rsi(closed_15m["close"])
        rsi_15m = float(rsi_s.iloc[-1])
        rsi_prev = float(rsi_s.iloc[-2]) if len(rsi_s) > 1 else rsi_15m

        recent_high_24 = float(closed_15m["high"].tail(24).max())
        near_local_peak = (recent_high_24 > 0) and (close >= recent_high_24 * 0.996)
        wave_exhausted = (
            rsi_15m >= 72.0
            or ((close - ema20) > max(2.2 * atr_15m, close * 0.025) and rsi_15m >= 65.0)
            or (near_local_peak and rsi_15m >= 68.0)
        )

        prev_close = float(closed_15m["close"].iloc[-2]) if len(closed_15m) > 1 else close
        candle_range = max(high_15m - low_15m, 1e-12)
        lower_wick = max(0.0, min(op, close) - low_15m)
        has_lower_wick_rejection = lower_wick >= (candle_range * 0.35)
        bullish_15m = (close >= op) or (close > prev_close and has_lower_wick_rejection)
        rebound_turning_up = (rsi_15m > rsi_prev) or bullish_15m

        sweep_info = self._detect_liquidity_sweep_15m(df_15m)
        struct_15m = self._detect_15m_choch_bos(df_15m)
        fvg_1h = self._detect_1h_fvg(df_1h, close)
        ob_1h = self._detect_1h_order_block(df_1h, close)

        score = 0
        reasons = []

        if wave_exhausted:
            score -= 15
            reasons.append(f"15m Wave Exhausted (RSI {rsi_15m:.1f})")
        else:
            score += 4
            reasons.append(f"15m No Exhaustion (RSI {rsi_15m:.1f})")

        if close >= ema50 * 0.99:
            score += 3
            reasons.append("15m>=EMA50")

        if rebound_turning_up and not wave_exhausted:
            score += 4
            reasons.append("15m Closed Rebound OK")
        elif not rebound_turning_up:
            score -= 5
            reasons.append("15m Still Pulling/Flat")

        if struct_15m["confirmed"]:
            score += 5
            reasons.append(struct_15m["tag"])

        if sweep_info["swept"]:
            score += 5
            reasons.append("liquidity sweep")

        if fvg_1h["found"]:
            score += 4 if fvg_1h["near"] else 2
            reasons.append("1H FVG")

        if ob_1h["found"]:
            score += 4 if ob_1h["near"] else 2
            reasons.append("1H OB")

        ok = (not wave_exhausted) and rebound_turning_up
        return {
            "ok": ok,
            "score": score,
            "rsi": rsi_15m,
            "atr_15m": atr_15m,
            "closed_confirmed": bool(ok),
            "sweep_ok": bool(sweep_info["swept"]),
            "struct_15m": struct_15m,
            "fvg_1h": fvg_1h,
            "ob_1h": ob_1h,
            "reason": "، ".join(reasons),
        }

    def _long_levels(self, w_closed, m_closed, h1_closed, price, atr_w):
        try:
            w_lows = (
                w_closed["low"].tail(20).to_numpy(dtype=float)
                if (w_closed is not None and len(w_closed) >= 3)
                else np.array([price * 0.94])
            )
            w_highs = (
                w_closed["high"].tail(20).to_numpy(dtype=float)
                if (w_closed is not None and len(w_closed) >= 3)
                else np.array([price * 1.06])
            )
            m_lows = (
                m_closed["low"].tail(12).to_numpy(dtype=float)
                if (m_closed is not None and len(m_closed) >= 2)
                else w_lows
            )
            m_highs = (
                m_closed["high"].tail(12).to_numpy(dtype=float)
                if (m_closed is not None and len(m_closed) >= 2)
                else w_highs
            )
            h1_lows = (
                h1_closed["low"].tail(36).to_numpy(dtype=float)
                if (h1_closed is not None and len(h1_closed) >= 6)
                else np.array([], dtype=float)
            )

            below_all = sorted(
                [v for v in np.concatenate([w_lows, m_lows, h1_lows]) if v < price * 0.992],
                reverse=True,
            )
            above_all = sorted(
                [v for v in np.concatenate([w_highs, m_highs]) if v > price * 1.008]
            )

            key_sup = float(below_all[0]) if len(below_all) > 0 else float(price * 0.94)
            deep_sup = (
                float(below_all[1])
                if len(below_all) > 1
                else float(min(key_sup * 0.96, price * 0.90))
            )
            if deep_sup > key_sup:
                key_sup, deep_sup = deep_sup, key_sup

            res_low = (
                float(above_all[0]) if len(above_all) > 0 else float(price * 1.08)
            )
            res_high = (
                float(above_all[1])
                if len(above_all) > 1
                else float(max(res_low * 1.08, price * 1.16))
            )
            if res_low > res_high:
                res_low, res_high = res_high, res_low

            return {
                "key_support": key_sup,
                "deep_support": deep_sup,
                "resistance_low": res_low,
                "resistance_high": res_high,
            }
        except Exception:
            return {
                "key_support": max(0.0, price * 0.94),
                "deep_support": max(0.0, price * 0.90),
                "resistance_low": price * 1.08,
                "resistance_high": price * 1.16,
            }

    def _build_long_plan(
        self,
        entry_price,
        atr_w,
        atr_15m,
        levels,
        fvg_1h=None,
        ob_1h=None,
        poc_val=None,
    ):
        """Builds a strict pullback zone below or at current price, main SL, wide SL, and TPs."""
        if entry_price <= 0 or atr_w <= 0:
            return None
        max_risk_pct = 14.0
        min_risk_pct = 2.0

        micro_atr = atr_15m if (atr_15m and atr_15m > 0) else (0.15 * atr_w)
        pullback_depth = min(max(1.2 * micro_atr, 0.12 * atr_w), entry_price * 0.05)
        raw_low = max(0.0, entry_price - pullback_depth)
        raw_high = max(
            raw_low * 1.004,
            min(
                entry_price - max(0.25 * micro_atr, entry_price * 0.004),
                entry_price * 0.995,
            ),
        )

        for zone in (ob_1h, fvg_1h):
            if zone and zone.get("found") and zone.get("near"):
                z_low = float(zone.get("low") or 0.0)
                z_high = float(zone.get("high") or 0.0)
                if 0 < z_low < z_high < entry_price * 0.998:
                    if (entry_price - z_low) / entry_price <= 0.06:
                        raw_low = min(raw_low, z_low)
                    raw_high = min(max(raw_high, z_high), entry_price * 0.995)

        if poc_val is not None and float(poc_val) > 0:
            poc_f = float(poc_val)
            if raw_low <= poc_f <= raw_high:
                raw_high = min(raw_high, max(raw_low * 1.004, poc_f * 1.003))

        if raw_high >= entry_price:
            raw_high = entry_price * 0.993
        if raw_low >= raw_high:
            raw_low = raw_high * 0.988

        entry_low = max(0.0, raw_low)
        entry_high = max(entry_low * 1.003, raw_high)
        entry_mid = (entry_low + entry_high) / 2.0

        main_sl_cand = max(
            levels["key_support"] - 0.15 * atr_w,
            entry_mid - max(2.2 * micro_atr, 0.45 * atr_w),
            entry_mid * (1.0 - max_risk_pct / 100.0),
        )
        main_sl = min(main_sl_cand, entry_low * 0.988)

        structural_wide_sl = (
            min(levels["key_support"], levels["deep_support"]) - 0.25 * atr_w
        )
        atr_wide_sl = entry_mid - max(3.2 * micro_atr, 0.85 * atr_w)
        sl_floor = entry_mid * (1.0 - max_risk_pct / 100.0)
        wide_sl = max(min(structural_wide_sl, atr_wide_sl), sl_floor)
        if wide_sl >= main_sl:
            wide_sl = min(main_sl * 0.975, entry_mid * (1.0 - min_risk_pct / 100.0))

        risk = entry_mid - main_sl
        if risk <= 0 or (risk / entry_mid * 100) > max_risk_pct:
            return None
        if (risk / entry_mid * 100) < min_risk_pct:
            main_sl = entry_mid * (1.0 - min_risk_pct / 100.0)
            risk = entry_mid - main_sl

        tp1_cand = entry_mid + 1.10 * risk
        if (
            levels["resistance_low"] > entry_mid * 1.03
            and levels["resistance_low"] < entry_mid + 1.45 * risk
        ):
            tp1 = max(tp1_cand, levels["resistance_low"])
        else:
            tp1 = tp1_cand

        tp2_cand = entry_mid + 2.00 * risk
        if (
            levels["resistance_high"] > tp1 * 1.04
            and levels["resistance_high"] < entry_mid + 2.75 * risk
        ):
            tp2 = levels["resistance_high"]
        else:
            tp2 = tp2_cand

        tp3 = max(tp2 + 0.85 * risk, entry_mid + 3.00 * risk)
        tp2_rr = abs(tp2 - entry_mid) / max(risk, 1e-12)
        if tp2_rr < MIN_TP2_RR:
            return None

        distance_risk_pct = round(
            abs(entry_mid - main_sl) / max(entry_mid, 1e-12) * 100.0, 4
        )

        zone_status = (
            "داخل منطقة التمركز"
            if entry_low <= entry_price <= entry_high
            else "السعر أعلى من منطقة التمركز (انتظر تراجعاً للمنطقة)"
        )

        return {
            "entry_low": entry_low,
            "entry_high": entry_high,
            "stop_loss": main_sl,
            "main_stop_loss": main_sl,
            "wide_stop_loss": wide_sl,
            "tp1": tp1,
            "tp2": tp2,
            "tp3": tp3,
            "risk_pct": round(risk / entry_mid * 100, 2),
            "distance_risk_pct": distance_risk_pct,
            "tp2_rr": round(tp2_rr, 2),
            "zone_status": zone_status,
        }

    def _momentum_after_target(self, candles_15m):
        """Evaluates whether 15m momentum remains bullish or is fading after TP1/TP2."""
        try:
            df = self.prepare_dataframe(candles_15m)
            closed = self._closed_slice(df, keep_min_bars=15)
            if closed is None or len(closed) < 15:
                return None
            rsi_s = self.calculate_rsi(closed["close"])
            rsi_now = float(rsi_s.iloc[-1])
            rsi_prev = float(rsi_s.iloc[-2]) if len(rsi_s) > 1 else rsi_now
            ema20 = float(self.calculate_ema(closed["close"], 20).iloc[-1])
            last_close = float(closed["close"].iloc[-1])
            last_open = float(closed["open"].iloc[-1])
            weak_momentum = (rsi_now < rsi_prev and rsi_now < 62.0) or (
                last_close < last_open and last_close < ema20
            )
            return not weak_momentum
        except Exception:
            return None

    def evaluate_open_position(
        self,
        direction,
        entry_price,
        stop_loss,
        take_profits,
        current_price,
        candles_15m=None,
    ):
        try:
            entry = float(entry_price)
            sl = float(stop_loss)
            curr = float(current_price)
            tps = [float(x) for x in (take_profits or [])]
            tp1 = tps[0] if len(tps) > 0 else None
            tp2 = tps[1] if len(tps) > 1 else None
            tp3 = tps[2] if len(tps) > 2 else None
            mom_strong = self._momentum_after_target(candles_15m)

            if curr <= sl:
                return {
                    "action": "STOP_HIT",
                    "message": "🛑 تم كسر وقف الخسارة؛ إغلاق صفقة الشراء والتركيز على الفرصة التالية.",
                }
            if tp3 is not None and tp3 > 0 and curr >= tp3:
                return {
                    "action": "TP3_REACHED",
                    "message": "🚀 تم الوصول للهدف الثالث الممتد (TP3)؛ إغلاق كامل الصفقة وحجز الأرباح.",
                }
            if tp2 is not None and tp2 > 0 and curr >= tp2:
                if mom_strong is False:
                    msg = "🎯 تحقق TP2 مع ضعف زخم 15m؛ يُفضّل جني الجزء الأكبر الآن وتأمين الباقي."
                elif mom_strong is True:
                    msg = "🎯 تحقق TP2 والزخم إيجابي؛ يمكنك تأمين الربح وإبقاء جزء صغير لـ TP3."
                else:
                    msg = "🎯 تم الوصول للهدف الثاني (TP2)؛ أقفل الجزء الأساسي وتابع المتبقي نحو TP3."
                return {"action": "TP2_REACHED", "message": msg}
            if tp1 is not None and tp1 > 0 and curr >= tp1:
                if mom_strong is False:
                    msg = "🥇 تحقق TP1 لكن الزخم تراجع؛ انقل الوقف للدخول واخرج مبكراً إذا استمر الضعف."
                elif mom_strong is True:
                    msg = "🥇 تحقق TP1 بزخم قوي؛ انقل الوقف للدخول (Break-Even) واستمر نحو TP2."
                else:
                    msg = "🥇 تم الوصول للهدف الأول (TP1)؛ انقل الوقف للدخول (Break-Even) وتابع نحو TP2."
                return {"action": "TP1_REACHED", "message": msg}
            return {
                "action": "HOLD",
                "message": "⏳ صفقة الشراء قيد المتابعة نحو TP1 ثم TP2.",
            }
        except Exception:
            return {"action": "HOLD", "message": "⏳ الصفقة قيد المتابعة."}

    def _make_neutral(
        self,
        reason="NO TRADE → LONG(zone): macro/pullback/15M confirmation incomplete",
        score=0,
        rsi=50,
        atr=0,
        details=None,
    ):
        return build_signal(
            "NEUTRAL", 0, 0, 0, [], score, rsi, atr, reason, details or {}
        )

    def analyze_market_structure(
        self,
        ohlcv_daily,
        ohlcv_4h=None,
        ohlcv_1h=None,
        asset_type="crypto",
        ohlcv_15m=None,
        ohlcv_1w=None,
        ohlcv_1m=None,
        btc_bullish=True,
    ):
        neutral = self._make_neutral()
        try:
            daily = self.prepare_dataframe(ohlcv_daily)
            w1 = self.prepare_dataframe(ohlcv_1w)
            mn1 = self.prepare_dataframe(ohlcv_1m)
            h1 = self.prepare_dataframe(ohlcv_1h)
            m15 = self.prepare_dataframe(ohlcv_15m)

            if len(w1) < 6:
                return (
                    "NEUTRAL",
                    0.0,
                    self._make_neutral("بيانات الفريم الأسبوعي (1W) غير كافية"),
                )

            w1_closed = self._closed_slice(w1, keep_min_bars=5)
            mn1_closed = (
                self._closed_slice(mn1, keep_min_bars=4)
                if len(mn1) > 0
                else pd.DataFrame()
            )
            h1_closed = (
                self._closed_slice(h1, keep_min_bars=6)
                if len(h1) > 0
                else pd.DataFrame()
            )
            has_monthly = len(mn1_closed) >= 4

            ref_price = (
                float(m15["close"].iloc[-1])
                if len(m15) > 0
                else (
                    float(h1["close"].iloc[-1])
                    if len(h1) > 0
                    else (
                        float(daily["close"].iloc[-1])
                        if len(daily) > 0
                        else float(w1["close"].iloc[-1])
                    )
                )
            )
            atr_w = float(self.calculate_atr(w1_closed).iloc[-1])
            if ref_price <= 0 or atr_w <= 0:
                return (
                    "NEUTRAL",
                    0.0,
                    self._make_neutral("بيانات السعر أو التذبذب الأسبوعي غير صالحة"),
                )

            liq_ok, vol_expanded = self._check_volume_ok(
                w1_closed, daily, ref_price, asset_type
            )
            if not liq_ok:
                return (
                    "NEUTRAL",
                    0.0,
                    self._make_neutral("السيولة أو حجم التداول غير كافٍ"),
                )

            levels = self._long_levels(w1_closed, mn1_closed, h1_closed, ref_price, atr_w)
            m_info = self._macro_long_structure(
                mn1_closed, "1M", boost_without_monthly=False
            )
            w_info = self._macro_long_structure(
                w1_closed, "1W", boost_without_monthly=not has_monthly
            )
            d_info = (
                self._daily_long_timing(daily)
                if len(daily) >= 16
                else {"ok": True, "score": 6, "reason": "1D N/A"}
            )
            m15_info = self._micro_15m_timing(m15, df_1h=h1)
            poc_val = self.calculate_poc(h1, daily, ref_price)
            atr_15m = float(m15_info.get("atr_15m", 0.0))
            atr_display = atr_15m if atr_15m > 0 else atr_w

            vol_bonus = 6 if vol_expanded else 0
            btc_penalty = -14 if (asset_type == "crypto" and not btc_bullish) else 0
            effective_min_score = self.min_score + (
                7 if (asset_type == "crypto" and not btc_bullish) else 0
            )

            if has_monthly:
                macro_ok = (m_info["ok"] and w_info["ok"]) or (
                    m_info["score"] >= 18 and w_info["ok"] and w_info["score"] >= 26
                )
            else:
                macro_ok = w_info["ok"] and w_info["score"] >= 34

            if asset_type == "crypto" and not btc_bullish:
                macro_ok = macro_ok and (vol_expanded or w_info["adx"] >= 26.0)

            timing_ok = d_info["ok"] and m15_info["ok"]

            raw_score = (
                m_info["score"]
                + w_info["score"]
                + d_info["score"]
                + m15_info["score"]
                + vol_bonus
                + btc_penalty
            )
            total_score = int(round(min(100, max(0, raw_score))))

            vol_tag = "Vol+ (Confirmed)" if vol_expanded else "Vol Normal"
            btc_tag = "BTC Bullish" if btc_bullish else "BTC Caution (Reduce Size)"

            diag_long = {
                "score": total_score,
                "1m": m_info["reason"],
                "1w": f"{w_info['reason']}، {vol_tag}",
                "1d": f"{d_info['reason']}، {btc_tag}",
                "15m": m15_info["reason"],
            }

            if macro_ok and timing_ok and total_score >= effective_min_score:
                plan = self._build_long_plan(
                    ref_price,
                    atr_w,
                    atr_15m,
                    levels,
                    fvg_1h=m15_info.get("fvg_1h"),
                    ob_1h=m15_info.get("ob_1h"),
                    poc_val=poc_val,
                )
                if plan and (
                    plan["wide_stop_loss"]
                    <= plan["stop_loss"]
                    < plan["entry_low"]
                    <= plan["entry_high"]
                    < plan["tp1"]
                ):
                    quality = (
                        "A+"
                        if total_score >= 88
                        else "A"
                        if total_score >= 80
                        else "B+"
                    )
                    strategy_reason = (
                        "LONG: macro + daily bias + pullback zone + "
                        "15M confirmation (CHoCH/BOS, liquidity sweep, 1H FVG/OB)"
                    )
                    decimals = (
                        10
                        if ref_price < 0.0001
                        else 8
                        if ref_price < 0.01
                        else 7
                        if ref_price < 0.1
                        else 6
                        if ref_price < 1
                        else 4
                        if ref_price < 100
                        else 2
                    )
                    signal = build_signal(
                        "LONG",
                        round(plan["entry_low"], decimals),
                        round(plan["entry_high"], decimals),
                        round(plan["stop_loss"], decimals),
                        [
                            round(plan["tp1"], decimals),
                            round(plan["tp2"], decimals),
                            round(plan["tp3"], decimals),
                        ],
                        total_score,
                        m15_info.get("rsi", w_info["rsi"]),
                        atr_display,
                        strategy_reason,
                        {
                            "strategy_name": "LONG_ZONE_PULLBACK",
                            "quality": quality,
                            "trade_style": "LONG_ZONE_PULLBACK",
                            "regime": "BULLISH_MACRO",
                            "adx": round(w_info["adx"], 1),
                            "tp2_rr": plan["tp2_rr"],
                            "main_stop_loss": round(plan["main_stop_loss"], decimals),
                            "wide_stop_loss": round(plan["wide_stop_loss"], decimals),
                            "poc": round(poc_val, decimals),
                            "distance_risk_pct": plan["distance_risk_pct"],
                            "anti_chase": True,
                            "closed_confirmation": True,
                            "signal_only": True,
                            "key_support": round(levels["key_support"], decimals),
                            "deep_support": round(levels["deep_support"], decimals),
                            "resistance_low": round(levels["resistance_low"], decimals),
                            "resistance_high": round(levels["resistance_high"], decimals),
                            "timeframes": "1W + 1M + 1D + 1H + 15m (LONG ONLY)",
                            "risk_pct": plan["risk_pct"],
                            "zone_status": plan["zone_status"],
                            "asset_type": asset_type,
                            "1m_summary": m_info["reason"],
                            "1w_summary": f"{w_info['reason']}، {vol_tag}",
                            "1d_summary": f"{d_info['reason']}، {btc_tag}",
                            "15m_summary": m15_info["reason"],
                        },
                    )
                    return "LONG", ref_price, signal

            extra_reasons = []
            if not macro_ok:
                extra_reasons.append("macro_ok=False")
            if not m15_info["ok"]:
                extra_reasons.append(f"15M: {m15_info['reason']}")
            elif not d_info["ok"]:
                extra_reasons.append(f"1D: {d_info['reason']}")
            extra_note = f" ({' | '.join(extra_reasons)})" if extra_reasons else ""

            return (
                "NEUTRAL",
                0.0,
                self._make_neutral(
                    f"NO TRADE → LONG(zone): score={total_score}/{effective_min_score}{extra_note}",
                    total_score,
                    float(self.calculate_rsi(w1_closed["close"]).iloc[-1]),
                    atr_display,
                    {
                        "diagnostics": {"LONG": diag_long},
                        "best_candidate": f"LONG(zone) ({total_score}/{effective_min_score})",
                    },
                ),
            )
        except Exception as exc:
            logger.exception("Analysis error: %s", exc)
            return "NEUTRAL", 0.0, neutral
