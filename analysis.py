import logging
import uuid
from datetime import datetime, timezone
import numpy as np
import pandas as pd

logger = logging.getLogger("StrategyEngine")

SIGNAL_EXPIRY_SECONDS = 86400 * 7
MIN_SCORE_DEFAULT = 80
MIN_SCORE_FLOOR = 80
MIN_TP2_RR = 2.0
TARGET_RR_RATIO = 2.0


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
    """4H Swept-Low Bullish-Close Lower-Half + 15M Structure Break (2:1 R:R / DOL) Engine."""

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

    def _detect_4h_lower_half_setup(self, df_4h, df_1h):
        """Step 1 & 2 (4H):
        - Bearish candle sweeps below previous candle low (low < prev_low)
          and closes above its own open (close > open).
        - Mark lower half of candle range as Buy Zone: [low, (high + low) / 2].
        """
        res = {
            "found": False,
            "zone_low": 0.0,
            "zone_high": 0.0,
            "candle_low": 0.0,
            "candle_high": 0.0,
            "candle_open": 0.0,
            "candle_close": 0.0,
            "mid_range": 0.0,
            "dol_target": 0.0,
            "tag": "4H Lower-Half Buy Zone",
        }
        src = df_4h if (df_4h is not None and len(df_4h) >= 5) else df_1h
        if src is None or len(src) < 5:
            return res

        closed = self._closed_slice(src, min_required=4)
        if len(closed) < 3:
            return res

        o = closed["open"].to_numpy(dtype=float)
        h = closed["high"].to_numpy(dtype=float)
        l = closed["low"].to_numpy(dtype=float)
        c = closed["close"].to_numpy(dtype=float)

        # Look at the most recent qualifying candle within last 4 closed 4H bars
        start_idx = max(1, len(closed) - 4)
        for idx in range(len(closed) - 1, start_idx - 1, -1):
            swept_prev_low = l[idx] < l[idx - 1]
            closed_above_open = c[idx] > o[idx]
            if swept_prev_low and closed_above_open:
                mid_rng = (h[idx] + l[idx]) / 2.0
                zone_low = float(l[idx])
                zone_high = float(max(zone_low * 1.002, min(mid_rng, o[idx] if o[idx] > zone_low else mid_rng)))
                if zone_high <= zone_low:
                    zone_high = float(mid_rng)
                recent_highs = h[max(0, idx - 6) : min(len(h), idx + 3)]
                dol_target = float(np.max(recent_highs)) if len(recent_highs) > 0 else float(h[idx])
                res.update(
                    {
                        "found": True,
                        "zone_low": zone_low,
                        "zone_high": zone_high,
                        "candle_low": float(l[idx]),
                        "candle_high": float(h[idx]),
                        "candle_open": float(o[idx]),
                        "candle_close": float(c[idx]),
                        "mid_range": float(mid_rng),
                        "dol_target": dol_target,
                        "tag": "4H Sweep+Close>Open Lower-Half",
                    }
                )
                return res
        return res

    def _detect_15m_pullback_and_bos(self, df_15m, df_1h, zone_low, zone_high):
        """Step 3 & 4 (15M):
        - Price pulls down into / near the 4H lower-half buy zone.
        - 15M breaks upward structure (BOS / CHoCH above recent swing high) and retests/holds.
        """
        out = {
            "in_or_touched_zone": False,
            "bos_15m": False,
            "retest_after_bos": False,
            "ready": False,
            "rsi_15m": 50.0,
            "reason": "15m Waiting Zone+BOS",
        }
        src = df_15m if (df_15m is not None and len(df_15m) >= 8) else df_1h
        if src is None or len(src) < 8:
            return out

        closed = self._closed_slice(src, min_required=6)
        o = closed["open"].to_numpy(dtype=float)
        h = closed["high"].to_numpy(dtype=float)
        l = closed["low"].to_numpy(dtype=float)
        c = closed["close"].to_numpy(dtype=float)

        rsi_now = float(self.calculate_rsi(closed["close"]).iloc[-1])
        out["rsi_15m"] = rsi_now

        if zone_low <= 0 or zone_high <= 0:
            return out

        # Check if price came down into or very close to the 4H lower-half buy zone
        tolerance_high = zone_high * 1.015
        tolerance_low = zone_low * 0.992
        touched_zone = bool(
            np.any((l[-12:] <= tolerance_high) & (h[-12:] >= tolerance_low))
            or (c[-1] <= tolerance_high * 1.01)
        )

        # Detect 15M bullish structure break (BOS / CHoCH)
        swing_high = float(np.max(h[-10:-2])) if len(h) >= 10 else float(np.max(h[:-1]))
        bos_15m = bool(c[-1] > swing_high or (len(c) >= 2 and c[-2] > swing_high))
        retest_after_bos = bool(
            bos_15m and (l[-1] <= swing_high * 1.012) and (c[-1] >= min(swing_high * 0.996, o[-1]))
        )

        ready = bool(touched_zone and (bos_15m or retest_after_bos))
        parts = []
        if touched_zone:
            parts.append("4H-BuyZone")
        if bos_15m:
            parts.append("15M-BOS")
        if retest_after_bos:
            parts.append("Retest")

        out.update(
            {
                "in_or_touched_zone": touched_zone,
                "bos_15m": bos_15m,
                "retest_after_bos": retest_after_bos,
                "ready": ready,
                "reason": " + ".join(parts) if parts else "15m Awaiting Zone/BOS",
            }
        )
        return out

    def _volume_metrics(self, df, asset_type="crypto"):
        try:
            if df is None or len(df) < 6:
                return {"ok": True, "rvol": 1.0, "label": "RVOL 1.0x"}
            closed = self._closed_slice(df, min_required=5)
            vol = pd.to_numeric(closed["volume"], errors="coerce").fillna(0.0)
            avg_all = float(vol.tail(20).mean()) if len(vol) > 0 else 0.0
            if asset_type == "crypto" and avg_all <= 1e-6:
                return {"ok": False, "rvol": 0.0, "label": "Zero Volume"}
            avg_20 = (
                float(vol.iloc[-21:-1].mean())
                if len(vol) >= 21
                else float(vol.tail(10).mean())
            )
            if avg_20 <= 0:
                avg_20 = max(avg_all, 1.0)
            rvol = round(float(vol.iloc[-1]) / max(avg_20, 1e-9), 2)
            label = (
                f"RVOL {rvol}x (Expansion)"
                if rvol >= 1.15
                else f"RVOL {rvol}x (Normal)"
            )
            return {"ok": True, "rvol": rvol, "label": label}
        except Exception:
            return {"ok": True, "rvol": 1.0, "label": "RVOL 1.0x"}

    def _build_4h_15m_buy_plan(self, price, atr, setup_4h, m15_info):
        if price <= 0 or atr <= 0 or not setup_4h.get("found"):
            return None

        zone_low = float(setup_4h["zone_low"])
        zone_high = float(setup_4h["zone_high"])
        buf = max(0.35 * atr, price * 0.003)

        entry_low = max(1e-8, zone_low)
        entry_high = max(entry_low * 1.005, min(zone_high, price * 1.003))
        if entry_low >= entry_high:
            entry_high = entry_low * 1.01

        entry_mid = (entry_low + entry_high) / 2.0
        sl = max(1e-8, min(zone_low - buf, entry_low - max(0.85 * atr, entry_low * 0.012)))
        if sl >= entry_mid:
            sl = entry_mid * 0.985

        stop_dist = entry_mid - sl
        risk_pct = (stop_dist / max(entry_mid, 1e-12)) * 100.0
        if stop_dist <= 0 or risk_pct <= 0 or risk_pct > 15.0:
            return None

        # Target 2:1 R:R (as shown in chart: 2:1 / Hit DOL)
        tp1 = entry_mid + (TARGET_RR_RATIO * stop_dist)
        dol_res = float(setup_4h.get("dol_target") or 0.0)
        tp2 = max(tp1 * 1.015, dol_res if dol_res > tp1 else entry_mid + 2.6 * stop_dist)
        tp3 = max(tp2 * 1.02, entry_mid + 3.2 * stop_dist)

        tp1_rr = (tp1 - entry_mid) / stop_dist
        if tp1_rr < MIN_TP2_RR:
            return None

        risk_amount = self.capital * self.risk_per_trade
        position_size_units = risk_amount / stop_dist
        sl_far = max(1e-8, sl - 0.60 * atr)

        return {
            "entry_low": entry_low,
            "entry_high": entry_high,
            "stop_loss": sl,
            "stop_loss_far": sl_far,
            "tp1": tp1,
            "tp2": tp2,
            "tp3": tp3,
            "risk_pct": round(risk_pct, 2),
            "tp1_rr": round(tp1_rr, 2),
            "tp2_rr": round((tp2 - entry_mid) / stop_dist, 2),
            "tp3_rr": round((tp3 - entry_mid) / stop_dist, 2),
            "risk_amount": round(risk_amount, 2),
            "position_size_units": round(position_size_units, 4),
        }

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
                    return {
                        "action": "TP2_REACHED",
                        "message": "🎯 تحقق الهدف الثاني (TP2) للـ SHORT؛ جني الجزء الأساسي ومتابعة المتبقي نحو TP3.",
                    }
                if tp1 is not None and tp1 > 0 and curr <= tp1:
                    return {
                        "action": "TP1_REACHED",
                        "message": "🥇 تحقق الهدف الأول (TP1 - 2:1) للـ SHORT؛ انقل الوقف إلى Breakeven وتابع نحو TP2.",
                    }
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
                return {
                    "action": "TP2_REACHED",
                    "message": "🎯 تحقق الهدف الثاني (TP2 / DOL)؛ جني الجزء الأساسي ومتابعة المتبقي نحو TP3.",
                }
            if tp1 is not None and tp1 > 0 and curr >= tp1:
                return {
                    "action": "TP1_REACHED",
                    "message": "🥇 تحقق الهدف الأول (TP1 - 2:1)؛ انقل الوقف إلى Breakeven وتابع نحو TP2.",
                }
            return {"action": "HOLD", "message": "⏳ الصفقة قيد المتابعة نحو TP1."}
        except Exception:
            return {"action": "HOLD", "message": "⏳ الصفقة قيد المتابعة."}

    def _make_neutral(
        self,
        reason="WAIT — NO TRADE: 4H Lower-Half + 15M BOS conditions not met",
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
        try:
            daily = self.prepare_dataframe(ohlcv_daily)
            h4 = self.prepare_dataframe(ohlcv_4h)
            h1 = self.prepare_dataframe(ohlcv_1h)
            m15 = self.prepare_dataframe(ohlcv_15m)

            primary_df = h4 if len(h4) >= 5 else (h1 if len(h1) >= 5 else daily)
            if len(primary_df) < 4:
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
            atr_df = h4 if len(h4) >= 6 else (h1 if len(h1) >= 6 else primary_df)
            atr_val = float(self.calculate_atr(atr_df).iloc[-1])
            if ref_price <= 0 or atr_val <= 0:
                return (
                    "NEUTRAL",
                    0.0,
                    self._make_neutral("قيمة السعر أو ATR غير صالحة"),
                )

            vol_info = self._volume_metrics(
                h1 if len(h1) >= 6 else primary_df, asset_type=asset_type
            )
            setup_4h = self._detect_4h_lower_half_setup(h4, h1)
            m15_info = self._detect_15m_pullback_and_bos(
                m15, h1, setup_4h["zone_low"], setup_4h["zone_high"]
            )

            regime = "🟢 BULLISH" if setup_4h["found"] else "🟡 NEUTRAL"
            base_diag = {
                "1m": f"Regime: {regime}",
                "1w": "4H: SweepLow+Close>Open" if setup_4h["found"] else "4H: No Setup",
                "1d": f"Zone: [{setup_4h['zone_low']:.6f} - {setup_4h['zone_high']:.6f}] | {vol_info['label']}",
                "15m": f"15M: {m15_info['reason']}",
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
                            "best_candidate": f"4H-15M-BOS (15/{eff_min_score})",
                        },
                    ),
                )

            score = 0
            if setup_4h["found"]:
                score += 45
            if m15_info["in_or_touched_zone"]:
                score += 20
            if m15_info["bos_15m"]:
                score += 20
            if m15_info["retest_after_bos"]:
                score += 10
            if vol_info["rvol"] >= 1.0:
                score += 5
            score = int(min(100, max(0, score)))

            if setup_4h["found"] and m15_info["ready"] and score >= eff_min_score:
                plan = self._build_4h_15m_buy_plan(
                    ref_price, atr_val, setup_4h, m15_info
                )
                if plan:
                    decimals = self._decimals_for_price(ref_price)
                    quality = "🔥 STRONG SETUP" if score >= 85 else "🟢 GOOD SETUP"
                    reason_txt = (
                        f"LONG (4H Lower-Half Buy Zone + 15M {m15_info['reason']} -> 2:1 R:R / DOL)"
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
                        score,
                        m15_info["rsi_15m"],
                        atr_val,
                        reason_txt,
                        {
                            "strategy_name": "4H_LOWER_HALF_15M_BOS",
                            "quality": quality,
                            "regime": regime,
                            "entry_mode": "4H_LOWER_HALF_15M_BOS",
                            "demand_candle": setup_4h["tag"],
                            "demand_patterns": ["4H Swept Low + Bullish Close", m15_info["reason"]],
                            "tf_1d": "BULLISH" if setup_4h["found"] else "NEUTRAL",
                            "tf_4h": "BULLISH" if setup_4h["found"] else "NEUTRAL",
                            "tf_1h": "BULLISH" if m15_info["bos_15m"] else "NEUTRAL",
                            "tf_15m": "BULLISH" if m15_info["bos_15m"] else "NEUTRAL",
                            "rvol": vol_info["rvol"],
                            "volume_label": vol_info["label"],
                            "support": round(setup_4h["zone_low"], decimals),
                            "resistance": round(plan["tp1"], decimals),
                            "liquidity_pool": round(setup_4h["candle_low"], decimals),
                            "supply_pool": round(setup_4h["dol_target"], decimals),
                            "stop_loss_far": round(plan["stop_loss_far"], decimals),
                            "tp1_rr": plan["tp1_rr"],
                            "tp2_rr": plan["tp2_rr"],
                            "tp3_rr": plan["tp3_rr"],
                            "risk_pct": plan["risk_pct"],
                            "risk_amount": plan["risk_amount"],
                            "position_size_units": plan["position_size_units"],
                            "anti_chase": True,
                            "closed_confirmation": True,
                            "signal_only": True,
                            "1m_summary": base_diag["1m"],
                            "1w_summary": base_diag["1w"],
                            "1d_summary": base_diag["1d"],
                            "15m_summary": base_diag["15m"],
                        },
                    )
                    return "LONG", ref_price, signal

            diag_both = dict(base_diag, score=score)
            return (
                "NEUTRAL",
                0.0,
                self._make_neutral(
                    f"WAIT — NO TRADE: score={score}/{eff_min_score} ({base_diag['15m']})",
                    score,
                    m15_info["rsi_15m"],
                    atr_val,
                    {
                        "diagnostics": {"LONG": diag_both, "SHORT": diag_both},
                        "best_candidate": f"4H-15M-BOS ({score}/{eff_min_score})",
                    },
                ),
            )
        except Exception as exc:
            logger.exception("Analysis error: %s", exc)
            return "NEUTRAL", 0.0, neutral
