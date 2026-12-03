import logging
import uuid
from datetime import datetime, timezone
import numpy as np
import pandas as pd

logger = logging.getLogger("StrategyEngine")

SIGNAL_EXPIRY_SECONDS = 86400 * 7
MIN_SCORE_DEFAULT = 75
MIN_TP2_RR = 1.45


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
    """MULTI-MARKET PRE-MOVE SCANNER engine:
    - Detects pre-move setups (Accumulation -> Compression -> Breakout / Retest -> Confirmation)
    - Detects 9 Bullish Demand Candle Confirmations (Engulfing, Morning Star, Pin Bar, FVG,
      Marubozu, Three White Soldiers, Harami, Inverted Hammer, Twin Pin Bar)
    - Multi-timeframe alignment (1D, 4H, 1H, 15M) + Liquidity Sweep/Reclaim + BOS/CHoCH
    - Anti-Chase & Hard Rejection filters against vertical pumps, overbought extremes, and poor R:R
    - Position sizing (Capital * Risk% / Stop Distance), SL/TP plan, and post-TP momentum guard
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
        """Returns closed candles (excluding the latest forming bar when enough bars exist)."""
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

    def _detect_demand_candle_patterns(self, df_15m, df_1h, demand_zone=None):
        """Detects the 9 bullish demand-zone candlestick confirmations shown in the reference chart:
        1. Bullish Engulfing
        2. Morning Star
        3. Pin Bar (Hammer)
        4. Bullish FVG / Gap
        5. Marubozu
        6. Three White Soldiers
        7. Bullish Harami
        8. Inverted Hammer
        9. Twin Pin Bar
        """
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
            near_demand = abs(ref_low - dz) / max(dz, 1e-12) <= 0.035 or ref_low <= dz * 1.015

        found = []

        def _rng(idx):
            return max(h[idx] - l[idx], 1e-12)

        def _body(idx):
            return abs(c[idx] - o[idx])

        # 1. Bullish Engulfing
        if (
            c[-2] < o[-2]
            and c[-1] > o[-1]
            and o[-1] <= c[-2] * 1.001
            and c[-1] >= o[-2] * 0.999
            and _body(-1) > _body(-2) * 0.9
        ):
            found.append("Bullish Engulfing")

        # 2. Morning Star
        if len(c) >= 3:
            c1_bear = (c[-3] < o[-3]) and (_body(-3) >= _rng(-3) * 0.45)
            c2_small = (_body(-2) <= _rng(-2) * 0.35) and (max(o[-2], c[-2]) <= c[-3] * 1.002)
            c3_bull = (c[-1] > o[-1]) and (_body(-1) >= _rng(-1) * 0.50) and (
                c[-1] >= (o[-3] + c[-3]) * 0.5
            )
            if c1_bear and c2_small and c3_bull:
                found.append("Morning Star")

        # 3. Pin Bar (Bullish Hammer)
        lower_wick_1 = min(o[-1], c[-1]) - l[-1]
        upper_wick_1 = h[-1] - max(o[-1], c[-1])
        if (
            lower_wick_1 >= _body(-1) * 2.0
            and lower_wick_1 >= _rng(-1) * 0.55
            and upper_wick_1 <= _rng(-1) * 0.2
            and c[-1] >= o[-1] * 0.998
        ):
            found.append("Pin Bar")

        # 4. Bullish FVG / Gap
        if len(c) >= 3 and (l[-1] > h[-3]) and (c[-2] > o[-2]):
            found.append("Bullish FVG")

        # 5. Marubozu (Strong Bullish Body)
        if (
            c[-1] > o[-1]
            and (_body(-1) / _rng(-1)) >= 0.78
            and (h[-1] - c[-1]) <= _rng(-1) * 0.12
            and (o[-1] - l[-1]) <= _rng(-1) * 0.12
        ):
            found.append("Marubozu")

        # 6. Three White Soldiers
        if len(c) >= 3:
            s1 = c[-3] > o[-3] and (_body(-3) / _rng(-3)) >= 0.55
            s2 = c[-2] > o[-2] and (_body(-2) / _rng(-2)) >= 0.55 and c[-2] > c[-3]
            s3 = c[-1] > o[-1] and (_body(-1) / _rng(-1)) >= 0.55 and c[-1] > c[-2]
            if s1 and s2 and s3:
                found.append("Three White Soldiers")

        # 7. Bullish Harami
        if (
            c[-2] < o[-2]
            and _body(-2) >= _rng(-2) * 0.5
            and c[-1] > o[-1]
            and h[-1] <= o[-2]
            and l[-1] >= c[-2]
        ):
            found.append("Bullish Harami")

        # 8. Inverted Hammer
        if (
            upper_wick_1 >= _body(-1) * 2.0
            and upper_wick_1 >= _rng(-1) * 0.55
            and lower_wick_1 <= _rng(-1) * 0.2
            and c[-1] >= o[-1] * 0.997
        ):
            found.append("Inverted Hammer")

        # 9. Twin Pin Bar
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
        """Calculates relative volume, volume expansion, and practical liquidity check."""
        try:
            if df is None or len(df) < 6:
                return {
                    "ok": True,
                    "rvol": 1.0,
                    "expanded": False,
                    "confirmed": False,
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
            expanded = rvol >= 1.12
            confirmed = (
                expanded
                and (curr_vol >= prev_vol * 0.92)
                and (float(closed["close"].iloc[-1]) >= float(closed["open"].iloc[-1]) * 0.998)
            )

            if rvol >= 1.5:
                label = f"RVOL {rvol}x (Strong Expansion)"
            elif rvol > 1.0:
                label = f"RVOL {rvol}x (Above Avg)"
            else:
                label = f"RVOL {rvol}x (Quiet/Accumulation)"

            return {
                "ok": True,
                "rvol": rvol,
                "expanded": bool(expanded),
                "confirmed": bool(confirmed),
                "label": label,
            }
        except Exception:
            return {
                "ok": True,
                "rvol": 1.0,
                "expanded": False,
                "confirmed": False,
                "label": "RVOL 1.0x",
            }

    def _detect_accumulation_and_compression(self, df_4h, df_1h):
        """Detects accumulation, higher lows, volatility compression, and breakout/retest."""
        res = {
            "accumulation": False,
            "compression": False,
            "hh": False,
            "hl": False,
            "bos_choch": False,
            "struct_tag": "NONE",
            "breakout": False,
            "retest": False,
            "entry_mode": "PULLBACK",
        }
        src = df_4h if (df_4h is not None and len(df_4h) >= 10) else df_1h
        if src is None or len(src) < 10:
            return res

        closed = self._closed_slice(src, min_required=8)
        highs, lows = self._swings(closed.tail(40).reset_index(drop=True), left=2, right=2)
        if len(highs) >= 2:
            res["hh"] = bool(highs[-1][1] > highs[-2][1])
        if len(lows) >= 2:
            res["hl"] = bool(lows[-1][1] > lows[-2][1])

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

        if highs and last_close > highs[-1][1]:
            res["bos_choch"] = True
            res["struct_tag"] = "BOS" if res["hl"] else "CHoCH"
        elif len(lows) >= 2 and lows[-1][1] > lows[-2][1] and last_close > prev_close:
            res["bos_choch"] = True
            res["struct_tag"] = "CHoCH"

        broke_level = (last_close > range_high) or (prev_close > range_high)
        retested_level = (
            broke_level
            and (float(closed["low"].iloc[-1]) <= range_high * 1.015)
            and (last_close >= range_high * 0.994)
        )
        res["breakout"] = bool(broke_level)
        res["retest"] = bool(retested_level)
        res["entry_mode"] = "BREAKOUT_RETEST" if retested_level else "PULLBACK"
        return res

    def _detect_liquidity_and_momentum_15m(self, df_15m, df_1h):
        """Detects 15m liquidity sweep + reclaim, RSI structure/divergence, and anti-chase flags."""
        out = {
            "sweep": False,
            "reclaim": False,
            "rsi_15m": 50.0,
            "rsi_ok": True,
            "div_ok": False,
            "vertical_pump": False,
            "overextended": False,
            "ok": True,
            "score": 0,
            "reason": "15m N/A",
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
        ema20 = float(self.calculate_ema(closed["close"], 20).iloc[-1])
        atr15 = float(self.calculate_atr(closed).iloc[-1])

        six_ago_close = float(closes[-7]) if len(closes) >= 7 else float(closes[0])
        jump_pct = ((closes[-1] - six_ago_close) / max(six_ago_close, 1e-12)) * 100.0
        max_recent_high = (
            float(np.max(highs[-16:])) if len(highs) >= 16 else float(np.max(highs))
        )
        vertical_pump = (jump_pct >= 18.0 and closes[-1] >= max_recent_high * 0.992) or (
            rsi_now >= 76.0 and closes[-1] > opens[-1]
        )
        overextended = (rsi_now >= 75.0) or (
            (closes[-1] - ema20) > max(2.4 * atr15, closes[-1] * 0.035) and rsi_now >= 68.0
        )

        recent_swing_low = (
            float(np.min(lows[-11:-1])) if len(lows) >= 12 else float(np.min(lows[:-1]))
        )
        sweep = bool(lows[-1] < recent_swing_low)
        reclaim = bool(sweep and closes[-1] > recent_swing_low and closes[-1] >= opens[-1])

        div_ok = False
        if len(closes) >= 10 and len(rsi_s) >= 10:
            price_lower_low = closes[-1] <= float(np.min(closes[-9:-3])) * 1.003
            rsi_higher_low = rsi_now > float(np.min(rsi_s.iloc[-9:-3])) + 2.0
            div_ok = bool(
                (price_lower_low and rsi_higher_low)
                or (rsi_now > rsi_prev and 40.0 <= rsi_now <= 68.0)
            )

        rsi_ok = bool(35.0 <= rsi_now <= 72.0 and not overextended)
        score = 0
        reasons = []

        if sweep:
            score += 5
            reasons.append("Sweep")
        if reclaim:
            score += 5
            reasons.append("Reclaim")
        if 40.0 <= rsi_now <= 69.0 and rsi_now >= rsi_prev:
            score += 5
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

        ok = bool(
            (not vertical_pump)
            and (not overextended)
            and (reclaim or closes[-1] >= opens[-1] * 0.997 or rsi_now >= rsi_prev)
        )

        out.update(
            {
                "sweep": sweep,
                "reclaim": reclaim,
                "rsi_15m": rsi_now,
                "rsi_ok": rsi_ok,
                "div_ok": div_ok,
                "vertical_pump": vertical_pump,
                "overextended": overextended,
                "ok": ok,
                "score": score,
                "reason": "، ".join(reasons) if reasons else "15m Neutral",
            }
        )
        return out

    def _timeframe_bias(self, df, tf_name):
        """Evaluates directional bias (BULLISH / NEUTRAL / BEARISH) and EMA trend alignment."""
        if df is None or len(df) < 6:
            return {
                "bias": "NEUTRAL",
                "score": 2,
                "above_ema20": True,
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
        stack_bull = (c >= ema20) and (ema20 >= ema50 * 0.99)
        below_ema200 = c < ema200 * 0.985

        if stack_bull and rsi >= 44.0:
            bias = "BULLISH"
            score = 5
            label = f"{tf_name}: BULLISH"
        elif above_ema20 and rsi >= 36.0:
            bias = "NEUTRAL"
            score = 3
            label = f"{tf_name}: NEUTRAL/REBOUND"
        else:
            bias = "BEARISH"
            score = 0
            label = f"{tf_name}: BEARISH"

        return {
            "bias": bias,
            "score": score,
            "above_ema20": above_ema20,
            "below_ema200": below_ema200,
            "ema20": ema20,
            "ema50": ema50,
            "ema200": ema200,
            "label": label,
        }

    def _levels_and_liquidity(self, df_1d, df_4h, df_1h, price, atr):
        """Extracts key support, liquidity pool / swing low, and resistance targets."""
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

            support = float(supports[0]) if supports else float(price * 0.95)
            deep_support = float(supports[1]) if len(supports) > 1 else float(support * 0.97)
            tp1_res = float(resistances[0]) if resistances else float(price * 1.04)
            tp2_res = float(resistances[1]) if len(resistances) > 1 else float(tp1_res * 1.04)
            tp3_res = float(resistances[2]) if len(resistances) > 2 else float(tp2_res * 1.05)

            return {
                "support": support,
                "deep_support": deep_support,
                "liquidity_pool": liq_pool,
                "tp1_res": tp1_res,
                "tp2_res": tp2_res,
                "tp3_res": tp3_res,
            }
        except Exception:
            return {
                "support": price * 0.95,
                "deep_support": price * 0.92,
                "liquidity_pool": price * 0.95,
                "tp1_res": price * 1.04,
                "tp2_res": price * 1.08,
                "tp3_res": price * 1.13,
            }

    def _build_premove_plan(self, price, atr, levels, pa_info, m15_info):
        """Builds Entry Zone, SL behind structure/sweep + ATR buffer, TP1/TP2/TP3, and R:R."""
        if price <= 0 or atr <= 0:
            return None

        atr_buf = max(0.35 * atr, price * 0.003)
        if pa_info.get("retest"):
            entry_high = (
                min(price * 1.002, levels["support"] * 1.015)
                if levels["support"] > price * 0.95
                else price * 1.001
            )
            entry_low = max(0.0, min(entry_high * 0.992, entry_high - 0.5 * atr))
        else:
            pullback_span = min(0.85 * atr, price * 0.035)
            entry_high = price * 0.996
            entry_low = max(0.0, min(entry_high * 0.992, price - pullback_span))

        if entry_low >= entry_high:
            entry_low = entry_high * 0.99

        entry_mid = (entry_low + entry_high) / 2.0
        anchor_low = min(levels["support"], levels["liquidity_pool"])
        if anchor_low >= entry_low:
            anchor_low = entry_low * 0.985

        sl = anchor_low - atr_buf
        if sl >= entry_low * 0.995:
            sl = entry_low - max(1.0 * atr, entry_low * 0.015)
        if sl <= 0:
            return None

        stop_dist = entry_mid - sl
        risk_pct = (stop_dist / max(entry_mid, 1e-12)) * 100.0
        if stop_dist <= 0 or risk_pct > 12.0 or risk_pct < 0.45:
            return None

        tp1 = (
            levels["tp1_res"]
            if levels["tp1_res"] >= entry_mid + 1.0 * stop_dist
            else entry_mid + 1.15 * stop_dist
        )
        tp2 = (
            levels["tp2_res"]
            if levels["tp2_res"] >= entry_mid + 1.45 * stop_dist
            else entry_mid + 1.75 * stop_dist
        )
        tp3 = max(levels["tp3_res"], tp2 + 0.65 * stop_dist, entry_mid + 2.40 * stop_dist)

        tp2_rr = (tp2 - entry_mid) / stop_dist
        if tp2_rr < MIN_TP2_RR:
            return None

        risk_amount = self.capital * self.risk_per_trade
        position_size_units = risk_amount / stop_dist

        return {
            "entry_low": entry_low,
            "entry_high": entry_high,
            "stop_loss": sl,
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

    def _momentum_after_target(self, candles_15m):
        """Checks 15m momentum after TP1/TP2 to guide holding vs taking profit."""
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
                    "message": "🛑 تم ضرب وقف الخسارة؛ إغلاق الصفقة والانتظار لفرصة PRE-MOVE جديدة.",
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
            return {
                "action": "HOLD",
                "message": "⏳ الصفقة قيد المتابعة نحو TP1.",
            }
        except Exception:
            return {"action": "HOLD", "message": "⏳ الصفقة قيد المتابعة."}

    def _make_neutral(
        self,
        reason="WAIT — NO TRADE: PRE-MOVE conditions not fully confirmed",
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
        derivatives=None,
    ):
        neutral = self._make_neutral()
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

            bull_count = sum(
                1 for t in (d_tf, h4_tf, h1_tf, m15_tf) if t["bias"] == "BULLISH"
            )
            bear_count = sum(
                1 for t in (d_tf, h4_tf, h1_tf, m15_tf) if t["bias"] == "BEARISH"
            )
            if bull_count >= 2 and btc_bullish and d_tf["bias"] != "BEARISH":
                regime = "🟢 BULLISH"
            elif bear_count >= 3 or (
                asset_type == "crypto" and not btc_bullish and bull_count == 0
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
                            "diagnostics": {"LONG": diag_rej},
                            "best_candidate": "PRE-MOVE (15/75)",
                        },
                    ),
                )

            if m15_info["vertical_pump"] or m15_info["overextended"]:
                diag_rej = dict(base_diag, score=20)
                return (
                    "NEUTRAL",
                    0.0,
                    self._make_neutral(
                        f"HARD REJECTION / ANTI-CHASE: {m15_info['reason']}",
                        score=20,
                        rsi=m15_info["rsi_15m"],
                        atr=atr_val,
                        details={
                            "diagnostics": {"LONG": diag_rej},
                            "best_candidate": "PRE-MOVE (20/75)",
                        },
                    ),
                )

            if regime == "🔴 BEARISH" and not (
                pa_info["bos_choch"] and (m15_info["reclaim"] or candle_info["primary_pattern"])
            ):
                diag_rej = dict(base_diag, score=25)
                return (
                    "NEUTRAL",
                    0.0,
                    self._make_neutral(
                        "HARD REJECTION: السوق هابط ولا يوجد انعكاس مؤكد",
                        score=25,
                        rsi=m15_info["rsi_15m"],
                        atr=atr_val,
                        details={
                            "diagnostics": {"LONG": diag_rej},
                            "best_candidate": "PRE-MOVE (25/75)",
                        },
                    ),
                )

            pa_score = (
                (5 if pa_info["hh"] else 0)
                + (5 if pa_info["hl"] else 0)
                + (5 if pa_info["breakout"] else 0)
                + (5 if pa_info["retest"] else 0)
            )
            mtf_score = (
                d_tf["score"] + h4_tf["score"] + h1_tf["score"] + m15_tf["score"]
            )
            vol_score = (
                (5 if vol_info["expanded"] else 0)
                + (5 if vol_info["rvol"] >= 1.2 else 0)
                + (5 if vol_info["confirmed"] else 0)
            )
            struct_score = (5 if pa_info["bos_choch"] else 0) + (
                5 if (pa_info["accumulation"] or pa_info["compression"]) else 0
            )
            liq_score = (5 if m15_info["sweep"] else 0) + (
                5 if m15_info["reclaim"] else 0
            )
            mom_score = (5 if m15_info["rsi_ok"] else 0) + (
                5 if m15_info["div_ok"] else 0
            )
            candle_score = candle_info["score"]

            deriv = derivatives or {}
            deriv_score = 5 if asset_type == "crypto" else 0
            if asset_type == "crypto" and deriv:
                if deriv.get("crowded_long"):
                    deriv_score = 0
                elif deriv.get("healthy_oi"):
                    deriv_score = 10

            rs_score = (
                5 if (d_tf["above_ema20"] and not h4_tf["below_ema200"]) else 2
            )

            penalty = 6 if h4_tf["below_ema200"] and not pa_info["bos_choch"] else 0
            total_score = int(
                round(
                    min(
                        100,
                        max(
                            0,
                            pa_score
                            + mtf_score
                            + vol_score
                            + struct_score
                            + liq_score
                            + mom_score
                            + candle_score
                            + deriv_score
                            + rs_score
                            - penalty,
                        ),
                    )
                )
            )

            neutral_bump = 3 if (regime == "🟡 NEUTRAL" and not candle_info["primary_pattern"]) else (
                5 if regime == "🟡 NEUTRAL" else 0
            )
            eff_min = self.min_score + neutral_bump
            setup_ready = (
                total_score >= eff_min
                and m15_info["ok"]
                and (
                    pa_info["accumulation"]
                    or pa_info["compression"]
                    or pa_info["breakout"]
                    or m15_info["reclaim"]
                    or bool(candle_info["primary_pattern"])
                )
            )

            diag_long = dict(base_diag, score=total_score)

            if setup_ready:
                plan = self._build_premove_plan(
                    ref_price, atr_val, levels, pa_info, m15_info
                )
                if plan:
                    quality = (
                        "🔥 STRONG SETUP"
                        if total_score >= 85
                        else "🟢 GOOD SETUP"
                    )
                    candle_part = (
                        f", DemandCandle={candle_info['label']}"
                        if candle_info["primary_pattern"]
                        else ""
                    )
                    reason_txt = (
                        f"PRE-MOVE ({pa_info['entry_mode']}): "
                        f"Acc={pa_info['accumulation']}, Comp={pa_info['compression']}, "
                        f"Struct={pa_info['struct_tag']}, 15M={m15_info['reason']}{candle_part}"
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
                        m15_info["rsi_15m"],
                        atr_val,
                        reason_txt,
                        {
                            "strategy_name": "MULTI_MARKET_PRE_MOVE",
                            "quality": quality,
                            "regime": regime,
                            "entry_mode": pa_info["entry_mode"],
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
                            "tp1_rr": plan["tp1_rr"],
                            "tp2_rr": plan["tp2_rr"],
                            "tp3_rr": plan["tp3_rr"],
                            "risk_pct": plan["risk_pct"],
                            "risk_amount": plan["risk_amount"],
                            "position_size_units": plan["position_size_units"],
                            "anti_chase": True,
                            "closed_confirmation": True,
                            "signal_only": True,
                            "1m_summary": diag_long["1m"],
                            "1w_summary": diag_long["1w"],
                            "1d_summary": diag_long["1d"],
                            "15m_summary": diag_long["15m"],
                        },
                    )
                    return "LONG", ref_price, signal

            return (
                "NEUTRAL",
                0.0,
                self._make_neutral(
                    f"WAIT — NO TRADE: score={total_score}/{eff_min} ({regime})",
                    total_score,
                    m15_info["rsi_15m"],
                    atr_val,
                    {
                        "diagnostics": {"LONG": diag_long},
                        "best_candidate": f"PRE-MOVE ({total_score}/{eff_min})",
                    },
                ),
            )
        except Exception as exc:
            logger.exception("Analysis error: %s", exc)
            return "NEUTRAL", 0.0, neutral
