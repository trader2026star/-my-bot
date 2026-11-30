# ============================================================
# analysis.py — MY EXPERT CRYPTO BOT V138.1 (LONG ONLY)
# LONG Only | Anti-Chase | Pullback Confirmation
# 1M/1W Macro -> 1D Bias -> 4H Setup -> 1H Zone -> 15M Entry
# Signal-only: NEVER places exchange orders.
# ============================================================

import logging
import math
import uuid
from datetime import datetime, timezone

import numpy as np
import pandas as pd

logger = logging.getLogger("MY_EXPERT_CRYPTO_BOT.V138")

SIGNAL_EXPIRY_SECONDS = 86400 * 3
MIN_SCORE_DEFAULT = 80
MIN_TP2_RR = 1.50


def _utc_now():
    return datetime.now(timezone.utc)


def build_signal(
    direction,
    entry_low,
    entry_high,
    stop_loss,
    take_profits,
    score,
    rsi=None,
    atr=None,
    reason="",
    details=None,
):
    now = _utc_now()
    return {
        "signal_id": str(uuid.uuid4())[:12],
        "created_at": now.isoformat(),
        "expiry": (now.timestamp() + SIGNAL_EXPIRY_SECONDS),
        "direction": direction,
        "entry_low": float(entry_low),
        "entry_high": float(entry_high),
        "stop_loss": float(stop_loss),
        "take_profits": [float(x) for x in take_profits],
        "score": int(round(score)),
        "rsi": None if rsi is None else float(rsi),
        "atr": None if atr is None else float(atr),
        "reason": reason,
        "details": details or {},
    }


class StrategyEngine:
    """
    V138.1 (LONG ONLY):
      - LONG signals only.
      - Uses closed candles only.
      - Separates macro, setup, zone and entry confirmation.
      - Strong anti-chase protection.
      - Requires price to be at/near the actual entry zone.
      - Supports crypto, stocks/ETFs and FX/metals.
    """

    def __init__(
        self,
        capital=10000,
        risk_per_trade=0.01,
        min_score=MIN_SCORE_DEFAULT,
        allowed_directions=("LONG",),
        **kwargs,
    ):
        self.total_capital = max(1.0, float(capital))
        self.risk_per_trade = min(max(float(risk_per_trade), 0.001), 0.02)
        self.min_score = int(min_score)
        dirs = tuple(
            str(d).upper()
            for d in (allowed_directions or ("LONG",))
            if str(d).upper() in ("LONG", "SHORT")
        )
        self.allowed_directions = dirs or ("LONG",)

    # ---------------- Indicators ----------------

    @staticmethod
    def _rsi(close, period=14):
        c = pd.to_numeric(close, errors="coerce")
        d = c.diff()
        up = d.clip(lower=0)
        down = -d.clip(upper=0)
        avg_up = up.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
        avg_down = down.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
        rs = avg_up / avg_down.replace(0, np.nan)
        rsi = 100 - (100 / (1 + rs))
        return rsi.fillna(50)

    @staticmethod
    def _atr(df, period=14):
        h = pd.to_numeric(df["high"], errors="coerce")
        l = pd.to_numeric(df["low"], errors="coerce")
        c = pd.to_numeric(df["close"], errors="coerce")
        prev = c.shift(1)
        tr = pd.concat([(h - l), (h - prev).abs(), (l - prev).abs()], axis=1).max(axis=1)
        return tr.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()

    @staticmethod
    def _ema(close, period):
        return pd.to_numeric(close, errors="coerce").ewm(span=period, adjust=False).mean()

    @staticmethod
    def _adx(df, period=14):
        h = pd.to_numeric(df["high"], errors="coerce")
        l = pd.to_numeric(df["low"], errors="coerce")
        c = pd.to_numeric(df["close"], errors="coerce")
        up = h.diff()
        dn = -l.diff()
        plus_dm = up.where((up > dn) & (up > 0), 0.0)
        minus_dm = dn.where((dn > up) & (dn > 0), 0.0)
        prev = c.shift(1)
        tr = pd.concat([(h - l), (h - prev).abs(), (l - prev).abs()], axis=1).max(axis=1)
        atr = tr.ewm(alpha=1 / period, adjust=False).mean()
        plus_di = 100 * plus_dm.ewm(alpha=1 / period, adjust=False).mean() / atr.replace(0, np.nan)
        minus_di = 100 * minus_dm.ewm(alpha=1 / period, adjust=False).mean() / atr.replace(0, np.nan)
        dx = (100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan))
        return dx.ewm(alpha=1 / period, adjust=False).mean().fillna(0)

    @staticmethod
    def _macd(close):
        c = pd.to_numeric(close, errors="coerce")
        fast = c.ewm(span=12, adjust=False).mean()
        slow = c.ewm(span=26, adjust=False).mean()
        line = fast - slow
        signal = line.ewm(span=9, adjust=False).mean()
        return line, signal

    @staticmethod
    def prepare_dataframe(data):
        if data is None:
            return None
        if isinstance(data, pd.DataFrame):
            df = data.copy()
        else:
            try:
                if len(data) == 0:
                    return None
                df = pd.DataFrame(data)
            except Exception:
                return None

        if df.empty:
            return None

        rename = {}
        for c in df.columns:
            lc = str(c).lower()
            if lc in ("timestamp", "time", "datetime", "date"):
                rename[c] = "timestamp"
            elif lc in ("open",):
                rename[c] = "open"
            elif lc in ("high",):
                rename[c] = "high"
            elif lc in ("low",):
                rename[c] = "low"
            elif lc in ("close",):
                rename[c] = "close"
            elif lc in ("volume",):
                rename[c] = "volume"
        df = df.rename(columns=rename)

        needed = ["open", "high", "low", "close"]
        if not all(x in df.columns for x in needed):
            return None

        for c in needed + (["volume"] if "volume" in df.columns else []):
            df[c] = pd.to_numeric(df[c], errors="coerce")

        df = df.dropna(subset=needed).copy()
        if "volume" not in df.columns:
            df["volume"] = np.nan

        if "timestamp" in df.columns:
            try:
                df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True, errors="coerce")
                df = df.dropna(subset=["timestamp"]).set_index("timestamp")
            except Exception:
                pass

        try:
            df = df.sort_index()
        except Exception:
            pass
        return df

    @staticmethod
    def _closed(df, minimum=30):
        df = StrategyEngine.prepare_dataframe(df)
        if df is None or len(df) < minimum:
            return None
        return df.iloc[:-1].copy()

    @staticmethod
    def _last(df, col, default=None):
        try:
            x = df[col].iloc[-1]
            return float(x)
        except Exception:
            return default

    @staticmethod
    def _last_val(series, default=0.0):
        try:
            if series is None or len(series) == 0:
                return default
            x = float(series.iloc[-1])
            return x if math.isfinite(x) else default
        except Exception:
            return default

    @staticmethod
    def _swing_points(df, lookback=3):
        highs, lows = [], []
        if df is None or len(df) < lookback * 2 + 3:
            return highs, lows
        h = df["high"].values
        l = df["low"].values
        for i in range(lookback, len(df) - lookback):
            if h[i] >= max(h[i - lookback : i]) and h[i] >= max(h[i + 1 : i + lookback + 1]):
                highs.append((i, float(h[i])))
            if l[i] <= min(l[i - lookback : i]) and l[i] <= min(l[i + 1 : i + lookback + 1]):
                lows.append((i, float(l[i])))
        return highs, lows

    @staticmethod
    def _volume_ratio(df, n=20):
        if df is None or "volume" not in df.columns:
            return 1.0
        v = pd.to_numeric(df["volume"], errors="coerce")
        if v.isna().all() or float(v.iloc[-1]) <= 0:
            return 1.0
        base = v.iloc[-n - 1 : -1].replace(0, np.nan).mean()
        if not np.isfinite(base) or base <= 0:
            return 1.0
        return float(v.iloc[-1] / base)

    # ---------------- Structure ----------------

    def _trend_score(self, df, direction):
        close = self._last(df, "close", 0.0)
        ema20 = self._last_val(self._ema(df["close"], 20), close)
        ema50 = self._last_val(self._ema(df["close"], 50), close)
        rsi = self._last_val(self._rsi(df["close"]), 50.0)
        adx = self._last_val(self._adx(df), 0.0)
        macd, sig = self._macd(df["close"])
        macd_v = self._last_val(macd, 0.0)
        sig_v = self._last_val(sig, 0.0)

        score = 0
        reasons = []

        if direction == "LONG":
            if close > ema20:
                score += 8
            if ema20 > ema50:
                score += 8
            if macd_v > sig_v:
                score += 5
            if 48 <= rsi <= 68:
                score += 5
            elif rsi > 72:
                score -= 8
            if adx >= 18:
                score += 4
            if len(df) >= 6 and close > float(df["close"].iloc[-5:-1].max()):
                score += 5
                reasons.append("recent bullish BOS")
        else:
            if close < ema20:
                score += 8
            if ema20 < ema50:
                score += 8
            if macd_v < sig_v:
                score += 5
            if 32 <= rsi <= 55:
                score += 5
            elif rsi < 28:
                score -= 8
            if adx >= 18:
                score += 4
            if len(df) >= 6 and close < float(df["close"].iloc[-5:-1].min()):
                score += 5
                reasons.append("recent bearish BOS")

        return score, {
            "close": close,
            "ema20": ema20,
            "ema50": ema50,
            "rsi": rsi,
            "adx": adx,
            "macd": macd_v,
            "macd_signal": sig_v,
            "reasons": reasons,
        }

    def _daily_bias(self, d1, direction):
        d = self._closed(d1, 40)
        if d is None:
            return False, 0, {}
        score, x = self._trend_score(d, direction)
        if direction == "LONG":
            ok = x["close"] >= x["ema50"] and x["rsi"] < 73
        else:
            ok = x["close"] <= x["ema50"] and x["rsi"] > 27
        return ok, score, x

    def _macro_score(self, w1, m1, direction):
        score = 0
        info = {}
        w = self._closed(w1, 45)
        m = self._closed(m1, 24) if m1 is not None else None

        if w is None:
            return 0, False, info

        ws, wi = self._trend_score(w, direction)
        score += min(30, max(0, ws))
        info["weekly"] = wi

        if m is not None:
            ms, mi = self._trend_score(m, direction)
            score += min(20, max(0, ms))
            info["monthly"] = mi

        if direction == "LONG":
            ok = wi["close"] >= wi["ema50"] and wi["rsi"] < 75
            if m is not None:
                ok = ok and mi["close"] >= mi["ema50"] * 0.97
        else:
            ok = wi["close"] <= wi["ema50"] and wi["rsi"] > 25
            if m is not None:
                ok = ok and mi["close"] <= mi["ema50"] * 1.03

        return score, ok, info

    # ---------------- Liquidity / zone / confirmation ----------------

    def _liquidity_sweep(self, df, direction):
        d = self._closed(df, 35)
        if d is None or len(d) < 10:
            return False, 0.0, {}
        last = d.iloc[-1]
        prev = d.iloc[-7:-1]
        if direction == "LONG":
            prior_low = float(prev["low"].min())
            sweep = float(last["low"]) < prior_low and float(last["close"]) > prior_low
            return sweep, prior_low, {
                "prior_level": prior_low,
                "last_low": float(last["low"]),
                "last_close": float(last["close"]),
            }
        prior_high = float(prev["high"].max())
        sweep = float(last["high"]) > prior_high and float(last["close"]) < prior_high
        return sweep, prior_high, {
            "prior_level": prior_high,
            "last_high": float(last["high"]),
            "last_close": float(last["close"]),
        }

    def _find_zone(self, df, direction):
        d = self._closed(df, 40)
        if d is None:
            return None
        atr = self._last_val(self._atr(d), 0.0)
        if not atr or atr <= 0:
            return None

        recent = d.iloc[-12:]
        if direction == "LONG":
            lows = recent["low"].astype(float)
            zone_low = float(lows.min())
            zone_high = zone_low + max(0.65 * atr, float(d["close"].iloc[-1]) * 0.004)
            for i in range(len(recent) - 2, -1, -1):
                row = recent.iloc[i]
                if row["close"] < row["open"]:
                    zone_low = min(zone_low, float(row["low"]))
                    zone_high = max(zone_high, float(max(row["open"], row["close"])))
                    break
        else:
            highs = recent["high"].astype(float)
            zone_high = float(highs.max())
            zone_low = zone_high - max(0.65 * atr, float(d["close"].iloc[-1]) * 0.004)
            for i in range(len(recent) - 2, -1, -1):
                row = recent.iloc[i]
                if row["close"] > row["open"]:
                    zone_high = max(zone_high, float(row["high"]))
                    zone_low = min(zone_low, float(min(row["open"], row["close"])))
                    break

        if zone_low >= zone_high:
            return None
        return {
            "low": float(zone_low),
            "high": float(zone_high),
            "atr": float(atr),
        }

    def _fvg(self, df, direction):
        d = self._closed(df, 12)
        if d is None or len(d) < 5:
            return None
        for i in range(len(d) - 1, 1, -1):
            a = d.iloc[i - 2]
            c = d.iloc[i]
            if direction == "LONG" and float(c["low"]) > float(a["high"]):
                return {"low": float(a["high"]), "high": float(c["low"])}
            if direction == "SHORT" and float(c["high"]) < float(a["low"]):
                return {"low": float(c["high"]), "high": float(a["low"])}
        return None

    def _entry_confirmation(self, h1, m15, direction):
        h = self._closed(h1, 45)
        q = self._closed(m15, 45)
        if h is None or q is None:
            return False, 0, {}, "missing lower timeframe"

        score = 0
        reasons = []

        hs, hi = self._trend_score(h, direction)
        qs, qi = self._trend_score(q, direction)
        score += min(12, max(0, hs))
        score += min(18, max(0, qs))

        sweep, level, sweep_info = self._liquidity_sweep(q, direction)
        if sweep:
            score += 15
            reasons.append("liquidity sweep")

        if direction == "LONG":
            prior_high = float(q["high"].iloc[-7:-1].max())
            mss = float(q["close"].iloc[-1]) > prior_high
        else:
            prior_low = float(q["low"].iloc[-7:-1].min())
            mss = float(q["close"].iloc[-1]) < prior_low

        if mss:
            score += 18
            reasons.append("15m MSS/BOS")

        vr = self._volume_ratio(q)
        if vr >= 1.15:
            score += 8
            reasons.append("volume expansion")
        elif vr >= 0.95:
            score += 3

        fvg = self._fvg(h, direction)
        if fvg:
            score += 7
            reasons.append("1H FVG")

        atr15 = self._last_val(self._atr(q), 0.0)
        body = abs(float(q["close"].iloc[-1]) - float(q["open"].iloc[-1]))
        impulse = bool(atr15 and body > 1.8 * atr15)

        if impulse:
            score -= 15
            reasons.append("oversized entry candle")

        return score >= 28, score, {
            "h1": hi,
            "m15": qi,
            "sweep": sweep_info,
            "sweep_level": level,
            "mss": mss,
            "volume_ratio": vr,
            "fvg": fvg,
            "impulse": impulse,
        }, ", ".join(reasons)

    def _anti_chase(self, d1, h4, h1, direction):
        d = self._closed(d1, 40)
        h4c = self._closed(h4, 40)
        h1c = self._closed(h1, 45)
        if d is None or h4c is None or h1c is None:
            return False, 0, {"reason": "missing anti-chase data"}

        price = float(h1c["close"].iloc[-1])
        atr1 = self._last_val(self._atr(h1c), 0.0)
        ema20_1 = self._last_val(self._ema(h1c["close"], 20), price)
        ema20_d = self._last_val(self._ema(d["close"], 20), float(d["close"].iloc[-1]))
        atr_d = self._last_val(self._atr(d), 0.0)

        if not atr1 or atr1 <= 0 or not ema20_1 or not ema20_d:
            return False, 0, {"reason": "invalid ATR/EMA"}

        dist_atr = abs(price - ema20_1) / atr1
        daily_dist = abs(float(d["close"].iloc[-1]) - ema20_d) / max(1e-12, atr_d)

        highs, lows = self._swing_points(h1c, 3)
        last_swing_high = highs[-1][1] if highs else float(h1c["high"].iloc[-10:-1].max())
        last_swing_low = lows[-1][1] if lows else float(h1c["low"].iloc[-10:-1].min())

        if direction == "LONG":
            room_to_high = (last_swing_high - price) / atr1
            extended = dist_atr > 2.25 or daily_dist > 2.75 or room_to_high < 0.65
        else:
            room_to_low = (price - last_swing_low) / atr1
            extended = dist_atr > 2.25 or daily_dist > 2.75 or room_to_low < 0.65

        move = (price - float(h1c["close"].iloc[-7])) / max(1e-12, float(h1c["close"].iloc[-7]))
        if direction == "LONG" and move > 0.08:
            extended = True
        if direction == "SHORT" and move < -0.08:
            extended = True

        return (not extended), (0 if extended else 12), {
            "price": price,
            "dist_atr": dist_atr,
            "daily_dist_atr": daily_dist,
            "last_swing_high": last_swing_high,
            "last_swing_low": last_swing_low,
            "move_6h": move,
            "extended": extended,
        }

    def _plan(self, h1, direction, zone, current_price):
        d = self._closed(h1, 45)
        if d is None or zone is None:
            return None
        atr = self._last_val(self._atr(d), 0.0)
        if not atr:
            return None

        if direction == "LONG":
            entry_low = zone["low"]
            entry_high = zone["high"]
            tolerance = max(0.35 * atr, current_price * 0.006)
            in_zone = entry_low - tolerance <= current_price <= entry_high + tolerance
            structural = min(entry_low, float(d["low"].iloc[-8:].min()))
            stop = structural - 0.25 * atr
            risk = current_price - stop
            if risk <= 0:
                return None
            stop = min(stop, current_price - max(0.018 * current_price, 0.9 * atr))
            risk = current_price - stop
            tp1 = current_price + 1.0 * risk
            tp2 = current_price + 2.0 * risk
            tp3 = current_price + 3.0 * risk
            far_stop = min(stop, structural - 0.65 * atr)
        else:
            entry_low = zone["low"]
            entry_high = zone["high"]
            tolerance = max(0.35 * atr, current_price * 0.006)
            in_zone = entry_low - tolerance <= current_price <= entry_high + tolerance
            structural = max(entry_high, float(d["high"].iloc[-8:].max()))
            stop = structural + 0.25 * atr
            risk = stop - current_price
            if risk <= 0:
                return None
            stop = max(stop, current_price + max(0.018 * current_price, 0.9 * atr))
            risk = stop - current_price
            tp1 = current_price - 1.0 * risk
            tp2 = current_price - 2.0 * risk
            tp3 = current_price - 3.0 * risk
            far_stop = max(stop, structural + 0.65 * atr)

        risk_pct = risk / current_price
        if risk_pct > 0.10 or risk_pct < 0.012:
            return None

        return {
            "entry_low": min(entry_low, entry_high),
            "entry_high": max(entry_low, entry_high),
            "stop": float(stop),
            "far_stop": float(far_stop),
            "tp1": float(tp1),
            "tp2": float(tp2),
            "tp3": float(tp3),
            "risk_pct": float(risk_pct * 100),
            "in_zone": bool(in_zone),
            "rr2": 2.0,
        }

    # ---------------- Public compatibility API ----------------

    def calculate_risk_management(self, entry_price, stop_loss, direction="LONG", **kwargs):
        entry = float(entry_price)
        sl = float(stop_loss)
        risk = abs(entry - sl)
        if risk <= 0:
            return {"risk_amount": 0.0, "risk_pct": 0.0, "position_size": 0.0}
        risk_amount = self.total_capital * self.risk_per_trade
        size = risk_amount / risk
        return {
            "risk_amount": float(risk_amount),
            "risk_pct": float(risk / entry * 100),
            "position_size": float(size),
            "direction": direction,
        }

    def analyze_multi_timeframe(
        self,
        ohlcv_1d=None,
        ohlcv_4h=None,
        ohlcv_1h=None,
        ohlcv_15m=None,
        ohlcv_1w=None,
        ohlcv_1m=None,
        btc_bullish=None,
        btc_bearish=None,
        asset_type="crypto",
        **kwargs,
    ):
        return self.analyze_market_structure(
            ohlcv_1d=ohlcv_1d,
            ohlcv_4h=ohlcv_4h,
            ohlcv_1h=ohlcv_1h,
            ohlcv_15m=ohlcv_15m,
            ohlcv_1w=ohlcv_1w,
            ohlcv_1m=ohlcv_1m,
            btc_bullish=btc_bullish,
            btc_bearish=btc_bearish,
            asset_type=asset_type,
        )

    def _neutral(self, reason, details=None):
        return {
            "direction": "NONE",
            "score": 0,
            "reason": reason,
            "details": details or {},
        }

    def analyze_market_structure(
        self,
        ohlcv_1d=None,
        ohlcv_4h=None,
        ohlcv_1h=None,
        asset_type="crypto",
        ohlcv_15m=None,
        ohlcv_1w=None,
        ohlcv_1m=None,
        btc_bullish=None,
        btc_bearish=None,
        **kwargs,
    ):
        if any(x is None for x in [ohlcv_1d, ohlcv_4h, ohlcv_1h, ohlcv_15m]):
            msg = "WAIT: missing 1D/4H/1H/15M data"
            logger.info("[DIAG] %s", msg)
            return self._neutral(msg)

        candidates = []
        rejections = []

        for direction in self.allowed_directions:
            macro_score, macro_ok, macro = self._macro_score(ohlcv_1w, ohlcv_1m, direction)
            if not macro_ok:
                rejections.append(f"{direction}: macro_ok=False (macro_score={macro_score})")
                continue

            day_ok, day_score, day = self._daily_bias(ohlcv_1d, direction)
            if not day_ok:
                rejections.append(f"{direction}: day_ok=False (day_score={day_score})")
                continue

            anti_ok, anti_score, anti = self._anti_chase(ohlcv_1d, ohlcv_4h, ohlcv_1h, direction)
            if not anti_ok:
                rejections.append(f"{direction}: anti_chase failed ({anti})")
                continue

            btc_bonus = 0
            if str(asset_type).lower() in ("crypto", "cryptocurrency"):
                if direction == "LONG" and btc_bullish is True:
                    btc_bonus = 7
                elif direction == "SHORT" and btc_bearish is True:
                    btc_bonus = 7
                elif (direction == "LONG" and btc_bearish is True) or (
                    direction == "SHORT" and btc_bullish is True
                ):
                    btc_bonus = -8

            zone = self._find_zone(ohlcv_1h, direction)
            if not zone:
                rejections.append(f"{direction}: no valid 1H zone")
                continue

            try:
                current = float(self._closed(ohlcv_1h, 45)["close"].iloc[-1])
            except Exception:
                rejections.append(f"{direction}: missing closed 1H price")
                continue

            plan = self._plan(ohlcv_1h, direction, zone, current)
            if not plan:
                rejections.append(f"{direction}: plan invalid or risk_pct out of 1.2%-10% range")
                continue
            if not plan["in_zone"]:
                rejections.append(
                    f"{direction}: outside zone (price={current:.6g}, zone={plan['entry_low']:.6g}-{plan['entry_high']:.6g})"
                )
                continue

            confirm_ok, confirm_score, confirm, confirm_reason = self._entry_confirmation(
                ohlcv_1h, ohlcv_15m, direction
            )
            if not confirm_ok:
                rejections.append(
                    f"{direction}: 15M confirmation failed (score={confirm_score}, reasons={confirm_reason or 'none'})"
                )
                continue

            score = macro_score + day_score + anti_score + confirm_score + btc_bonus
            score = max(0, min(100, int(round(score))))

            if score < self.min_score:
                rejections.append(f"{direction}: total score {score} < min_score {self.min_score}")
                continue

            rsi = confirm["m15"]["rsi"]
            risk = self.calculate_risk_management(current, plan["stop"], direction)

            details = {
                "asset_type": asset_type,
                "macro": macro,
                "daily": day,
                "anti_chase": anti,
                "confirmation": confirm,
                "zone": zone,
                "risk": risk,
                "stop_loss_far": plan["far_stop"],
                "entry_confirmed": True,
                "state": "CONFIRMED",
                "timeframes": "1M/1W → 1D → 4H → 1H → 15M",
                "warning": "Signal is based on closed candles; not a profit guarantee.",
            }

            candidates.append(
                (
                    score,
                    build_signal(
                        direction=direction,
                        entry_low=plan["entry_low"],
                        entry_high=plan["entry_high"],
                        stop_loss=plan["stop"],
                        take_profits=[plan["tp1"], plan["tp2"], plan["tp3"]],
                        score=score,
                        rsi=rsi,
                        atr=zone["atr"],
                        reason=(
                            f"{direction}: macro + daily bias + pullback zone + "
                            f"15M confirmation ({confirm_reason})"
                        ),
                        details=details,
                    ),
                )
            )

        if not candidates:
            diag = " | ".join(rejections) if rejections else "no candidate passed"
            logger.info("[DIAG] %s", diag)
            return self._neutral(f"NO TRADE → {diag}", {"rejections": rejections})

        candidates.sort(key=lambda x: x[0], reverse=True)
        return candidates[0][1]

    def evaluate_open_position(self, current_price, position):
        try:
            p = float(current_price)
            direction = str(position.get("direction", "LONG")).upper()
            sl = float(position["stop_loss"])
            tp1, tp2, tp3 = [float(x) for x in position["take_profits"][:3]]
        except Exception:
            return "HOLD"

        if direction == "LONG":
            if p <= sl:
                return "STOP_HIT"
            if p >= tp3:
                return "TP3_REACHED"
            if p >= tp2:
                return "TP2_REACHED"
            if p >= tp1:
                return "TP1_REACHED"
        else:
            if p >= sl:
                return "STOP_HIT"
            if p <= tp3:
                return "TP3_REACHED"
            if p <= tp2:
                return "TP2_REACHED"
            if p <= tp1:
                return "TP1_REACHED"

        return "HOLD"
