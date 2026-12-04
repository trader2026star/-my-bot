import logging
import uuid
from datetime import datetime, timezone
import numpy as np
import pandas as pd

logger = logging.getLogger("StrategyEngine")

SIGNAL_EXPIRY_SECONDS = 86400 * 7
MIN_SCORE_DEFAULT = 80
MIN_SCORE_FLOOR = 80
MIN_TP2_RR = 1.45
MIN_SHORT_RVOL = 0.75
LOW_RVOL_THRESHOLD = 0.65
STRONG_RVOL_THRESHOLD = 1.25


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
    """REGIME-ADAPTIVE CRYPTO-FOCUSED SCANNER engine:
    - Prioritizes crypto pairs and penalizes non-crypto / synthetic FX symbols (e.g. NCFX)
    - SHORT setups target strong prior upward moves followed by a confirmed rejection candle
    - LONG setups target liquidity sweeps, reclaims, retests, and demand candles without chasing pumps
    - Enforces a hard minimum score floor (80), low-RVOL penalties, and clean R:R & ATR buffers
    """

    def __init__(self, capital=10000.0, risk_per_trade=0.01, min_score=MIN_SCORE_DEFAULT):
        self.capital = max(1.0, float(capital))
        self.risk_per_trade = min(0.02, max(0.005, float(risk_per_trade)))
        self.min_score = max(MIN_SCORE_FLOOR, int(min_score))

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

    def _closed_slice(self, df, min_required=4):
        if df is None or df.empty:
            return pd.DataFrame()
        if len(df) > max(2, min_required):
            return df.iloc[:-1].reset_index(drop=True)
        return df.reset_index(drop=True)

    def _swings(self, df, left=2, right=2):
        if df is None or len(df) < left + right + 3:
            return [], []
        highs, lows = [], []
        h = df["high"].to_numpy(dtype=float)
        l = df["low"].to_numpy(dtype=float)
        last_confirmed = len(df) - right - 1
        for i in range(left, last_confirmed + 1):
            if h[i] > np.max(h[i - left : i]) and h[i] >= np.max(h[i + 1 : i + right + 1]):
                highs.append((i, h[i]))
            if l[i] < np.min(l[i - left : i]) and l[i] <= np.min(l[i + 1 : i + right + 1]):
                lows.append((i, l[i]))
        return highs, lows

    def _detect_closed_candle_confirmation(self, df_15m, df_1h):
        info = {
            "bull_candle_ok": True,
            "bear_candle_ok": True,
            "strong_bear_candle": False,
            "strong_bull_candle": False,
            "rejection_wick_candle": False,
            "candle_tag": "Neutral Candle",
        }
        src = df_15m if (df_15m is not None and len(df_15m) >= 5) else df_1h
        if src is None or len(src) < 5:
            return info

        closed = self._closed_slice(src, min_required=4)
        if len(closed) < 2:
            return info

        o = float(closed["open"].iloc[-1])
        h = float(closed["high"].iloc[-1])
        l = float(closed["low"].iloc[-1])
        c = float(closed["close"].iloc[-1])
        rng = max(h - l, 1e-12)
        body = abs(c - o)
        lower_wick = max(0.0, min(o, c) - l)
        upper_wick = max(0.0, h - max(o, c))

        strong_bear = bool(c < o and (body / rng) >= 0.65 and lower_wick <= rng * 0.18)
        strong_bull = bool(c > o and (body / rng) >= 0.65 and upper_wick <= rng * 0.18)
        rejection_wick = bool(upper_wick >= rng * 0.35 and c <= o * 1.002)

        bull_ok = bool((c >= o * 0.998 or lower_wick >= rng * 0.40) and not strong_bear)
        bear_ok = bool((c <= o * 1.002 or upper_wick >= rng * 0.35) and not strong_bull)

        if strong_bull:
            tag = "Strong Bull Close"
        elif strong_bear:
            tag = "Strong Bear Close"
        elif lower_wick >= rng * 0.40 and c >= o * 0.998:
            tag = "Bull Wick Reject"
        elif rejection_wick:
            tag = "Bear Wick Reject"
        elif c > o:
            tag = "Bull Close"
        elif c < o:
            tag = "Bear Close"
        else:
            tag = "Doji/Flat"

        info.update(
            {
                "bull_candle_ok": bull_ok,
                "bear_candle_ok": bear_ok,
                "strong_bear_candle": strong_bear,
                "strong_bull_candle": strong_bull,
                "rejection_wick_candle": rejection_wick,
                "candle_tag": tag,
            }
        )
        return info

    def _detect_demand_candle_patterns(self, df_15m, df_1h, demand_zone=None):
        result = {
            "patterns": [],
            "primary_pattern": None,
            "score": 0,
            "label": "No Demand Candle",
        }
        src = df_15m if (df_15m is not None and len(df_15m) >= 6) else df_1h
        if src is None or len(src) < 5:
            return result

        closed = self._closed_slice(src, min_required=5)
        if len(closed) < 4:
            return result

        o = closed["open"].to_numpy(dtype=float)
        h = closed["high"].to_numpy(dtype=float)
        l = closed["low"].to_numpy(dtype=float)
        c = closed["close"].to_numpy(dtype=float)

        near_demand = True
        if demand_zone is not None and float(demand_zone) > 0:
            dz = float(demand_zone)
            ref_low = min(l[-1], l[-2])
            near_demand = (
                abs(ref_low - dz) / max(dz, 1e-12) <= 0.035 or ref_low <= dz * 1.015
            )

        found = []

        def _rng(idx):
            return max(h[idx] - l[idx], 1e-12)

        def _body(idx):
            return abs(c[idx] - o[idx])

        if (
            c[-2] < o[-2]
            and c[-1] > o[-1]
            and o[-1] <= c[-2] * 1.001
            and c[-1] >= o[-2] * 0.999
            and _body(-1) > _body(-2) * 0.9
        ):
            found.append("Bullish Engulfing")

        if len(c) >= 3:
            c1_bear = (c[-3] < o[-3]) and (_body(-3) >= _rng(-3) * 0.45)
            c2_small = (_body(-2) <= _rng(-2) * 0.35) and (
                max(o[-2], c[-2]) <= c[-3] * 1.002
            )
            c3_bull = (c[-1] > o[-1]) and (_body(-1) >= _rng(-1) * 0.50) and (
                c[-1] >= (o[-3] + c[-3]) * 0.5
            )
            if c1_bear and c2_small and c3_bull:
                found.append("Morning Star")

        lower_wick_1 = min(o[-1], c[-1]) - l[-1]
        upper_wick_1 = h[-1] - max(o[-1], c[-1])
        if (
            lower_wick_1 >= _body(-1) * 2.0
            and lower_wick_1 >= _rng(-1) * 0.55
            and upper_wick_1 <= _rng(-1) * 0.2
            and c[-1] >= o[-1] * 0.998
        ):
            found.append("Pin Bar")

        if len(c) >= 3 and (l[-1] > h[-3]) and (c[-2] > o[-2]):
            found.append("Bullish FVG")

        if (
            c[-1] > o[-1]
            and (_body(-1) / _rng(-1)) >= 0.78
            and (h[-1] - c[-1]) <= _rng(-1) * 0.12
            and (o[-1] - l[-1]) <= _rng(-1) * 0.12
        ):
            found.append("Marubozu")

        if len(c) >= 3:
            s1 = c[-3] > o[-3] and (_body(-3) / _rng(-3)) >= 0.55
            s2 = c[-2] > o[-2] and (_body(-2) / _rng(-2)) >= 0.55 and c[-2] > c[-3]
            s3 = c[-1] > o[-1] and (_body(-1) / _rng(-1)) >= 0.55 and c[-1] > c[-2]
            if s1 and s2 and s3:
                found.append("Three White Soldiers")

        if (
            c[-2] < o[-2]
            and _body(-2) >= _rng(-2) * 0.5
            and c[-1] > o[-1]
            and h[-1] <= o[-2]
            and l[-1] >= c[-2]
        ):
            found.append("Bullish Harami")

        if (
            upper_wick_1 >= _body(-1) * 2.0
            and upper_wick_1 >= _rng(-1) * 0.55
            and lower_wick_1 <= _rng(-1) * 0.2
            and c[-1] >= o[-1] * 0.997
        ):
            found.append("Inverted Hammer")

        lower_wick_2 = min(o[-2], c[-2]) - l[-2]
        if (
            lower_wick_1 >= _body(-1) * 1.5
            and lower_wick_2 >= _body(-2) * 1.5
            and abs(l[-1] - l[-2]) / max(l[-1], 1e-12) <= 0.008
            and c[-1] >= o[-1] * 0.998
        ):
            found.append("Twin Pin Bar")

        if not found:
            return result

        base_pts = 8 if near_demand else 4
        bonus_pts = min(6, (len(found) - 1) * 3)
        total_pts = min(14, base_pts + bonus_pts)
        zone_tag = " @ Demand" if near_demand else ""
        return {
            "patterns": found,
            "primary_pattern": found[0],
            "score": total_pts,
            "label": f"{', '.join(found[:2])}{zone_tag}",
        }

    def _volume_metrics(self, df, asset_type="crypto"):
        try:
            if df is None or len(df) < 6:
                return {
                    "ok": True,
                    "rvol": 1.0,
                    "expanded": False,
                    "confirmed": False,
                    "low_rvol": False,
                    "label": "RVOL 1.0x (Default)",
                }
            closed = self._closed_slice(df, min_required=5)
            vol = pd.to_numeric(closed["volume"], errors="coerce").fillna(0.0)
            avg_all = float(vol.tail(20).mean()) if len(vol) > 0 else 0.0

            if asset_type == "crypto" and avg_all <= 1e-6:
                return {
                    "ok": False,
                    "rvol": 0.0,
                    "expanded": False,
                    "confirmed": False,
                    "low_rvol": True,
                    "label": "Zero Volume",
                }

            avg_20 = (
                float(vol.iloc[-21:-1].mean())
                if len(vol) >= 21
                else float(vol.tail(10).mean())
            )
            if avg_20 <= 0:
                avg_20 = max(avg_all, 1.0)
            curr_vol = float(vol.iloc[-1])
            prev_vol = float(vol.iloc[-2]) if len(vol) >= 2 else curr_vol
            rvol = round(curr_vol / max(avg_20, 1e-9), 2)
            expanded = rvol >= 1.15
            confirmed = expanded and (curr_vol >= prev_vol * 0.92)
            low_rvol = bool(rvol < LOW_RVOL_THRESHOLD)

            if rvol >= 1.5:
                label = f"RVOL {rvol}x (Strong Expansion)"
            elif rvol >= STRONG_RVOL_THRESHOLD:
                label = f"RVOL {rvol}x (Active Expansion)"
            elif rvol > 1.0:
                label = f"RVOL {rvol}x (Above Avg)"
            elif low_rvol:
                label = f"RVOL {rvol}x (Low Volume)"
            else:
                label = f"RVOL {rvol}x (Quiet/Range)"

            return {
                "ok": True,
                "rvol": rvol,
                "expanded": bool(expanded),
                "confirmed": bool(confirmed),
                "low_rvol": low_rvol,
                "label": label,
            }
        except Exception:
            return {
                "ok": True,
                "rvol": 1.0,
                "expanded": False,
                "confirmed": False,
                "low_rvol": False,
                "label": "RVOL 1.0x",
            }

    def _detect_accumulation_and_compression(self, df_4h, df_1h):
        res = {
            "accumulation": False,
            "distribution": False,
            "compression": False,
            "hh": False,
            "hl": False,
            "lh": False,
            "ll": False,
            "bos_choch": False,
            "bear_bos_choch": False,
            "struct_tag": "NONE",
            "bear_struct_tag": "NONE",
            "breakout": False,
            "retest": False,
            "breakdown": False,
            "short_retest": False,
            "entry_mode": "PULLBACK",
            "short_entry_mode": "PULLBACK",
        }
        src = df_4h if (df_4h is not None and len(df_4h) >= 10) else df_1h
        if src is None or len(src) < 10:
            return res

        closed = self._closed_slice(src, min_required=8)
        highs, lows = self._swings(closed.tail(40).reset_index(drop=True), left=2, right=2)
        if len(highs) >= 2:
            res["hh"] = bool(highs[-1][1] > highs[-2][1])
            res["lh"] = bool(highs[-1][1] < highs[-2][1])
        if len(lows) >= 2:
            res["hl"] = bool(lows[-1][1] > lows[-2][1])
            res["ll"] = bool(lows[-1][1] < lows[-2][1])

        recent = closed.tail(16)
        ranges = (recent["high"] - recent["low"]) / recent["close"].replace(0, np.nan)
        first_half_rng = float(ranges.iloc[:8].mean()) if len(ranges) >= 8 else 0.0
        second_half_rng = (
            float(ranges.iloc[8:].mean()) if len(ranges) >= 16 else first_half_rng
        )
        res["compression"] = bool(
            first_half_rng > 0 and second_half_rng <= first_half_rng * 0.82
        )

        last_close = float(closed["close"].iloc[-1])
        prev_close = float(closed["close"].iloc[-2]) if len(closed) >= 2 else last_close
        range_high = (
            float(closed["high"].iloc[-12:-2].max())
            if len(closed) >= 13
            else (float(highs[-1][1]) if highs else last_close)
        )
        range_low = (
            float(closed["low"].iloc[-12:-2].min())
            if len(closed) >= 13
            else (float(lows[-1][1]) if lows else last_close)
        )

        res["accumulation"] = bool(
            (res["hl"] or res["compression"])
            and last_close >= range_low * 1.005
            and last_close <= range_high * 1.045
        )
        res["distribution"] = bool(
            (res["lh"] or res["compression"])
            and last_close <= range_high * 0.995
            and last_close >= range_low * 0.955
        )

        if highs and last_close > highs[-1][1]:
            res["bos_choch"] = True
            res["struct_tag"] = "BOS" if res["hl"] else "CHoCH"
        elif len(lows) >= 2 and lows[-1][1] > lows[-2][1] and last_close > prev_close:
            res["bos_choch"] = True
            res["struct_tag"] = "CHoCH"

        if lows and last_close < lows[-1][1]:
            res["bear_bos_choch"] = True
            res["bear_struct_tag"] = "BOS" if res["ll"] else "CHoCH"
        elif len(highs) >= 2 and highs[-1][1] < highs[-2][1] and last_close < prev_close:
            res["bear_bos_choch"] = True
            res["bear_struct_tag"] = "CHoCH"

        broke_level = (last_close > range_high) or (prev_close > range_high)
        retested_level = (
            broke_level
            and (float(closed["low"].iloc[-1]) <= range_high * 1.015)
            and (last_close >= range_high * 0.994)
        )
        res["breakout"] = bool(broke_level)
        res["retest"] = bool(retested_level)
        res["entry_mode"] = "BREAKOUT_RETEST" if retested_level else "PULLBACK"

        broke_down = (last_close < range_low) or (prev_close < range_low)
        retested_down = (
            broke_down
            and (float(closed["high"].iloc[-1]) >= range_low * 0.985)
            and (last_close <= range_low * 1.006)
        )
        res["breakdown"] = bool(broke_down)
        res["short_retest"] = bool(retested_down)
        res["short_entry_mode"] = "BREAKDOWN_RETEST" if retested_down else "PULLBACK_SHORT"
        return res

    def _detect_liquidity_and_momentum_15m(self, df_15m, df_1h):
        out = {
            "sweep": False,
            "reclaim": False,
            "bear_sweep": False,
            "bear_reject": False,
            "strong_prior_pump": False,
            "pump_reject_short": False,
            "above_ema20_15m": False,
            "rsi_15m": 50.0,
            "rsi_ok": True,
            "rsi_short_ok": True,
            "div_ok": False,
            "bear_div_ok": False,
            "reversal_long_rsi": False,
            "reversal_short_rsi": False,
            "vertical_pump": False,
            "vertical_dump": False,
            "overextended": False,
            "oversold_extended": False,
            "short_squeeze_rally": False,
            "ok": True,
            "short_ok": True,
            "score": 0,
            "short_score": 0,
            "reason": "15m N/A",
            "short_reason": "15m Short N/A",
        }
        src = df_15m if (df_15m is not None and len(df_15m) >= 10) else df_1h
        if src is None or len(src) < 10:
            return out

        closed = self._closed_slice(src, min_required=8)
        closes = closed["close"].to_numpy(dtype=float)
        lows = closed["low"].to_numpy(dtype=float)
        highs = closed["high"].to_numpy(dtype=float)
        opens = closed["open"].to_numpy(dtype=float)

        rsi_s = self.calculate_rsi(closed["close"])
        rsi_now = float(rsi_s.iloc[-1])
        rsi_prev = float(rsi_s.iloc[-2]) if len(rsi_s) > 1 else rsi_now
        rsi_peak_recent = (
            float(np.max(rsi_s.iloc[-8:-1])) if len(rsi_s) >= 9 else max(rsi_now, rsi_prev)
        )
        ema20 = float(self.calculate_ema(closed["close"], 20).iloc[-1])
        atr15 = float(self.calculate_atr(closed).iloc[-1])
        above_ema20_15m = bool(closes[-1] > ema20 * 1.002)

        six_ago_close = float(closes[-7]) if len(closes) >= 7 else float(closes[0])
        four_ago_close = float(closes[-5]) if len(closes) >= 5 else float(closes[0])
        min_before_pump = (
            float(np.min(lows[-10:-1])) if len(lows) >= 11 else float(np.min(lows[:-1]))
        )
        peak_high_recent = (
            float(np.max(highs[-8:])) if len(highs) >= 8 else float(np.max(highs))
        )

        pump_from_low_pct = (
            (peak_high_recent - min_before_pump) / max(min_before_pump, 1e-12)
        ) * 100.0
        jump_pct = ((closes[-1] - six_ago_close) / max(six_ago_close, 1e-12)) * 100.0
        short_jump_pct = ((closes[-1] - four_ago_close) / max(four_ago_close, 1e-12)) * 100.0
        drop_pct = ((six_ago_close - closes[-1]) / max(six_ago_close, 1e-12)) * 100.0
        max_recent_high = (
            float(np.max(highs[-16:])) if len(highs) >= 16 else float(np.max(highs))
        )
        min_recent_low = (
            float(np.min(lows[-16:])) if len(lows) >= 16 else float(np.min(lows))
        )

        strong_prior_pump = bool(
            pump_from_low_pct >= 3.5
            or jump_pct >= 2.5
            or short_jump_pct >= 2.0
            or rsi_peak_recent >= 64.0
        )

        vertical_pump = (jump_pct >= 18.0 and closes[-1] >= max_recent_high * 0.992) or (
            rsi_now >= 76.0 and closes[-1] > opens[-1]
        )
        overextended = (rsi_now >= 75.0) or (
            (closes[-1] - ema20) > max(2.4 * atr15, closes[-1] * 0.035) and rsi_now >= 68.0
        )
        short_squeeze_rally = bool(
            (short_jump_pct >= 2.2 and closes[-1] > ema20 and rsi_now >= 53.0)
            or (
                closes[-1] > ema20 + 1.0 * atr15
                and rsi_now >= rsi_prev - 0.5
                and rsi_now >= 52.0
            )
        )

        vertical_dump = (drop_pct >= 18.0 and closes[-1] <= min_recent_low * 1.008) or (
            rsi_now <= 24.0 and closes[-1] < opens[-1]
        )
        oversold_extended = (rsi_now <= 25.0) or (
            (ema20 - closes[-1]) > max(2.4 * atr15, closes[-1] * 0.035) and rsi_now <= 32.0
        )

        recent_swing_low = (
            float(np.min(lows[-11:-1])) if len(lows) >= 12 else float(np.min(lows[:-1]))
        )
        sweep = bool(lows[-1] < recent_swing_low)
        reclaim = bool(sweep and closes[-1] > recent_swing_low and closes[-1] >= opens[-1])

        recent_swing_high = (
            float(np.max(highs[-11:-1]))
            if len(highs) >= 12
            else float(np.max(highs[:-1]))
        )
        bear_sweep = bool(highs[-1] > recent_swing_high)
        upper_wick_last = max(0.0, highs[-1] - max(opens[-1], closes[-1]))
        rng_last = max(highs[-1] - lows[-1], 1e-12)
        rejection_candle_now = bool(
            (closes[-1] < opens[-1])
            or (upper_wick_last >= rng_last * 0.35 and closes[-1] <= opens[-1] * 1.002)
        )
        bear_reject = bool(
            (bear_sweep and closes[-1] < recent_swing_high and closes[-1] <= opens[-1])
            or (strong_prior_pump and rejection_candle_now and closes[-1] <= highs[-1] * 0.996)
        )
        pump_reject_short = bool(strong_prior_pump and (bear_reject or rejection_candle_now))

        price_bull_div = False
        price_bear_div = False
        div_ok = False
        bear_div_ok = False
        if len(closes) >= 10 and len(rsi_s) >= 10:
            price_lower_low = closes[-1] <= float(np.min(closes[-9:-3])) * 1.003
            rsi_higher_low = rsi_now > float(np.min(rsi_s.iloc[-9:-3])) + 2.0
            price_bull_div = bool(price_lower_low and rsi_higher_low)
            div_ok = bool(
                price_bull_div or (rsi_now > rsi_prev and 40.0 <= rsi_now <= 69.0)
            )

            price_higher_high = closes[-1] >= float(np.max(closes[-9:-3])) * 0.997
            rsi_lower_high = rsi_now < float(np.max(rsi_s.iloc[-9:-3])) - 2.0
            price_bear_div = bool(price_higher_high and rsi_lower_high)
            bear_div_ok = bool(
                price_bear_div or (rsi_now < rsi_prev and 31.0 <= rsi_now <= 62.0)
            )

        trend_long_rsi = bool(50.0 < rsi_now < 72.0 and not overextended)
        reversal_long_setup = bool(sweep or reclaim or price_bull_div)
        reversal_long_rsi = bool(reversal_long_setup and rsi_now < 40.0)
        rsi_ok = bool(
            trend_long_rsi
            or reversal_long_rsi
            or (35.0 <= rsi_now <= 72.0 and not overextended)
        )

        trend_short_rsi = bool(28.0 < rsi_now < 55.0 and not oversold_extended)
        reversal_short_setup = bool(bear_sweep or bear_reject or price_bear_div or pump_reject_short)
        reversal_short_rsi = bool(reversal_short_setup and rsi_now >= 52.0)
        rsi_short_ok = bool(
            trend_short_rsi
            or reversal_short_rsi
            or (28.0 <= rsi_now <= 72.0 and not oversold_extended)
        )

        score = 0
        reasons = []
        if sweep:
            score += 5
            reasons.append("Sweep")
        if reclaim:
            score += 5
            reasons.append("Reclaim")
        if trend_long_rsi and rsi_now >= rsi_prev:
            score += 5
            reasons.append(f"RSI({rsi_now:.1f}) Trend-Up[50-72]")
        elif reversal_long_rsi:
            score += 5
            reasons.append(f"RSI({rsi_now:.1f}) Rev-Low[<40]")
        elif 40.0 <= rsi_now <= 69.0 and rsi_now >= rsi_prev:
            score += 4
            reasons.append(f"RSI({rsi_now:.1f}) Up")
        elif rsi_ok:
            score += 3
            reasons.append(f"RSI({rsi_now:.1f}) OK")
        else:
            score -= 10
            reasons.append(f"RSI({rsi_now:.1f}) Extreme")
        if div_ok:
            score += 5
            reasons.append("Momentum/Div+")
        if vertical_pump:
            score -= 20
            reasons.append("Vertical Pump!")
        if overextended:
            score -= 12
            reasons.append("Anti-Chase Extended")

        short_score = 0
        short_reasons = []
        if strong_prior_pump:
            short_score += 5
            short_reasons.append(f"PriorPump(+{pump_from_low_pct:.1f}%)")
        if bear_sweep:
            short_score += 5
            short_reasons.append("High Sweep")
        if bear_reject or pump_reject_short:
            short_score += 6
            short_reasons.append("Pump+Reject")
        if trend_short_rsi and rsi_now <= rsi_prev:
            short_score += 5
            short_reasons.append(f"RSI({rsi_now:.1f}) Trend-Dn")
        elif reversal_short_rsi:
            short_score += 5
            short_reasons.append(f"RSI({rsi_now:.1f}) Top-Reject")
        elif 32.0 <= rsi_now <= 68.0 and rsi_now <= rsi_prev:
            short_score += 4
            short_reasons.append(f"RSI({rsi_now:.1f}) Down")
        elif rsi_short_ok:
            short_score += 3
            short_reasons.append(f"RSI({rsi_now:.1f}) OK")
        else:
            short_score -= 10
            short_reasons.append(f"RSI({rsi_now:.1f}) Oversold")
        if bear_div_ok:
            short_score += 5
            short_reasons.append("Bear Div+")
        if not strong_prior_pump:
            short_score -= 12
            short_reasons.append("No Prior Pump")
        if vertical_dump:
            short_score -= 20
            short_reasons.append("Vertical Dump!")
        if oversold_extended:
            short_score -= 12
            short_reasons.append("Anti-Chase Low")

        ok = bool(
            (not vertical_pump)
            and (not overextended)
            and (reclaim or closes[-1] >= opens[-1] * 0.997 or rsi_now >= rsi_prev)
        )
        short_ok = bool(
            pump_reject_short
            and (not vertical_dump)
            and (not oversold_extended)
            and (closes[-1] <= opens[-1] * 1.001 or rejection_candle_now)
        )

        out.update(
            {
                "sweep": sweep,
                "reclaim": reclaim,
                "bear_sweep": bear_sweep,
                "bear_reject": bear_reject,
                "strong_prior_pump": strong_prior_pump,
                "pump_reject_short": pump_reject_short,
                "above_ema20_15m": above_ema20_15m,
                "rsi_15m": rsi_now,
                "rsi_ok": rsi_ok,
                "rsi_short_ok": rsi_short_ok,
                "div_ok": div_ok,
                "bear_div_ok": bear_div_ok,
                "reversal_long_rsi": reversal_long_rsi,
                "reversal_short_rsi": reversal_short_rsi,
                "vertical_pump": vertical_pump,
                "vertical_dump": vertical_dump,
                "overextended": overextended,
                "oversold_extended": oversold_extended,
                "short_squeeze_rally": short_squeeze_rally,
                "ok": ok,
                "short_ok": short_ok,
                "score": score,
                "short_score": short_score,
                "reason": "، ".join(reasons) if reasons else "15m Neutral",
                "short_reason": "، ".join(short_reasons) if short_reasons else "15m Short Neutral",
            }
        )
        return out

    def _timeframe_bias(self, df, tf_name):
        if df is None or len(df) < 6:
            return {
                "bias": "NEUTRAL",
                "score": 2,
                "short_score": 2,
                "above_ema20": True,
                "below_ema20": False,
                "below_ema200": False,
                "label": f"{tf_name}: NEUTRAL",
            }
        closed = self._closed_slice(df, min_required=5)
        c = float(closed["close"].iloc[-1])
        ema20 = float(self.calculate_ema(closed["close"], 20).iloc[-1])
        ema50 = float(self.calculate_ema(closed["close"], 50).iloc[-1])
        ema200 = float(self.calculate_ema(closed["close"], 200).iloc[-1])
        rsi = float(self.calculate_rsi(closed["close"]).iloc[-1])

        above_ema20 = c >= ema20 * 0.985
        below_ema20 = c <= ema20 * 1.015
        stack_bull = (c >= ema20) and (ema20 >= ema50 * 0.99)
        stack_bear = (c <= ema20) and (ema20 <= ema50 * 1.01)
        below_ema200 = c < ema200 * 0.985

        if stack_bull and rsi >= 44.0:
            bias = "BULLISH"
            score = 5
            short_score = 0
            label = f"{tf_name}: BULLISH"
        elif stack_bear and rsi <= 56.0:
            bias = "BEARISH"
            score = 0
            short_score = 5
            label = f"{tf_name}: BEARISH"
        else:
            bias = "NEUTRAL"
            score = 3
            short_score = 3
            label = f"{tf_name}: NEUTRAL/RANGE"

        return {
            "bias": bias,
            "score": score,
            "short_score": short_score,
            "above_ema20": above_ema20,
            "below_ema20": below_ema20,
            "below_ema200": below_ema200,
            "ema20": ema20,
            "ema50": ema50,
            "ema200": ema200,
            "label": label,
        }

    def _levels_and_liquidity(self, df_1d, df_4h, df_1h, price, atr):
        try:
            parts_low = []
            parts_high = []
            for d_part, n in ((df_1d, 25), (df_4h, 30), (df_1h, 40)):
                if d_part is not None and len(d_part) >= 5:
                    cl = self._closed_slice(d_part, min_required=4)
                    parts_low.append(cl["low"].tail(n).to_numpy(dtype=float))
                    parts_high.append(cl["high"].tail(n).to_numpy(dtype=float))

            all_lows = np.concatenate(parts_low) if parts_low else np.array([price * 0.95])
            all_highs = np.concatenate(parts_high) if parts_high else np.array([price * 1.06])

            supports = sorted([float(x) for x in all_lows if x < price * 0.993], reverse=True)
            resistances = sorted([float(x) for x in all_highs if x > price * 1.007])

            liq_pool = float(supports[0]) if supports else float(price * 0.95)
            for idx_s in range(len(supports) - 1):
                if abs(supports[idx_s] - supports[idx_s + 1]) / max(price, 1e-12) <= 0.004:
                    liq_pool = float(min(supports[idx_s], supports[idx_s + 1]))
                    break

            supply_pool = float(resistances[0]) if resistances else float(price * 1.05)
            for idx_r in range(len(resistances) - 1):
                if (
                    abs(resistances[idx_r] - resistances[idx_r + 1]) / max(price, 1e-12)
                    <= 0.004
                ):
                    supply_pool = float(max(resistances[idx_r], resistances[idx_r + 1]))
                    break

            support = float(supports[0]) if supports else float(price * 0.95)
            deep_support = float(supports[1]) if len(supports) > 1 else float(support * 0.97)
            tp1_res = float(resistances[0]) if resistances else float(price * 1.04)
            tp2_res = float(resistances[1]) if len(resistances) > 1 else float(tp1_res * 1.04)
            tp3_res = float(resistances[2]) if len(resistances) > 2 else float(tp2_res * 1.05)

            return {
                "support": support,
                "deep_support": deep_support,
                "liquidity_pool": liq_pool,
                "supply_pool": supply_pool,
                "tp1_res": tp1_res,
                "tp2_res": tp2_res,
                "tp3_res": tp3_res,
            }
        except Exception:
            return {
                "support": price * 0.95,
                "deep_support": price * 0.92,
                "liquidity_pool": price * 0.95,
                "supply_pool": price * 1.05,
                "tp1_res": price * 1.04,
                "tp2_res": price * 1.08,
                "tp3_res": price * 1.13,
            }

    def _build_long_plan(self, price, atr, levels, pa_info):
        if price <= 0 or atr <= 0:
            return None

        atr_buf = max(0.60 * atr, price * 0.0045)
        if pa_info.get("retest"):
            entry_high = (
                min(price * 1.001, levels["support"] * 1.012)
                if levels["support"] > price * 0.95
                else price * 0.999
            )
            entry_low = max(0.0, min(entry_high * 0.992, entry_high - 0.65 * atr))
        else:
            pullback_span = min(1.05 * atr, price * 0.035)
            entry_high = price * 0.995
            entry_low = max(0.0, min(entry_high * 0.992, price - pullback_span))

        if entry_low >= entry_high:
            entry_low = entry_high * 0.99

        entry_mid = (entry_low + entry_high) / 2.0
        anchor_low = min(levels["support"], levels["liquidity_pool"])
        if anchor_low >= entry_low:
            anchor_low = entry_low * 0.985

        sl = min(anchor_low - atr_buf, entry_low - max(1.30 * atr, entry_low * 0.016))
        if sl >= entry_low * 0.993:
            sl = entry_low - max(1.40 * atr, entry_low * 0.018)
        if sl <= 0:
            return None

        sl_far = max(1e-8, min(sl - 0.85 * atr, levels["deep_support"] - atr_buf))

        stop_dist = entry_mid - sl
        risk_pct = (stop_dist / max(entry_mid, 1e-12)) * 100.0
        if stop_dist <= 0 or risk_pct > 12.0 or risk_pct < 0.60:
            return None

        tp1 = (
            levels["tp1_res"]
            if levels["tp1_res"] >= entry_mid + 1.05 * stop_dist
            else entry_mid + 1.20 * stop_dist
        )
        tp2 = (
            levels["tp2_res"]
            if levels["tp2_res"] >= entry_mid + MIN_TP2_RR * stop_dist
            else entry_mid + 1.80 * stop_dist
        )
        tp3 = max(levels["tp3_res"], tp2 + 0.60 * stop_dist, entry_mid + 2.40 * stop_dist)

        tp2_rr = (tp2 - entry_mid) / stop_dist
        if tp2_rr < MIN_TP2_RR:
            return None

        risk_amount = self.capital * self.risk_per_trade
        position_size_units = risk_amount / stop_dist

        return {
            "entry_low": entry_low,
            "entry_high": entry_high,
            "stop_loss": sl,
            "stop_loss_far": sl_far,
            "tp1": tp1,
            "tp2": tp2,
            "tp3": tp3,
            "risk_pct": round(risk_pct, 2),
            "tp1_rr": round((tp1 - entry_mid) / stop_dist, 2),
            "tp2_rr": round(tp2_rr, 2),
            "tp3_rr": round((tp3 - entry_mid) / stop_dist, 2),
            "risk_amount": round(risk_amount, 2),
            "position_size_units": round(position_size_units, 4),
        }

    def _build_short_plan(self, price, atr, levels, pa_info):
        if price <= 0 or atr <= 0:
            return None

        atr_buf = max(0.60 * atr, price * 0.0045)
        if pa_info.get("short_retest"):
            entry_low = (
                max(price * 0.999, levels["tp1_res"] * 0.988)
                if levels["tp1_res"] < price * 1.05
                else price * 1.001
            )
            entry_high = max(entry_low * 1.008, entry_low + 0.65 * atr)
        else:
            bounce_span = min(1.05 * atr, price * 0.035)
            entry_low = price * 1.005
            entry_high = max(entry_low * 1.008, price + bounce_span)

        if entry_low >= entry_high:
            entry_high = entry_low * 1.01

        entry_mid = (entry_low + entry_high) / 2.0
        anchor_high = max(levels["tp1_res"], levels["supply_pool"])
        if anchor_high <= entry_high:
            anchor_high = entry_high * 1.015

        sl = max(anchor_high + atr_buf, entry_high + max(1.30 * atr, entry_high * 0.016))
        if sl <= entry_high * 1.007:
            sl = entry_high + max(1.40 * atr, entry_high * 0.018)

        sl_far = max(sl + 0.85 * atr, levels["supply_pool"] + atr_buf)

        stop_dist = sl - entry_mid
        risk_pct = (stop_dist / max(entry_mid, 1e-12)) * 100.0
        if stop_dist <= 0 or risk_pct > 12.0 or risk_pct < 0.60:
            return None

        sup1 = levels["support"]
        sup2 = levels["deep_support"]
        tp1 = (
            sup1
            if sup1 < entry_mid and (entry_mid - sup1) >= 1.05 * stop_dist
            else entry_mid - 1.20 * stop_dist
        )
        tp2 = (
            sup2
            if sup2 < tp1 and (entry_mid - sup2) >= MIN_TP2_RR * stop_dist
            else entry_mid - 1.80 * stop_dist
        )
        tp3 = min(tp2 - 0.60 * stop_dist, entry_mid - 2.40 * stop_dist)
        if tp1 <= 0 or tp2 <= 0 or tp3 <= 0:
            return None

        tp2_rr = (entry_mid - tp2) / stop_dist
        if tp2_rr < MIN_TP2_RR:
            return None

        risk_amount = self.capital * self.risk_per_trade
        position_size_units = risk_amount / stop_dist

        return {
            "entry_low": entry_low,
            "entry_high": entry_high,
            "stop_loss": sl,
            "stop_loss_far": sl_far,
            "tp1": tp1,
            "tp2": tp2,
            "tp3": tp3,
            "risk_pct": round(risk_pct, 2),
            "tp1_rr": round((entry_mid - tp1) / stop_dist, 2),
            "tp2_rr": round(tp2_rr, 2),
            "tp3_rr": round((entry_mid - tp3) / stop_dist, 2),
            "risk_amount": round(risk_amount, 2),
            "position_size_units": round(position_size_units, 4),
        }

    def _momentum_after_target(self, candles_15m, direction="LONG"):
        try:
            df = self.prepare_dataframe(candles_15m)
            closed = self._closed_slice(df, min_required=10)
            if closed is None or len(closed) < 10:
                return None
            rsi_s = self.calculate_rsi(closed["close"])
            rsi_now = float(rsi_s.iloc[-1])
            rsi_prev = float(rsi_s.iloc[-2]) if len(rsi_s) > 1 else rsi_now
            ema20 = float(self.calculate_ema(closed["close"], 20).iloc[-1])
            c_now = float(closed["close"].iloc[-1])
            o_now = float(closed["open"].iloc[-1])
            if str(direction).upper() == "SHORT":
                fading = (rsi_now > rsi_prev and rsi_now > 38.0) or (
                    c_now > o_now and c_now > ema20
                )
                return not fading
            fading = (rsi_now < rsi_prev and rsi_now < 62.0) or (
                c_now < o_now and c_now < ema20
            )
            return not fading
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
            side = str(direction or "LONG").upper()
            sl = float(stop_loss)
            curr = float(current_price)
            tps = [float(x) for x in (take_profits or [])]
            tp1 = tps[0] if len(tps) > 0 else None
            tp2 = tps[1] if len(tps) > 1 else None
            tp3 = tps[2] if len(tps) > 2 else None
            mom_strong = self._momentum_after_target(candles_15m, direction=side)

            if side == "SHORT":
                if curr >= sl:
                    return {
                        "action": "STOP_HIT",
                        "message": "🛑 تم ضرب وقف الخسارة (SHORT)؛ إغلاق الصفقة وانتظار فرصة جديدة.",
                    }
                if tp3 is not None and tp3 > 0 and curr <= tp3:
                    return {
                        "action": "TP3_REACHED",
                        "message": "🚀 تحقق الهدف الثالث (TP3) للـ SHORT؛ إغلاق كامل الصفقة وحجز الأرباح.",
                    }
                if tp2 is not None and tp2 > 0 and curr <= tp2:
                    if mom_strong is False:
                        msg = "🎯 تحقق TP2 للـ SHORT مع ارتداد زخم 15m؛ يُفضّل جني الجزء الأكبر الآن."
                    elif mom_strong is True:
                        msg = "🎯 تحقق TP2 للـ SHORT والزخم الهابط مستمر؛ أمّن الأرباح واترك جزءاً نحو TP3."
                    else:
                        msg = "🎯 تحقق الهدف الثاني (TP2) للـ SHORT؛ جني الجزء الأساسي ومتابعة المتبقي نحو TP3."
                    return {"action": "TP2_REACHED", "message": msg}
                if tp1 is not None and tp1 > 0 and curr <= tp1:
                    if mom_strong is False:
                        msg = "🥇 تحقق TP1 للـ SHORT وتراجع الزخم الهابط؛ انقل الوقف إلى Breakeven واخرج مبكراً عند الارتداد."
                    elif mom_strong is True:
                        msg = "🥇 تحقق TP1 للـ SHORT بزخم هابط قوي؛ انقل الوقف إلى Breakeven وتابع نحو TP2."
                    else:
                        msg = "🥇 تحقق الهدف الأول (TP1) للـ SHORT؛ انقل الوقف إلى Breakeven وتابع نحو TP2."
                    return {"action": "TP1_REACHED", "message": msg}
                return {"action": "HOLD", "message": "⏳ صفقة SHORT قيد المتابعة نحو TP1."}

            if curr <= sl:
                return {
                    "action": "STOP_HIT",
                    "message": "🛑 تم ضرب وقف الخسارة؛ إغلاق الصفقة والانتظار لفرصة جديدة.",
                }
            if tp3 is not None and tp3 > 0 and curr >= tp3:
                return {
                    "action": "TP3_REACHED",
                    "message": "🚀 تحقق الهدف الثالث (TP3)؛ إغلاق كامل الصفقة وحجز الأرباح.",
                }
            if tp2 is not None and tp2 > 0 and curr >= tp2:
                if mom_strong is False:
                    msg = "🎯 تحقق TP2 مع فتور زخم 15m؛ يُفضّل جني الجزء الأكبر الآن وتأمين الباقي."
                elif mom_strong is True:
                    msg = "🎯 تحقق TP2 والزخم إيجابي؛ أمّن الأرباح واترك جزءاً صغيراً نحو TP3."
                else:
                    msg = "🎯 تحقق الهدف الثاني (TP2)؛ جني الجزء الأساسي ومتابعة المتبقي نحو TP3."
                return {"action": "TP2_REACHED", "message": msg}
            if tp1 is not None and tp1 > 0 and curr >= tp1:
                if mom_strong is False:
                    msg = "🥇 تحقق TP1 وتراجع الزخم؛ انقل الوقف إلى Breakeven واخرج مبكراً عند أي ضعف."
                elif mom_strong is True:
                    msg = "🥇 تحقق TP1 بزخم صاعد قوي؛ انقل الوقف إلى Breakeven وتابع نحو TP2."
                else:
                    msg = "🥇 تحقق الهدف الأول (TP1)؛ انقل الوقف إلى Breakeven وتابع نحو TP2."
                return {"action": "TP1_REACHED", "message": msg}
            return {"action": "HOLD", "message": "⏳ الصفقة قيد المتابعة نحو TP1."}
        except Exception:
            return {"action": "HOLD", "message": "⏳ الصفقة قيد المتابعة."}

    def _make_neutral(
        self,
        reason="WAIT — NO TRADE: Regime setup conditions not confirmed",
        score=0,
        rsi=50,
        atr=0,
        details=None,
    ):
        return build_signal(
            "NEUTRAL", 0, 0, 0, [], score, rsi, atr, reason, details or {}
        )

    def _decimals_for_price(self, price):
        return (
            10
            if price < 0.0001
            else 8
            if price < 0.01
            else 7
            if price < 0.1
            else 6
            if price < 1
            else 4
            if price < 100
            else 2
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
        derivatives=None,
        symbol=None,
    ):
        neutral = self._make_neutral()
        eff_min_score = max(MIN_SCORE_FLOOR, int(self.min_score))
        sym_str = str(symbol or "").upper()
        is_crypto_asset = str(asset_type or "crypto").lower() == "crypto"
        is_synthetic_fx = sym_str.startswith("NCFX") or (
            not is_crypto_asset and ("GBP" in sym_str or "AUD" in sym_str or "NZD" in sym_str)
        )
        try:
            daily = self.prepare_dataframe(ohlcv_daily)
            h4 = self.prepare_dataframe(ohlcv_4h)
            h1 = self.prepare_dataframe(ohlcv_1h)
            m15 = self.prepare_dataframe(ohlcv_15m)

            primary_df = h4 if len(h4) >= 8 else (h1 if len(h1) >= 8 else daily)
            if len(primary_df) < 5:
                return (
                    "NEUTRAL",
                    0.0,
                    self._make_neutral("بيانات السعر غير كافية للفحص"),
                )

            ref_price = (
                float(m15["close"].iloc[-1])
                if len(m15) > 0
                else (
                    float(h1["close"].iloc[-1])
                    if len(h1) > 0
                    else (
                        float(h4["close"].iloc[-1])
                        if len(h4) > 0
                        else float(daily["close"].iloc[-1])
                    )
                )
            )
            atr_df = h1 if len(h1) >= 8 else primary_df
            atr_val = float(self.calculate_atr(atr_df).iloc[-1])
            if ref_price <= 0 or atr_val <= 0:
                return (
                    "NEUTRAL",
                    0.0,
                    self._make_neutral("قيمة السعر أو ATR غير صالحة"),
                )

            d_tf = self._timeframe_bias(daily, "1D")
            h4_tf = self._timeframe_bias(h4, "4H")
            h1_tf = self._timeframe_bias(h1, "1H")
            m15_tf = self._timeframe_bias(m15, "15M")
            vol_info = self._volume_metrics(
                h1 if len(h1) >= 8 else primary_df, asset_type=asset_type
            )
            pa_info = self._detect_accumulation_and_compression(h4, h1)
            m15_info = self._detect_liquidity_and_momentum_15m(m15, h1)
            levels = self._levels_and_liquidity(daily, h4, h1, ref_price, atr_val)
            candle_info = self._detect_demand_candle_patterns(
                m15, h1, demand_zone=levels.get("support")
            )
            close_candle = self._detect_closed_candle_confirmation(m15, h1)

            bull_count = sum(
                1 for t in (d_tf, h4_tf, h1_tf, m15_tf) if t["bias"] == "BULLISH"
            )
            bear_count = sum(
                1 for t in (d_tf, h4_tf, h1_tf, m15_tf) if t["bias"] == "BEARISH"
            )
            lower_tf_bullish_surge = bool(
                m15_tf["bias"] == "BULLISH"
                and (h1_tf["bias"] == "BULLISH" or m15_info.get("short_squeeze_rally"))
            )

            if bull_count >= 2 and bear_count == 0 and (btc_bullish or asset_type != "crypto"):
                regime = "🟢 BULLISH"
            elif (
                bear_count >= 2
                and bull_count == 0
                and not lower_tf_bullish_surge
                and not (asset_type == "crypto" and btc_bullish and m15_tf["bias"] == "BULLISH")
            ):
                regime = "🔴 BEARISH"
            elif bull_count > bear_count and btc_bullish and d_tf["bias"] != "BEARISH":
                regime = "🟢 BULLISH"
            elif (
                bear_count > bull_count
                and d_tf["bias"] != "BULLISH"
                and not lower_tf_bullish_surge
            ):
                regime = "🔴 BEARISH"
            else:
                regime = "🟡 NEUTRAL"

            base_diag = {
                "1m": f"Regime: {regime}",
                "1w": f"{d_tf['label']} | {h4_tf['label']}",
                "1d": f"{h1_tf['label']} | {vol_info['label']}",
                "15m": f"{m15_tf['label']} | {m15_info['reason']} | {candle_info['label']}",
            }

            if not vol_info["ok"]:
                diag_rej = dict(base_diag, score=15)
                return (
                    "NEUTRAL",
                    0.0,
                    self._make_neutral(
                        "HARD REJECTION: انعدام حجم التداول",
                        score=15,
                        rsi=m15_info["rsi_15m"],
                        atr=atr_val,
                        details={
                            "diagnostics": {"LONG": diag_rej, "SHORT": diag_rej},
                            "best_candidate": f"REGIME-ADAPTIVE (15/{eff_min_score})",
                        },
                    ),
                )

            vol_score = (
                (5 if vol_info["expanded"] else 0)
                + (5 if vol_info["rvol"] >= STRONG_RVOL_THRESHOLD else 0)
                + (5 if vol_info["confirmed"] else 0)
                - (8 if vol_info["low_rvol"] else 0)
            )
            low_vol_extra_min = 5 if vol_info["low_rvol"] else 0
            crypto_focus_bonus = 4 if (is_crypto_asset and not is_synthetic_fx) else 0
            synthetic_penalty = 12 if is_synthetic_fx else 0
            synthetic_extra_min = 10 if is_synthetic_fx else 0

            deriv = derivatives or {}
            deriv_base = 5 if is_crypto_asset else 0
            decimals = self._decimals_for_price(ref_price)
            rsi_val = float(m15_info["rsi_15m"])

            long_candidate = None
            long_liq_retest = bool(
                m15_info["sweep"]
                or m15_info["reclaim"]
                or pa_info["retest"]
                or bool(candle_info["primary_pattern"])
            )
            if not (m15_info["vertical_pump"] or m15_info["overextended"]) and long_liq_retest:
                is_breakout_long = bool(
                    pa_info["breakout"]
                    or (pa_info["bos_choch"] and vol_info["expanded"])
                )
                is_reversal_long = bool(
                    m15_info["sweep"] or m15_info["reclaim"] or m15_info["div_ok"]
                )
                if is_breakout_long and not is_reversal_long:
                    rsi_mode_bonus = 3 if (50.0 < rsi_val < 72.0) else -4
                elif is_reversal_long:
                    rsi_mode_bonus = 3 if (rsi_val < 40.0) else 0
                else:
                    rsi_mode_bonus = 0

                mtf_conflict_long = bool(
                    (d_tf["bias"] == "BEARISH" or h4_tf["bias"] == "BEARISH")
                    and not m15_info["reclaim"]
                )
                candle_bonus_long = 3 if close_candle["bull_candle_ok"] else -4
                liq_retest_bonus = 4 if (pa_info["retest"] or m15_info["reclaim"]) else 0

                pa_long = (
                    (5 if pa_info["hh"] else 0)
                    + (5 if pa_info["hl"] else 0)
                    + (5 if pa_info["breakout"] else 0)
                    + (5 if pa_info["retest"] else 0)
                )
                mtf_long = (
                    d_tf["score"] + h4_tf["score"] + h1_tf["score"] + m15_tf["score"]
                )
                struct_long = (5 if pa_info["bos_choch"] else 0) + (
                    5 if (pa_info["accumulation"] or pa_info["compression"]) else 0
                )
                liq_long = (5 if m15_info["sweep"] else 0) + (
                    5 if m15_info["reclaim"] else 0
                )
                mom_long = (5 if m15_info["rsi_ok"] else 0) + (
                    5 if m15_info["div_ok"] else 0
                )
                rs_long = (
                    5 if (d_tf["above_ema20"] and not h4_tf["below_ema200"]) else 2
                )
                pen_long = (6 if (regime == "🔴 BEARISH" and not m15_info["reclaim"]) else 0) + (
                    synthetic_penalty
                )

                long_score = int(
                    round(
                        min(
                            100,
                            max(
                                0,
                                pa_long
                                + mtf_long
                                + vol_score
                                + struct_long
                                + liq_long
                                + mom_long
                                + rsi_mode_bonus
                                + candle_bonus_long
                                + liq_retest_bonus
                                + candle_info["score"]
                                + deriv_base
                                + crypto_focus_bonus
                                + rs_long
                                - pen_long,
                            ),
                        )
                    )
                )
                weak_struct_long = bool(
                    pa_info["struct_tag"] == "NONE" and m15_tf["bias"] == "BEARISH"
                )
                long_min = (
                    eff_min_score
                    + low_vol_extra_min
                    + synthetic_extra_min
                    + (
                        4
                        if (regime == "🟡 NEUTRAL" and not candle_info["primary_pattern"])
                        else (2 if regime == "🟡 NEUTRAL" else (6 if regime == "🔴 BEARISH" else 0))
                    )
                    + (5 if weak_struct_long else 0)
                    + (6 if mtf_conflict_long else 0)
                )
                long_ready = (
                    long_score >= long_min
                    and m15_info["ok"]
                    and close_candle["bull_candle_ok"]
                    and (
                        pa_info["accumulation"]
                        or pa_info["compression"]
                        or pa_info["breakout"]
                        or m15_info["reclaim"]
                        or bool(candle_info["primary_pattern"])
                    )
                )
                if long_ready:
                    plan_l = self._build_long_plan(ref_price, atr_val, levels, pa_info)
                    if plan_l:
                        long_candidate = (long_score, plan_l)

            short_candidate = None
            short_liq_reject = bool(
                m15_info["pump_reject_short"]
                and (
                    m15_info["bear_reject"]
                    or close_candle["rejection_wick_candle"]
                    or close_candle["bear_candle_ok"]
                )
            )
            short_vol_ok = bool(vol_info["rvol"] >= MIN_SHORT_RVOL)
            if (
                short_vol_ok
                and not (m15_info["vertical_dump"] or m15_info["oversold_extended"])
                and short_liq_reject
            ):
                is_breakdown_short = bool(
                    pa_info["breakdown"]
                    or (pa_info["bear_bos_choch"] and vol_info["expanded"])
                )
                is_reversal_short = bool(
                    m15_info["bear_sweep"]
                    or m15_info["bear_reject"]
                    or m15_info["bear_div_ok"]
                )
                if is_breakdown_short and not is_reversal_short:
                    rsi_short_mode_bonus = 3 if (28.0 < rsi_val < 55.0) else -4
                elif is_reversal_short:
                    rsi_short_mode_bonus = 3 if (rsi_val >= 52.0) else 0
                else:
                    rsi_short_mode_bonus = 0

                candle_bonus_short = (
                    4
                    if (close_candle["rejection_wick_candle"] or close_candle["bear_candle_ok"])
                    else -6
                )
                short_retest_bonus = (
                    4 if (m15_info["bear_reject"] or pa_info["short_retest"]) else 0
                )

                pa_short = (
                    (5 if pa_info["ll"] else 0)
                    + (5 if pa_info["lh"] else 0)
                    + (5 if pa_info["breakdown"] else 0)
                    + (5 if pa_info["short_retest"] else 0)
                )
                mtf_short = (
                    d_tf["short_score"]
                    + h4_tf["short_score"]
                    + h1_tf["short_score"]
                    + m15_tf["short_score"]
                )
                struct_short = (5 if pa_info["bear_bos_choch"] else 0) + (
                    5 if (pa_info["distribution"] or pa_info["compression"]) else 0
                )
                liq_short = (5 if m15_info["bear_sweep"] else 0) + (
                    5 if m15_info["bear_reject"] else 0
                )
                mom_short = (5 if m15_info["rsi_short_ok"] else 0) + (
                    5 if m15_info["bear_div_ok"] else 0
                )
                rs_short = 5 if (not d_tf["above_ema20"] or h4_tf["below_ema20"]) else 2
                pen_short = (
                    4 if (regime == "🟢 BULLISH" and not m15_info["bear_reject"]) else 0
                ) + synthetic_penalty

                short_score = int(
                    round(
                        min(
                            100,
                            max(
                                0,
                                pa_short
                                + mtf_short
                                + vol_score
                                + struct_short
                                + liq_short
                                + mom_short
                                + rsi_short_mode_bonus
                                + candle_bonus_short
                                + short_retest_bonus
                                + deriv_base
                                + crypto_focus_bonus
                                + rs_short
                                - pen_short,
                            ),
                        )
                    )
                )
                short_min = (
                    eff_min_score
                    + low_vol_extra_min
                    + synthetic_extra_min
                    + (3 if regime == "🟡 NEUTRAL" else (4 if regime == "🟢 BULLISH" else 0))
                )
                short_ready = (
                    short_score >= short_min
                    and m15_info["short_ok"]
                    and close_candle["bear_candle_ok"]
                    and not close_candle["strong_bull_candle"]
                )
                if short_ready:
                    plan_s = self._build_short_plan(ref_price, atr_val, levels, pa_info)
                    if plan_s:
                        short_candidate = (short_score, plan_s)

            chosen_side = None
            chosen_score = 0
            chosen_plan = None
            if long_candidate and short_candidate:
                if short_candidate[0] > long_candidate[0] and (
                    regime == "🔴 BEARISH" or m15_info["pump_reject_short"]
                ):
                    chosen_side, (chosen_score, chosen_plan) = "SHORT", short_candidate
                else:
                    chosen_side, (chosen_score, chosen_plan) = "LONG", long_candidate
            elif long_candidate:
                chosen_side, (chosen_score, chosen_plan) = "LONG", long_candidate
            elif short_candidate:
                chosen_side, (chosen_score, chosen_plan) = "SHORT", short_candidate

            if chosen_side and chosen_plan:
                quality = "🔥 STRONG SETUP" if chosen_score >= 85 else "🟢 GOOD SETUP"
                if chosen_side == "LONG":
                    candle_part = (
                        f", DemandCandle={candle_info['label']}"
                        if candle_info["primary_pattern"]
                        else f", Candle={close_candle['candle_tag']}"
                    )
                    reason_txt = (
                        f"LONG ({pa_info['entry_mode']} + Sweep/Retest): "
                        f"Acc={pa_info['accumulation']}, Comp={pa_info['compression']}, "
                        f"Struct={pa_info['struct_tag']}, 15M={m15_info['reason']}{candle_part}"
                    )
                    mode_val = pa_info["entry_mode"]
                    m15_sum = f"{m15_tf['label']} | {m15_info['reason']} | {candle_info['label']}"
                else:
                    reason_txt = (
                        f"SHORT (Pump+Reject Candle): "
                        f"15M={m15_info['short_reason']}, Candle={close_candle['candle_tag']}"
                    )
                    mode_val = "PUMP_REJECT_SHORT"
                    m15_sum = f"{m15_tf['label']} | {m15_info['short_reason']} | {close_candle['candle_tag']}"

                signal = build_signal(
                    chosen_side,
                    round(chosen_plan["entry_low"], decimals),
                    round(chosen_plan["entry_high"], decimals),
                    round(chosen_plan["stop_loss"], decimals),
                    [
                        round(chosen_plan["tp1"], decimals),
                        round(chosen_plan["tp2"], decimals),
                        round(chosen_plan["tp3"], decimals),
                    ],
                    chosen_score,
                    m15_info["rsi_15m"],
                    atr_val,
                    reason_txt,
                    {
                        "strategy_name": "ADAPTIVE_REGIME_SCANNER",
                        "quality": quality,
                        "regime": regime,
                        "entry_mode": mode_val,
                        "demand_candle": candle_info["label"],
                        "demand_patterns": candle_info["patterns"],
                        "tf_1d": d_tf["bias"],
                        "tf_4h": h4_tf["bias"],
                        "tf_1h": h1_tf["bias"],
                        "tf_15m": m15_tf["bias"],
                        "rvol": vol_info["rvol"],
                        "volume_label": vol_info["label"],
                        "support": round(levels["support"], decimals),
                        "resistance": round(levels["tp1_res"], decimals),
                        "liquidity_pool": round(levels["liquidity_pool"], decimals),
                        "supply_pool": round(levels["supply_pool"], decimals),
                        "stop_loss_far": round(chosen_plan["stop_loss_far"], decimals),
                        "tp1_rr": chosen_plan["tp1_rr"],
                        "tp2_rr": chosen_plan["tp2_rr"],
                        "tp3_rr": chosen_plan["tp3_rr"],
                        "risk_pct": chosen_plan["risk_pct"],
                        "risk_amount": chosen_plan["risk_amount"],
                        "position_size_units": chosen_plan["position_size_units"],
                        "anti_chase": True,
                        "closed_confirmation": True,
                        "signal_only": True,
                        "1m_summary": base_diag["1m"],
                        "1w_summary": base_diag["1w"],
                        "1d_summary": base_diag["1d"],
                        "15m_summary": m15_sum,
                    },
                )
                return chosen_side, ref_price, signal

            best_score = max(
                int(long_candidate[0]) if long_candidate else 0,
                int(short_candidate[0]) if short_candidate else 0,
            )
            diag_both = dict(base_diag, score=best_score)
            return (
                "NEUTRAL",
                0.0,
                self._make_neutral(
                    f"WAIT — NO TRADE: best_score={best_score}/{eff_min_score} ({regime})",
                    best_score,
                    m15_info["rsi_15m"],
                    atr_val,
                    {
                        "diagnostics": {"LONG": diag_both, "SHORT": diag_both},
                        "best_candidate": f"ADAPTIVE ({best_score}/{eff_min_score})",
                    },
                ),
            )
        except Exception as exc:
            logger.exception("Analysis error: %s", exc)
            return "NEUTRAL", 0.0, neutral
