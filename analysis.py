import datetime
import logging
import math
import uuid
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

logger = logging.getLogger("GanaasHcEngine")


class StrategyEngine:
    """
    GANAAS - HC Expert Engine:
    - Combines 15m momentum/candle structure/volume with 1h higher-timeframe directional context.
    - Reads volume (RVOL + instant/24h quote volume), order book (OBI, spread, walls),
      and cumulative depth chart skew (±1% and ±2%).
    - Enforces minimum liquidity floor, momentum threshold, and session awareness.
    - Guards against chasing overextended 15m/24h moves and computes SL + 3 TPs (~1:2.5 R:R).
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
        min_rvol: float = 1.25,
        max_24h_chase_pct: float = 80.0,
        max_15m_chase_pct: float = 7.5,
        min_liquidity_usd: float = 150000.0,
        min_momentum_pct: int = 45,
        require_trend_alignment: bool = True,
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
        self.min_rvol = max(float(min_rvol or 1.25), 0.3)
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
                "note": "بعد نيويورك — سيولة أضعف خارج نافذة الافتتاح الرئيسية",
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

    def _order_book_imbalance(
        self, order_book: Optional[Dict[str, Any]], mid_price: float = 0.0
    ) -> Tuple[Optional[float], str]:
        try:
            px = float(mid_price or 0.0)
            if px <= 0 and isinstance(order_book, dict):
                bids = order_book.get("bids") or []
                asks = order_book.get("asks") or []
                if bids and asks:
                    px = (float(bids[0][0]) + float(asks[0][0])) / 2.0
            info = self._analyze_order_book_and_depth(order_book, px)
            if not info["available"] or info["obi"] is None:
                return None, "UNAVAILABLE"
            return float(info["obi"]), info["summary"]
        except Exception:
            return None, "UNAVAILABLE"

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

    def _m15_momentum_metrics(
        self, df_m15: pd.DataFrame, live_price: float = 0.0
    ) -> Dict[str, Any]:
        h, l, c, o, v = [
            df_m15[x].astype(float).to_numpy()
            for x in ("high", "low", "close", "open", "volume")
        ]
        px = float(live_price) if float(live_price or 0.0) > 0 else float(c[-1])

        win_start = max(0, len(o) - 4)
        base_open = float(o[win_start]) if float(o[win_start]) > 0 else float(o[-1])
        frame_move_pct = ((px - base_open) / max(base_open, 1e-12)) * 100.0

        last_4_closes = c[max(0, len(c) - 4) :]
        last_4_opens = o[max(0, len(o) - 4) :]
        bull_candles_4 = int(np.sum(last_4_closes > last_4_opens))
        bear_candles_4 = int(np.sum(last_4_closes < last_4_opens))

        avg_v = float(np.mean(v[max(0, len(v) - 21) : -1])) if len(v) > 1 else 0.0
        rvol = float(v[-1] / avg_v) if avg_v > 0 else 1.0

        cur_open = float(o[-1]) if float(o[-1]) > 0 else px
        rng = max(float(h[-1] - l[-1]), 1e-12)
        delta_ratio = float((px - cur_open) / rng)
        candle_push = float((px - cur_open) / max(cur_open, 1e-12)) * 100.0

        recent_quote_vol = float(np.sum(v[max(0, len(v) - 4) :]) * px)

        return {
            "price": px,
            "frame_move_pct": round(frame_move_pct, 2),
            "candle_push_pct": round(candle_push, 2),
            "bull_candles_4": bull_candles_4,
            "bear_candles_4": bear_candles_4,
            "rvol": round(rvol, 2),
            "delta_ratio": round(delta_ratio, 2),
            "instant_liquidity_usd": round(recent_quote_vol, 2),
        }

    def _signal_label(self, direction: str, score: int) -> str:
        if direction == "LONG":
            return "GANAAS شراء قوي 🚀" if score >= 85 else "GANAAS شراء 🟢"
        if direction == "SHORT":
            return "GANAAS بيع قوي 🔻" if score >= 85 else "GANAAS بيع 🔴"
        return "انتظار - عدم اكتمال شروط الزخم والسيولة"

    def _evaluate_momentum_direction(
        self,
        direction: str,
        m15_metrics: Dict[str, Any],
        session_info: Dict[str, Any],
        htf_info: Optional[Dict[str, Any]] = None,
        change_24h_pct: Optional[float] = None,
        obi_val: Optional[float] = None,
        depth_info: Optional[Dict[str, Any]] = None,
        volume_24h_usd: Optional[float] = None,
        funding_rate: Optional[float] = None,
    ) -> Dict[str, Any]:
        is_long = direction == "LONG"
        px = max(float(m15_metrics.get("price") or 0.0), 1e-12)
        frame_move = float(m15_metrics.get("frame_move_pct") or 0.0)
        candle_push = float(m15_metrics.get("candle_push_pct") or 0.0)
        bull_4 = int(m15_metrics.get("bull_candles_4") or 0)
        bear_4 = int(m15_metrics.get("bear_candles_4") or 0)
        rvol = float(m15_metrics.get("rvol") or 0.0)
        delta_ratio = float(m15_metrics.get("delta_ratio") or 0.0)
        liq_usd = float(m15_metrics.get("instant_liquidity_usd") or 0.0)

        depth = depth_info or {}
        depth_available = bool(depth.get("available"))
        spread_pct = depth.get("spread_pct")
        skew_1 = depth.get("depth_skew_1pct")
        skew_2 = depth.get("depth_skew_2pct")
        bid_wall_px = depth.get("bid_wall_price")
        ask_wall_px = depth.get("ask_wall_price")

        htf = htf_info or {
            "available": False,
            "bias": "NEUTRAL",
            "htf_move_pct": 0.0,
            "above_ref": None,
        }
        htf_bias = htf.get("bias", "NEUTRAL")
        htf_move = float(htf.get("htf_move_pct") or 0.0)
        htf_aligned = (is_long and htf_bias == "BULLISH") or (
            (not is_long) and htf_bias == "BEARISH"
        )
        htf_opposed = (is_long and htf_bias == "BEARISH") or (
            (not is_long) and htf_bias == "BULLISH"
        )

        reasons: List[str] = []
        rejects: List[str] = []

        aligned_move = (frame_move > 0.6) if is_long else (frame_move < -0.6)
        consistent_candles = (bull_4 >= 3) if is_long else (bear_4 >= 3)

        if aligned_move and consistent_candles:
            trend_pts = "5 / 5"
            trend_score = 24
        elif aligned_move or consistent_candles:
            trend_pts = "5 / 3"
            trend_score = 15
            if self.require_trend_alignment:
                rejects.append("عدم اكتمال تناسق الشموع والحركة على 15m")
        else:
            trend_pts = "5 / 1"
            trend_score = 5
            rejects.append("اتجاه/زخم الفريم 15m غير مكتمل أو غير مستقر")

        htf_bonus = 0
        if htf.get("available"):
            if htf_aligned:
                htf_bonus = 6
                reasons.append(
                    f"توافق الفريم الأكبر (1h): {htf_bias} ({htf_move:+.2f}%)"
                )
            elif htf_opposed:
                htf_bonus = -10
                reasons.append(
                    f"مخالفة الفريم الأكبر (1h): {htf_bias} ({htf_move:+.2f}%)"
                )
                if not self.allow_counter_trend:
                    rejects.append("الفريم الأكبر (1h) يعاكس اتجاه الصفقة")
            else:
                reasons.append(f"الفريم الأكبر (1h): محايد ({htf_move:+.2f}%)")
                if self.require_trend_alignment:
                    rejects.append("الفريم الأكبر (1h) محايد وليس داعماً")

        mom_pct = min(
            100,
            int(
                round(
                    min(abs(frame_move) * 8.0 + max(rvol, 0.3) * 28.0, 100.0)
                )
            ),
        )
        if mom_pct >= 75:
            mom_pts = "5 / 5"
            mom_score = 22
        elif mom_pct >= 45:
            mom_pts = "5 / 3"
            mom_score = 14
        else:
            mom_pts = "5 / 1"
            mom_score = 6

        if self.min_momentum_pct > 0 and mom_pct < self.min_momentum_pct:
            rejects.append(
                f"الزخم أضعف من الحد المطلوب ({mom_pct}% < {self.min_momentum_pct}%)"
            )

        timing_pts = session_info.get("timing_pts", "3 / 1")
        timing_score = 14 if session_info.get("active") else 4

        if obi_val is not None:
            liq_inflow = (obi_val > 0.03) if is_long else (obi_val < -0.03)
        else:
            if is_long:
                liq_inflow = (frame_move > 0.4) and (
                    candle_push >= -0.15 or delta_ratio >= -0.05
                )
            else:
                liq_inflow = (frame_move < -0.4) and (
                    candle_push <= 0.15 or delta_ratio <= 0.05
                )

        if liq_inflow:
            liq_dir_txt = "داخلة"
            liq_pct = min(100, max(25, int(round(max(rvol, 0.5) * 58))))
            liq_score = 22 if rvol >= self.min_rvol else 15
        else:
            liq_dir_txt = "خارجة / غير مؤكدة"
            liq_pct = min(45, max(10, int(round(max(rvol, 0.2) * 25))))
            liq_score = 4
            rejects.append("السيولة ليست داخلة بوضوح في اتجاه الصفقة")

        depth_bonus = 0
        if depth_available:
            if spread_pct is not None and float(spread_pct) > self.max_spread_pct:
                depth_bonus -= 10
                rejects.append(
                    f"فرق السعر (Spread) واسع ({float(spread_pct):.3f}% > {self.max_spread_pct:.2f}%)"
                )
            if skew_1 is not None and skew_2 is not None:
                s1, s2 = float(skew_1), float(skew_2)
                if is_long:
                    if s1 > 0.05 and s2 > 0.0:
                        depth_bonus += 5
                        reasons.append(f"مخطط العمق داعم للشراء (Depth1%:{s1:+.2f} | Depth2%:{s2:+.2f})")
                    elif s1 < -0.15 and s2 < -0.10:
                        depth_bonus -= 8
                        rejects.append(f"مخطط العمق يعاكس الشراء (Depth1%:{s1:+.2f})")
                else:
                    if s1 < -0.05 and s2 < 0.0:
                        depth_bonus += 5
                        reasons.append(f"مخطط العمق داعم للبيع (Depth1%:{s1:+.2f} | Depth2%:{s2:+.2f})")
                    elif s1 > 0.15 and s2 > 0.10:
                        depth_bonus -= 8
                        rejects.append(f"مخطط العمق يعاكس البيع (Depth1%:{s1:+.2f})")
            if is_long and ask_wall_px is not None:
                dist_wall = ((float(ask_wall_px) - px) / px) * 100.0
                if 0.0 <= dist_wall <= 1.2:
                    reasons.append(f"تنبيه: جدار بيع قريب على مخطط الطلبات ({dist_wall:+.2f}%)")
            if (not is_long) and bid_wall_px is not None:
                dist_wall = ((px - float(bid_wall_px)) / px) * 100.0
                if 0.0 <= dist_wall <= 1.2:
                    reasons.append(f"تنبيه: جدار شراء قريب على مخطط الطلبات ({dist_wall:+.2f}%)")

        liq_penalty = 0
        if self.min_liquidity_usd > 0 and liq_usd < self.min_liquidity_usd:
            liq_penalty = 15
            rejects.append(
                f"السيولة اللحظية أقل من الحد (${liq_usd:,.0f} < ${self.min_liquidity_usd:,.0f})"
            )

        score = min(
            100,
            max(
                0,
                8
                + trend_score
                + htf_bonus
                + mom_score
                + timing_score
                + liq_score
                + depth_bonus
                - liq_penalty,
            ),
        )

        overextended_15m = (is_long and frame_move > self.max_15m_chase_pct) or (
            (not is_long) and frame_move < -self.max_15m_chase_pct
        )
        if overextended_15m:
            score = max(0, score - 12)
            rejects.append(
                f"حركة 15m ممتدة بقوة ({frame_move:+.2f}%) — خطر انعكاس/تصحيح بعد القفزة"
            )

        reasons.append(f"صعود/زخم الفريم (15m): {frame_move:+.2f}% | RVOL: {rvol:.2f}x")
        if volume_24h_usd is not None and float(volume_24h_usd) > 0:
            v24 = float(volume_24h_usd)
            v24_str = f"${v24 / 1_000_000:.2f}M" if v24 >= 1_000_000 else f"${v24:,.0f}"
            reasons.append(f"حجم تداول 24h: {v24_str}")
        if change_24h_pct is not None:
            reasons.append(f"تغير 24h: {change_24h_pct:+.2f}%")
            if is_long and change_24h_pct > self.max_24h_chase_pct:
                rejects.append(
                    f"ارتفاع 24h مرتفع ({change_24h_pct:+.2f}%) — قد تكون الحركة الكبيرة حدثت بالفعل"
                )
        reasons.append(
            f"نقاط الترند: {trend_pts} | نقاط الزخم: {mom_pts} | نقاط التوقيت: {timing_pts}"
        )
        reasons.append(f"الجلسة: {session_info.get('name')} ({session_info.get('note')})")

        if rvol < self.min_rvol:
            reasons.append("ملاحظة: حجم التداول/السيولة أقل من المتوسط المعتاد")
            rejects.append(f"RVOL أقل من الحد ({rvol:.2f} < {self.min_rvol:.2f})")

        if funding_rate is not None:
            fr = float(funding_rate)
            if is_long and fr > self.max_funding_rate:
                rejects.append("Funding مرتفع ضد صفقة LONG")
            if (not is_long) and fr < self.min_funding_rate:
                rejects.append("Funding سلبي بشدة ضد صفقة SHORT")

        entry = px
        sl_pct = min(max(abs(frame_move) * 0.45 + 3.0, 2.5), self.max_stop_pct)
        if is_long:
            sl = entry * (1.0 - sl_pct / 100.0)
            risk_dist = max(entry - sl, entry * 0.004)
            tp1 = entry + risk_dist * 1.0
            tp2 = entry + risk_dist * 1.75
            tp3 = entry + risk_dist * 2.5
        else:
            sl = entry * (1.0 + sl_pct / 100.0)
            risk_dist = max(sl - entry, entry * 0.004)
            tp1 = entry - risk_dist * 1.0
            tp2 = entry - risk_dist * 1.75
            tp3 = entry - risk_dist * 2.5

        risk_pct = (risk_dist / max(entry, 1e-12)) * 100.0
        rr3 = abs(tp3 - entry) / max(risk_dist, 1e-12)

        if risk_pct > self.max_stop_pct:
            rejects.append(f"الوقف أعلى من الحد ({risk_pct:.2f}% > {self.max_stop_pct:.2f}%)")
        if score < self.min_score:
            rejects.append(f"النتيجة أقل من الحد الأدنى ({score}/{self.min_score})")

        band = entry * 0.002
        chg_24h_str = f"{change_24h_pct:+.2f}%" if change_24h_pct is not None else "N/A"
        liq_m_str = (
            f"${liq_usd / 1_000_000:.2f}M"
            if liq_usd >= 1_000_000
            else f"${liq_usd:,.0f}"
        )
        aligned_cnt = (1 if aligned_move else 0) + (1 if htf_aligned else 0)

        return {
            "direction": direction,
            "score": score,
            "setup_type": "GANAAS-HC",
            "signal_label": self._signal_label(direction, score),
            "entry_low": round(max(entry - band, 1e-12), 10),
            "entry_high": round(entry + band, 10),
            "entry_price": round(entry, 10),
            "poc_price": round(entry, 10),
            "mtf_aligned_count": max(1, aligned_cnt),
            "mtf_summary": (
                f"15m:{frame_move:+.2f}% | 1h:{htf_bias}({htf_move:+.2f}%) | "
                f"24h:{chg_24h_str} | زخم:{mom_pct}% | سيولة:{liq_pct}% ({liq_dir_txt}) | {session_info.get('code')}"
            ),
            "entry_status": "GANAAS_HC_LIVE",
            "alignment_status": "ALIGNED" if (aligned_move and htf_aligned) else "PARTIAL",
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
            "zone_source": "GANAAS_HC_15M_1H",
            "trend_counter": htf_opposed,
            "filter_path": f"GANAAS_HC[{direction}|1h:{htf_bias}|Score:{score}|Liq:{liq_m_str}]",
            "chase_reasons": rejects,
            "reasons": reasons
            + [
                f"السيولة اللحظية: {liq_m_str} ({liq_dir_txt})",
                "مدة الصفقة: 24 ساعة كحد أقصى، أو تنتهي عند فتور الزخم وخروج السيولة، أيهما أولاً",
            ],
            "breakdown": {
                "Momentum_15m_24h": mom_pct,
                "Liquidity_Flow": liq_pct,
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
        regime="GANAAS - HC",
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

        if len(closed_15m) < 6 and raw_15m.empty:
            return (
                "WAIT",
                0.0,
                {
                    "direction": "WAIT",
                    "score": 0,
                    "reason": "WAIT — NO TRADE (بيانات فريم 15m غير كافية حالياً)",
                    "details": {
                        "quality": "WEAK",
                        "regime": "GANAAS - HC",
                        "best_candidate": "GANAAS-WAIT",
                        "diagnostics": {},
                    },
                },
            )

        base_df = closed_15m if len(closed_15m) >= 6 else raw_15m
        live_px = (
            float(raw_15m["close"].iloc[-1])
            if not raw_15m.empty
            else float(base_df["close"].iloc[-1])
        )
        session_info = self.get_session_status()
        depth_info = self._analyze_order_book_and_depth(order_book, live_px)
        obi_val = depth_info.get("obi")
        obi_lbl = depth_info.get("summary") or "OB:UNAVAILABLE"
        m15_metrics = self._m15_momentum_metrics(base_df, live_price=live_px)
        df_1h = self.prepare_dataframe(ohlcv_1h)
        htf_info = self._htf_bias_metrics(df_1h, live_price=live_px)

        long_res = self._evaluate_momentum_direction(
            "LONG",
            m15_metrics,
            session_info,
            htf_info=htf_info,
            change_24h_pct=change_24h_pct,
            obi_val=obi_val,
            depth_info=depth_info,
            volume_24h_usd=volume_24h_usd,
            funding_rate=funding_rate,
        )
        short_res = self._evaluate_momentum_direction(
            "SHORT",
            m15_metrics,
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
            "GANAAS - HC",
            False,
        )

        regime_str = f"{session_info.get('name')} | {best['mtf_summary']}"
        layer_intel_summary = (
            f"{obi_lbl} | 24h:{f'{change_24h_pct:+.2f}%' if change_24h_pct is not None else 'N/A'} | "
            f"Liq:${m15_metrics.get('instant_liquidity_usd', 0.0):,.0f}"
        )

        details = {
            "quality": tier,
            "signal_label": best["signal_label"],
            "setup_type": best["setup_type"],
            "timeframe": "15m + 1h (GANAAS - HC)",
            "entry_low": best["entry_low"],
            "entry_high": best["entry_high"],
            "entry_status": best["entry_status"],
            "alignment_status": best["alignment_status"],
            "tf_alignment": best["mtf_summary"],
            "regime": regime_str,
            "layer_intel": layer_intel_summary,
            "volume_label": f"15m RVOL {m15_metrics.get('rvol', 0.0):.2f}x",
            "liquidity_zone_desc": f"15m Move {m15_metrics.get('frame_move_pct', 0.0):+.2f}%",
            "poc_price": best["poc_price"],
            "mtf_aligned_count": best["mtf_aligned_count"],
            "mtf_summary": best["mtf_summary"],
            "suggested_leverage": best["leverage_range"],
            "effective_risk_budget_pct": risk["effective_risk_budget_pct"],
            "position_size_units": risk["position_size_units"],
            "risk_pct": best["risk_pct"],
            "rvol": m15_metrics.get("rvol", 0.0),
            "adx": 0.0,
            "reasons": best["reasons"],
            "confirmation_evidence": " | ".join(best["reasons"][:5]),
            "best_candidate": f"GANAAS-{chosen} ({score}%)",
            "filter_path": best["filter_path"],
            "tp4": best["tp4"],
            "final_target": best["final_target"],
            "rr_ratio": best["rr_ratio"],
            "invalidation_level": best["stop_loss"],
            "window_candles": best["window_candles"],
            "window_hours": best["window_hours"],
            "time_window": "24 ساعة كحد أقصى، أو تنتهي عند فتور الزخم وخروج السيولة، أيهما أولاً",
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
                "timeframe": "15m + 1h (GANAAS - HC)",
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
            "timeframe": "15m + 1h (GANAAS - HC)",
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
