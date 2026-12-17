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
    GANAAS - HC Engine (15m Momentum + 1H/4H & BTC Context, Session, Liquidity Flow & R:R):
    - Evaluates 15m momentum & extension, 1H & 4H trends, BTC context, 24h price change,
      trading session, momentum score, liquidity flow (داخلة / خارجة), and instant liquidity ($).
    - Builds entry zone, swing/volatility-aware stop-loss, 3 progressive targets (~1:2.5 R:R),
      and monitors open positions for TP/SL, breakeven accuracy, or momentum fade.
    """

    def __init__(
        self,
        capital: float = 10000.0,
        risk_per_trade: float = 0.015,
        min_score: int = 75,
        max_stop_pct: float = 9.5,
        auto_min_score: int = 75,
        max_auto_risk_pct: float = 2.0,
        allow_counter_trend: bool = False,
        min_adx: float = 18.0,
        min_rvol: float = 1.15,
        max_24h_chase_pct: float = 80.0,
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
        self.auto_min_score = min(max(int(auto_min_score or 75), 50), 95)
        self.max_stop_pct = min(max(float(max_stop_pct or 9.5), 0.5), 35.0)
        self.allow_counter_trend = bool(allow_counter_trend)
        self.min_adx = max(float(min_adx or 18.0), 0.0)
        self.min_rvol = max(float(min_rvol or 1.15), 0.3)
        self.max_24h_chase_pct = max(float(max_24h_chase_pct or 80.0), 15.0)

        self.min_funding_rate = -0.0015
        self.max_funding_rate = 0.0015
        self.fee_rate = 0.0006
        self.slippage_rate = 0.0005
        self.funding_buffer_rate = 0.0004

        self.market_cap_status = "UNAVAILABLE (No verified live Market Cap feed)"
        self.oi_status = "UNAVAILABLE (No verified live Open Interest feed)"
        self.whale_status = "UNAVAILABLE (No verified live Whale on-chain feed)"
        self.spot_vs_futures_status = "UNAVAILABLE (No verified live Spot vs Futures feed)"
        self.news_filter_status = "UNAVAILABLE (No verified live news feed configured)"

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

    def calculate_ema(self, series: pd.Series, period: int) -> pd.Series:
        p = max(int(period or 1), 1)
        return (
            pd.to_numeric(series, errors="coerce")
            .astype(float)
            .ewm(span=p, adjust=False, min_periods=1)
            .mean()
        )

    def _htf_bias(self, df_htf: pd.DataFrame) -> str:
        """Determines higher-timeframe trend ('BULL', 'BEAR', 'NEUTRAL') from closed candles."""
        closed = self._closed_df(df_htf)
        if len(closed) < 15:
            return "NEUTRAL"
        c = closed["close"].astype(float)
        ema20 = float(self.calculate_ema(c, 20).iloc[-1])
        ema50 = float(self.calculate_ema(c, 50).iloc[-1]) if len(c) >= 50 else ema20
        px = float(c.iloc[-1])
        if px > ema20 and ema20 >= ema50:
            return "BULL"
        if px < ema20 and ema20 <= ema50:
            return "BEAR"
        return "NEUTRAL"

    def _order_book_imbalance(
        self, order_book: Optional[Dict[str, Any]]
    ) -> Tuple[Optional[float], str]:
        try:
            if not isinstance(order_book, dict):
                return None, "UNAVAILABLE"
            bids = order_book.get("bids") or []
            asks = order_book.get("asks") or []
            bid_vol = sum(
                float(x[1] or 0.0)
                for x in bids[:15]
                if isinstance(x, (list, tuple)) and len(x) >= 2
            )
            ask_vol = sum(
                float(x[1] or 0.0)
                for x in asks[:15]
                if isinstance(x, (list, tuple)) and len(x) >= 2
            )
            tot = bid_vol + ask_vol
            if tot <= 0:
                return None, "UNAVAILABLE"
            imb = (bid_vol - ask_vol) / tot
            return round(imb, 2), f"OBI:{imb:+.2f}"
        except Exception:
            return None, "UNAVAILABLE"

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
        cur_high = max(float(h[-1]), px, cur_open)
        cur_low = min(float(l[-1]), px, cur_open)
        rng = max(cur_high - cur_low, 1e-12)
        delta_ratio = float((px - cur_open) / rng)

        upper_wick_ratio = float((cur_high - max(px, cur_open)) / rng)
        lower_wick_ratio = float((min(px, cur_open) - cur_low) / rng)

        start_i = max(0, len(c) - 4)
        candle_usd = v[start_i:] * c[start_i:]
        recent_quote_vol = float(np.sum(candle_usd))

        sw_start = max(0, len(l) - 12)
        swing_low = float(np.min(l[sw_start:]))
        swing_high = float(np.max(h[sw_start:]))

        ema20_15m = float(self.calculate_ema(pd.Series(c), 20).iloc[-1])
        ema_dist_pct = ((px - ema20_15m) / max(ema20_15m, 1e-12)) * 100.0

        return {
            "price": px,
            "frame_move_pct": round(frame_move_pct, 2),
            "bull_candles_4": bull_candles_4,
            "bear_candles_4": bear_candles_4,
            "rvol": round(rvol, 2),
            "delta_ratio": round(delta_ratio, 2),
            "upper_wick_ratio": round(upper_wick_ratio, 2),
            "lower_wick_ratio": round(lower_wick_ratio, 2),
            "instant_liquidity_usd": round(recent_quote_vol, 2),
            "swing_low": swing_low,
            "swing_high": swing_high,
            "ema_dist_pct": round(ema_dist_pct, 2),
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
        h1_bias: str = "NEUTRAL",
        h4_bias: str = "NEUTRAL",
        btc_bullish: Optional[bool] = None,
        change_24h_pct: Optional[float] = None,
        obi_val: Optional[float] = None,
        funding_rate: Optional[float] = None,
    ) -> Dict[str, Any]:
        is_long = direction == "LONG"
        px = max(float(m15_metrics.get("price") or 0.0), 1e-12)
        frame_move = float(m15_metrics.get("frame_move_pct") or 0.0)
        bull_4 = int(m15_metrics.get("bull_candles_4") or 0)
        bear_4 = int(m15_metrics.get("bear_candles_4") or 0)
        rvol = float(m15_metrics.get("rvol") or 0.0)
        delta_ratio = float(m15_metrics.get("delta_ratio") or 0.0)
        upper_wick = float(m15_metrics.get("upper_wick_ratio") or 0.0)
        lower_wick = float(m15_metrics.get("lower_wick_ratio") or 0.0)
        liq_usd = float(m15_metrics.get("instant_liquidity_usd") or 0.0)
        swing_low = float(m15_metrics.get("swing_low") or px * 0.96)
        swing_high = float(m15_metrics.get("swing_high") or px * 1.04)
        ema_dist_pct = float(m15_metrics.get("ema_dist_pct") or 0.0)

        reasons: List[str] = []
        rejects: List[str] = []

        aligned_move = (frame_move > 0.6) if is_long else (frame_move < -0.6)
        consistent_candles = (bull_4 >= 3) if is_long else (bear_4 >= 3)

        h1_aligned = (is_long and h1_bias == "BULL") or ((not is_long) and h1_bias == "BEAR")
        h1_opposed = (is_long and h1_bias == "BEAR") or ((not is_long) and h1_bias == "BULL")

        h4_aligned = (is_long and h4_bias == "BULL") or ((not is_long) and h4_bias == "BEAR")
        h4_opposed = (is_long and h4_bias == "BEAR") or ((not is_long) and h4_bias == "BULL")

        btc_aligned = (btc_bullish is True and is_long) or (
            btc_bullish is False and (not is_long)
        )
        btc_opposed = (btc_bullish is False and is_long) or (
            btc_bullish is True and (not is_long)
        )

        if aligned_move and consistent_candles:
            trend_pts = "5 / 5"
            trend_score = 22
        elif aligned_move or consistent_candles:
            trend_pts = "5 / 3"
            trend_score = 13
        else:
            trend_pts = "5 / 1"
            trend_score = 5
            rejects.append("اتجاه/زخم الفريم 15m غير مكتمل أو غير مستقر")

        if h4_aligned:
            trend_score = min(30, trend_score + 6)
            reasons.append(f"توافق مع إطار 4 ساعات (4H: {h4_bias})")
        elif h4_opposed:
            trend_score = max(0, trend_score - 10)
            if not self.allow_counter_trend:
                rejects.append(f"مخالفة لاتجاه 4 ساعات الرئيسي (4H: {h4_bias})")

        if h1_aligned:
            trend_score = min(30, trend_score + 4)
            reasons.append(f"توافق مع فريم الساعة (1H: {h1_bias})")
        elif h1_opposed:
            trend_score = max(0, trend_score - 6)
            if not self.allow_counter_trend:
                rejects.append(f"مخالفة لاتجاه فريم الساعة (1H: {h1_bias})")

        if btc_bullish is not None:
            if btc_aligned:
                reasons.append("اتجاه BTC داعم للصفقة")
            elif btc_opposed:
                rejects.append("اتجاه BTC معاكس للصفقة")

        if is_long and ema_dist_pct > 3.8:
            rejects.append(f"السعر ممتد أعلى EMA20 على 15m ({ema_dist_pct:+.2f}%)")
        if (not is_long) and ema_dist_pct < -3.8:
            rejects.append(f"السعر ممتد أسفل EMA20 على 15m ({ema_dist_pct:+.2f}%)")

        if is_long and upper_wick > 0.55 and delta_ratio < 0.15:
            rejects.append("ذيل علوي طويل يوضح ضغط بيع/رفض سعري")
        if (not is_long) and lower_wick > 0.55 and delta_ratio > -0.15:
            rejects.append("ذيل سفلي طويل يوضح ارتداد/رفض هبوطي")

        mom_pct = min(
            100,
            int(
                round(
                    min(abs(frame_move) * 8.5 + max(rvol, 0.4) * 32.0, 100.0)
                )
            ),
        )
        if mom_pct >= 75:
            mom_pts = "5 / 5"
            mom_score = 25
        elif mom_pct >= 45:
            mom_pts = "5 / 3"
            mom_score = 15
        else:
            mom_pts = "5 / 1"
            mom_score = 6

        timing_pts = session_info.get("timing_pts", "3 / 1")
        timing_score = 15 if session_info.get("active") else 4

        liq_pct = min(100, int(round(max(rvol, 0.25) * 62)))
        liq_inflow = (
            (
                is_long
                and (
                    delta_ratio > 0.12
                    or (obi_val is not None and obi_val > 0.05)
                )
            )
            or (
                (not is_long)
                and (
                    delta_ratio < -0.12
                    or (obi_val is not None and obi_val < -0.05)
                )
            )
        )
        liq_dir_txt = "داخلة" if liq_inflow else "خارجة / ضعيفة"
        liq_score = (18 if liq_inflow else 5) + (12 if rvol >= self.min_rvol else 4)

        score = min(100, max(0, 10 + trend_score + mom_score + timing_score + liq_score))

        reasons.append(f"صعود/زخم الفريم (15m): {frame_move:+.2f}%")
        if change_24h_pct is not None:
            reasons.append(f"تغير 24h: {change_24h_pct:+.2f}%")
            if is_long and change_24h_pct > self.max_24h_chase_pct:
                rejects.append(
                    f"ارتفاع 24h مرتفع ({change_24h_pct:+.2f}%) — قد تكون الحركة الكبيرة حدثت بالفعل"
                )
        reasons.append(f"نقاط الترند: {trend_pts} | نقاط الزخم: {mom_pts} | نقاط التوقيت: {timing_pts}")
        reasons.append(f"الجلسة: {session_info.get('name')} ({session_info.get('note')})")

        if rvol < self.min_rvol:
            reasons.append("ملاحظة: حجم التداول/السيولة أقل من المتوسط المعتاد")
        if not liq_inflow:
            rejects.append("السيولة ليست داخلة بوضوح في اتجاه الصفقة")

        if funding_rate is not None:
            fr = float(funding_rate)
            if is_long and fr > self.max_funding_rate:
                rejects.append("Funding مرتفع ضد صفقة LONG")
            if (not is_long) and fr < self.min_funding_rate:
                rejects.append("Funding سلبي بشدة ضد صفقة SHORT")

        entry = px
        base_sl_pct = min(max(abs(frame_move) * 0.45 + 2.5, 2.2), self.max_stop_pct)

        if is_long:
            swing_sl = swing_low * 0.998 if swing_low < entry else entry * (1.0 - base_sl_pct / 100.0)
            swing_dist_pct = ((entry - swing_sl) / max(entry, 1e-12)) * 100.0
            sl_pct = min(max(base_sl_pct, min(swing_dist_pct, self.max_stop_pct)), self.max_stop_pct)
            sl = entry * (1.0 - sl_pct / 100.0)
            risk_dist = max(entry - sl, entry * 0.004)
            tp1 = entry + risk_dist * 1.0
            tp2 = entry + risk_dist * 1.75
            tp3 = entry + risk_dist * 2.5
        else:
            swing_sl = swing_high * 1.002 if swing_high > entry else entry * (1.0 + base_sl_pct / 100.0)
            swing_dist_pct = ((swing_sl - entry) / max(entry, 1e-12)) * 100.0
            sl_pct = min(max(base_sl_pct, min(swing_dist_pct, self.max_stop_pct)), self.max_stop_pct)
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

        aligned_count = (
            (1 if aligned_move else 0)
            + (1 if h1_aligned else 0)
            + (1 if h4_aligned else 0)
            + (1 if btc_aligned else 0)
        )

        return {
            "direction": direction,
            "score": score,
            "setup_type": "GANAAS-HC",
            "signal_label": self._signal_label(direction, score),
            "entry_low": round(max(entry - band, 1e-12), 10),
            "entry_high": round(entry + band, 10),
            "entry_price": round(entry, 10),
            "poc_price": round(entry, 10),
            "mtf_aligned_count": max(1, aligned_count),
            "mtf_summary": (
                f"15m:{frame_move:+.2f}% | 1H:{h1_bias} | 4H:{h4_bias} | 24h:{chg_24h_str} | "
                f"زخم:{mom_pct}% | سيولة:{liq_pct}% ({liq_dir_txt}) | {session_info.get('code')}"
            ),
            "entry_status": "GANAAS_HC_LIVE",
            "alignment_status": "ALIGNED" if (h1_aligned and h4_aligned) else ("PARTIAL" if (h1_aligned or h4_aligned) else "NEUTRAL"),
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
            "zone_source": "GANAAS_HC_15M_1H_4H",
            "trend_counter": h1_opposed or h4_opposed or btc_opposed,
            "filter_path": f"GANAAS_HC[{direction}|1H:{h1_bias}|4H:{h4_bias}|Score:{score}|Liq:{liq_m_str}]",
            "chase_reasons": rejects,
            "reasons": reasons
            + [
                f"السيولة اللحظية: {liq_m_str} ({liq_dir_txt})",
                "مدة الصفقة: 24 ساعة كحد أقصى، أو تنتهي عند فتور الزخم وخروج السيولة، أيهما أولاً",
            ],
            "breakdown": {
                "Momentum_15m_24h": mom_pct,
                "Liquidity_Flow": liq_pct,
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
                moved_up = sl >= entry * 0.999
                adj_r = round(max((sl - entry) / risk, 0.0), 2) if moved_up else -1.0
                msg = (
                    "🔒 تم إغلاق الصفقة عند وقف التعادل/التأمين (0.0R+)."
                    if moved_up
                    else "❌ تم ضرب وقف الخسارة وإغلاق الصفقة."
                )
                return {
                    "action": "STOP_HIT",
                    "new_stop_loss": sl,
                    "r_result": adj_r,
                    "message": msg,
                }
            if tp3 > 0 and cur >= tp3:
                return {
                    "action": "TP3_REACHED",
                    "new_stop_loss": max(sl, tp1 or entry),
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
            df_m15 = self._closed_df(self.prepare_dataframe(candles_15m))
            if r >= 0.8 and len(df_m15) >= 3:
                c3 = df_m15["close"].iloc[-3:].to_numpy()
                o3 = df_m15["open"].iloc[-3:].to_numpy()
                if int(np.sum(c3 < o3)) >= 3:
                    return {
                        "action": "MOMENTUM_FADE",
                        "new_stop_loss": max(sl, entry),
                        "r_result": round(r, 2),
                        "message": "⚠️ فتور زخم صاعد (3 شموع هابطة متتالية) — فكّر في تأمين الربح.",
                    }
        else:
            r = (entry - cur) / risk
            if sl > 0 and cur >= sl:
                moved_down = sl <= entry * 1.001
                adj_r = round(max((entry - sl) / risk, 0.0), 2) if moved_down else -1.0
                msg = (
                    "🔒 تم إغلاق الصفقة عند وقف التعادل/التأمين (0.0R+)."
                    if moved_down
                    else "❌ تم ضرب وقف الخسارة وإغلاق الصفقة."
                )
                return {
                    "action": "STOP_HIT",
                    "new_stop_loss": sl,
                    "r_result": adj_r,
                    "message": msg,
                }
            if tp3 > 0 and cur <= tp3:
                return {
                    "action": "TP3_REACHED",
                    "new_stop_loss": min(sl, tp1 or entry),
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
            df_m15 = self._closed_df(self.prepare_dataframe(candles_15m))
            if r >= 0.8 and len(df_m15) >= 3:
                c3 = df_m15["close"].iloc[-3:].to_numpy()
                o3 = df_m15["open"].iloc[-3:].to_numpy()
                if int(np.sum(c3 > o3)) >= 3:
                    return {
                        "action": "MOMENTUM_FADE",
                        "new_stop_loss": min(sl, entry) if sl else entry,
                        "r_result": round(r, 2),
                        "message": "⚠️ فتور زخم هابط (3 شموع صاعدة متتالية) — فكّر في تأمين الربح.",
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
        obi_val, obi_lbl = self._order_book_imbalance(order_book)
        m15_metrics = self._m15_momentum_metrics(base_df, live_price=live_px)
        h1_bias = self._htf_bias(self.prepare_dataframe(ohlcv_1h))
        h4_bias = self._htf_bias(self.prepare_dataframe(ohlcv_4h))

        long_res = self._evaluate_momentum_direction(
            "LONG",
            m15_metrics,
            session_info,
            h1_bias=h1_bias,
            h4_bias=h4_bias,
            btc_bullish=btc_bullish,
            change_24h_pct=change_24h_pct,
            obi_val=obi_val,
            funding_rate=funding_rate,
        )
        short_res = self._evaluate_momentum_direction(
            "SHORT",
            m15_metrics,
            session_info,
            h1_bias=h1_bias,
            h4_bias=h4_bias,
            btc_bullish=btc_bullish,
            change_24h_pct=change_24h_pct,
            obi_val=obi_val,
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
            f"{obi_lbl} | 1H:{h1_bias} | 4H:{h4_bias} | "
            f"24h:{f'{change_24h_pct:+.2f}%' if change_24h_pct is not None else 'N/A'} | "
            f"Liq:${m15_metrics.get('instant_liquidity_usd', 0.0):,.0f}"
        )

        details = {
            "quality": tier,
            "signal_label": best["signal_label"],
            "setup_type": best["setup_type"],
            "timeframe": "15m + 1H + 4H (GANAAS - HC)",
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
                "timeframe": "15m + 1H + 4H (GANAAS - HC)",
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
            "timeframe": "15m + 1H + 4H (GANAAS - HC)",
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
