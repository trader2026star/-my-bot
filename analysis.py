"""MY EXPERT SMC LIQUIDITY PRO
Local rule-based SMC/ICT scoring engine (No paid AI/API calls, signal-only).
Timeframes: 1D regime, 4H bias, 1H OB/FVG zone, 15M sweep/BOS trigger.
"""
import logging
import uuid
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

log = logging.getLogger("SmcLiquidityPro")


class StrategyEngine:
    def __init__(
        self, capital=10000.0, risk_per_trade=0.01, min_score=78,
        max_stop_pct=6.5, auto_min_score=80, max_auto_risk_pct=2.0,
        allow_counter_trend=False, min_adx=16.0, min_rvol=0.85,
        min_liquidity_usd=0.0, entry_min_liquidity_usd=0.0,
        preferred_liquidity_usd=0.0, max_pump_extension_pct=250.0,
        long_only=False,
        block_1d_conflict=True,
        require_1d_alignment=False,
        require_15m_confirmation=True,
        require_rvol_filter=True,
        min_rr2=2.0,
        swing_lookback=30,
        allow_pending_retest=True,
        retest_max_pct=4.5,
        **kwargs
    ):
        self.capital = float(capital)
        self.risk_per_trade = float(risk_per_trade)
        self.min_score = int(min_score)
        self.max_stop_pct = float(max_stop_pct)
        self.auto_min_score = int(auto_min_score)
        self.max_auto_risk_pct = float(max_auto_risk_pct)
        self.allow_counter_trend = bool(allow_counter_trend)
        self.min_adx = float(min_adx)
        self.min_rvol = float(min_rvol)
        self.min_liquidity_usd = float(min_liquidity_usd)
        self.entry_min_liquidity_usd = float(entry_min_liquidity_usd)
        self.preferred_liquidity_usd = float(preferred_liquidity_usd)
        self.max_pump_extension_pct = float(max_pump_extension_pct)
        self.long_only = bool(long_only)

        self.block_1d_conflict = bool(block_1d_conflict)
        self.require_1d_alignment = bool(require_1d_alignment)
        self.require_15m_confirmation = bool(require_15m_confirmation)
        self.require_rvol_filter = bool(require_rvol_filter)
        self.min_rr2 = float(min_rr2)
        self.swing_lookback = int(swing_lookback)
        self.allow_pending_retest = bool(allow_pending_retest)
        self.retest_max_pct = float(retest_max_pct)

    @staticmethod
    def prepare_dataframe(data):
        if isinstance(data, pd.DataFrame):
            df = data.copy()
        else:
            df = pd.DataFrame(data, columns=["timestamp", "open", "high", "low", "close", "volume"])
        if df.empty:
            return df
        for c in ("open", "high", "low", "close", "volume"):
            df[c] = pd.to_numeric(df[c], errors="coerce")
        df = df.dropna(subset=["open", "high", "low", "close"]).reset_index(drop=True)
        return df

    @classmethod
    def _closed_df(cls, data):
        df = cls.prepare_dataframe(data)
        if len(df) > 2:
            df = df.iloc[:-1].copy().reset_index(drop=True)
        return df

    @staticmethod
    def _indicators(df):
        d = df.copy()
        c, h, l = d.close, d.high, d.low
        d["ema21"] = c.ewm(span=21, adjust=False).mean()
        d["ema50"] = c.ewm(span=50, adjust=False).mean()
        d["ema200"] = c.ewm(span=200, adjust=False).mean()

        delta = c.diff()
        gain = delta.clip(lower=0).ewm(alpha=1/14, adjust=False).mean()
        loss = (-delta.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean()
        rs = gain / loss.replace(0, np.nan)
        d["rsi"] = (100 - 100 / (1 + rs)).fillna(50)

        tr = pd.concat([(h - l), (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
        d["atr"] = tr.ewm(alpha=1/14, adjust=False).mean()

        up = h.diff()
        down = -l.diff()
        plus_dm = up.where((up > down) & (up > 0), 0.0)
        minus_dm = down.where((down > up) & (down > 0), 0.0)
        atr = d["atr"].replace(0, np.nan)
        plus_di = 100 * plus_dm.ewm(alpha=1/14, adjust=False).mean() / atr
        minus_di = 100 * minus_dm.ewm(alpha=1/14, adjust=False).mean() / atr
        dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
        d["adx"] = dx.ewm(alpha=1/14, adjust=False).mean().fillna(0)

        vol_base = d.volume.shift(1).rolling(20).mean().replace(0, np.nan)
        d["rvol"] = (d.volume / vol_base).replace([np.inf, -np.inf], np.nan).fillna(1.0)
        return d

    @staticmethod
    def _swing_points(df: pd.DataFrame, lookback: int = 24) -> Tuple[List[float], List[float]]:
        if df is None or len(df) < 6:
            return [], []
        sub = df.iloc[:-1].tail(max(lookback, 8)).reset_index(drop=True)
        highs = sub["high"].to_numpy(dtype=float)
        lows = sub["low"].to_numpy(dtype=float)
        swing_highs, swing_lows = [], []
        for i in range(1, len(highs) - 1):
            if highs[i] >= highs[i - 1] and highs[i] >= highs[i + 1]:
                swing_highs.append(float(highs[i]))
            if lows[i] <= lows[i - 1] and lows[i] <= lows[i + 1]:
                swing_lows.append(float(lows[i]))
        return swing_highs, swing_lows

    @classmethod
    def _trend_smc(cls, df: pd.DataFrame) -> str:
        row = df.iloc[-1]
        sh, sl = cls._swing_points(df, lookback=20)
        if len(sh) >= 2 and len(sl) >= 2:
            hh_hl = sh[-1] > sh[-2] and sl[-1] > sl[-2]
            lh_ll = sh[-1] < sh[-2] and sl[-1] < sl[-2]
            if hh_hl and row.close >= row.ema50:
                return "LONG"
            if lh_ll and row.close <= row.ema50:
                return "SHORT"
        if row.close > row.ema50 > row.ema200:
            return "LONG"
        if row.close < row.ema50 < row.ema200:
            return "SHORT"
        return "NEUTRAL"

    @staticmethod
    def _trigger_15m(df: pd.DataFrame, direction: str) -> Tuple[bool, str]:
        x = df.tail(14)
        if len(x) < 10:
            return False, "بيانات 15M غير كافية"
        last = x.iloc[-1]
        prev_high = float(x.high.iloc[:-1].tail(8).max())
        prev_low = float(x.low.iloc[:-1].tail(8).min())
        body = abs(float(last.close) - float(last.open))
        rng = max(float(last.high) - float(last.low), 1e-12)
        impulse = body >= rng * 0.55

        if direction == "LONG":
            swept_and_reclaimed = float(last.low) < prev_low and float(last.close) > prev_low and float(last.close) > float(last.open)
            bos_up = float(last.close) > prev_high and impulse
            if swept_and_reclaimed:
                return True, "Sweep قاع + استرداد 15M"
            if bos_up:
                return True, "BOS صاعد بزخم 15M"
        else:
            swept_and_rejected = float(last.high) > prev_high and float(last.close) < prev_high and float(last.close) < float(last.open)
            bos_down = float(last.close) < prev_low and impulse
            if swept_and_rejected:
                return True, "Sweep قمة + رفض 15M"
            if bos_down:
                return True, "BOS هابط بزخم 15M"
        return False, "لا يوجد Sweep أو BOS مؤكد على 15M"

    @staticmethod
    def _find_ob_zone(df: pd.DataFrame, direction: str, atr: float) -> Tuple[float, float]:
        sub = df.tail(25)
        if direction == "LONG":
            bear_candles = sub[sub["close"] < sub["open"]]
            if not bear_candles.empty:
                ob = bear_candles.iloc[-1]
                low_z = float(ob["low"])
                high_z = max(float(ob["open"]), low_z + atr * 0.35)
                return low_z, high_z
            px = float(sub.iloc[-1]["close"])
            return px - atr * 0.6, px
        else:
            bull_candles = sub[sub["close"] > sub["open"]]
            if not bull_candles.empty:
                ob = bull_candles.iloc[-1]
                high_z = float(ob["high"])
                low_z = min(float(ob["open"]), high_z - atr * 0.35)
                return low_z, high_z
            px = float(sub.iloc[-1]["close"])
            return px, px + atr * 0.6

    def _swing_tp2(
        self, direction: str, entry: float, risk: float, h1: pd.DataFrame, d1: pd.DataFrame
    ) -> Tuple[Optional[float], Optional[float], str]:
        min_dist = risk * self.min_rr2
        pool: List[float] = []
        h1_sh, h1_sl = self._swing_points(h1, lookback=self.swing_lookback)
        d1_sh, d1_sl = self._swing_points(d1, lookback=16)

        if direction == "LONG":
            pool = [x for x in (h1_sh + d1_sh) if (x - entry) >= min_dist]
            if not pool:
                return None, None, "لا يوجد Swing High حقيقي يحقق >= 2R"
            tp2 = min(pool)
            rr2 = (tp2 - entry) / risk
        else:
            pool = [x for x in (h1_sl + d1_sl) if (entry - x) >= min_dist]
            if not pool:
                return None, None, "لا يوجد Swing Low حقيقي يحقق >= 2R"
            tp2 = max(pool)
            rr2 = (entry - tp2) / risk

        return float(tp2), float(rr2), f"Swing TP2 ({tp2:.5f} | 1:{rr2:.2f})"

    def _evaluate(self, direction, d1, h4, h1, m15, volume_24h_usd=None, btc_bullish=None, current_price=None):
        a, b, c = d1.iloc[-1], h4.iloc[-1], h1.iloc[-1]
        trend1d = self._trend_smc(d1)
        trend4h = self._trend_smc(h4)
        score, reasons = 52, []

        # 1) Block 1D conflict
        opposite_1d = (direction == "LONG" and trend1d == "SHORT") or (direction == "SHORT" and trend1d == "LONG")
        if self.block_1d_conflict and opposite_1d:
            return None, f"منع تعارض 1D ({trend1d})"
        if self.require_1d_alignment and trend1d != direction:
            return None, f"اشتراط توافق 1D ({trend1d})"

        if trend1d == direction:
            score += 14; reasons.append("1D متوافق")
        elif trend1d == "NEUTRAL":
            score -= 2; reasons.append("1D محايد")

        if trend4h == direction:
            score += 15; reasons.append("4H متوافق")
        elif not self.allow_counter_trend and trend4h != "NEUTRAL":
            return None, f"4H معاكس ({trend4h})"

        # 2) RVOL >= 0.85x
        rvol_floor = max(self.min_rvol, 0.85) if self.require_rvol_filter else self.min_rvol
        rvol_val = float(c.rvol)
        if self.require_rvol_filter and rvol_val < rvol_floor:
            return None, f"RVOL {rvol_val:.2f}x < {rvol_floor:.2f}x"
        score += 8 if rvol_val >= 1.2 else 5
        reasons.append(f"RVOL {rvol_val:.2f}x")

        # 3) 15M confirmation
        trig_ok, trig_text = self._trigger_15m(m15, direction)
        if self.require_15m_confirmation and not trig_ok:
            return None, f"15M: {trig_text}"
        score += 14 if trig_ok else -10
        reasons.append(f"15M: {trig_text}")

        # ADX & RSI context
        if float(c.adx) >= self.min_adx:
            score += 6
        if direction == "LONG" and 38 <= float(c.rsi) <= 68:
            score += 5
        elif direction == "SHORT" and 32 <= float(c.rsi) <= 62:
            score += 5

        if btc_bullish is not None:
            if (direction == "LONG" and btc_bullish) or (direction == "SHORT" and not btc_bullish):
                score += 4; reasons.append("BTC داعم")

        if volume_24h_usd is not None and self.min_liquidity_usd > 0:
            if float(volume_24h_usd) < self.min_liquidity_usd:
                return None, "سيولة 24س أقل من الحد"

        atr = max(float(c.atr), float(c.close) * 0.001)
        low_z, high_z = self._find_ob_zone(h1, direction, atr)
        close_1h = float(c.close)

        entry_mode = "MARKET_ZONE"
        entry = close_1h
        if current_price and current_price > 0 and self.allow_pending_retest:
            dev_pct = abs(current_price - close_1h) / current_price * 100.0
            if direction == "SHORT" and current_price < low_z and dev_pct <= self.retest_max_pct:
                entry_mode = "PENDING_RETEST"
                entry = (low_z + high_z) * 0.5
            elif direction == "LONG" and current_price > high_z and dev_pct <= self.retest_max_pct:
                entry_mode = "PENDING_RETEST"
                entry = (low_z + high_z) * 0.5

        if direction == "LONG":
            stop = min(low_z - atr * 0.35, float(h1.tail(12).low.min()) - atr * 0.2)
            risk = entry - stop
            if risk <= 0:
                return None, "وقف غير صالح"
            tp2, rr2, swing_note = self._swing_tp2(direction, entry, risk, h1, d1)
            if tp2 is None or rr2 is None:
                return None, swing_note
            tp1 = entry + risk * 1.0
            tp3 = max(tp2 + risk * 1.0, entry + risk * 3.0)
        else:
            stop = max(high_z + atr * 0.35, float(h1.tail(12).high.max()) + atr * 0.2)
            risk = stop - entry
            if risk <= 0:
                return None, "وقف غير صالح"
            tp2, rr2, swing_note = self._swing_tp2(direction, entry, risk, h1, d1)
            if tp2 is None or rr2 is None:
                return None, swing_note
            tp1 = entry - risk * 1.0
            tp3 = min(tp2 - risk * 1.0, entry - risk * 3.0)

        stop_pct = risk / entry * 100.0
        if stop_pct > self.max_stop_pct:
            return None, f"الوقف {stop_pct:.2f}% > {self.max_stop_pct:.2f}%"
        if stop_pct < 0.25:
            return None, "الوقف ضيق جداً"
        if rr2 < self.min_rr2:
            return None, f"R:R {rr2:.2f} < {self.min_rr2:.2f}"

        reasons.append(swing_note)
        score = max(0, min(100, int(round(score))))
        return {
            "signal_id": str(uuid.uuid4())[:8],
            "direction": direction, "score": score,
            "entry_mode": entry_mode,
            "entry_price": entry, "entry_low": min(low_z, high_z),
            "entry_high": max(low_z, high_z), "stop_loss": stop,
            "tp1": tp1, "tp2": tp2, "tp3": tp3,
            "stop_pct": stop_pct, "rr_ratio": f"1 : {rr2:.2f}",
            "rr_ratio_num": rr2, "rvol": rvol_val,
            "rsi": float(c.rsi), "adx": float(c.adx),
            "volume_24h_usd": float(volume_24h_usd or 0.0),
            "atr": atr, "trend_1d": trend1d, "trend_4h": trend4h,
            "structure_15m": trig_text,
            "reasons": reasons, "strategy": "SMC_LIQUIDITY_PRO",
            "diagnostics": {
                "d1": trend1d, "h4": trend4h,
                "trigger15m": trig_ok, "rvol": rvol_val,
                "rr2_swing": rr2, "entry_mode": entry_mode,
            },
        }, None

    def analyze_multi_timeframe(
        self, symbol, d1, h4, h1, m15, current_price=None,
        btc_bullish=None, btc_closes=None, order_book=None,
        volume_24h_usd=None, **kwargs
    ):
        frames = {}
        for name, raw in (("1D", d1), ("4H", h4), ("1H", h1), ("15M", m15)):
            df = self._closed_df(raw)
            if len(df) < 55:
                return {"valid": False, "direction": "WAIT", "score": 0,
                        "reason": f"بيانات {name} غير كافية"}
            frames[name] = self._indicators(df)

        candidates = []
        directions = ["LONG"] if self.long_only else ["LONG", "SHORT"]
        for direction in directions:
            item, _ = self._evaluate(
                direction, frames["1D"], frames["4H"], frames["1H"], frames["15M"],
                volume_24h_usd, btc_bullish, current_price=current_price
            )
            if item:
                candidates.append(item)

        if not candidates:
            return {
                "valid": False, "direction": "WAIT", "score": 0,
                "reason": "لا توجد فرصة SMC مستوفية للشروط",
                "trend_1d": self._trend_smc(frames["1D"]),
                "trend_4h": self._trend_smc(frames["4H"]),
            }

        best = max(candidates, key=lambda x: x["score"])
        if best["score"] < self.min_score:
            return {
                "valid": False, "direction": "WAIT", "score": best["score"],
                "reason": "التقييم أقل من الحد المطلوب",
                "best_candidate": best,
                "trend_1d": best["trend_1d"], "trend_4h": best["trend_4h"],
            }
        best["valid"] = True
        best["symbol"] = symbol
        best["reason"] = " | ".join(best["reasons"])
        return best

    def calculate_risk_management(self, entry, stop, capital=None, risk_pct=None):
        capital = float(capital or self.capital)
        risk_pct = float(risk_pct or self.risk_per_trade)
        risk_amount = capital * min(risk_pct, self.max_auto_risk_pct / 100.0)
        distance = abs(float(entry) - float(stop))
        if distance <= 0:
            return {"valid": False, "reason": "Invalid stop distance"}
        qty = risk_amount / distance
        return {
            "valid": True, "risk_amount": risk_amount,
            "position_size": qty, "notional": qty * float(entry),
            "risk_pct": risk_amount / capital * 100,
        }

    def evaluate_open_position(self, position, price):
        direction = position.get("direction", "LONG")
        stop = float(position["stop_loss"])
        if direction == "LONG":
            if price <= stop: return {"event": "STOP"}
            if price >= float(position["tp3"]): return {"event": "TP3"}
            if price >= float(position["tp2"]): return {"event": "TP2"}
            if price >= float(position["tp1"]): return {"event": "TP1"}
        else:
            if price >= stop: return {"event": "STOP"}
            if price <= float(position["tp3"]): return {"event": "TP3"}
            if price <= float(position["tp2"]): return {"event": "TP2"}
            if price <= float(position["tp1"]): return {"event": "TP1"}
        return {"event": "OPEN"}
