"""MY EXPERT AI REGIME PRO
Local rule-based scoring engine. No paid AI/API calls and never submits orders.
Timeframes: 1D regime, 4H bias, 1H pullback/setup, 15M trigger.
"""
import logging
import uuid
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

log = logging.getLogger("AiRegimePro")


class StrategyEngine:
    def __init__(
        self, capital=10000.0, risk_per_trade=0.01, min_score=78,
        max_stop_pct=6.5, auto_min_score=80, max_auto_risk_pct=2.0,
        allow_counter_trend=False, min_adx=16.0, min_rvol=0.85,
        min_liquidity_usd=0.0, entry_min_liquidity_usd=0.0,
        preferred_liquidity_usd=0.0, max_pump_extension_pct=250.0,
        long_only=False,
        # 4 required rules
        block_1d_conflict=True,
        require_1d_alignment=False,
        require_15m_confirmation=True,
        require_rvol_filter=True,
        min_rr2=2.0,
        swing_lookback=24,
        # Zone / retest entry support (for chart-style setups)
        allow_pending_retest=True,
        retest_max_pct=12.0,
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
        d["ema9"] = c.ewm(span=9, adjust=False).mean()
        d["ema21"] = c.ewm(span=21, adjust=False).mean()
        d["ema50"] = c.ewm(span=50, adjust=False).mean()
        d["ema200"] = c.ewm(span=200, adjust=False).mean()
        delta = c.diff()
        gain = delta.clip(lower=0).ewm(alpha=1/14, adjust=False).mean()
        loss = (-delta.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean()
        rs = gain / loss.replace(0, np.nan)
        d["rsi"] = (100 - 100 / (1 + rs)).fillna(50)
        tr = pd.concat([(h-l), (h-c.shift()).abs(), (l-c.shift()).abs()], axis=1).max(axis=1)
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
        d["rvol"] = d.volume / d.volume.shift(1).rolling(20).mean().replace(0, np.nan)
        d["rvol"] = d["rvol"].replace([np.inf, -np.inf], np.nan).fillna(1.0)
        return d

    @staticmethod
    def _trend(row):
        if row.close > row.ema50 > row.ema200 and row.ema21 > row.ema50:
            return "LONG"
        if row.close < row.ema50 < row.ema200 and row.ema21 < row.ema50:
            return "SHORT"
        return "NEUTRAL"

    @staticmethod
    def _structure(df, direction):
        x = df.tail(12)
        if len(x) < 8:
            return False, "بيانات هيكلية غير كافية"
        last = x.iloc[-1]
        prev_high = float(x.high.iloc[:-1].tail(6).max())
        prev_low = float(x.low.iloc[:-1].tail(6).min())
        if direction == "LONG":
            if last.close > prev_high:
                return True, "BOS صاعد"
            if last.low < prev_low and last.close > prev_low:
                return True, "سحب سيولة سفلي واسترداد"
            if last.close > last.open and last.close > x.close.iloc[-2] and last.close > last.low + (last.high-last.low)*0.65:
                return True, "شمعة رفض/استعادة صاعدة"
        else:
            if last.close < prev_low:
                return True, "BOS هابط"
            if last.high > prev_high and last.close < prev_high:
                return True, "سحب سيولة علوي ورفض"
            if last.close < last.open and last.close < x.close.iloc[-2] and last.close < last.low + (last.high-last.low)*0.35:
                return True, "شمعة رفض هابطة"
        return False, "لا يوجد كسر أو تأكيد هيكلي واضح"

    @staticmethod
    def _extract_swing_levels(df: pd.DataFrame, direction: str, lookback: int = 24) -> List[float]:
        if df is None or len(df) < 5:
            return []
        sub = df.iloc[:-1].tail(max(lookback, 6)).reset_index(drop=True)
        highs = sub["high"].to_numpy(dtype=float)
        lows = sub["low"].to_numpy(dtype=float)
        levels: List[float] = []

        if direction == "LONG":
            for i in range(1, len(highs) - 1):
                if highs[i] >= highs[i - 1] and highs[i] >= highs[i + 1]:
                    levels.append(float(highs[i]))
            if not levels and len(highs) > 0:
                levels.append(float(np.max(highs)))
        else:
            for i in range(1, len(lows) - 1):
                if lows[i] <= lows[i - 1] and lows[i] <= lows[i + 1]:
                    levels.append(float(lows[i]))
            if not levels and len(lows) > 0:
                levels.append(float(np.min(lows)))
        return levels

    def _swing_tp2(
        self,
        direction: str,
        entry: float,
        risk: float,
        h1: pd.DataFrame,
        d1: Optional[pd.DataFrame] = None,
    ) -> Tuple[Optional[float], Optional[float], str]:
        min_target_dist = risk * self.min_rr2
        candidates: List[float] = []

        for lvl in self._extract_swing_levels(h1, direction, lookback=self.swing_lookback):
            if direction == "LONG" and (lvl - entry) >= min_target_dist:
                candidates.append(lvl)
            elif direction == "SHORT" and (entry - lvl) >= min_target_dist:
                candidates.append(lvl)

        if not candidates and d1 is not None:
            for lvl in self._extract_swing_levels(d1, direction, lookback=min(self.swing_lookback, 15)):
                if direction == "LONG" and (lvl - entry) >= min_target_dist:
                    candidates.append(lvl)
                elif direction == "SHORT" and (entry - lvl) >= min_target_dist:
                    candidates.append(lvl)

        if not candidates:
            return None, None, "لا يوجد مستوى Swing حقيقي يحقق عائد >= 2R لـ TP2"

        if direction == "LONG":
            tp2 = min(candidates)
            rr2 = (tp2 - entry) / risk
        else:
            tp2 = max(candidates)
            rr2 = (entry - tp2) / risk

        return float(tp2), float(rr2), f"TP2 Swing ({tp2:.5f}, R:R 1:{rr2:.2f})"

    def _build_entry_zone(self, direction: str, close_px: float, ema_ref: float, atr: float, current_price: Optional[float]):
        zone_pad = atr * 0.35
        low_z = min(close_px, ema_ref) - zone_pad * 0.5
        high_z = max(close_px, ema_ref) + zone_pad * 0.5
        if low_z >= high_z:
            low_z = close_px - atr * 0.25
            high_z = close_px + atr * 0.25

        mode = "MARKET_PULLBACK"
        entry = close_px
        if current_price is not None and current_price > 0 and self.allow_pending_retest:
            dev_pct = abs(current_price - close_px) / current_price * 100.0
            if direction == "SHORT" and current_price < low_z and dev_pct <= self.retest_max_pct:
                mode = "PENDING_RETEST"
                entry = (low_z + high_z) / 2.0
            elif direction == "LONG" and current_price > high_z and dev_pct <= self.retest_max_pct:
                mode = "PENDING_RETEST"
                entry = (low_z + high_z) / 2.0
        return entry, low_z, high_z, mode

    def _evaluate(self, direction, d1, h4, h1, m15, volume_24h_usd=None, btc_bullish=None, current_price=None):
        a, b, c, t = d1.iloc[-1], h4.iloc[-1], h1.iloc[-1], m15.iloc[-1]
        trend1d, trend4h = self._trend(a), self._trend(b)
        reasons, score = [], 50

        # 1) Block 1D conflict
        opposite_1d = (direction == "LONG" and trend1d == "SHORT") or (direction == "SHORT" and trend1d == "LONG")
        if self.block_1d_conflict and opposite_1d:
            return None, f"منع تعارض 1D: الاتجاه اليومي {trend1d} يعاكس {direction}"
        if self.require_1d_alignment and trend1d != direction:
            return None, f"اشتراط توافق 1D: الاتجاه اليومي {trend1d} وليس {direction}"

        if trend1d == direction:
            score += 12; reasons.append("اتجاه 1D متوافق")
        elif trend1d == "NEUTRAL":
            score -= 3; reasons.append("اتجاه 1D محايد")
        else:
            score -= 14; reasons.append("اتجاه 1D معاكس")

        if trend4h == direction:
            score += 15; reasons.append("اتجاه 4H متوافق")
        elif trend4h == "NEUTRAL":
            score -= 2; reasons.append("اتجاه 4H غير حاسم")
        else:
            score -= 18; reasons.append("اتجاه 4H معاكس")

        if not self.allow_counter_trend and trend4h not in (direction, "NEUTRAL"):
            return None, "اتجاه 4H معاكس للصفقة"

        ema_ref = float(c.ema21 if abs(c.close - c.ema21) <= abs(c.close - c.ema50) else c.ema50)
        distance_pct = abs(float(c.close) - ema_ref) / max(float(c.close), 1e-12) * 100
        if distance_pct <= 1.4:
            score += 12; reasons.append("ارتداد قريب من EMA21/50 على 1H")
        elif distance_pct <= 2.5:
            score += 5; reasons.append("السعر قريب نسبياً من منطقة الارتداد")
        else:
            score -= 12; reasons.append("السعر ممتد بعيداً عن منطقة الارتداد")

        if direction == "LONG":
            if 42 <= c.rsi <= 66: score += 7; reasons.append("RSI مناسب للونج")
            elif c.rsi > 74: score -= 12; reasons.append("تشبع شرائي")
            elif c.rsi < 30: score -= 4
        else:
            if 34 <= c.rsi <= 58: score += 7; reasons.append("RSI مناسب للشورت")
            elif c.rsi < 26: score -= 12; reasons.append("تشبع بيعي")
            elif c.rsi > 70: score -= 4

        if c.adx >= self.min_adx:
            score += 6; reasons.append(f"قوة اتجاه ADX {c.adx:.1f}")
        else:
            score -= 5; reasons.append("قوة الاتجاه ضعيفة")

        # 2) Reject RVOL < 0.85x
        effective_min_rvol = max(self.min_rvol, 0.85) if self.require_rvol_filter else self.min_rvol
        rvol_val = float(c.rvol)
        if self.require_rvol_filter and rvol_val < effective_min_rvol:
            return None, f"رفض الحجم النسبي: {rvol_val:.2f}x أقل من {effective_min_rvol:.2f}x"
        if rvol_val >= effective_min_rvol:
            score += 5; reasons.append(f"حجم نسبي جيد {rvol_val:.2f}x")
        else:
            score -= 5; reasons.append("الحجم النسبي ضعيف")

        # 3) Require 15M confirmation
        structure_ok, structure_text = self._structure(m15, direction)
        if self.require_15m_confirmation and not structure_ok:
            return None, f"رفض بدون تأكيد 15M: {structure_text}"
        if structure_ok:
            score += 13; reasons.append("تأكيد 15M: " + structure_text)
        else:
            score -= 12; reasons.append("15M: " + structure_text)

        if btc_bullish is not None:
            if (direction == "LONG" and btc_bullish) or (direction == "SHORT" and not btc_bullish):
                score += 3; reasons.append("سياق BTC داعم")
            else:
                score -= 4; reasons.append("سياق BTC غير داعم")

        if volume_24h_usd is not None and self.min_liquidity_usd > 0:
            if float(volume_24h_usd) < self.min_liquidity_usd:
                return None, f"حجم تداول 24 ساعة أقل من الحد ({self.min_liquidity_usd:,.0f}$)"
            if self.preferred_liquidity_usd > 0 and float(volume_24h_usd) >= self.preferred_liquidity_usd:
                score += 3; reasons.append("سيولة يومية مفضلة")

        atr = max(float(c.atr), float(c.close) * 0.001)
        extension_atr = abs(float(c.close) - float(c.ema21)) / atr
        if extension_atr > 2.6:
            score -= 15; reasons.append("امتداد سعري مرتفع عن EMA21")
        elif extension_atr <= 1.2:
            score += 4; reasons.append("امتداد سعري مقبول")

        entry, entry_low, entry_high, entry_mode = self._build_entry_zone(
            direction, float(c.close), ema_ref, atr, current_price
        )
        recent = h1.tail(10)
        if direction == "LONG":
            structural = float(recent.low.min())
            stop = min(structural - atr * 0.25, entry_low - atr * 0.4)
            risk = entry - stop
            if risk <= 0:
                return None, "وقف الخسارة غير صالح"
            # 4) TP2 from real Swing levels >= 2R
            tp2, rr2, swing_note = self._swing_tp2(direction, entry, risk, h1, d1)
            if tp2 is None or rr2 is None:
                return None, swing_note
            tp1 = entry + risk * 1.0
            tp3 = max(tp2 + risk * 1.0, entry + risk * 3.0)
        else:
            structural = float(recent.high.max())
            stop = max(structural + atr * 0.25, entry_high + atr * 0.4)
            risk = stop - entry
            if risk <= 0:
                return None, "وقف الخسارة غير صالح"
            # 4) TP2 from real Swing levels >= 2R
            tp2, rr2, swing_note = self._swing_tp2(direction, entry, risk, h1, d1)
            if tp2 is None or rr2 is None:
                return None, swing_note
            tp1 = entry - risk * 1.0
            tp3 = min(tp2 - risk * 1.0, entry - risk * 3.0)

        stop_pct = risk / entry * 100
        if stop_pct > self.max_stop_pct:
            return None, f"وقف الخسارة {stop_pct:.2f}% يتجاوز الحد {self.max_stop_pct:.2f}%"
        if stop_pct < 0.25:
            return None, "وقف الخسارة ضيق جداً ومعرض لضوضاء السوق"
        if rr2 < self.min_rr2:
            return None, f"العائد إلى المخاطرة للهدف الثاني ({rr2:.2f}R) أقل من {self.min_rr2:.2f}R"

        reasons.append(swing_note)
        score = max(0, min(100, int(round(score))))
        result = {
            "signal_id": str(uuid.uuid4())[:8],
            "direction": direction, "score": score,
            "entry_mode": entry_mode,
            "entry_price": entry, "entry_low": entry_low,
            "entry_high": entry_high, "stop_loss": stop,
            "tp1": tp1, "tp2": tp2, "tp3": tp3,
            "stop_pct": stop_pct, "rr_ratio": f"1 : {rr2:.2f}",
            "rr_ratio_num": rr2, "rvol": rvol_val,
            "rsi": float(c.rsi), "adx": float(c.adx),
            "volume_24h_usd": float(volume_24h_usd or 0.0),
            "atr": atr, "trend_1d": trend1d, "trend_4h": trend4h,
            "structure_15m": structure_text,
            "reasons": reasons, "strategy": "AI_REGIME_PRO",
            "diagnostics": {
                "d1": trend1d, "h4": trend4h,
                "h1_pullback_pct": distance_pct,
                "trigger15m": structure_ok,
                "adx": float(c.adx), "rvol": rvol_val,
                "rr2_swing": rr2, "entry_mode": entry_mode,
            }
        }
        return result, None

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
                        "reason": f"بيانات {name} غير كافية بعد إغلاق الشمعة"}
            frames[name] = self._indicators(df)

        candidates = []
        directions = ["LONG"] if self.long_only else ["LONG", "SHORT"]
        rejections = []
        for direction in directions:
            item, error = self._evaluate(
                direction, frames["1D"], frames["4H"], frames["1H"], frames["15M"],
                volume_24h_usd, btc_bullish, current_price=current_price
            )
            if item:
                candidates.append(item)
            elif error:
                rejections.append(f"{direction}: {error}")
        if not candidates:
            return {"valid": False, "direction": "WAIT", "score": 0,
                    "reason": " | ".join(rejections) if rejections else "لم تكتمل شروط الدخول الهيكلية والاتجاهية",
                    "trend_1d": self._trend(frames["1D"].iloc[-1]),
                    "trend_4h": self._trend(frames["4H"].iloc[-1])}
        best = max(candidates, key=lambda x: x["score"])
        threshold = self.min_score
        if best["score"] < threshold:
            return {"valid": False, "direction": "WAIT", "score": best["score"],
                    "reason": "التقييم أقل من الحد المطلوب",
                    "best_candidate": best, "trend_1d": best["trend_1d"],
                    "trend_4h": best["trend_4h"]}
        best["valid"] = True
        best["symbol"] = symbol
        best["reason"] = " | ".join(best["reasons"])
        return best

    def calculate_risk_management(self, entry, stop, capital=None, risk_pct=None):
        capital = float(capital or self.capital)
        risk_pct = float(risk_pct or self.risk_per_trade)
        risk_amount = capital * min(risk_pct, self.max_auto_risk_pct/100.0)
        distance = abs(float(entry)-float(stop))
        if distance <= 0:
            return {"valid": False, "reason": "Invalid stop distance"}
        qty = risk_amount / distance
        return {"valid": True, "risk_amount": risk_amount,
                "position_size": qty, "notional": qty*float(entry),
                "risk_pct": risk_amount/capital*100}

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
