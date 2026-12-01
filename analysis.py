# ============================================================
# analysis.py — Unified StrategyEngine (V138.1 + V132.0 LONG ONLY)
# LONG Only | Structure Pullback + Momentum Breakout
# Distinct Stop & Far-Stop | RSI & Risk Guard | Clear Rejections
# Signal-only: NEVER places exchange orders.
# ============================================================

import logging
import math
import uuid
from datetime import datetime, timezone

import numpy as np
import pandas as pd

logger = logging.getLogger("MY_EXPERT_CRYPTO_BOT.ENGINE")

SIGNAL_EXPIRY_SECONDS = 86400 * 3
MIN_SCORE_DEFAULT = 80
MIN_TP2_RR = 1.35
MAX_ZONE_RISK_PCT = 0.045
MIN_LONG_RSI = 30.0


def _utc_now():
    return datetime.now(timezone.utc)


def decimals_for_price(price):
    try:
        val = float(price)
        if not math.isfinite(val) or val <= 0:
            return 4
        if val < 0.0001:
            return 10
        if val < 0.01:
            return 8
        if val < 0.1:
            return 7
        if val < 1:
            return 6
        if val < 100:
            return 4
        return 2
    except Exception:
        return 4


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
        "expires_at_seconds": SIGNAL_EXPIRY_SECONDS,
        "direction": direction,
        "entry_low": float(entry_low),
        "entry_high": float(entry_high),
        "stop_loss": float(stop_loss),
        "take_profits": [float(x) for x in take_profits],
        "score": int(round(score)),
        "rsi": 50.0 if rsi is None else float(rsi),
        "atr": 0.0 if atr is None else float(atr),
        "reason": str(reason),
        "details": details or {},
    }


class StrategyEngine:
    """
    Unified LONG-ONLY engine combining V138.1 multi-timeframe zone/anti-chase
    confirmation with V132.0 closed-candle momentum breakout and distinct stop levels.
    """

    def __init__(
        self,
        capital=10000.0,
        risk_per_trade=0.01,
        min_score=MIN_SCORE_DEFAULT,
        allowed_directions=("LONG",),
        **kwargs,
    ):
        self.capital = max(1.0, float(capital))
        self.total_capital = self.capital
        self.risk_per_trade = min(0.02, max(0.001, float(risk_per_trade)))
        self.min_score = int(min_score)
        dirs = tuple(
            str(d).upper()
            for d in (allowed_directions or ("LONG",))
            if str(d).upper() == "LONG"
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
        return rsi.replace([np.inf, -np.inf], np.nan).fillna(50.0)

    def calculate_rsi(self, series, period=14):
        return self._rsi(series, period)

    @staticmethod
    def _atr(df, period=14):
        h = pd.to_numeric(df["high"], errors="coerce")
        l = pd.to_numeric(df["low"], errors="coerce")
        c = pd.to_numeric(df["close"], errors="coerce")
        prev = c.shift(1)
        tr = pd.concat([(h - l), (h - prev).abs(), (l - prev).abs()], axis=1).max(axis=1)
        return tr.ewm(alpha=1 / period, adjust=False, min_periods=period).mean().replace([np.inf, -np.inf], np.nan).fillna(0.0)

    def calculate_atr(self, df, period=14):
        return self._atr(df, period)

    @staticmethod
    def _ema(close, period):
        return pd.to_numeric(close, errors="coerce").ewm(span=period, adjust=False, min_periods=min(period, 5)).mean()

    def calculate_ema(self, series, period):
        return self._ema(series, period)

    @staticmethod
    def _adx(df, period=14):
        try:
            h = pd.to_numeric(df["high"], errors="coerce")
            l = pd.to_numeric(df["low"], errors="coerce")
            c = pd.to_numeric(df["close"], errors="coerce")
            up = h.diff()
            dn = -l.diff()
            plus_dm = pd.Series(np.where((up > dn) & (up > 0), up, 0.0), index=df.index)
            minus_dm = pd.Series(np.where((dn > up) & (dn > 0), dn, 0.0), index=df.index)
            prev = c.shift(1)
            tr = pd.concat([(h - l), (h - prev).abs(), (l - prev).abs()], axis=1).max(axis=1)
            atr = tr.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
            plus_di = 100 * plus_dm.ewm(alpha=1 / period, adjust=False, min_periods=period).mean() / atr.replace(0, 1e-10)
            minus_di = 100 * minus_dm.ewm(alpha=1 / period, adjust=False, min_periods=period).mean() / atr.replace(0, 1e-10)
            dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, 1e-10)
            return dx.ewm(alpha=1 / period, adjust=False, min_periods=period).mean().replace([np.inf, -np.inf], np.nan).fillna(25.0)
        except Exception:
            return pd.Series([25.0] * len(df), index=df.index)

    def calculate_adx(self, df, period=14):
        return self._adx(df, period)

    @staticmethod
    def _macd(close, fast=12, slow=26, signal=9):
        c = pd.to_numeric(close, errors="coerce")
        exp1 = c.ewm(span=fast, adjust=False).mean()
        exp2 = c.ewm(span=slow, adjust=False).mean()
        line = exp1 - exp2
        sig = line.ewm(span=signal, adjust=False).mean()
        hist = line - sig
        return line, sig, hist

    def calculate_macd(self, series, fast=12, slow=26, signal=9):
        return self._macd(series, fast, slow, signal)

    @staticmethod
    def _compute_far_stop_long(stop_loss, atr, price):
        extra = max(0.65 * float(atr), float(price) * 0.012)
        far = float(stop_loss) - extra
        if far >= float(stop_loss):
            far = float(stop_loss) * 0.985
        return max(0.0, far)

    @staticmethod
    def prepare_dataframe(data):
        if data is None:
            return pd.DataFrame()
        if isinstance(data, pd.DataFrame):
            df = data.copy()
        else:
            try:
                if len(data) == 0:
                    return pd.DataFrame()
                first = data[0]
                if isinstance(first, (list, tuple)) and len(first) >= 5:
                    cols = ["timestamp", "open", "high", "low", "close", "volume"][: len(first)]
                    df = pd.DataFrame(data, columns=cols)
                else:
                    df = pd.DataFrame(data)
            except Exception:
                return pd.DataFrame()

        if df.empty:
            return pd.DataFrame()

        rename = {}
        for c in df.columns:
            lc = str(c).lower()
            if lc in ("timestamp", "time", "datetime", "date"):
                rename[c] = "timestamp"
            elif lc == "open":
                rename[c] = "open"
            elif lc == "high":
                rename[c] = "high"
            elif lc == "low":
                rename[c] = "low"
            elif lc == "close":
                rename[c] = "close"
            elif lc == "volume":
                rename[c] = "volume"
        df = df.rename(columns=rename)

        needed = ["open", "high", "low", "close"]
        if not all(x in df.columns for x in needed):
            return pd.DataFrame()

        for c in needed + (["volume"] if "volume" in df.columns else []):
            df[c] = pd.to_numeric(df[c], errors="coerce")

        df = df.dropna(subset=needed).copy()
        if "volume" not in df.columns:
            df["volume"] = 1000.0
        else:
            df["volume"] = df["volume"].fillna(1000.0)

        if "timestamp" in df.columns:
            try:
                df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True, errors="coerce")
                df = df.dropna(subset=["timestamp"]).drop_duplicates(subset=["timestamp"]).sort_values("timestamp").reset_index(drop=True)
            except Exception:
                df = df.reset_index(drop=True)
        else:
            df = df.reset_index(drop=True)
        return df

    @staticmethod
    def _closed(df, minimum=30):
        prepared = StrategyEngine.prepare_dataframe(df)
        if prepared is None or prepared.empty or len(prepared) < minimum:
            return None
        return prepared.iloc[:-1].copy()

    @staticmethod
    def _last(df, col, default=None):
        try:
            x = df[col].iloc[-1]
            xf = float(x)
            return xf if math.isfinite(xf) else default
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
        h = df["high"].to_numpy(dtype=float)
        l = df["low"].to_numpy(dtype=float)
        for i in range(lookback, len(df) - lookback):
            if h[i] >= np.max(h[i - lookback : i]) and h[i] >= np.max(h[i + 1 : i + lookback + 1]):
                highs.append((i, float(h[i])))
            if l[i] <= np.min(l[i - lookback : i]) and l[i] <= np.min(l[i + 1 : i + lookback + 1]):
                lows.append((i, float(l[i])))
        return highs, lows

    @staticmethod
    def _volume_ratio(df, n=20, closed_only=False):
        if df is None or "volume" not in df.columns or len(df) < 5:
            return 1.0
        v = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0)
        idx = -2 if (closed_only and len(v) >= 3) else -1
        end_slice = idx if idx < -1 else len(v)
        start_slice = max(0, end_slice - n)
        base = v.iloc[start_slice:end_slice].replace(0, np.nan).mean()
        cur = float(v.iloc[idx])
        if not math.isfinite(cur) or cur <= 0 or base is None or not math.isfinite(float(base)) or float(base) <= 0:
            return 1.0
        return round(float(cur / float(base)), 2)

    def calculate_fib_and_poc(self, df, direction="LONG", lookback=36):
        try:
            prep = self.prepare_dataframe(df)
            if prep.empty:
                return {"fib_382": 0.0, "fib_500": 0.0, "fib_618": 0.0, "poc": 0.0}
            sub = prep.tail(lookback)
            hi = float(sub["high"].max())
            lo = float(sub["low"].min())
            rng = max(hi - lo, 1e-9)
            fib_382 = hi - 0.382 * rng
            fib_500 = hi - 0.500 * rng
            fib_618 = hi - 0.618 * rng

            bins = 20
            edges = np.linspace(lo, hi, bins + 1)
            vol_profile = np.zeros(bins, dtype=float)
            closes = sub["close"].to_numpy(dtype=float)
            vols = sub["volume"].to_numpy(dtype=float)
            for c_val, v_val in zip(closes, vols):
                idx = min(bins - 1, max(0, int(np.searchsorted(edges, c_val, side="right") - 1)))
                vol_profile[idx] += max(0.0, float(v_val))
            poc_idx = int(np.argmax(vol_profile))
            poc_price = float((edges[poc_idx] + edges[poc_idx + 1]) / 2.0)

            return {
                "fib_382": fib_382,
                "fib_500": fib_500,
                "fib_618": fib_618,
                "poc": poc_price,
                "range_high": hi,
                "range_low": lo,
            }
        except Exception:
            return {"fib_382": 0.0, "fib_500": 0.0, "fib_618": 0.0, "poc": 0.0}

    def _key_levels(self, h4, h1, price, atr):
        try:
            h1_sub = h1.tail(36)
            h4_sub = h4.tail(24)
            lows_1h = h1_sub["low"].to_numpy(dtype=float)
            highs_1h = h1_sub["high"].to_numpy(dtype=float)
            lows_4h = h4_sub["low"].to_numpy(dtype=float)
            highs_4h = h4_sub["high"].to_numpy(dtype=float)

            below_lows = [v for v in np.concatenate([lows_1h[-18:], lows_4h[-10:]]) if v < price]
            key_support = float(np.percentile(below_lows, 65)) if below_lows else float(price - 1.5 * atr)

            above_highs = sorted([v for v in np.concatenate([highs_1h, highs_4h]) if v > price])
            if len(above_highs) >= 2:
                res_low = float(above_highs[0])
                res_high = float(max(above_highs[min(len(above_highs) - 1, 2)], res_low + 0.65 * atr))
            elif len(above_highs) == 1:
                res_low = float(above_highs[0])
                res_high = float(res_low + 0.85 * atr)
            else:
                res_low = float(price + 1.2 * atr)
                res_high = float(price + 1.9 * atr)

            return {
                "key_support": key_support,
                "resistance_low": res_low,
                "resistance_high": res_high,
            }
        except Exception:
            return {
                "key_support": max(0.0, price - 1.5 * atr),
                "resistance_low": price + 1.2 * atr,
                "resistance_high": price + 1.9 * atr,
            }

    # ---------------- Structure & Bias ----------------

    def _trend_score(self, df, direction="LONG"):
        close = self._last(df, "close", 0.0)
        ema20 = self._last_val(self._ema(df["close"], 20), close)
        ema50 = self._last_val(self._ema(df["close"], 50), close)
        rsi = self._last_val(self._rsi(df["close"]), 50.0)
        adx = self._last_val(self._adx(df), 0.0)
        _, _, hist = self._macd(df["close"])
        hist_v = self._last_val(hist, 0.0)

        score = 0
        reasons = []
        if close > ema20:
            score += 8
        if ema20 > ema50:
            score += 8
        if hist_v > 0:
            score += 5
        if 45 <= rsi <= 68:
            score += 5
        elif rsi > 72 or rsi < MIN_LONG_RSI:
            score -= 8
        if adx >= 18:
            score += 4
        if len(df) >= 6 and close > float(df["close"].iloc[-5:-1].max()):
            score += 5
            reasons.append("recent bullish BOS")

        return score, {
            "close": close,
            "ema20": ema20,
            "ema50": ema50,
            "rsi": rsi,
            "adx": adx,
            "macd_hist": hist_v,
            "reasons": reasons,
        }

    def _daily_bias(self, d1, direction="LONG"):
        d = self._closed(d1, 40)
        if d is None:
            return False, 0, {}
        score, x = self._trend_score(d, "LONG")
        ok = (x["close"] >= x["ema50"] * 0.992) and (MIN_LONG_RSI <= x["rsi"] <= 74)
        return ok, score, x

    def _macro_score(self, w1, m1, direction="LONG"):
        score = 0
        info = {}
        w = self._closed(w1, 45)
        m = self._closed(m1, 24) if m1 is not None else None

        if w is None:
            return 0, False, info

        ws, wi = self._trend_score(w, "LONG")
        score += min(30, max(0, ws))
        info["weekly"] = wi

        if m is not None:
            ms, mi = self._trend_score(m, "LONG")
            score += min(20, max(0, ms))
            info["monthly"] = mi

        ok = wi["close"] >= wi["ema50"] * 0.99 and wi["rsi"] < 75
        if m is not None:
            ok = ok and mi["close"] >= mi["ema50"] * 0.97

        return score, ok, info

    # ---------------- Zone, Anti-Chase & Confirmation ----------------

    def _liquidity_sweep(self, df, direction="LONG"):
        d = self._closed(df, 35)
        if d is None or len(d) < 10:
            return False, 0.0, {}
        last = d.iloc[-1]
        prev = d.iloc[-7:-1]
        prior_low = float(prev["low"].min())
        sweep = float(last["low"]) < prior_low and float(last["close"]) > prior_low
        return sweep, prior_low, {
            "prior_level": prior_low,
            "last_low": float(last["low"]),
            "last_close": float(last["close"]),
        }

    def _find_zone(self, df, direction="LONG"):
        d = self._closed(df, 40)
        if d is None:
            return None
        atr = self._last_val(self._atr(d), 0.0)
        if not atr or atr <= 0:
            return None

        recent = d.iloc[-12:]
        lows = recent["low"].astype(float)
        zone_low = float(lows.min())
        zone_high = zone_low + max(0.65 * atr, float(d["close"].iloc[-1]) * 0.004)
        for i in range(len(recent) - 2, -1, -1):
            row = recent.iloc[i]
            if float(row["close"]) < float(row["open"]):
                zone_low = min(zone_low, float(row["low"]))
                zone_high = max(zone_high, float(max(float(row["open"]), float(row["close"]))))
                break

        if zone_low >= zone_high:
            return None
        return {"low": float(zone_low), "high": float(zone_high), "atr": float(atr)}

    def _fvg(self, df, direction="LONG"):
        d = self._closed(df, 12)
        if d is None or len(d) < 5:
            return None
        for i in range(len(d) - 1, 1, -1):
            a = d.iloc[i - 2]
            c = d.iloc[i]
            if float(c["low"]) > float(a["high"]):
                return {"low": float(a["high"]), "high": float(c["low"])}
        return None

    def _entry_confirmation(self, h1, m15, direction="LONG"):
        h = self._closed(h1, 45)
        q = self._closed(m15, 45)
        if h is None or q is None:
            return False, 0, {}, "missing lower timeframe"

        score = 0
        reasons = []

        hs, hi = self._trend_score(h, "LONG")
        qs, qi = self._trend_score(q, "LONG")
        if qi["rsi"] < MIN_LONG_RSI:
            return False, 0, {"h1": hi, "m15": qi}, f"15M RSI {qi['rsi']:.1f} < {MIN_LONG_RSI:.0f}"

        score += min(12, max(0, hs))
        score += min(18, max(0, qs))

        sweep, level, sweep_info = self._liquidity_sweep(q, "LONG")
        if sweep:
            score += 15
            reasons.append("liquidity sweep")

        prior_high = float(q["high"].iloc[-7:-1].max())
        mss = float(q["close"].iloc[-1]) > prior_high
        if mss:
            score += 18
            reasons.append("15m MSS/BOS")

        vr = self._volume_ratio(q, n=20, closed_only=False)
        if vr >= 1.15:
            score += 8
            reasons.append("volume expansion")
        elif vr >= 0.95:
            score += 3

        fvg = self._fvg(h, "LONG")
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

    def _anti_chase(self, d1, h4, h1, direction="LONG"):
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

        room_to_high = (last_swing_high - price) / atr1
        extended = dist_atr > 2.25 or daily_dist > 2.75 or room_to_high < 0.65

        move = (price - float(h1c["close"].iloc[-7])) / max(1e-12, float(h1c["close"].iloc[-7]))
        if move > 0.08:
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
        if not atr or current_price <= 0:
            return None

        entry_low = zone["low"]
        entry_high = zone["high"]
        tolerance = max(0.35 * atr, current_price * 0.006)
        in_zone = entry_low - tolerance <= current_price <= entry_high + tolerance
        structural = min(entry_low, float(d["low"].iloc[-8:].min()))
        stop = structural - 0.25 * atr
        if stop >= current_price:
            return None
        stop = min(stop, current_price - max(0.015 * current_price, 0.85 * atr))
        risk = current_price - stop
        if risk <= 0:
            return None

        risk_pct = risk / current_price
        if risk_pct > MAX_ZONE_RISK_PCT or risk_pct < 0.010:
            return None

        tp1 = current_price + 1.0 * risk
        tp2 = current_price + 2.0 * risk
        tp3 = current_price + 3.0 * risk
        far_stop = self._compute_far_stop_long(stop, atr, current_price)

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

    # ---------------- V132.0 Momentum Breakout Pathway (LONG ONLY) ----------------

    def _momentum_breakout_long(self, daily_prep, h4_prep, h1_prep, m15_prep, asset_type):
        try:
            if len(h4_prep) < 35 or len(h1_prep) < 32:
                return None, "insufficient H4/H1 bars for breakout"

            price = float(h1_prep["close"].iloc[-1])
            closed_1h = float(h1_prep["close"].iloc[-2])
            open_1h = float(h1_prep["open"].iloc[-2])
            atr_1h = float(self._atr(h1_prep).iloc[-2])
            rsi_1h = float(self._rsi(h1_prep["close"]).iloc[-2])
            rsi_15m = float(self._rsi(m15_prep["close"]).iloc[-2]) if (not m15_prep.empty and len(m15_prep) >= 16) else rsi_1h

            if price <= 0 or closed_1h <= 0 or atr_1h <= 0:
                return None, "invalid H1 price or ATR"

            sub_flat = h1_prep.tail(12)
            if ((float(sub_flat["high"].max()) - float(sub_flat["low"].min())) / atr_1h) < 1.85:
                return None, "H1 range too flat for breakout"

            adx_1h = float(self._adx(h1_prep).iloc[-2])
            if adx_1h < 13.0:
                return None, f"H1 ADX {adx_1h:.1f} < 13"

            ema20_1h = float(self._ema(h1_prep["close"], 20).iloc[-2])
            ema50_1h = float(self._ema(h1_prep["close"], 50).iloc[-2]) if len(h1_prep) >= 50 else ema20_1h
            close_4h = float(h4_prep["close"].iloc[-1])
            ema20_4h = float(self._ema(h4_prep["close"], 20).iloc[-1])
            ema50_4h = float(self._ema(h4_prep["close"], 50).iloc[-1]) if len(h4_prep) >= 50 else ema20_4h

            _, _, macd_h1 = self._macd(h1_prep["close"])
            hist_1h = float(macd_h1.iloc[-2]) if len(macd_h1) >= 2 else 0.0
            prev_hist_1h = float(macd_h1.iloc[-3]) if len(macd_h1) >= 3 else hist_1h

            breakout_high_1h = float(h1_prep["high"].iloc[-14:-2].max()) if len(h1_prep) >= 14 else float(h1_prep["high"].iloc[-8:-2].max())
            h4_bull_ok = (close_4h >= ema20_4h * 0.992) and (ema20_4h >= ema50_4h * 0.985)

            c_prev4 = float(h1_prep["close"].iloc[-5]) if len(h1_prep) >= 5 else closed_1h
            overextended = (
                abs(closed_1h - open_1h) > 1.95 * atr_1h
                or (price - c_prev4) > 2.9 * atr_1h
                or (price - ema20_1h) > 2.3 * atr_1h
            )
            if overextended:
                return None, "breakout candle/move overextended (anti-chase)"

            vol_ratio = self._volume_ratio(h1_prep, n=20, closed_only=True)
            vol_ok = vol_ratio >= 1.25

            rng_1h = max(float(h1_prep["high"].iloc[-2]) - float(h1_prep["low"].iloc[-2]), 1e-9)
            body_ratio = abs(closed_1h - open_1h) / rng_1h
            bull_close_ok = (closed_1h > open_1h) and (body_ratio >= 0.45)

            m15_ok = True
            if not m15_prep.empty and len(m15_prep) >= 16:
                m15_c = float(m15_prep["close"].iloc[-2])
                m15_o = float(m15_prep["open"].iloc[-2])
                m15_h = float(m15_prep["high"].iloc[-2])
                m15_l = float(m15_prep["low"].iloc[-2])
                m15_now = float(m15_prep["close"].iloc[-1])
                m15_rng = max(m15_h - m15_l, 1e-9)
                m15_body_ratio = abs(m15_c - m15_o) / m15_rng
                m15_ok = (m15_c > m15_o) and (m15_body_ratio >= 0.42) and (rsi_15m <= 76) and (m15_now >= m15_c * 0.995)

            is_breakout = (
                h4_bull_ok
                and (closed_1h > breakout_high_1h)
                and (price >= breakout_high_1h * 0.995)
                and (closed_1h > ema20_1h)
                and (ema20_1h >= ema50_1h * 0.995)
                and (hist_1h > 0 and hist_1h >= prev_hist_1h * 0.85)
                and bull_close_ok
                and m15_ok
                and (50 <= rsi_1h <= 75)
            )
            if not is_breakout:
                return None, "no confirmed bullish 1H/15M breakout"

            levels = self._key_levels(h4_prep, h1_prep, price, atr_1h)
            swing_sl = float(h1_prep["low"].iloc[-8:-1].min()) - 0.35 * atr_1h if len(h1_prep) >= 8 else price - 1.5 * atr_1h
            atr_sl = price - 1.55 * atr_1h
            stop_loss = max(min(swing_sl, atr_sl), price * 0.95)
            risk = price - stop_loss
            if risk <= 0 or (risk / price * 100) > 4.5:
                return None, "breakout stop risk out of range"

            entry_low = max(0.0, min(price - 0.25 * atr_1h, levels["key_support"] if levels["key_support"] < price else price - 0.25 * atr_1h))
            entry_high = price + 0.08 * atr_1h
            if entry_low >= entry_high:
                entry_low = price - 0.20 * atr_1h

            tp1 = max(price + 0.85 * risk, min(levels["resistance_low"], price + 1.15 * risk))
            tp2 = max(price + 1.50 * risk, levels["resistance_high"] if levels["resistance_high"] > tp1 else price + 1.60 * risk)
            tp3 = price + 2.25 * risk

            rr_tp2 = (tp2 - price) / risk
            if rr_tp2 < MIN_TP2_RR or not (stop_loss < price < tp1 < tp2):
                return None, f"breakout R:R {rr_tp2:.2f} below {MIN_TP2_RR}"

            score = (
                80
                + (7 if vol_ok else 0)
                + (5 if body_ratio >= 0.62 else 0)
                + (4 if close_4h > ema20_4h else 0)
                + (4 if adx_1h >= 22 else 0)
            )
            score = min(98, int(round(score)))
            if score < self.min_score:
                return None, f"breakout score {score} < min_score {self.min_score}"

            dec = decimals_for_price(price)
            fib_poc = self.calculate_fib_and_poc(h1_prep, "LONG", lookback=36)
            risk_info = self.calculate_risk_management(price, stop_loss, "LONG")
            far_stop = self._compute_far_stop_long(stop_loss, atr_1h, price)
            details = {
                "asset_type": asset_type,
                "setup_type": "BULLISH_MOMENTUM_BREAKOUT",
                "quality": "A+" if score >= 88 else "A",
                "vol_ratio": vol_ratio,
                "rr_tp2": round(rr_tp2, 2),
                "key_support": round(levels["key_support"], dec),
                "resistance_low": round(levels["resistance_low"], dec),
                "resistance_high": round(levels["resistance_high"], dec),
                "fib_poc": fib_poc,
                "risk": risk_info,
                "risk_pct": round((risk / price) * 100, 2),
                "stop_loss_far": round(far_stop, dec),
                "close_confirmed": True,
                "entry_confirmed": True,
                "timeframes": "1D + 4H + 1H + 15M",
            }
            sig = build_signal(
                direction="LONG",
                entry_low=round(entry_low, dec),
                entry_high=round(entry_high, dec),
                stop_loss=round(stop_loss, dec),
                take_profits=[round(tp1, dec), round(tp2, dec), round(tp3, dec)],
                score=score,
                rsi=rsi_1h,
                atr=atr_1h,
                reason=f"LONG Momentum Breakout: 1H/15M closed breakout (Vol {vol_ratio}x, R:R {rr_tp2:.2f})",
                details=details,
            )
            return sig, "OK"
        except Exception as exc:
            return None, f"breakout check error: {exc}"

    # ---------------- Public API ----------------

    def calculate_risk_management(self, entry_price, stop_loss, direction="LONG", **kwargs):
        entry = float(entry_price)
        sl = float(stop_loss)
        risk = abs(entry - sl)
        if risk <= 0 or entry <= 0:
            return {"risk_amount": 0.0, "risk_pct": 0.0, "position_size": 0.0}
        risk_amount = self.total_capital * self.risk_per_trade
        size = risk_amount / risk
        return {
            "risk_amount": float(risk_amount),
            "risk_pct": float(risk / entry * 100),
            "position_size": float(size),
            "direction": "LONG",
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

        rejections = []

        # Path 1: V138.1 Multi-Timeframe Zone + Anti-Chase + 15M Confirmation
        macro_score, macro_ok, macro = self._macro_score(ohlcv_1w, ohlcv_1m, "LONG")
        day_ok, day_score, day = self._daily_bias(ohlcv_1d, "LONG")
        anti_ok, anti_score, anti = self._anti_chase(ohlcv_1d, ohlcv_4h, ohlcv_1h, "LONG")
        zone = self._find_zone(ohlcv_1h, "LONG")

        current = None
        try:
            closed_h1 = self._closed(ohlcv_1h, 45)
            if closed_h1 is not None:
                current = float(closed_h1["close"].iloc[-1])
        except Exception:
            current = None

        plan = self._plan(ohlcv_1h, "LONG", zone, current) if (zone and current) else None
        confirm_ok, confirm_score, confirm, confirm_reason = self._entry_confirmation(ohlcv_1h, ohlcv_15m, "LONG")

        btc_bonus = 0
        if str(asset_type).lower() in ("crypto", "cryptocurrency"):
            if btc_bullish is True:
                btc_bonus = 7
            elif btc_bearish is True:
                btc_bonus = -8

        v138_passed = True
        if not macro_ok:
            rejections.append(f"LONG(zone): macro_ok=False (score={macro_score})")
            v138_passed = False
        elif not day_ok:
            rejections.append(f"LONG(zone): day_ok=False (score={day_score})")
            v138_passed = False
        elif not anti_ok:
            rejections.append(f"LONG(zone): anti_chase failed ({anti})")
            v138_passed = False
        elif not zone:
            rejections.append("LONG(zone): no valid 1H zone")
            v138_passed = False
        elif current is None or not plan:
            rejections.append(f"LONG(zone): plan invalid or risk_pct outside 1.0%-{MAX_ZONE_RISK_PCT*100:.1f}%")
            v138_passed = False
        elif not plan["in_zone"]:
            rejections.append(
                f"LONG(zone): outside zone (price={current:.6g}, zone={plan['entry_low']:.6g}-{plan['entry_high']:.6g})"
            )
            v138_passed = False
        elif not confirm_ok:
            rejections.append(
                f"LONG(zone): 15M confirmation failed (score={confirm_score}, reasons={confirm_reason or 'none'})"
            )
            v138_passed = False

        if v138_passed:
            score = max(0, min(100, int(round(macro_score + day_score + anti_score + confirm_score + btc_bonus))))
            if score >= self.min_score:
                dec = decimals_for_price(current)
                fib_poc = self.calculate_fib_and_poc(ohlcv_1h, "LONG", lookback=36)
                risk = self.calculate_risk_management(current, plan["stop"], "LONG")
                details = {
                    "asset_type": asset_type,
                    "setup_type": "LONG_ZONE_PULLBACK",
                    "quality": "A+" if score >= 88 else "A",
                    "macro": macro,
                    "daily": day,
                    "anti_chase": anti,
                    "confirmation": confirm,
                    "zone": zone,
                    "fib_poc": fib_poc,
                    "risk": risk,
                    "risk_pct": round(plan["risk_pct"], 2),
                    "stop_loss_far": round(plan["far_stop"], dec),
                    "close_confirmed": True,
                    "entry_confirmed": True,
                    "timeframes": "1M/1W → 1D → 4H → 1H → 15M",
                }
                return build_signal(
                    direction="LONG",
                    entry_low=round(plan["entry_low"], dec),
                    entry_high=round(plan["entry_high"], dec),
                    stop_loss=round(plan["stop"], dec),
                    take_profits=[round(plan["tp1"], dec), round(plan["tp2"], dec), round(plan["tp3"], dec)],
                    score=score,
                    rsi=confirm["m15"]["rsi"],
                    atr=zone["atr"],
                    reason=f"LONG: macro + daily bias + pullback zone + 15M confirmation ({confirm_reason})",
                    details=details,
                )
            rejections.append(f"LONG(zone): score {score} < min_score {self.min_score}")

        # Path 2: V132.0 Closed-Candle Momentum Breakout (LONG ONLY)
        d_prep = self.prepare_dataframe(ohlcv_1d)
        h4_prep = self.prepare_dataframe(ohlcv_4h)
        h1_prep = self.prepare_dataframe(ohlcv_1h)
        m15_prep = self.prepare_dataframe(ohlcv_15m)
        mom_sig, mom_reason = self._momentum_breakout_long(d_prep, h4_prep, h1_prep, m15_prep, asset_type)
        if mom_sig is not None:
            return mom_sig
        rejections.append(f"LONG(breakout): {mom_reason}")

        diag = " | ".join(rejections) if rejections else "no LONG setup passed"
        logger.info("[DIAG] %s", diag)
        return self._neutral(f"NO TRADE → {diag}", {"rejections": rejections})

    def evaluate_open_position(self, current_price, position):
        try:
            p = float(current_price)
            sl = float(position["stop_loss"])
            tps = [float(x) for x in (position.get("take_profits") or [])]
            tp1 = tps[0] if len(tps) > 0 else float(position.get("tp1") or 0.0)
            tp2 = tps[1] if len(tps) > 1 else float(position.get("tp2") or 0.0)
            tp3 = tps[2] if len(tps) > 2 else float(position.get("tp3") or 0.0)
            if p <= sl:
                return "STOP_HIT"
            if tp3 > 0 and p >= tp3:
                return "TP3_REACHED"
            if tp2 > 0 and p >= tp2:
                return "TP2_REACHED"
            if tp1 > 0 and p >= tp1:
                return "TP1_REACHED"
            return "HOLD"
        except Exception:
            return "HOLD"
