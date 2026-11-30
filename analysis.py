# ============================================================
# analysis.py — StrategyEngine V137.4 (LONG Only — 1W / 1M)
# Long-only position engine on Monthly (1M) + Weekly (1W) closed
# candles with Daily (1D) timing, disciplined pullback entry zone,
# anti-chase filter, confirmed rebound logic, ADX filter,
# and BTC regime check.
# ============================================================

import logging
import uuid
from datetime import datetime, timezone
import numpy as np
import pandas as pd

logger = logging.getLogger("StrategyEngine")

SIGNAL_EXPIRY_SECONDS = 86400 * 7
MIN_SCORE_DEFAULT = 75
MIN_TP2_RR = 1.30


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def _new_signal_id():
    return uuid.uuid4().hex[:16]


def build_signal(direction, entry_low, entry_high, stop_loss, take_profits,
                 score, rsi, atr, reason, details=None):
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
    """Long-only position engine on Monthly (1M) and Weekly (1W)
    with Daily (1D) timing and TP1/TP2/TP3 targets."""

    def __init__(self, capital=10000.0, risk_per_trade=0.01,
                 min_score=MIN_SCORE_DEFAULT):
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
        tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
        return tr.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean().replace([np.inf, -np.inf], np.nan).fillna(0)

    def calculate_ema(self, series, period):
        s = pd.to_numeric(series, errors="coerce")
        eff_period = min(period, max(2, len(s)))
        return s.ewm(span=eff_period, adjust=False, min_periods=1).mean()

    def calculate_adx(self, df, period=14):
        try:
            if df is None or len(df) < 8:
                return pd.Series([25.0] * (len(df) if df is not None else 1), index=df.index if df is not None else None)
            eff = min(period, max(3, len(df) - 2))
            h = pd.to_numeric(df["high"], errors="coerce")
            l = pd.to_numeric(df["low"], errors="coerce")
            c = pd.to_numeric(df["close"], errors="coerce")
            plus_dm_raw = h.diff()
            minus_dm_raw = -l.diff()
            plus_dm = pd.Series(
                np.where((plus_dm_raw > minus_dm_raw) & (plus_dm_raw > 0), plus_dm_raw, 0.0),
                index=df.index,
            )
            minus_dm = pd.Series(
                np.where((minus_dm_raw > plus_dm_raw) & (minus_dm_raw > 0), minus_dm_raw, 0.0),
                index=df.index,
            )
            tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
            atr = tr.ewm(alpha=1.0 / eff, min_periods=1, adjust=False).mean()
            plus_di = 100 * plus_dm.ewm(alpha=1.0 / eff, min_periods=1, adjust=False).mean() / atr.replace(0, 1e-10)
            minus_di = 100 * minus_dm.ewm(alpha=1.0 / eff, min_periods=1, adjust=False).mean() / atr.replace(0, 1e-10)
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

    def prepare_dataframe(self, candles):
        if candles is None or len(candles) == 0:
            return pd.DataFrame()
        try:
            df = pd.DataFrame(candles, columns=["timestamp", "open", "high", "low", "close", "volume"])
            for col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")
            df = df.dropna().drop_duplicates(subset=["timestamp"]).sort_values("timestamp").reset_index(drop=True)
            return df
        except Exception as exc:
            logger.error("prepare_dataframe error: %s", exc)
            return pd.DataFrame()

    def _closed_slice(self, df, min_remaining=6):
        """Returns dataframe excluding the live unclosed candle when enough bars exist."""
        if df is None or df.empty:
            return pd.DataFrame()
        if len(df) > min_remaining:
            return df.iloc[:-1].reset_index(drop=True)
        return df.reset_index(drop=True)

    def _check_volume_ok(self, df_w, df_daily, price, asset_type):
        """Checks basic volume/dollar liquidity AND volume confirmation on closed weekly candle."""
        try:
            if asset_type != "crypto":
                return True, True
            if df_w is None or len(df_w) < 4:
                return False, False
            vol_series = pd.to_numeric(df_w["volume"], errors="coerce").dropna()
            if len(vol_series) < 3:
                return False, False
            avg_vol_w = float(vol_series.tail(6).mean())
            if avg_vol_w <= 0:
                return False, False
            est_weekly_usd = avg_vol_w * float(price)
            if est_weekly_usd < 250000:
                return False, False

            if df_daily is not None and len(df_daily) >= 10:
                avg_vol_d = float(pd.to_numeric(df_daily["volume"], errors="coerce").tail(14).mean())
                if avg_vol_d * float(price) < 50000:
                    return False, False

            last_vol = float(vol_series.iloc[-1])
            prev_avg = float(vol_series.iloc[:-1].tail(8).mean()) if len(vol_series) > 1 else avg_vol_w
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
            if h[i] >= np.max(h[i-left:i+right+1]) and h[i] >= np.max(h[i-left:i]):
                highs.append((i, h[i]))
            if l[i] <= np.min(l[i-left:i+right+1]) and l[i] <= np.min(l[i-left:i]):
                lows.append((i, l[i]))
        return highs, lows

    def _macro_long_structure(self, df, label, boost_without_monthly=False):
        """Evaluates bullish structure & trend on confirmed closed Weekly (1W) or Monthly (1M) candles."""
        closed_df = self._closed_slice(df, min_remaining=6)
        if closed_df is None or len(closed_df) < 6:
            return {"ok": False, "score": 0, "rsi": 50.0, "adx": 20.0, "reason": f"{label} closed data insufficient"}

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

        highs, lows = self._swings(closed_df, left=2, right=1 if len(closed_df) < 15 else 2)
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

        overextended = (close - ema_fast) > (ema_fast * (0.28 if label == "1W" else 0.35))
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
        """Uses confirmed closed Daily (1D) candles for LONG timing & anti-chase discipline."""
        closed_d = self._closed_slice(df_daily, min_remaining=30)
        if closed_d is None or len(closed_d) < 30:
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
        return {"ok": ok, "score": score, "rsi": rsi_d, "atr": atr_d, "reason": "، ".join(reasons)}

    def _long_levels(self, df_w, df_m, price, atr_w):
        """Computes ordered long-term support/resistance levels around current price."""
        try:
            w_closed = self._closed_slice(df_w, min_remaining=4)
            m_closed = self._closed_slice(df_m, min_remaining=3)
            w_lows = w_closed["low"].tail(20).to_numpy(dtype=float) if (w_closed is not None and len(w_closed) >= 4) else np.array([price * 0.94])
            w_highs = w_closed["high"].tail(20).to_numpy(dtype=float) if (w_closed is not None and len(w_closed) >= 4) else np.array([price * 1.06])
            m_lows = m_closed["low"].tail(12).to_numpy(dtype=float) if (m_closed is not None and len(m_closed) >= 3) else w_lows
            m_highs = m_closed["high"].tail(12).to_numpy(dtype=float) if (m_closed is not None and len(m_closed) >= 3) else w_highs

            below_all = sorted([v for v in np.concatenate([w_lows, m_lows]) if v < price * 0.992], reverse=True)
            above_all = sorted([v for v in np.concatenate([w_highs, m_highs]) if v > price * 1.008])

            key_sup = float(below_all[0]) if len(below_all) > 0 else float(price * 0.94)
            deep_sup = float(below_all[1]) if len(below_all) > 1 else float(min(key_sup * 0.96, price * 0.90))
            if deep_sup > key_sup:
                key_sup, deep_sup = deep_sup, key_sup

            res_low = float(above_all[0]) if len(above_all) > 0 else float(price * 1.06)
            res_high = float(above_all[1]) if len(above_all) > 1 else float(max(res_low * 1.06, price * 1.12))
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
                "resistance_low": price * 1.06,
                "resistance_high": price * 1.12,
            }

    def _build_long_plan(self, entry_price, atr_w, levels):
        """Builds a disciplined pullback/mid-zone entry range, stop-loss (max 14% risk), and TP1/TP2/TP3."""
        if entry_price <= 0 or atr_w <= 0:
            return None
        max_risk_pct = 14.0
        min_risk_pct = 2.5

        # Target lower/mid pullback zone so entries avoid buying at local peaks
        pullback_depth = min(0.32 * atr_w, entry_price * 0.075)
        entry_low = max(0.0, entry_price - pullback_depth)
        entry_high = max(entry_low * 1.005, min(entry_price - min(0.06 * atr_w, entry_price * 0.015), entry_price * 0.992))
        if entry_high <= entry_low:
            entry_high = entry_low * 1.01
        entry_mid = (entry_low + entry_high) / 2.0

        structural_sl = min(levels["key_support"], levels["deep_support"]) - 0.25 * atr_w
        atr_sl = entry_mid - 1.65 * atr_w
        sl_floor = entry_mid * (1.0 - max_risk_pct / 100.0)
        stop = max(min(structural_sl, atr_sl), sl_floor)
        if stop >= entry_low:
            stop = entry_low * 0.96

        risk = entry_mid - stop
        if risk <= 0 or (risk / entry_mid * 100) > max_risk_pct:
            return None
        if (risk / entry_mid * 100) < min_risk_pct:
            stop = entry_mid * (1.0 - min_risk_pct / 100.0)
            risk = entry_mid - stop

        tp1_cand = entry_mid + 1.10 * risk
        if levels["resistance_low"] > entry_mid * 1.03 and levels["resistance_low"] < entry_mid + 1.45 * risk:
            tp1 = max(tp1_cand, levels["resistance_low"])
        else:
            tp1 = tp1_cand

        tp2_cand = entry_mid + 2.00 * risk
        if levels["resistance_high"] > tp1 * 1.04 and levels["resistance_high"] < entry_mid + 2.75 * risk:
            tp2 = levels["resistance_high"]
        else:
            tp2 = tp2_cand

        tp3 = max(tp2 + 0.85 * risk, entry_mid + 3.00 * risk)
        tp2_rr = abs(tp2 - entry_mid) / max(risk, 1e-12)
        if tp2_rr < MIN_TP2_RR:
            return None

        zone_status = (
            "داخل منطقة التمركز"
            if entry_low <= entry_price <= entry_high
            else "السعر أعلى من منطقة التمركز (انتظر تراجعاً للمنطقة)"
        )

        return {
            "entry_low": entry_low,
            "entry_high": entry_high,
            "stop_loss": stop,
            "tp1": tp1,
            "tp2": tp2,
            "tp3": tp3,
            "risk_pct": round(risk / entry_mid * 100, 2),
            "tp2_rr": round(tp2_rr, 2),
            "zone_status": zone_status,
        }

    def evaluate_open_position(self, direction, entry_price, stop_loss, take_profits,
                               current_price, candles_15m=None):
        try:
            entry = float(entry_price)
            sl = float(stop_loss)
            curr = float(current_price)
            tps = [float(x) for x in (take_profits or [])]
            tp1 = tps[0] if len(tps) > 0 else None
            tp2 = tps[1] if len(tps) > 1 else None

            if curr <= sl:
                return {"action": "STOP_HIT", "message": "🛑 تم كسر وقف الخسارة؛ إغلاق صفقة الشراء والتركيز على الفرصة التالية."}
            if tp2 is not None and curr >= tp2:
                return {"action": "TP2_REACHED", "message": "🎯 تم الوصول للهدف الثاني (TP2)؛ أقفل الجزء الأساسي واحجز ربحك."}
            if tp1 is not None and curr >= tp1:
                return {"action": "TP1_REACHED", "message": "🥇 تم الوصول للهدف الأول (TP1)؛ انقل الوقف للدخول (Break-Even) وتابع نحو TP2."}
            return {"action": "HOLD", "message": "⏳ صفقة الشراء طويلة المدى (1W/1M) قيد المتابعة نحو TP1 ثم TP2."}
        except Exception:
            return {"action": "HOLD", "message": "⏳ الصفقة قيد المتابعة."}

    def _make_neutral(self, reason="لا توجد فرصة شراء (LONG) أسبوعية/شهرية مكتملة حالياً", score=0, rsi=50, atr=0, details=None):
        return build_signal("NEUTRAL", 0, 0, 0, [], score, rsi, atr, reason, details or {})

    def analyze_market_structure(self, ohlcv_daily, ohlcv_4h=None, ohlcv_1h=None,
                                 asset_type="crypto", ohlcv_15m=None,
                                 ohlcv_1w=None, ohlcv_1m=None, btc_bullish=True):
        """LONG-only analysis on Monthly (1M) + Weekly (1W) closed candles with Daily (1D) timing,
        disciplined pullback entry zone, anti-chase filter, confirmed rebound logic, ADX filter,
        and BTC regime check."""
        neutral = self._make_neutral()
        try:
            daily = self.prepare_dataframe(ohlcv_daily)
            w1 = self.prepare_dataframe(ohlcv_1w)
            mn1 = self.prepare_dataframe(ohlcv_1m)

            if len(w1) < 9:
                return "NEUTRAL", 0.0, self._make_neutral("بيانات الفريم الأسبوعي (1W) المغلقة غير كافية")

            w1_closed = self._closed_slice(w1, min_remaining=6)
            mn1_closed = self._closed_slice(mn1, min_remaining=6) if len(mn1) > 0 else pd.DataFrame()
            has_monthly = len(mn1_closed) >= 6

            ref_price = float(daily["close"].iloc[-1]) if len(daily) > 0 else float(w1["close"].iloc[-1])
            atr_w = float(self.calculate_atr(w1_closed).iloc[-1])
            if ref_price <= 0 or atr_w <= 0:
                return "NEUTRAL", 0.0, self._make_neutral("بيانات السعر أو التذبذب الأسبوعي غير صالحة")

            liq_ok, vol_expanded = self._check_volume_ok(w1_closed, daily, ref_price, asset_type)
            if not liq_ok:
                return "NEUTRAL", 0.0, self._make_neutral("السيولة أو حجم التداول غير كافٍ")

            levels = self._long_levels(w1, mn1, ref_price, atr_w)
            m_info = self._macro_long_structure(mn1, "1M", boost_without_monthly=False)
            w_info = self._macro_long_structure(w1, "1W", boost_without_monthly=not has_monthly)
            d_info = self._daily_long_timing(daily) if len(daily) >= 31 else {"ok": True, "score": 8, "reason": "1D N/A"}

            vol_bonus = 6 if vol_expanded else 0
            btc_penalty = -14 if (asset_type == "crypto" and not btc_bullish) else 0
            effective_min_score = self.min_score + (7 if (asset_type == "crypto" and not btc_bullish) else 0)

            if has_monthly:
                macro_ok = (m_info["ok"] and w_info["ok"]) or (m_info["score"] >= 18 and w_info["ok"] and w_info["score"] >= 26)
            else:
                macro_ok = w_info["ok"] and w_info["score"] >= 34

            if asset_type == "crypto" and not btc_bullish:
                macro_ok = macro_ok and (vol_expanded or w_info["adx"] >= 26.0)

            total_score = int(round(min(100, max(0, m_info["score"] + w_info["score"] + d_info["score"] + vol_bonus + btc_penalty))))
            vol_tag = "Vol+ (Confirmed)" if vol_expanded else "Vol Normal"
            btc_tag = "BTC Bullish" if btc_bullish else "BTC Caution (Reduce Size)"

            diag_long = {
                "score": total_score,
                "1m": m_info["reason"],
                "1w": f"{w_info['reason']}، {vol_tag}",
                "1d": f"{d_info['reason']}، {btc_tag}",
            }

            if macro_ok and total_score >= effective_min_score:
                plan = self._build_long_plan(ref_price, atr_w, levels)
                if plan and (plan["stop_loss"] < plan["entry_low"] <= plan["entry_high"] < plan["tp1"]):
                    quality = "A+" if total_score >= 88 else "A" if total_score >= 80 else "B+"
                    reason = f"LONG ONLY [1W/1M Closed] | V137.4 | {plan['zone_status']} | {btc_tag}"
                    decimals = 10 if ref_price < 0.0001 else 8 if ref_price < 0.01 else 7 if ref_price < 0.1 else 6 if ref_price < 1 else 4 if ref_price < 100 else 2

                    signal = build_signal(
                        "LONG",
                        round(plan["entry_low"], decimals),
                        round(plan["entry_high"], decimals),
                        round(plan["stop_loss"], decimals),
                        [round(plan["tp1"], decimals), round(plan["tp2"], decimals), round(plan["tp3"], decimals)],
                        total_score,
                        w_info["rsi"],
                        atr_w,
                        reason,
                        {
                            "quality": quality,
                            "trade_style": "LONG_ONLY_1W_1M_V137_4",
                            "regime": "BULLISH_MACRO",
                            "adx": round(w_info["adx"], 1),
                            "tp2_rr": plan["tp2_rr"],
                            "key_support": round(levels["key_support"], decimals),
                            "deep_support": round(levels["deep_support"], decimals),
                            "resistance_low": round(levels["resistance_low"], decimals),
                            "resistance_high": round(levels["resistance_high"], decimals),
                            "timeframes": "1M + 1W + 1D Closed (LONG ONLY)",
                            "risk_pct": plan["risk_pct"],
                            "zone_status": plan["zone_status"],
                            "asset_type": asset_type,
                            "1m_summary": m_info["reason"],
                            "1w_summary": f"{w_info['reason']}، {vol_tag}",
                            "1d_summary": f"{d_info['reason']}، {btc_tag}",
                        },
                    )
                    return "LONG", ref_price, signal

            extra_note = "" if macro_ok else " (الهيكل الشهري/الأسبوعي أو تأكيد الزخم لم يكتمل بالكامل)"
            return "NEUTRAL", 0.0, self._make_neutral(
                f"لا توجد فرصة شراء (LONG) أسبوعية/شهرية مكتملة حالياً ({total_score}/{effective_min_score}){extra_note}",
                total_score,
                float(self.calculate_rsi(w1_closed["close"]).iloc[-1]),
                atr_w,
                {"diagnostics": {"LONG": diag_long}, "best_candidate": f"LONG ({total_score}/{effective_min_score})"},
            )
        except Exception as exc:
            logger.exception("Analysis error: %s", exc)
            return "NEUTRAL", 0.0, neutral
