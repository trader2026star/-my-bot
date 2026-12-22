import math
import uuid
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd


class StrategyEngine:
    """
    محرك تلاقي 4H (EMA 50 + Rolling VWAP + Fib 0.618):
    - سيولة متدرجة: < 5M استبعاد | 5M-10M مراقبة فقط | >= 10M دخول مشروط | >= 20M أفضلية تقييم
    - تأكيد الزخم + عمق دفتر الأوامر (Order Book Depth & Imbalance)
    - وقف خسارة هيكلي (أسفل/أعلى القاع أو القمة المرجعية مع هامش)
    - أهداف هيكلية/فيبوناتشي (TP1, TP2, TP3)
    """

    def __init__(
        self,
        capital: float = 10000.0,
        risk_per_trade: float = 0.015,
        min_score: int = 85,
        max_stop_pct: float = 6.5,
        auto_min_score: int = 85,
        max_auto_risk_pct: float = 6.5,
        allow_counter_trend: bool = False,
        min_adx: float = 20.0,
        min_rvol: float = 1.0,
        max_24h_chase_pct: float = 80.0,
        min_liquidity_usd: float = 5_000_000.0,
        entry_min_liquidity_usd: float = 10_000_000.0,
        preferred_liquidity_usd: float = 20_000_000.0,
        max_spread_pct: float = 0.25,
    ) -> None:
        self.capital = max(float(capital or 10000.0), 100.0)
        risk = float(risk_per_trade if risk_per_trade is not None else 0.015)
        if risk > 1:
            risk /= 100.0
        self.default_risk_pct = min(max(risk, 0.001), 0.03)
        self.max_stop_pct = min(max(float(max_stop_pct or 6.5), 1.0), 12.0)
        self.max_auto_risk_pct = min(max(float(max_auto_risk_pct or 6.5), 1.0), 12.0)
        self.min_liquidity_usd = max(float(min_liquidity_usd or 5_000_000.0), 5_000_000.0)
        self.entry_min_liquidity_usd = max(
            float(entry_min_liquidity_usd or 10_000_000.0), self.min_liquidity_usd
        )
        self.preferred_liquidity_usd = max(
            float(preferred_liquidity_usd or 20_000_000.0), self.entry_min_liquidity_usd
        )
        self.min_score = min(max(int(min_score or 85), 60), 100)
        self.auto_min_score = min(max(int(auto_min_score or 85), 60), 100)
        self.allow_counter_trend = bool(allow_counter_trend)
        self.min_adx = float(min_adx or 20.0)
        self.min_rvol = float(min_rvol or 1.0)
        self.max_24h_chase_pct = float(max_24h_chase_pct or 80.0)
        self.max_spread_pct = float(max_spread_pct or 0.25)

    def prepare_dataframe(self, bars: Optional[List[Any]]) -> pd.DataFrame:
        cols = ["ts", "open", "high", "low", "close", "volume"]
        if not isinstance(bars, list) or not bars:
            return pd.DataFrame(columns=cols)
        rows = []
        for bar in bars:
            try:
                if not isinstance(bar, (list, tuple)) or len(bar) < 5:
                    continue
                ts, op, hi, lo, cl = map(float, bar[:5])
                vol = float(bar[5] or 0.0) if len(bar) > 5 else 0.0
                if not all(math.isfinite(x) for x in (ts, op, hi, lo, cl, vol)):
                    continue
                if min(op, hi, lo, cl) <= 0:
                    continue
                rows.append(
                    [ts, op, max(hi, op, cl), min(lo, op, cl), cl, max(vol, 0.0)]
                )
            except (TypeError, ValueError, OverflowError):
                continue
        if not rows:
            return pd.DataFrame(columns=cols)
        df = pd.DataFrame(rows, columns=cols)
        return (
            df.sort_values("ts")
            .drop_duplicates("ts", keep="last")
            .reset_index(drop=True)
        )

    def _closed_df(self, df: Optional[pd.DataFrame]) -> pd.DataFrame:
        cols = ["ts", "open", "high", "low", "close", "volume"]
        if df is None or df.empty:
            return pd.DataFrame(columns=cols)
        return (
            df.iloc[:-1].copy().reset_index(drop=True) if len(df) >= 2 else df.copy()
        )

    def _ema(self, s: pd.Series, period: int) -> pd.Series:
        return s.ewm(span=period, adjust=False).mean()

    def _htf_bias_4h(self, df_4h: pd.DataFrame) -> str:
        if df_4h is None or len(df_4h) < 55:
            return "UNKNOWN"
        c = df_4h["close"].astype(float)
        ema50 = float(self._ema(c, 50).iloc[-1])
        px = float(c.iloc[-1])
        if px > ema50 * 1.005:
            return "LONG"
        if px < ema50 * 0.995:
            return "SHORT"
        return "NEUTRAL"

    def _rolling_vwap(self, df: pd.DataFrame, window: int = 30) -> float:
        sub = df.tail(window)
        vol = sub["volume"].astype(float)
        tp = (sub["high"] + sub["low"] + sub["close"]) / 3.0
        v_sum = float(vol.sum())
        if v_sum <= 0:
            return float(tp.iloc[-1])
        return float((tp * vol).sum() / v_sum)

    def _check_order_book(
        self, order_book: Optional[Dict[str, Any]], direction: str
    ) -> Tuple[bool, str, Optional[str]]:
        if not isinstance(order_book, dict):
            return False, "OB:MISSING", "Order book unavailable"
        bids = order_book.get("bids") or []
        asks = order_book.get("asks") or []
        if not bids or not asks:
            return False, "OB:EMPTY", "Order book bids/asks empty"

        bid_depth = sum(
            float(b[0]) * float(b[1])
            for b in bids[:10]
            if isinstance(b, (list, tuple)) and len(b) >= 2
        )
        ask_depth = sum(
            float(a[0]) * float(a[1])
            for a in asks[:10]
            if isinstance(a, (list, tuple)) and len(a) >= 2
        )
        total_depth = bid_depth + ask_depth
        if total_depth < 50_000.0:
            return False, f"OB_Depth:{total_depth:.0f}", f"Thin order book depth ({total_depth:,.0f})"

        best_bid = float(bids[0][0])
        best_ask = float(asks[0][0])
        if best_bid > 0 and best_ask >= best_bid:
            spread_pct = ((best_ask - best_bid) / best_bid) * 100.0
            if spread_pct > self.max_spread_pct:
                return False, f"Spread:{spread_pct:.2f}%", f"Spread too wide ({spread_pct:.2f}%)"

        if direction == "LONG" and bid_depth < ask_depth * 0.95:
            return False, f"OB_Ratio:{bid_depth / max(ask_depth, 1e-9):.2f}", "Order book asks > bids"
        if direction == "SHORT" and ask_depth < bid_depth * 0.95:
            return False, f"OB_Ratio:{ask_depth / max(bid_depth, 1e-9):.2f}", "Order book bids > asks"

        ratio = (bid_depth / max(ask_depth, 1e-9)) if direction == "LONG" else (ask_depth / max(bid_depth, 1e-9))
        return True, f"OB_Ratio:{ratio:.2f}", None

    def analyze_multi_timeframe(
        self,
        ohlcv_daily: Optional[List[Any]] = None,
        ohlcv_4h: Optional[List[Any]] = None,
        ohlcv_1h: Optional[List[Any]] = None,
        ohlcv_15m: Optional[List[Any]] = None,
        ohlcv_5m: Optional[List[Any]] = None,
        asset_type: str = "crypto",
        btc_bullish: Optional[bool] = True,
        btc_closes: Optional[List[float]] = None,
        funding_rate: Optional[float] = None,
        oi_change_pct: Optional[float] = None,
        order_book: Optional[Dict[str, Any]] = None,
        change_24h_pct: Optional[float] = None,
        volume_24h_usd: Optional[float] = None,
    ) -> Tuple[str, float, Dict[str, Any]]:
        df_4h = self._closed_df(self.prepare_dataframe(ohlcv_4h))
        no_trade_msg = "لا يوجد تلاقي 4H (EMA50 + VWAP + Fib 0.618) مكتمل حالياً"

        if str(asset_type or "crypto").lower() != "crypto":
            return (
                "WAIT",
                0.0,
                {
                    "direction": "WAIT",
                    "score": 0,
                    "reason": no_trade_msg,
                    "reasons": [no_trade_msg],
                    "details": {"quality": "WEAK", "reasons": [no_trade_msg]},
                },
            )

        vol_usd = float(volume_24h_usd) if volume_24h_usd is not None else None
        if vol_usd is not None and vol_usd < self.min_liquidity_usd:
            r = f"Excluded: 24h Volume < 5M ({vol_usd:,.0f})"
            return (
                "WAIT",
                0.0,
                {
                    "direction": "WAIT",
                    "score": 0,
                    "reason": "مستبعد — سيولة 24h أقل من 5M USD",
                    "reasons": [r],
                    "details": {"quality": "WEAK", "reasons": [r]},
                },
            )

        if len(df_4h) < 60:
            r = f"4H candles < 60 ({len(df_4h)})"
            return (
                "WAIT",
                0.0,
                {
                    "direction": "WAIT",
                    "score": 0,
                    "reason": no_trade_msg,
                    "reasons": [r],
                    "details": {"quality": "WEAK", "reasons": [r]},
                },
            )

        c = df_4h["close"].astype(float)
        h = df_4h["high"].astype(float)
        l = df_4h["low"].astype(float)
        o = df_4h["open"].astype(float)
        v = df_4h["volume"].astype(float)
        live_px = float(c.iloc[-1])

        ema50 = float(self._ema(c, 50).iloc[-1])
        vwap = self._rolling_vwap(df_4h, window=30)

        swing_low = float(l.iloc[-35:-3].min())
        swing_high = float(h.iloc[-35:-3].max())
        rng = max(swing_high - swing_low, 1e-12)

        fib_618_long = swing_high - (rng * 0.618)
        fib_618_short = swing_low + (rng * 0.618)

        rejects: List[str] = []
        chosen_dir: Optional[str] = None
        ref_level = 0.0

        near_long_fib = abs(live_px - fib_618_long) / max(live_px, 1e-12) <= 0.025
        long_confluence = (live_px >= ema50 * 0.985) and (
            abs(live_px - vwap) / max(live_px, 1e-12) <= 0.03
        )
        if (
            swing_high > swing_low * 1.04
            and near_long_fib
            and long_confluence
            and float(c.iloc[-1]) >= float(o.iloc[-1])
        ):
            chosen_dir = "LONG"
            ref_level = fib_618_long

        near_short_fib = abs(live_px - fib_618_short) / max(live_px, 1e-12) <= 0.025
        short_confluence = (live_px <= ema50 * 1.015) and (
            abs(live_px - vwap) / max(live_px, 1e-12) <= 0.03
        )
        if (
            chosen_dir is None
            and swing_high > swing_low * 1.04
            and near_short_fib
            and short_confluence
            and float(c.iloc[-1]) <= float(o.iloc[-1])
        ):
            chosen_dir = "SHORT"
            ref_level = fib_618_short

        if chosen_dir is None:
            rejects.append("No 4H Fib 0.618 + EMA50 + VWAP confluence")
            return (
                "WAIT",
                live_px,
                {
                    "direction": "WAIT",
                    "score": 0,
                    "setup_type": "CONFLUENCE-4H",
                    "timeframe": "4H",
                    "entry_price": round(live_px, 10),
                    "reasons": rejects,
                    "reason": no_trade_msg,
                    "details": {
                        "quality": "WEAK",
                        "regime": f"EMA50:{ema50:.6f} | VWAP:{vwap:.6f}",
                        "risk_pct": 0.0,
                        "reasons": rejects,
                    },
                },
            )

        # 1) حد الدخول بالسيولة (10M)
        if vol_usd is not None and vol_usd < self.entry_min_liquidity_usd:
            rejects.append(f"Watch-only liquidity: 5M-10M ({vol_usd:,.0f})")

        # 2) تأكيد الزخم (اتجاه شمعة 4H + حجم أعلى من متوسط 20 شمعة)
        c_last = float(c.iloc[-1])
        o_last = float(o.iloc[-1])
        vol_avg20 = float(v.iloc[-21:-1].mean()) if len(v) >= 22 else float(v.mean())
        vol_last = float(v.iloc[-1])
        momentum_ok = (c_last > o_last) if chosen_dir == "LONG" else (c_last < o_last)
        if not momentum_ok:
            rejects.append("Weak 4H candle momentum")
        if vol_avg20 > 0 and vol_last < vol_avg20 * 0.85:
            rejects.append(f"Low 4H volume vs Avg20 ({vol_last:.0f} < {vol_avg20 * 0.85:.0f})")

        # 3) عمق دفتر الأوامر
        ob_ok, ob_note, ob_reject = self._check_order_book(order_book, chosen_dir)
        if not ob_ok and ob_reject:
            rejects.append(ob_reject)

        if rejects:
            return (
                "WAIT",
                live_px,
                {
                    "direction": "WAIT",
                    "score": 0,
                    "setup_type": "CONFLUENCE-4H",
                    "timeframe": "4H",
                    "entry_price": round(live_px, 10),
                    "reasons": rejects,
                    "reason": "مراقبة فقط — لم تكتمل السيولة/الزخم/دفتر الأوامر",
                    "details": {
                        "quality": "WATCH",
                        "regime": f"EMA50:{ema50:.6f} | VWAP:{vwap:.6f} | {ob_note}",
                        "risk_pct": 0.0,
                        "reasons": rejects,
                    },
                },
            )

        if chosen_dir == "LONG":
            fib_786_long = swing_high - (rng * 0.786)
            sl = min(swing_low * 0.995, fib_786_long)
            sl_pct = ((live_px - sl) / max(live_px, 1e-12)) * 100.0
            if sl_pct <= 0 or sl_pct > self.max_stop_pct:
                sl_pct = min(max(sl_pct, 1.5), self.max_stop_pct)
                sl = live_px * (1.0 - sl_pct / 100.0)

            tp1 = max(swing_high - (rng * 0.382), live_px * 1.025)
            tp2 = max(swing_high, tp1 * 1.03)
            tp3 = max(swing_low + (rng * 1.272), tp2 * 1.04)
            rr_denom = max(live_px - sl, 1e-12)
            rr_num = tp3 - live_px
        else:
            fib_786_short = swing_low + (rng * 0.786)
            sl = max(swing_high * 1.005, fib_786_short)
            sl_pct = ((sl - live_px) / max(live_px, 1e-12)) * 100.0
            if sl_pct <= 0 or sl_pct > self.max_stop_pct:
                sl_pct = min(max(sl_pct, 1.5), self.max_stop_pct)
                sl = live_px * (1.0 + sl_pct / 100.0)

            tp1 = min(swing_low + (rng * 0.382), live_px * 0.975)
            tp2 = min(swing_low, tp1 * 0.97)
            tp3 = min(swing_high - (rng * 1.272), tp2 * 0.96)
            rr_denom = max(sl - live_px, 1e-12)
            rr_num = live_px - tp3

        # أفضلية التقييم للسيولة >= 20M
        score = 100 if (vol_usd is not None and vol_usd >= self.preferred_liquidity_usd) else 85
        liq_tier = "20M+ (PRIME)" if score == 100 else "10M-20M (QUALIFIED)"

        summary_line = (
            f"4H {chosen_dir} Confluence ({liq_tier}, {ob_note}) | "
            f"Fib0.618={ref_level:.6f}, EMA50={ema50:.6f}, VWAP={vwap:.6f}"
        )
        payload = {
            "signal_id": uuid.uuid4().hex[:16],
            "direction": chosen_dir,
            "score": score,
            "setup_type": "CONFLUENCE-4H",
            "timeframe": "4H",
            "entry_low": round(min(live_px, ref_level), 10),
            "entry_high": round(max(live_px, ref_level), 10),
            "entry_price": round(live_px, 10),
            "stop_loss": round(sl, 10),
            "take_profits": [round(tp1, 10), round(tp2, 10), round(tp3, 10)],
            "rr_ratio": f"1 : {rr_num / rr_denom:.2f}",
            "reasons": [summary_line],
            "reason": summary_line,
            "details": {
                "quality": "STRONG" if score == 100 else "GOOD",
                "regime": f"4H:{chosen_dir} | {liq_tier} | {ob_note}",
                "risk_pct": round(sl_pct, 2),
                "reasons": [summary_line],
            },
        }
        return chosen_dir, live_px, payload
