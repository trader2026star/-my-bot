import datetime
import logging
import math
import uuid
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

logger = logging.getLogger("GanaasSweepEngine")


class StrategyEngine:
    """
    GANAAS - Liquidity Sweep Retest & Depth Engine:
    - Detects 15m liquidity sweeps (20-candle low/high grab + reclaim with wick rejection).
    - Blocks late entries when 1h extension is >= 7%.
    - Confirms with RVOL, Order Book Imbalance (OBI), and Depth Chart skew (±1% / ±2%).
    - Computes retest-based entry zones with structural SL and 3 take-profit targets.
    """

    def __init__(
        self,
        capital: float = 10000.0,
        risk_per_trade: float = 0.015,
        min_score: int = 75,
        max_stop_pct: float = 9.5,
        auto_min_score: int = 80,
        max_auto_risk_pct: float = 2.0,
        allow_counter_trend: bool = False,
        min_adx: float = 18.0,
        min_rvol: float = 1.35,
        max_24h_chase_pct: float = 80.0,
        max_15m_chase_pct: float = 7.5,
        min_liquidity_usd: float = 150000.0,
        min_momentum_pct: int = 45,
        require_trend_alignment: bool = False,
        max_spread_pct: float = 0.25,
    ) -> None:
        self.capital = max(float(capital or 10000.0), 100.0)
        risk = float(risk_per_trade if risk_per_trade is not None else 0.015)
        if risk > 1:
            risk /= 100.0
        self.default_risk_pct = min(max(risk, 0.001), 0.02)

        cap = float(max_auto_risk_pct or 2.0)
        if cap > 1:
            cap /= 100.0
        self.max_risk_cap_pct = min(max(cap, 0.001), 0.02)
        self.risk_per_trade = self.default_risk_pct

        self.min_score = min(max(int(min_score or 75), 50), 95)
        self.auto_min_score = min(max(int(auto_min_score or 80), 50), 95)
        self.max_stop_pct = min(max(float(max_stop_pct or 9.5), 0.5), 35.0)
        self.allow_counter_trend = bool(allow_counter_trend)
        self.min_adx = max(float(min_adx or 18.0), 0.0)
        self.min_rvol = max(float(min_rvol or 1.35), 0.3)
        self.max_24h_chase_pct = max(float(max_24h_chase_pct or 80.0), 15.0)
        self.max_15m_chase_pct = max(float(max_15m_chase_pct or 7.5), 2.0)
        self.min_liquidity_usd = max(float(min_liquidity_usd or 0.0), 0.0)
        self.min_momentum_pct = min(max(int(min_momentum_pct or 0), 0), 95)
        self.require_trend_alignment = bool(require_trend_alignment)
        self.max_spread_pct = max(float(max_spread_pct or 0.25), 0.05)

        self.min_funding_rate = -0.0015
        self.max_funding_rate = 0.0015
        self.fee_rate = 0.0006
        self.slippage_rate = 0.0005
        self.funding_buffer_rate = 0.0004

        self.market_cap_status = "UNAVAILABLE"
        self.oi_status = "UNAVAILABLE"
        self.whale_status = "UNAVAILABLE"
        self.spot_vs_futures_status = "UNAVAILABLE"
        self.news_filter_status = "UNAVAILABLE"

    def get_session_status(self, utc_hour: Optional[int] = None) -> Dict[str, Any]:
        if utc_hour is None:
            utc_hour = datetime.datetime.now(datetime.timezone.utc).hour
        h = int(utc_hour) % 24
        if 7 <= h < 13:
            return {
                "name": "جلسة لندن",
                "code": "LONDON",
                "active": True,
                "timing_pts": "3 / 3",
                "note": "جلسة لندن نشطة",
            }
        if 13 <= h < 16:
            return {
                "name": "تداخل لندن ونيويورك",
                "code": "LONDON_NY",
                "active": True,
                "timing_pts": "3 / 3",
                "note": "نافذة سيولة عالية (لندن + نيويورك)",
            }
        if 16 <= h < 22:
            return {
                "name": "جلسة نيويورك",
                "code": "NY",
                "active": True,
                "timing_pts": "3 / 2",
                "note": "جلسة نيويورك نشطة",
            }
        if 22 <= h or h < 2:
            return {
                "name": "بعد نيويورك - سيولة متراجعة",
                "code": "POST_NY",
                "active": False,
                "timing_pts": "3 / 0",
                "note": "سيولة أضعف خارج نافذة الافتتاح الرئيسية",
            }
        return {
            "name": "جلسة آسيا",
            "code": "ASIA",
            "active": True,
            "timing_pts": "3 / 1",
            "note": "جلسة آسيا",
        }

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
                rows.append([ts, op, max(hi, op, cl), min(lo, op, cl), cl, max(vol, 0.0)])
            except (TypeError, ValueError, OverflowError):
                continue
        if not rows:
            return pd.DataFrame(columns=cols)
        df = pd.DataFrame(rows, columns=cols)
        return df.sort_values("ts").drop_duplicates("ts", keep="last").reset_index(drop=True)

    def _closed_df(self, df: Optional[pd.DataFrame]) -> pd.DataFrame:
        cols = ["ts", "open", "high", "low", "close", "volume"]
        if df is None or df.empty:
            return pd.DataFrame(columns=cols)
        return df.iloc[:-1].copy().reset_index(drop=True) if len(df) >= 2 else df.copy()

    def _analyze_order_book_and_depth(
        self,
        order_book: Optional[Dict[str, Any]],
        mid_price: float,
    ) -> Dict[str, Any]:
        empty = {
            "available": False,
            "obi": None,
            "spread_pct": None,
            "depth_skew_1pct": None,
            "depth_skew_2pct": None,
            "bid_wall_price": None,
            "ask_wall_price": None,
            "bid_wall_usd": 0.0,
            "ask_wall_usd": 0.0,
            "summary": "OB:UNAVAILABLE",
        }
        if not isinstance(order_book, dict) or mid_price <= 0:
            return empty

        raw_bids = order_book.get("bids") or []
        raw_asks = order_book.get("asks") or []

        bids: List[Tuple[float, float]] = []
        asks: List[Tuple[float, float]] = []
        for x in raw_bids[:50]:
            if isinstance(x, (list, tuple)) and len(x) >= 2:
                try:
                    p, q = float(x[0] or 0.0), float(x[1] or 0.0)
                    if math.isfinite(p) and math.isfinite(q) and p > 0 and q > 0:
                        bids.append((p, q))
                except (TypeError, ValueError):
                    continue
        for x in raw_asks[:50]:
            if isinstance(x, (list, tuple)) and len(x) >= 2:
                try:
                    p, q = float(x[0] or 0.0), float(x[1] or 0.0)
                    if math.isfinite(p) and math.isfinite(q) and p > 0 and q > 0:
                        asks.append((p, q))
                except (TypeError, ValueError):
                    continue

        if not bids or not asks:
            return empty

        best_bid = bids[0][0]
        best_ask = asks[0][0]
        spread_pct = ((best_ask - best_bid) / max(mid_price, 1e-12)) * 100.0

        bid_top_usd = sum(p * q for p, q in bids[:15])
        ask_top_usd = sum(p * q for p, q in asks[:15])
        tot_top = bid_top_usd + ask_top_usd
        obi = ((bid_top_usd - ask_top_usd) / tot_top) if tot_top > 0 else 0.0

        def _cum_usd(
            levels: List[Tuple[float, float]], pct_band: float, is_bid: bool
        ) -> float:
            limit_px = (
                mid_price * (1.0 - pct_band) if is_bid else mid_price * (1.0 + pct_band)
            )
            total = 0.0
            for p, q in levels:
                if (is_bid and p >= limit_px) or ((not is_bid) and p <= limit_px):
                    total += p * q
            return total

        bid_1, ask_1 = _cum_usd(bids, 0.01, True), _cum_usd(asks, 0.01, False)
        bid_2, ask_2 = _cum_usd(bids, 0.02, True), _cum_usd(asks, 0.02, False)

        skew_1 = ((bid_1 - ask_1) / (bid_1 + ask_1)) if (bid_1 + ask_1) > 0 else 0.0
        skew_2 = ((bid_2 - ask_2) / (bid_2 + ask_2)) if (bid_2 + ask_2) > 0 else 0.0

        bid_walls = [(p, p * q) for p, q in bids]
        ask_walls = [(p, p * q) for p, q in asks]
        bid_wall_px, bid_wall_usd = max(bid_walls, key=lambda t: t[1])
        ask_wall_px, ask_wall_usd = max(ask_walls, key=lambda t: t[1])

        avg_bid_usd = sum(usd for _, usd in bid_walls) / max(len(bid_walls), 1)
        avg_ask_usd = sum(usd for _, usd in ask_walls) / max(len(ask_walls), 1)

        bid_wall_hit = bid_wall_usd >= avg_bid_usd * 3.0
        ask_wall_hit = ask_wall_usd >= avg_ask_usd * 3.0

        summary = (
            f"OBI:{obi:+.2f} | Depth1%:{skew_1:+.2f} | Depth2%:{skew_2:+.2f} | "
            f"Spr:{spread_pct:.3f}%"
        )

        return {
            "available": True,
            "obi": round(obi, 3),
            "spread_pct": round(spread_pct, 4),
            "depth_skew_1pct": round(skew_1, 3),
            "depth_skew_2pct": round(skew_2, 3),
            "bid_wall_price": bid_wall_px if bid_wall_hit else None,
            "ask_wall_price": ask_wall_px if ask_wall_hit else None,
            "bid_wall_usd": round(bid_wall_usd, 0),
            "ask_wall_usd": round(ask_wall_usd, 0),
            "summary": summary,
        }

    def _htf_bias_metrics(
        self, df_htf: Optional[pd.DataFrame], live_price: float = 0.0
    ) -> Dict[str, Any]:
        if df_htf is None or df_htf.empty or len(df_htf) < 5:
            return {
                "available": False,
                "bias": "NEUTRAL",
                "htf_move_pct": 0.0,
                "above_ref": None,
            }
        c = df_htf["close"].astype(float).to_numpy()
        o = df_htf["open"].astype(float).to_numpy()
        px = float(live_price) if float(live_price or 0.0) > 0 else float(c[-1])

        win_n = min(6, len(c))
        base_c = float(c[-win_n]) if float(c[-win_n]) > 0 else float(o[-win_n])
        htf_move_pct = ((px - base_c) / max(base_c, 1e-12)) * 100.0

        ema_n = min(20, len(c))
        ema_ref = float(pd.Series(c).ewm(span=ema_n, adjust=False).mean().iloc[-1])
        above_ref = px >= ema_ref

        if htf_move_pct > 0.8 and above_ref:
            bias = "BULLISH"
        elif htf_move_pct < -0.8 and (not above_ref):
            bias = "BEARISH"
        else:
            bias = "NEUTRAL"

        return {
            "available": True,
            "bias": bias,
            "htf_move_pct": round(htf_move_pct, 2),
            "above_ref": above_ref,
        }

    def _detect_liquidity_sweep(
        self, df_m15: pd.DataFrame, lookback: int = 20
    ) -> Dict[str, Any]:
        if df_m15 is None or len(df_m15) < lookback + 2:
            return {
                "long_sweep": False,
                "short_sweep": False,
                "sweep_low": 0.0,
                "sweep_high": 0.0,
                "prev_low": 0.0,
                "prev_high": 0.0,
                "lower_wick_ratio": 0.0,
                "upper_wick_ratio": 0.0,
                "rvol": 0.0,
                "instant_liquidity_usd": 0.0,
                "close": 0.0,
            }

        h = df_m15["high"].astype(float).to_numpy()
        l = df_m15["low"].astype(float).to_numpy()
        o = df_m15["open"].astype(float).to_numpy()
        c = df_m15["close"].astype(float).to_numpy()
        v = df_m15["volume"].astype(float).to_numpy()

        prev_high = float(np.max(h[-(lookback + 1) : -1]))
        prev_low = float(np.min(l[-(lookback + 1) : -1]))

        cur_h = float(h[-1])
        cur_l = float(l[-1])
        cur_o = float(o[-1])
        cur_c = float(c[-1])
        rng = max(cur_h - cur_l, 1e-12)

        lower_wick = max(min(cur_o, cur_c) - cur_l, 0.0)
        upper_wick = max(cur_h - max(cur_o, cur_c), 0.0)
        lower_wick_ratio = lower_wick / rng
        upper_wick_ratio = upper_wick / rng

        long_sweep = (
            (cur_l < prev_low) and (cur_c > prev_low) and (lower_wick_ratio >= 0.35)
        )
        short_sweep = (
            (cur_h > prev_high) and (cur_c < prev_high) and (upper_wick_ratio >= 0.35)
        )

        avg_v = float(np.mean(v[max(0, len(v) - 21) : -1])) if len(v) > 1 else 0.0
        rvol = float(v[-1] / avg_v) if avg_v > 0 else 1.0
        recent_quote_vol = float(np.sum(v[max(0, len(v) - 4) :]) * cur_c)

        return {
            "long_sweep": bool(long_sweep),
            "short_sweep": bool(short_sweep),
            "sweep_low": cur_l,
            "sweep_high": cur_h,
            "prev_low": prev_low,
            "prev_high": prev_high,
            "lower_wick_ratio": round(lower_wick_ratio, 2),
            "upper_wick_ratio": round(upper_wick_ratio, 2),
            "rvol": round(rvol, 2),
            "instant_liquidity_usd": round(recent_quote_vol, 2),
            "close": cur_c,
        }

    def _signal_label(self, direction: str, score: int) -> str:
        if direction == "LONG":
            return (
                "RETEST شراء انعكاسي قوي 🚀"
                if score >= 85
                else "RETEST شراء انعكاسي 🟢"
            )
        if direction == "SHORT":
            return (
                "RETEST بيع انعكاسي قوي 🔻"
                if score >= 85
                else "RETEST بيع انعكاسي 🔴"
            )
        return "انتظار - لا يوجد سحب سيولة مؤكد حالياً"

    def _evaluate_sweep_direction(
        self,
        direction: str,
        sweep_info: Dict[str, Any],
        live_px: float,
        session_info: Dict[str, Any],
        htf_info: Optional[Dict[str, Any]] = None,
        change_24h_pct: Optional[float] = None,
        obi_val: Optional[float] = None,
        depth_info: Optional[Dict[str, Any]] = None,
        volume_24h_usd: Optional[float] = None,
        funding_rate: Optional[float] = None,
    ) -> Dict[str, Any]:
        is_long = direction == "LONG"
        px = max(float(live_px or sweep_info.get("close") or 0.0), 1e-12)
        rvol = float(sweep_info.get("rvol") or 0.0)
        liq_usd = float(sweep_info.get("instant_liquidity_usd") or 0.0)
        has_sweep = (
            bool(sweep_info.get("long_sweep"))
            if is_long
            else bool(sweep_info.get("short_sweep"))
        )
        wick_ratio = (
            float(sweep_info.get("lower_wick_ratio") or 0.0)
            if is_long
            else float(sweep_info.get("upper_wick_ratio") or 0.0)
        )

        depth = depth_info or {}
        depth_available = bool(depth.get("available"))
        spread_pct = depth.get("spread_pct")
        skew_1 = depth.get("depth_skew_1pct")
        skew_2 = depth.get("depth_skew_2pct")

        htf = htf_info or {"available": False, "bias": "NEUTRAL", "htf_move_pct": 0.0}
        htf_bias = htf.get("bias", "NEUTRAL")
        htf_move = float(htf.get("htf_move_pct") or 0.0)

        reasons: List[str] = []
        rejects: List[str] = []
        score = 0

        if abs(htf_move) >= 7.0:
            rejects.append(f"امتداد 1h مرتفع ({htf_move:+.2f}%) — تجنب الدخول المتأخر")

        if has_sweep:
            score += 40
            reasons.append(
                f"سحب سيولة {'صاعد' if is_long else 'هابط'} | ذيل: {int(wick_ratio * 100)}%"
            )
        else:
            rejects.append("لا يوجد سحب سيولة مكتمل على 15m")

        if rvol >= self.min_rvol:
            score += 20
            reasons.append(f"RVOL داعم: {rvol:.2f}x")
        else:
            rejects.append(f"RVOL غير كافٍ ({rvol:.2f}x < {self.min_rvol:.2f}x)")

        if depth_available:
            if spread_pct is not None and float(spread_pct) > self.max_spread_pct:
                rejects.append(f"Spread واسع ({float(spread_pct):.3f}%)")
            s1 = float(skew_1) if skew_1 is not None else 0.0
            s2 = float(skew_2) if skew_2 is not None else 0.0
            ob_ok = (
                (obi_val is not None and obi_val > 0.03)
                if is_long
                else (obi_val is not None and obi_val < -0.03)
            )
            depth_ok = (
                (s1 > 0.03 and s2 >= 0.0) if is_long else (s1 < -0.03 and s2 <= 0.0)
            )
            if ob_ok and depth_ok:
                score += 25
                reasons.append(
                    f"عمق داعم كامل (OBI:{obi_val:+.2f} | Depth1%:{s1:+.2f})"
                )
            else:
                rejects.append("العمق/الطلب غير متوافق بالكامل مع الاتجاه")
        else:
            rejects.append("بيانات دفتر الطلبات غير متاحة")

        if session_info.get("active"):
            score += 10
        else:
            rejects.append("خارج جلسة السيولة الرئيسية")

        if self.min_liquidity_usd > 0 and liq_usd >= self.min_liquidity_usd:
            score += 5
        elif self.min_liquidity_usd > 0:
            rejects.append(f"سيولة لحظية أقل من الحد (${liq_usd:,.0f})")

        if funding_rate is not None:
            fr = float(funding_rate)
            if is_long and fr > self.max_funding_rate:
                rejects.append("Funding مرتفع ضد LONG")
            if (not is_long) and fr < self.min_funding_rate:
                rejects.append("Funding سلبي ضد SHORT")

        if volume_24h_usd is not None and float(volume_24h_usd) > 0:
            v24 = float(volume_24h_usd)
            v24_str = (
                f"${v24 / 1_000_000:.2f}M" if v24 >= 1_000_000 else f"${v24:,.0f}"
            )
            reasons.append(f"حجم تداول 24h: {v24_str}")
        if htf.get("available"):
            reasons.append(f"سياق الفريم الأكبر (1h): {htf_bias} ({htf_move:+.2f}%)")
        if change_24h_pct is not None:
            reasons.append(f"تغير 24h: {change_24h_pct:+.2f}%")

        prev_low = float(sweep_info.get("prev_low") or px * 0.99)
        prev_high = float(sweep_info.get("prev_high") or px * 1.01)
        sweep_low = float(sweep_info.get("sweep_low") or px * 0.98)
        sweep_high = float(sweep_info.get("sweep_high") or px * 1.02)

        buffer = 0.003
        if is_long:
            entry = min(
                px,
                (prev_low + sweep_low) * 0.5
                if prev_low > sweep_low
                else px * 0.995,
            )
            sl = max(
                sweep_low * (1.0 - buffer),
                entry * (1.0 - self.max_stop_pct / 100.0),
            )
            risk_dist = max(entry - sl, entry * 0.008)
            tp1 = entry + risk_dist * 1.0
            tp2 = entry + risk_dist * 1.75
            tp3 = entry + risk_dist * 2.5
        else:
            entry = max(
                px,
                (prev_high + sweep_high) * 0.5
                if sweep_high > prev_high
                else px * 1.005,
            )
            sl = min(
                sweep_high * (1.0 + buffer),
                entry * (1.0 + self.max_stop_pct / 100.0),
            )
            risk_dist = max(sl - entry, entry * 0.008)
            tp1 = entry - risk_dist * 1.0
            tp2 = entry - risk_dist * 1.75
            tp3 = entry - risk_dist * 2.5

        risk_pct = (risk_dist / max(entry, 1e-12)) * 100.0
        rr3 = abs(tp3 - entry) / max(risk_dist, 1e-12)

        if risk_pct > self.max_stop_pct:
            rejects.append(f"الوقف أعلى من الحد ({risk_pct:.2f}%)")
        if score < self.min_score:
            rejects.append(f"النتيجة أقل من الحد ({score}/{self.min_score})")

        band = entry * 0.002
        chg_24h_str = f"{change_24h_pct:+.2f}%" if change_24h_pct is not None else "N/A"
        liq_m_str = (
            f"${liq_usd / 1_000_000:.2f}M" if liq_usd >= 1_000_000 else f"${liq_usd:,.0f}"
        )

        return {
            "direction": direction,
            "score": min(100, max(0, int(score))),
            "setup_type": "GANAAS-SWEEP-RETEST",
            "signal_label": self._signal_label(direction, int(score)),
            "entry_low": round(max(entry - band, 1e-12), 10),
            "entry_high": round(entry + band, 10),
            "entry_price": round(entry, 10),
            "poc_price": round(entry, 10),
            "mtf_aligned_count": 2 if has_sweep else 0,
            "mtf_summary": (
                f"RETEST_SWEEP | RVOL:{rvol:.2f}x | 1h:{htf_bias}({htf_move:+.2f}%) | "
                f"24h:{chg_24h_str} | {session_info.get('code')}"
            ),
            "entry_status": "SWEEP_RETEST_LIMIT",
            "alignment_status": "ALIGNED" if has_sweep else "PARTIAL",
            "stop_loss": round(max(sl, 1e-12), 10),
            "tp1": round(max(tp1, 1e-12), 10),
            "tp2": round(max(tp2, 1e-12), 10),
            "tp3": round(max(tp3, 1e-12), 10),
            "tp4": round(max(tp3, 1e-12), 10),
            "final_target": round(max(tp3, 1e-12), 10),
            "rr_ratio_num": round(rr3, 2),
            "rr_ratio": f"1 : {rr3:.2f}",
            "risk_pct": round(risk_pct, 2),
            "window_candles": 96,
            "window_hours": 24.0,
            "leverage_range": "3x - 5x",
            "zone_source": "SWEEP_RETEST_15M",
            "trend_counter": False,
            "filter_path": f"SWEEP_RETEST[{direction}|RVOL:{rvol:.2f}|Score:{int(score)}]",
            "chase_reasons": rejects,
            "reasons": reasons + [f"السيولة اللحظية: {liq_m_str}"],
            "breakdown": {
                "Sweep_Detected": 100 if has_sweep else 0,
                "RVOL": rvol,
                "Liquidity_USD": round(liq_usd, 2),
                "Volume_24h_USD": round(float(volume_24h_usd or 0.0), 2),
                "OrderBook_Depth": depth,
                "Session_Timing": 100 if session_info.get("active") else 40,
                "Risk_Reward": int(min(100, rr3 * 40)),
            },
        }

    def _quality_tier(self, score: int) -> str:
        if score >= 85:
            return "STRONG"
        if score >= 75:
            return "GOOD"
        if score >= self.min_score:
            return "MODERATE"
        return "WEAK"

    def calculate_risk_management(
        self,
        entry_price,
        stop_loss,
        risk_pct=None,
        regime="GANAAS - SWEEP-RETEST",
        halve_size=False,
    ) -> Dict[str, Any]:
        entry = max(float(entry_price or 0), 1e-12)
        sl = float(stop_loss or entry * 0.95)
        dist = abs(entry - sl)
        actual_risk_pct = (dist / entry) * 100.0
        req = self.default_risk_pct if risk_pct is None else float(risk_pct)
        if req > 1:
            req /= 100.0
        effective = min(max(req, 0.001), self.max_risk_cap_pct)
        if halve_size:
            effective *= 0.5
        risk_cash = self.capital * effective
        drag = self.fee_rate * 2 + self.slippage_rate + self.funding_buffer_rate
        units = risk_cash / max(dist + entry * drag, 1e-12)
        return {
            "capital": self.capital,
            "effective_risk_budget_pct": round(effective * 100, 2),
            "risk_cash": round(risk_cash, 2),
            "risk_pct": round(actual_risk_pct, 2),
            "position_size_units": round(units, 6),
            "suggested_leverage": "3x - 5x",
            "estimated_cost_drag_pct": round(drag * 100, 3),
        }

    def evaluate_open_position(
        self,
        direction,
        entry_price,
        stop_loss,
        take_profits,
        current_price,
        candles_15m=None,
    ) -> Dict[str, Any]:
        side = str(direction or "LONG").upper()
        entry, sl, cur = (
            float(entry_price or 0),
            float(stop_loss or 0),
            float(current_price or 0),
        )
        tps = list(take_profits or [])
        tp1 = float(tps[0]) if len(tps) > 0 and tps[0] is not None else 0.0
        tp2 = float(tps[1]) if len(tps) > 1 and tps[1] is not None else 0.0
        tp3 = float(tps[2]) if len(tps) > 2 and tps[2] is not None else 0.0
        hold = {"action": "HOLD", "new_stop_loss": sl, "r_result": 0.0, "message": ""}
        if entry <= 0 or cur <= 0:
            return hold
        risk = max(abs(entry - sl), entry * 0.001)

        if side == "LONG":
            r = (cur - entry) / risk
            if sl > 0 and cur <= sl:
                is_be = sl >= entry * 0.999
                return {
                    "action": "STOP_HIT",
                    "new_stop_loss": sl,
                    "r_result": round(max((sl - entry) / risk, 0.0), 2) if is_be else -1.0,
                    "message": "🔒 تم إغلاق الصفقة عند وقف التعادل (0.0R+)." if is_be else "❌ تم ضرب وقف الخسارة وإغلاق الصفقة.",
                }
            if tp3 > 0 and cur >= tp3:
                return {
                    "action": "TP3_REACHED",
                    "new_stop_loss": max(sl, tp2 or tp1 or entry),
                    "r_result": round(r, 2),
                    "message": "🚀 تحقق TP3.",
                }
            if tp2 > 0 and cur >= tp2:
                return {
                    "action": "TP2_REACHED",
                    "new_stop_loss": max(sl, tp1 or entry),
                    "r_result": round(r, 2),
                    "message": "🥇 تحقق TP2 — أمّن جزءاً من الربح.",
                }
            if tp1 > 0 and cur >= tp1:
                return {
                    "action": "TP1_REACHED",
                    "new_stop_loss": max(sl, entry),
                    "r_result": round(r, 2),
                    "message": "🏆 تحقق TP1 — انقل الوقف إلى التعادل.",
                }
        else:
            r = (entry - cur) / risk
            if sl > 0 and cur >= sl:
                is_be = sl <= entry * 1.001
                return {
                    "action": "STOP_HIT",
                    "new_stop_loss": sl,
                    "r_result": round(max((entry - sl) / risk, 0.0), 2) if is_be else -1.0,
                    "message": "🔒 تم إغلاق الصفقة عند وقف التعادل (0.0R+)." if is_be else "❌ تم ضرب وقف الخسارة وإغلاق الصفقة.",
                }
            if tp3 > 0 and cur <= tp3:
                return {
                    "action": "TP3_REACHED",
                    "new_stop_loss": min(sl, tp2 or tp1 or entry),
                    "r_result": round(r, 2),
                    "message": "🚀 تحقق TP3.",
                }
            if tp2 > 0 and cur <= tp2:
                return {
                    "action": "TP2_REACHED",
                    "new_stop_loss": min(sl, tp1 or entry),
                    "r_result": round(r, 2),
                    "message": "🥇 تحقق TP2 — أمّن جزءاً من الربح.",
                }
            if tp1 > 0 and cur <= tp1:
                return {
                    "action": "TP1_REACHED",
                    "new_stop_loss": min(sl, entry) if sl else entry,
                    "r_result": round(r, 2),
                    "message": "🏆 تحقق TP1 — انقل الوقف إلى التعادل.",
                }
        return hold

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
        raw_15m = self.prepare_dataframe(ohlcv_15m)
        closed_15m = self._closed_df(raw_15m)

        if len(closed_15m) < 22:
            return (
                "WAIT",
                0.0,
                {
                    "direction": "WAIT",
                    "score": 0,
                    "reason": "WAIT — NO TRADE (بيانات فريم 15m غير كافية لاكتشاف سحب السيولة)",
                    "details": {
                        "quality": "WEAK",
                        "regime": "GANAAS - SWEEP-RETEST",
                        "best_candidate": "SWEEP-WAIT",
                        "diagnostics": {},
                    },
                },
            )

        live_px = (
            float(raw_15m["close"].iloc[-1])
            if not raw_15m.empty
            else float(closed_15m["close"].iloc[-1])
        )
        session_info = self.get_session_status()
        depth_info = self._analyze_order_book_and_depth(order_book, live_px)
        obi_val = depth_info.get("obi")
        obi_lbl = depth_info.get("summary") or "OB:UNAVAILABLE"
        sweep_info = self._detect_liquidity_sweep(closed_15m, lookback=20)
        df_1h = self.prepare_dataframe(ohlcv_1h)
        htf_info = self._htf_bias_metrics(df_1h, live_price=live_px)

        long_res = self._evaluate_sweep_direction(
            "LONG",
            sweep_info,
            live_px,
            session_info,
            htf_info=htf_info,
            change_24h_pct=change_24h_pct,
            obi_val=obi_val,
            depth_info=depth_info,
            volume_24h_usd=volume_24h_usd,
            funding_rate=funding_rate,
        )
        short_res = self._evaluate_sweep_direction(
            "SHORT",
            sweep_info,
            live_px,
            session_info,
            htf_info=htf_info,
            change_24h_pct=change_24h_pct,
            obi_val=obi_val,
            depth_info=depth_info,
            volume_24h_usd=volume_24h_usd,
            funding_rate=funding_rate,
        )

        candidates = [long_res, short_res]
        qualified = [
            x for x in candidates if x["score"] >= self.min_score and not x["chase_reasons"]
        ]
        best = (
            max(qualified, key=lambda x: x["score"])
            if qualified
            else max(candidates, key=lambda x: x["score"])
        )

        chosen, score = best["direction"], int(best["score"])
        tier = self._quality_tier(score)
        is_crypto = str(asset_type or "crypto").lower() == "crypto"
        accepted = is_crypto and best in qualified

        risk = self.calculate_risk_management(
            best["entry_price"],
            best["stop_loss"],
            self.default_risk_pct,
            "GANAAS - SWEEP-RETEST",
            False,
        )

        regime_str = f"{session_info.get('name')} | {best['mtf_summary']}"
        layer_intel_summary = (
            f"{obi_lbl} | 24h:{f'{change_24h_pct:+.2f}%' if change_24h_pct is not None else 'N/A'} | "
            f"Liq:${sweep_info.get('instant_liquidity_usd', 0.0):,.0f}"
        )

        details = {
            "quality": tier,
            "signal_label": best["signal_label"],
            "setup_type": best["setup_type"],
            "timeframe": "15m + 1h (GANAAS - SWEEP-RETEST)",
            "entry_low": best["entry_low"],
            "entry_high": best["entry_high"],
            "entry_status": best["entry_status"],
            "alignment_status": best["alignment_status"],
            "tf_alignment": best["mtf_summary"],
            "regime": regime_str,
            "layer_intel": layer_intel_summary,
            "volume_label": f"15m RVOL {sweep_info.get('rvol', 0.0):.2f}x",
            "liquidity_zone_desc": "20-Candle Sweep Retest",
            "poc_price": best["poc_price"],
            "mtf_aligned_count": best["mtf_aligned_count"],
            "mtf_summary": best["mtf_summary"],
            "suggested_leverage": best["leverage_range"],
            "effective_risk_budget_pct": risk["effective_risk_budget_pct"],
            "position_size_units": risk["position_size_units"],
            "risk_pct": best["risk_pct"],
            "rvol": sweep_info.get("rvol", 0.0),
            "adx": 0.0,
            "reasons": best["reasons"],
            "confirmation_evidence": " | ".join(best["reasons"][:5]),
            "best_candidate": f"SWEEP-RETEST-{chosen} ({score}%)",
            "filter_path": best["filter_path"],
            "tp4": best["tp4"],
            "final_target": best["final_target"],
            "rr_ratio": best["rr_ratio"],
            "invalidation_level": best["stop_loss"],
            "window_candles": best["window_candles"],
            "window_hours": best["window_hours"],
            "time_window": "24h max / خروج عند فتور الزخم وخروج السيولة",
            "score_breakdown": best["breakdown"],
            "market_cap_status": self.market_cap_status,
            "oi_status": self.oi_status,
            "whale_status": self.whale_status,
            "spot_vs_futures_status": self.spot_vs_futures_status,
            "news_filter": self.news_filter_status,
            "diagnostics": {
                "long_score": long_res["score"],
                "short_score": short_res["score"],
                "long_rejections": long_res["chase_reasons"],
                "short_rejections": short_res["chase_reasons"],
            },
        }

        if accepted:
            reason = (
                f"{best['signal_label']} ({score}%) | RR:{best['rr_ratio']} | Risk:{best['risk_pct']:.2f}%"
            )
            payload = {
                "signal_id": uuid.uuid4().hex[:16],
                "direction": chosen,
                "score": score,
                "setup_type": best["setup_type"],
                "signal_label": best["signal_label"],
                "timeframe": "15m + 1h (GANAAS - SWEEP-RETEST)",
                "entry_low": best["entry_low"],
                "entry_high": best["entry_high"],
                "entry_price": best["entry_price"],
                "poc_price": best["poc_price"],
                "mtf_aligned_count": best["mtf_aligned_count"],
                "mtf_summary": best["mtf_summary"],
                "entry_status": best["entry_status"],
                "alignment_status": best["alignment_status"],
                "stop_loss": best["stop_loss"],
                "take_profits": [best["tp1"], best["tp2"], best["tp3"], best["tp4"]],
                "tp4": best["tp4"],
                "final_target": best["final_target"],
                "rr_ratio": best["rr_ratio"],
                "window_candles": best["window_candles"],
                "window_hours": best["window_hours"],
                "leverage_range": best["leverage_range"],
                "invalidation_level": best["stop_loss"],
                "signal_expiry": "24h max / خروج عند فتور الزخم وخروج السيولة",
                "zone_source": best["zone_source"],
                "filter_path": best["filter_path"],
                "reasons": best["reasons"],
                "reason": reason,
                "details": details,
            }
            return chosen, live_px, payload

        block = (
            " | ".join(best["chase_reasons"])
            if best["chase_reasons"]
            else f"Score {score}/100 below {self.min_score}"
        )
        wait = {
            "direction": "WAIT",
            "score": score,
            "setup_type": best["setup_type"],
            "signal_label": best["signal_label"],
            "timeframe": "15m + 1h (GANAAS - SWEEP-RETEST)",
            "entry_low": best["entry_low"],
            "entry_high": best["entry_high"],
            "entry_price": best["entry_price"],
            "stop_loss": best["stop_loss"],
            "take_profits": [best["tp1"], best["tp2"], best["tp3"], best["tp4"]],
            "rr_ratio": best["rr_ratio"],
            "window_candles": best["window_candles"],
            "window_hours": best["window_hours"],
            "leverage_range": best["leverage_range"],
            "reasons": best["reasons"],
            "reason": f"WAIT — NO TRADE ({block} | {regime_str})",
            "details": details,
        }
        return "WAIT", live_px, wait
