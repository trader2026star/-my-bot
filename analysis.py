
import logging
import uuid
from datetime import datetime, timezone

import numpy as np
import pandas as pd

logger = logging.getLogger("StrategyEngine")

# ============================================================
# V140 — MULTI-TIMEFRAME LIQUIDITY & STRUCTURE STRATEGY
# LONG + SHORT | Signal Only | Crypto + Stocks + Forex + Indices
# ============================================================

SIGNAL_EXPIRY_SECONDS = 86400 * 7
MIN_SCORE_DEFAULT = 80
MIN_SCORE_FLOOR = 80

TARGET_RR_RATIO = 2.0
MIN_TP2_RR = 2.0
MAX_RISK_PCT = 7.5

ATR_STOP_BUFFER = 0.35
MAX_ENTRY_DISTANCE_ATR = 1.25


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
        "take_profits": [float(x) for x in take_profits],
        "score": int(score),
        "rsi": float(rsi),
        "atr": float(atr),
        "reason": str(reason),
        "details": details or {},
    }


class StrategyEngine:
    """
    V140:
    1D Trend
    4H Liquidity Sweep + Rejection
    1H Confirmed BOS
    15M Pullback + Retest
    ATR Risk Management
    2R Minimum TP1
    LONG + SHORT
    """

    def __init__(
        self,
        capital=10000.0,
        risk_per_trade=0.01,
        min_score=MIN_SCORE_DEFAULT,
    ):
        self.capital = max(1.0, float(capital))
        self.risk_per_trade = min(
            0.02, max(0.005, float(risk_per_trade))
        )
        self.min_score = max(
            MIN_SCORE_FLOOR, int(min_score)
        )

    # --------------------------------------------------------
    # INDICATORS
    # --------------------------------------------------------

    def calculate_rsi(self, series, period=14):
        s = pd.to_numeric(series, errors="coerce")
        delta = s.diff()

        gain = delta.clip(lower=0)
        loss = -delta.clip(upper=0)

        avg_gain = gain.ewm(
            alpha=1 / period,
            min_periods=period,
            adjust=False,
        ).mean()

        avg_loss = loss.ewm(
            alpha=1 / period,
            min_periods=period,
            adjust=False,
        ).mean()

        rs = avg_gain / avg_loss.replace(0, 1e-10)

        return (
            100 - (100 / (1 + rs))
        ).replace(
            [np.inf, -np.inf], np.nan
        ).fillna(50)

    def calculate_atr(self, df, period=14):
        h = pd.to_numeric(df["high"], errors="coerce")
        l = pd.to_numeric(df["low"], errors="coerce")
        c = pd.to_numeric(df["close"], errors="coerce")

        tr = pd.concat(
            [
                h - l,
                (h - c.shift()).abs(),
                (l - c.shift()).abs(),
            ],
            axis=1,
        ).max(axis=1)

        return tr.ewm(
            alpha=1 / period,
            min_periods=period,
            adjust=False,
        ).mean().replace(
            [np.inf, -np.inf], np.nan
        ).fillna(0)

    def calculate_ema(self, series, period):
        s = pd.to_numeric(series, errors="coerce")

        return s.ewm(
            span=period,
            adjust=False,
            min_periods=1,
        ).mean()

    def calculate_adx(self, df, period=14):
        try:
            if df is None or len(df) < 8:
                return pd.Series(
                    [25.0] * (len(df) if df is not None else 1),
                    index=df.index if df is not None else None,
                )

            h = df["high"].astype(float)
            l = df["low"].astype(float)
            c = df["close"].astype(float)

            plus_raw = h.diff()
            minus_raw = -l.diff()

            plus_dm = pd.Series(
                np.where(
                    (plus_raw > minus_raw) & (plus_raw > 0),
                    plus_raw,
                    0.0,
                ),
                index=df.index,
            )

            minus_dm = pd.Series(
                np.where(
                    (minus_raw > plus_raw) & (minus_raw > 0),
                    minus_raw,
                    0.0,
                ),
                index=df.index,
            )

            tr = pd.concat(
                [
                    h - l,
                    (h - c.shift()).abs(),
                    (l - c.shift()).abs(),
                ],
                axis=1,
            ).max(axis=1)

            atr = tr.ewm(
                alpha=1 / period,
                adjust=False,
                min_periods=1,
            ).mean()

            plus_di = (
                100 * plus_dm.ewm(
                    alpha=1 / period,
                    adjust=False,
                ).mean()
                / atr.replace(0, 1e-10)
            )

            minus_di = (
                100 * minus_dm.ewm(
                    alpha=1 / period,
                    adjust=False,
                ).mean()
                / atr.replace(0, 1e-10)
            )

            dx = (
                100 * (plus_di - minus_di).abs()
                / (plus_di + minus_di).replace(0, 1e-10)
            )

            return dx.ewm(
                alpha=1 / period,
                adjust=False,
            ).mean().fillna(25)

        except Exception:
            return pd.Series(
                [25.0] * len(df),
                index=df.index,
            )

    # --------------------------------------------------------
    # DATA PREPARATION
    # --------------------------------------------------------

    def prepare_dataframe(self, candles):
        if candles is None or len(candles) == 0:
            return pd.DataFrame()

        try:
            df = pd.DataFrame(
                candles,
                columns=[
                    "timestamp",
                    "open",
                    "high",
                    "low",
                    "close",
                    "volume",
                ],
            )

            for col in df.columns:
                df[col] = pd.to_numeric(
                    df[col],
                    errors="coerce",
                )

            df = (
                df.dropna()
                .drop_duplicates(subset=["timestamp"])
                .sort_values("timestamp")
                .reset_index(drop=True)
            )

            return df

        except Exception as exc:
            logger.error("Data preparation error: %s", exc)
            return pd.DataFrame()

    def _closed_slice(self, df, min_required=5):
        if df is None or df.empty:
            return pd.DataFrame()

        if len(df) > min_required:
            return df.iloc[:-1].reset_index(drop=True)

        return df.reset_index(drop=True)

    def _neutral(self, reason, score=0, rsi=50, atr=0, details=None):
        return build_signal(
            "NEUTRAL",
            0,
            0,
            0,
            [],
            score,
            rsi,
            atr,
            reason,
            details or {},
        )

    # --------------------------------------------------------
    # TREND ANALYSIS
    # --------------------------------------------------------

    def _trend(self, df):
        result = {
            "direction": "NEUTRAL",
            "strength": 0,
            "ema20": 0.0,
            "ema50": 0.0,
            "close": 0.0,
        }

        if df is None or len(df) < 20:
            return result

        closed = self._closed_slice(df)

        if len(closed) < 15:
            return result

        close = closed["close"].astype(float)

        ema20 = self.calculate_ema(close, 20)
        ema50 = self.calculate_ema(close, 50)

        last = float(close.iloc[-1])
        e20 = float(ema20.iloc[-1])
        e50 = float(ema50.iloc[-1])

        if last > e20 > e50:
            direction = "LONG"
            strength = 1
        elif last < e20 < e50:
            direction = "SHORT"
            strength = 1
        else:
            direction = "NEUTRAL"
            strength = 0

        return {
            "direction": direction,
            "strength": strength,
            "ema20": e20,
            "ema50": e50,
            "close": last,
        }

    # --------------------------------------------------------
    # SWING POINTS
    # --------------------------------------------------------

    def _swings(self, df, left=2, right=2):
        highs, lows = [], []

        if df is None or len(df) < left + right + 3:
            return highs, lows

        h = df["high"].to_numpy(dtype=float)
        l = df["low"].to_numpy(dtype=float)

        last = len(df) - right - 1

        for i in range(left, last + 1):
            if (
                h[i] > np.max(h[i-left:i])
                and h[i] >= np.max(h[i+1:i+right+1])
            ):
                highs.append((i, float(h[i])))

            if (
                l[i] < np.min(l[i-left:i])
                and l[i] <= np.min(l[i+1:i+right+1])
            ):
                lows.append((i, float(l[i])))

        return highs, lows

    # --------------------------------------------------------
    # LIQUIDITY SWEEP + REJECTION
    # --------------------------------------------------------

    def _detect_liquidity_setup(self, df, direction):
        result = {
            "found": False,
            "sweep": False,
            "rejection": False,
            "zone_low": 0.0,
            "zone_high": 0.0,
            "wick": 0.0,
            "target": 0.0,
            "label": "No liquidity setup",
        }

        if df is None or len(df) < 10:
            return result

        closed = self._closed_slice(df)

        if len(closed) < 8:
            return result

        o = closed["open"].to_numpy(dtype=float)
        h = closed["high"].to_numpy(dtype=float)
        l = closed["low"].to_numpy(dtype=float)
        c = closed["close"].to_numpy(dtype=float)

        start = max(5, len(closed) - 8)

        for i in range(len(closed) - 1, start - 1, -1):
            prior_high = float(np.max(h[max(0, i-6):i]))
            prior_low = float(np.min(l[max(0, i-6):i]))

            if direction == "LONG":
                sweep = l[i] < prior_low
                rejection = c[i] > o[i] and c[i] > prior_low

                if not (sweep and rejection):
                    continue

                zone_low = float(l[i])
                zone_high = float((l[i] + h[i]) / 2)

                target = max(
                    float(np.max(h[max(0, i-6):i])),
                    prior_high,
                )

                result.update({
                    "found": True,
                    "sweep": True,
                    "rejection": True,
                    "zone_low": zone_low,
                    "zone_high": zone_high,
                    "wick": zone_low,
                    "target": target,
                    "label": "4H Sell-Side Liquidity Sweep + Bullish Rejection",
                })

                return result

            if direction == "SHORT":
                sweep = h[i] > prior_high
                rejection = c[i] < o[i] and c[i] < prior_high

                if not (sweep and rejection):
                    continue

                zone_low = float((h[i] + l[i]) / 2)
                zone_high = float(h[i])

                target = min(
                    float(np.min(l[max(0, i-6):i])),
                    prior_low,
                )

                result.update({
                    "found": True,
                    "sweep": True,
                    "rejection": True,
                    "zone_low": zone_low,
                    "zone_high": zone_high,
                    "wick": zone_high,
                    "target": target,
                    "label": "4H Buy-Side Liquidity Sweep + Bearish Rejection",
                })

                return result

        return result

    # --------------------------------------------------------
    # CONFIRMED 1H BOS
    # --------------------------------------------------------

    def _detect_bos(self, df, direction):
        result = {
            "found": False,
            "level": 0.0,
            "label": "Waiting for confirmed 1H BOS",
        }

        if df is None or len(df) < 12:
            return result

        closed = self._closed_slice(df)

        if len(closed) < 10:
            return result

        h = closed["high"].to_numpy(dtype=float)
        l = closed["low"].to_numpy(dtype=float)
        c = closed["close"].to_numpy(dtype=float)

        # Search for a fresh break in the latest 5 closed candles.
        start = max(5, len(closed) - 6)

        for i in range(len(closed) - 1, start - 1, -1):
            prior_high = float(np.max(h[max(0, i-8):i]))
            prior_low = float(np.min(l[max(0, i-8):i]))

            if direction == "LONG":
                crossed = (
                    c[i] > prior_high
                    and c[i-1] <= prior_high
                )

                if crossed:
                    return {
                        "found": True,
                        "level": prior_high,
                        "label": "Confirmed Bullish 1H BOS",
                    }

            elif direction == "SHORT":
                crossed = (
                    c[i] < prior_low
                    and c[i-1] >= prior_low
                )

                if crossed:
                    return {
                        "found": True,
                        "level": prior_low,
                        "label": "Confirmed Bearish 1H BOS",
                    }

        return result

    # --------------------------------------------------------
    # 15M PULLBACK + RETEST
    # --------------------------------------------------------

    def _detect_15m_entry(
        self,
        df,
        direction,
        zone_low,
        zone_high,
        bos_level,
    ):
        result = {
            "ready": False,
            "in_zone": False,
            "retest": False,
            "price": 0.0,
            "rsi": 50.0,
            "label": "Waiting for 15M pullback",
        }

        if df is None or len(df) < 10:
            return result

        closed = self._closed_slice(df)

        if len(closed) < 8:
            return result

        o = closed["open"].to_numpy(dtype=float)
        h = closed["high"].to_numpy(dtype=float)
        l = closed["low"].to_numpy(dtype=float)
        c = closed["close"].to_numpy(dtype=float)

        result["price"] = float(c[-1])
        result["rsi"] = float(
            self.calculate_rsi(closed["close"]).iloc[-1]
        )

        if zone_low <= 0 or zone_high <= zone_low:
            return result

        # Recent candle interaction with the actual 4H zone.
        recent_l = l[-4:]
        recent_h = h[-4:]

        in_zone = bool(
            np.any(
                (recent_l <= zone_high)
                & (recent_h >= zone_low)
            )
        )

        if direction == "LONG":
            retest = bool(
                in_zone
                and c[-1] > bos_level
                and c[-1] > o[-1]
            )

        else:
            retest = bool(
                in_zone
                and c[-1] < bos_level
                and c[-1] < o[-1]
            )

        result.update({
            "in_zone": in_zone,
            "retest": retest,
            "ready": bool(in_zone and retest),
            "label": (
                "15M Zone Pullback + BOS Retest"
                if in_zone and retest
                else "15M Waiting for Zone Retest",
            )[0],
        })

        return result

    # --------------------------------------------------------
    # VOLUME CONFIRMATION
    # --------------------------------------------------------

    def _volume_metrics(self, df, asset_type="crypto"):
        try:
            if df is None or len(df) < 6:
                return {
                    "ok": True,
                    "rvol": 1.0,
                    "label": "Volume unavailable",
                }

            closed = self._closed_slice(df)
            vol = pd.to_numeric(
                closed["volume"],
                errors="coerce",
            ).fillna(0)

            avg = float(vol.tail(20).mean())

            if asset_type == "crypto" and avg <= 0:
                return {
                    "ok": False,
                    "rvol": 0.0,
                    "label": "Zero crypto volume",
                }

            baseline = float(vol.iloc[-21:-1].mean()) if len(vol) >= 21 else float(vol.head(max(1, len(vol)-1)).mean())

            if baseline <= 0:
                return {
                    "ok": True,
                    "rvol": 1.0,
                    "label": "Volume neutral",
                }

            rvol = round(float(vol.iloc[-1]) / baseline, 2)

            return {
                "ok": True,
                "rvol": rvol,
                "label": f"RVOL {rvol}x",
            }

        except Exception:
            return {
                "ok": True,
                "rvol": 1.0,
                "label": "Volume unavailable",
            }

    # --------------------------------------------------------
    # RISK MANAGEMENT
    # --------------------------------------------------------

    def calculate_risk_management(
        self,
        entry_price,
        stop_loss,
        direction="LONG",
        atr=0.0,
    ):
        try:
            entry = float(entry_price)
            sl = float(stop_loss)
            side = str(direction).upper()

            if entry <= 0 or sl <= 0:
                return {}

            if side == "SHORT":
                distance = sl - entry
            else:
                distance = entry - sl

            if distance <= 0:
                return {}

            risk_pct = distance / entry * 100

            if risk_pct > MAX_RISK_PCT:
                return {}

            risk_amount = self.capital * self.risk_per_trade

            return {
                "risk_pct": round(risk_pct, 2),
                "risk_amount": round(risk_amount, 2),
                "position_size_units": round(
                    risk_amount / distance,
                    6,
                ),
            }

        except Exception:
            return {}

    def _build_plan(
        self,
        direction,
        price,
        atr,
        setup,
        liquidity_df,
    ):
        if (
            price <= 0
            or atr <= 0
            or not setup.get("found")
        ):
            return None

        zone_low = float(setup["zone_low"])
        zone_high = float(setup["zone_high"])

        if zone_low <= 0 or zone_high <= zone_low:
            return None

        # Do not chase a price far away from the setup zone.
        distance = min(
            abs(price - zone_low),
            abs(price - zone_high),
        )

        if distance > MAX_ENTRY_DISTANCE_ATR * atr:
            return None

        entry_low = zone_low
        entry_high = zone_high
        entry_mid = (entry_low + entry_high) / 2

        if direction == "LONG":
            sl = float(setup["wick"]) - ATR_STOP_BUFFER * atr

            if sl >= entry_mid:
                return None

            stop_distance = entry_mid - sl

            risk_pct = stop_distance / entry_mid * 100

            if risk_pct <= 0 or risk_pct > MAX_RISK_PCT:
                return None

            tp1 = entry_mid + TARGET_RR_RATIO * stop_distance

            liquidity_target = float(setup.get("target", 0))

            if liquidity_target > tp1:
                tp2 = liquidity_target
            else:
                tp2 = entry_mid + 2.5 * stop_distance

            tp2 = max(tp2, entry_mid + MIN_TP2_RR * stop_distance)
            tp3 = max(
                tp2 + 0.5 * stop_distance,
                entry_mid + 3.0 * stop_distance,
            )

            if liquidity_df is not None and len(liquidity_df) >= 5:
                recent_high = float(
                    self._closed_slice(liquidity_df)["high"].tail(20).max()
                )
                if recent_high > tp2:
                    tp3 = max(tp3, recent_high)

        else:
            sl = float(setup["wick"]) + ATR_STOP_BUFFER * atr

            if sl <= entry_mid:
                return None

            stop_distance = sl - entry_mid

            risk_pct = stop_distance / entry_mid * 100

            if risk_pct <= 0 or risk_pct > MAX_RISK_PCT:
                return None

            tp1 = entry_mid - TARGET_RR_RATIO * stop_distance

            liquidity_target = float(setup.get("target", 0))

            if 0 < liquidity_target < tp1:
                tp2 = liquidity_target
            else:
                tp2 = entry_mid - 2.5 * stop_distance

            tp2 = min(tp2, entry_mid - MIN_TP2_RR * stop_distance)
            tp3 = min(
                tp2 - 0.5 * stop_distance,
                entry_mid - 3.0 * stop_distance,
            )

            if liquidity_df is not None and len(liquidity_df) >= 5:
                recent_low = float(
                    self._closed_slice(liquidity_df)["low"].tail(20).min()
                )
                if 0 < recent_low < tp2:
                    tp3 = min(tp3, recent_low)

        risk = self.calculate_risk_management(
            entry_mid,
            sl,
            direction,
            atr,
        )

        if not risk:
            return None

        return {
            "entry_low": entry_low,
            "entry_high": entry_high,
            "stop_loss": sl,
            "tp1": tp1,
            "tp2": tp2,
            "tp3": tp3,
            "risk_pct": risk["risk_pct"],
            "risk_amount": risk["risk_amount"],
            "position_size_units": risk["position_size_units"],
            "tp1_rr": 2.0,
            "tp2_rr": round(
                abs(tp2 - entry_mid) / stop_distance, 2
            ),
            "tp3_rr": round(
                abs(tp3 - entry_mid) / stop_distance, 2
            ),
        }

    # --------------------------------------------------------
    # POSITION MONITORING
    # --------------------------------------------------------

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

            tps = [
                float(x) for x in (take_profits or [])
            ]

            tp1 = tps[0] if len(tps) > 0 else None
            tp2 = tps[1] if len(tps) > 1 else None
            tp3 = tps[2] if len(tps) > 2 else None

            if side == "SHORT":
                if curr >= sl:
                    return {
                        "action": "STOP_HIT",
                        "message": "🛑 تم ضرب وقف الخسارة SHORT.",
                    }

                if tp3 and curr <= tp3:
                    return {
                        "action": "TP3_REACHED",
                        "message": "🚀 تحقق TP3 SHORT.",
                    }

                if tp2 and curr <= tp2:
                    return {
                        "action": "TP2_REACHED",
                        "message": "🎯 تحقق TP2 SHORT.",
                    }

                if tp1 and curr <= tp1:
                    return {
                        "action": "TP1_REACHED",
                        "message": "🥇 تحقق TP1 SHORT؛ انقل الوقف للتعادل.",
                    }

                return {
                    "action": "HOLD",
                    "message": "⏳ صفقة SHORT قيد المتابعة.",
                }

            if curr <= sl:
                return {
                    "action": "STOP_HIT",
                    "message": "🛑 تم ضرب وقف الخسارة LONG.",
                }

            if tp3 and curr >= tp3:
                return {
                    "action": "TP3_REACHED",
                    "message": "🚀 تحقق TP3 LONG.",
                }

            if tp2 and curr >= tp2:
                return {
                    "action": "TP2_REACHED",
                    "message": "🎯 تحقق TP2 LONG.",
                }

            if tp1 and curr >= tp1:
                return {
                    "action": "TP1_REACHED",
                    "message": "🥇 تحقق TP1؛ انقل الوقف للتعادل.",
                }

            return {
                "action": "HOLD",
                "message": "⏳ الصفقة قيد المتابعة.",
            }

        except Exception:
            return {
                "action": "HOLD",
                "message": "⏳ الصفقة قيد المتابعة.",
            }

    # --------------------------------------------------------
    # MAIN ANALYSIS
    # --------------------------------------------------------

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
        neutral = self._neutral(
            "WAIT — No confirmed setup"
        )

        try:
            daily = self.prepare_dataframe(ohlcv_daily)
            h4 = self.prepare_dataframe(ohlcv_4h)
            h1 = self.prepare_dataframe(ohlcv_1h)
            m15 = self.prepare_dataframe(ohlcv_15m)
            weekly = self.prepare_dataframe(ohlcv_1w)
            monthly = self.prepare_dataframe(ohlcv_1m)

            if len(h4) < 12 or len(h1) < 12 or len(m15) < 10:
                return (
                    "NEUTRAL",
                    0.0,
                    self._neutral(
                        "بيانات غير كافية للتحليل متعدد الأطر"
                    ),
                )

            daily_trend = self._trend(daily)
            h4_trend = self._trend(h4)
            h1_trend = self._trend(h1)

            price_df = self._closed_slice(m15)
            if price_df.empty:
                return "NEUTRAL", 0.0, neutral

            price = float(price_df["close"].iloc[-1])

            atr_df = self._closed_slice(h4)
            atr = float(
                self.calculate_atr(atr_df).iloc[-1]
            )

            if price <= 0 or atr <= 0:
                return (
                    "NEUTRAL",
                    0.0,
                    self._neutral("سعر أو ATR غير صالح"),
                )

            volume = self._volume_metrics(
                h1,
                asset_type,
            )

            if not volume["ok"]:
                return (
                    "NEUTRAL",
                    0.0,
                    self._neutral(
                        "HARD REJECTION: لا يوجد حجم تداول موثوق",
                        score=10,
                        atr=atr,
                    ),
                )

            candidates = []

            for direction in ("LONG", "SHORT"):
                setup = self._detect_liquidity_setup(
                    h4,
                    direction,
                )

                bos = self._detect_bos(
                    h1,
                    direction,
                )

                entry = self._detect_15m_entry(
                    m15,
                    direction,
                    setup["zone_low"],
                    setup["zone_high"],
                    bos["level"],
                ) if setup["found"] and bos["found"] else {
                    "ready": False,
                    "in_zone": False,
                    "retest": False,
                    "price": price,
                    "rsi": 50.0,
                    "label": "Waiting for BOS and retest",
                }

                score = 0
                confirmations = []

                # Liquidity sweep + rejection: 25 points.
                if setup["found"]:
                    score += 25
                    confirmations.append("Liquidity Sweep + Rejection")

                # Daily trend: 15 points.
                if daily_trend["direction"] == direction:
                    score += 15
                    confirmations.append("Daily Trend")

                # 4H trend: 15 points.
                if h4_trend["direction"] == direction:
                    score += 15
                    confirmations.append("4H Trend")

                # Confirmed 1H BOS: 20 points.
                if bos["found"]:
                    score += 20
                    confirmations.append("Confirmed 1H BOS")

                # 15M pullback and retest: 20 points.
                if entry["ready"]:
                    score += 20
                    confirmations.append("15M Pullback + Retest")

                # Volume confirmation: 5 points.
                if volume["rvol"] >= 1.2:
                    score += 5
                    confirmations.append("Volume Expansion")

                # Avoid buying altcoins against a bearish BTC regime.
                if (
                    asset_type == "crypto"
                    and direction == "LONG"
                    and btc_bullish is False
                ):
                    score = min(score, 70)

                # Avoid entries when 1H trend strongly opposes direction.
                if (
                    h1_trend["direction"] not in (direction, "NEUTRAL")
                    and h1_trend["strength"] > 0
                ):
                    score -= 10

                score = max(0, min(100, int(score)))

                plan = None

                if (
                    score >= max(self.min_score, MIN_SCORE_FLOOR)
                    and setup["found"]
                    and bos["found"]
                    and entry["ready"]
                ):
                    plan = self._build_plan(
                        direction,
                        price,
                        atr,
                        setup,
                        h4,
                    )

                candidates.append({
                    "direction": direction,
                    "score": score,
                    "setup": setup,
                    "bos": bos,
                    "entry": entry,
                    "plan": plan,
                    "confirmations": confirmations,
                })

            candidates.sort(
                key=lambda x: x["score"],
                reverse=True,
            )

            best = candidates[0]

            diagnostics = {}

            for item in candidates:
                side = item["direction"]

                diagnostics[side] = {
                    "score": item["score"],
                    "trend_1d": daily_trend["direction"],
                    "trend_4h": h4_trend["direction"],
                    "trend_1h": h1_trend["direction"],
                    "liquidity": item["setup"]["label"],
                    "bos": item["bos"]["label"],
                    "entry": item["entry"]["label"],
                    "volume": volume["label"],
                    "confirmations": item["confirmations"],
                }

            if best["plan"] is None:
                return (
                    "NEUTRAL",
                    0.0,
                    self._neutral(
                        (
                            f"WAIT — {best['direction']} "
                            f"score={best['score']}/"
                            f"{max(self.min_score, MIN_SCORE_FLOOR)} | "
                            f"{best['entry']['label']}"
                        ),
                        score=best["score"],
                        rsi=best["entry"]["rsi"],
                        atr=atr,
                        details={
                            "diagnostics": diagnostics,
                            "best_candidate": best["direction"],
                            "signal_only": True,
                        },
                    ),
                )

            plan = best["plan"]
            direction = best["direction"]

            decimals = (
                10 if price < 0.0001 else
                8 if price < 0.01 else
                7 if price < 0.1 else
                6 if price < 1 else
                4 if price < 100 else
                2
            )

            quality = (
                "STRONG SETUP"
                if best["score"] >= 90
                else "GOOD SETUP"
            )

            reason = (
                f"{direction}: 4H Liquidity Sweep + "
                f"1H Confirmed BOS + 15M Pullback Retest"
            )

            signal = build_signal(
                direction,
                round(plan["entry_low"], decimals),
                round(plan["entry_high"], decimals),
                round(plan["stop_loss"], decimals),
                [
                    round(plan["tp1"], decimals),
                    round(plan["tp2"], decimals),
                    round(plan["tp3"], decimals),
                ],
                best["score"],
                best["entry"]["rsi"],
                atr,
                reason,
                {
                    "strategy_name": "V140_MULTI_TF_LIQUIDITY_STRUCTURE",
                    "quality": quality,
                    "asset_type": asset_type,
                    "symbol": symbol or "",
                    "direction": direction,
                    "trend_1d": daily_trend["direction"],
                    "trend_4h": h4_trend["direction"],
                    "trend_1h": h1_trend["direction"],
                    "liquidity_setup": best["setup"]["label"],
                    "bos_confirmation": best["bos"]["label"],
                    "entry_confirmation": best["entry"]["label"],
                    "confirmations": best["confirmations"],
                    "rvol": volume["rvol"],
                    "volume_label": volume["label"],
                    "support": round(
                        best["setup"]["zone_low"],
                        decimals,
                    ),
                    "resistance": round(
                        best["setup"]["zone_high"],
                        decimals,
                    ),
                    "liquidity_target": round(
                        best["setup"]["target"],
                        decimals,
                    ),
                    "tp1_rr": plan["tp1_rr"],
                    "tp2_rr": plan["tp2_rr"],
                    "tp3_rr": plan["tp3_rr"],
                    "risk_pct": plan["risk_pct"],
                    "risk_amount": plan["risk_amount"],
                    "position_size_units": plan["position_size_units"],
                    "stop_loss_far": round(
                        plan["stop_loss"],
                        decimals,
                    ),
                    "btc_bullish": bool(btc_bullish),
                    "closed_confirmation": True,
                    "anti_chase": True,
                    "signal_only": True,
                    "diagnostics": diagnostics,
                },
            )

            return direction, price, signal

        except Exception as exc:
            logger.exception(
                "V140 analysis error: %s",
                exc,
            )

            return (
                "NEUTRAL",
                0.0,
                self._neutral(
                    f"Analysis error: {str(exc)[:120]}"
                ),
            )

    # --------------------------------------------------------
    # BACKWARD COMPATIBILITY
    # --------------------------------------------------------

    def analyze_multi_timeframe(
        self,
        ohlcv_daily,
        ohlcv_4h=None,
        ohlcv_1h=None,
        ohlcv_15m=None,
        **kwargs,
    ):
        return self.analyze_market_structure(
            ohlcv_daily=ohlcv_daily,
            ohlcv_4h=ohlcv_4h,
            ohlcv_1h=ohlcv_1h,
            ohlcv_15m=ohlcv_15m,
            **kwargs,
        )
