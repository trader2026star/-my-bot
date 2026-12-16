import datetime
import logging
import math
import uuid
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

logger = logging.getLogger("GanaasMomentumEngine")


class StrategyEngine:
    """
    GANAAS - HC Momentum & Liquidity Flow Engine (15m):
    - Evaluates 15m momentum, 24h price change, trading session (London / NY / Asia),
      volume/liquidity inflow, and order-book imbalance.
    - Computes entry, stop-loss, 3 progressive take-profits (up to ~1:2.5 R:R),
      max 24h window, and early exit warning on momentum/liquidity fade.
    """

    def __init__(
        self,
        capital: float = 10000.0,
        risk_per_trade: float = 0.015,
        min_score: int = 75,
        max_stop_pct: float = 7.5,
        auto_min_score: int = 75,
        max_auto_risk_pct: float = 2.0,
        allow_counter_trend: bool = False,
        min_adx: float = 18.0,
        min_rvol: float = 1.25,
        max_24h_chase_pct: float = 65.0,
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
        self.max_stop_pct = min(max(float(max_stop_pct or 7.5), 0.5), 15.0)
        self.allow_counter_trend = bool(allow_counter_trend)
        self.min_adx = max(float(min_adx or 18.0), 0.0)
        self.min_rvol = max(float(min_rvol or 1.25), 0.5)
        self.max_24h_chase_pct = max(float(max_24h_chase_pct or 65.0), 10.0)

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
            return {"name": "جلسة لندن", "code": "LONDON", "active": True}
        if 13 <= h < 16:
            return {"name": "تداخل لندن ونيويورك", "code": "LONDON_NY", "active": True}
        if 16 <= h < 22:
            return {"name": "جلسة نيويورك", "code": "NY", "active": True}
        if 0 <= h < 7:
            return {"name": "جلسة آسيا", "code": "ASIA", "active": True}
        return {"name": "خارج الجلسات الرئيسية", "code": "OFF_SESSION", "active": False}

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
        base_open = float(o[-1]) if float(o[-1]) > 0 else px
        m15_move_pct = ((px - base_open) / max(base_open, 1e-12)) * 100.0

        lookback_idx = max(0, len(c) - 9)
        ref_close_2h = float(c[lookback_idx])
        m15_2h_pct = ((px - ref_close_2h) / max(ref_close_2h, 1e-12)) * 100.0

        avg_v = float(np.mean(v[max(0, len(v) - 21) : -1])) if len(v) > 1 else 0.0
        rvol = float(v[-1] / avg_v) if avg_v > 0 else 1.0

        rng = max(float(h[-1] - l[-1]), 1e-12)
        delta_ratio = float((px - base_open) / rng)

        # Estimate instant liquidity in USD roughly from recent 15m quote turnover proxy
        recent_quote_vol = float(np.sum(v[max(0, len(v) - 4) :]) * px)

        return {
            "price": px,
            "m15_move_pct": round(m15_move_pct, 2),
            "m15_2h_pct": round(m15_2h_pct, 2),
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
        change_24h_pct: Optional[float] = None,
        obi_val: Optional[float] = None,
        funding_rate: Optional[float] = None,
    ) -> Dict[str, Any]:
        is_long = direction == "LONG"
        px = max(float(m15_metrics.get("price") or 0.0), 1e-12)
        m15_move = float(m15_metrics.get("m15_move_pct") or 0.0)
        m15_2h = float(m15_metrics.get("m15_2h_pct") or 0.0)
        rvol = float(m15_metrics.get("rvol") or 0.0)
        delta_ratio = float(m15_metrics.get("delta_ratio") or 0.0)
        liq_usd = float(m15_metrics.get("instant_liquidity_usd") or 0.0)

        reasons: List[str] = []
        rejects: List[str] = []
        score = 30

        # 1. Session filter
        if session_info.get("active"):
            score += 12
            reasons.append(f"الجلسة: {session_info.get('name')} ✅")
        else:
            reasons.append(f"الجلسة: {session_info.get('name')}")

        # 2. 15m momentum
        aligned_15m = (m15_move > 0.4) if is_long else (m15_move < -0.4)
        if aligned_15m:
            score += 24
            reasons.append(f"صعود/زخم الفريم (15m): {m15_move:+.2f}%")
        else:
            rejects.append("زخم فريم 15m غير داعم للاتجاه")

        # 3. 24h change & anti-chase guard
        if change_24h_pct is not None:
            if is_long:
                if change_24h_pct >= 3.0:
                    score += 14
                    reasons.append(f"تغير 24h صاعد: {change_24h_pct:+.2f}%")
                if change_24h_pct > self.max_24h_chase_pct:
                    rejects.append(
                        f"ارتفاع 24h مرتفع جداً ({change_24h_pct:+.2f}%) - قد تكون الحركة الكبيرة حدثت بالفعل"
                    )
            else:
                if change_24h_pct <= -3.0:
                    score += 14
                    reasons.append(f"تغير 24h هابط: {change_24h_pct:+.2f}%")

        # 4. Liquidity & inflow
        liq_pct = min(100, int(round(max(rvol, 0.3) * 65)))
        mom_pct = min(
            100, int(round(min(abs(m15_move) * 14.0 + max(rvol, 0.5) * 35.0, 100.0)))
        )

        liq_inflow = (
            (is_long and (delta_ratio > 0.15 or (obi_val is not None and obi_val > 0.05)))
            or (
                (not is_long)
                and (delta_ratio < -0.15 or (obi_val is not None and obi_val < -0.05))
            )
        )
        liq_dir_txt = "داخلة" if liq_inflow else "خارجة / غير مؤكدة"

        if rvol >= self.min_rvol:
            score += 12
            reasons.append(f"نسبة السيولة/الحجم: {liq_pct}% (RVOL {rvol:.2f}x)")
        if liq_inflow:
            score += 8
            reasons.append(f"اتجاه السيولة: {liq_dir_txt}")
        else:
            rejects.append("السيولة ليست داخلة بوضوح")

        if abs(m15_2h) >= 1.5 and ((is_long and m15_2h > 0) or ((not is_long) and m15_2h < 0)):
            score += 5
            reasons.append(f"استمرارية زخم ساعتين: {m15_2h:+.2f}%")

        # 5. Entry, Stop Loss, and 3 Targets (up to ~1:2.5 R:R)
        entry = px
        sl_pct = min(max(abs(m15_move) * 0.6 + 2.0, 1.5), self.max_stop_pct)
        if is_long:
            sl = entry * (1.0 - sl_pct / 100.0)
            risk_dist = max(entry - sl, entry * 0.003)
            tp1 = entry + risk_dist * 1.0
            tp2 = entry + risk_dist * 1.75
            tp3 = entry + risk_dist * 2.5
        else:
            sl = entry * (1.0 + sl_pct / 100.0)
            risk_dist = max(sl - entry, entry * 0.003)
            tp1 = entry - risk_dist * 1.0
            tp2 = entry - risk_dist * 1.75
            tp3 = entry - risk_dist * 2.5

        risk_pct = (risk_dist / max(entry, 1e-12)) * 100.0
        rr3 = abs(tp3 - entry) / max(risk_dist, 1e-12)

        if risk_pct > self.max_stop_pct:
            rejects.append(f"الوقف أعلى من الحد المسموح ({risk_pct:.2f}% > {self.max_stop_pct:.2f}%)")

        if funding_rate is not None:
            fr = float(funding_rate)
            if is_long and fr > self.max_funding_rate:
                rejects.append("Funding مرتفع ضد صفقة LONG")
            if (not is_long) and fr < self.min_funding_rate:
                rejects.append("Funding سلبي بشدة ضد صفقة SHORT")

        score = min(max(int(round(score)), 0), 100)
        if score < self.min_score:
            rejects.append(f"النتيجة أقل من الحد الأدنى ({score}/{self.min_score})")

        band = entry * 0.002
        chg_24h_str = f"{change_24h_pct:+.2f}%" if change_24h_pct is not None else "N/A"
        liq_m_str = f"${liq_usd / 1_000_000:.2f}M" if liq_usd >= 1_000_000 else f"${liq_usd:,.0f}"

        return {
            "direction": direction,
            "score": score,
            "setup_type": "GANAAS-HC-15M",
            "signal_label": self._signal_label(direction, score),
            "entry_low": round(max(entry - band, 1e-12), 10),
            "entry_high": round(entry + band, 10),
            "entry_price": round(entry, 10),
            "poc_price": round(entry, 10),
            "mtf_aligned_count": 2 if aligned_15m else 1,
            "mtf_summary": (
                f"15m:{m15_move:+.2f}% | 24h:{chg_24h_str} | "
                f"زخم:{mom_pct}% | سيولة:{liq_pct}% ({liq_dir_txt}) | {session_info.get('code')}"
            ),
            "entry_status": "GANAAS_15M_LIVE",
            "alignment_status": "ALIGNED" if aligned_15m else "NEUTRAL",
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
            "zone_source": "GANAAS_MOMENTUM_15M",
            "trend_counter": False,
            "filter_path": f"GANAAS_HC[{direction}|Score:{score}|Liq:{liq_m_str}]",
            "chase_reasons": rejects,
            "reasons": reasons + [
                f"السيولة اللحظية التقديرية: {liq_m_str} ({liq_dir_txt})",
                "مدة الصفقة: 24 ساعة كحد أقصى، أو الخروج فوراً عند فتور الزخم وخروج السيولة",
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
        regime="GANAAS Momentum",
        halve_size=False,
    ) -> Dict[str, Any]:
        entry = max(float(entry_price or 0), 1e-12)
        sl = float(stop_loss or entry * 0.98)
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
                return {
                    "action": "STOP_HIT",
                    "new_stop_loss": sl,
                    "r_result": -1.0,
                    "message": "❌ تم ضرب وقف الخسارة وإغلاق الصفقة.",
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
        else:
            r = (entry - cur) / risk
            if sl > 0 and cur >= sl:
                return {
                    "action": "STOP_HIT",
                    "new_stop_loss": sl,
                    "r_result": -1.0,
                    "message": "❌ تم ضرب وقف الخسارة وإغلاق الصفقة.",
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

        long_res = self._evaluate_momentum_direction(
            "LONG",
            m15_metrics,
            session_info,
            change_24h_pct=change_24h_pct,
            obi_val=obi_val,
            funding_rate=funding_rate,
        )
        short_res = self._evaluate_momentum_direction(
            "SHORT",
            m15_metrics,
            session_info,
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
            "GANAAS Momentum",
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
            "timeframe": "15m (GANAAS - HC)",
            "entry_low": best["entry_low"],
            "entry_high": best["entry_high"],
            "entry_status": best["entry_status"],
            "alignment_status": best["alignment_status"],
            "tf_alignment": best["mtf_summary"],
            "regime": regime_str,
            "layer_intel": layer_intel_summary,
            "volume_label": f"15m RVOL {m15_metrics.get('rvol', 0.0):.2f}x",
            "liquidity_zone_desc": f"15m Move {m15_metrics.get('m15_move_pct', 0.0):+.2f}%",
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
            "time_window": "24 ساعة كحد أقصى أو عند فتور الزخم وخروج السيولة",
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
                "timeframe": "15m (GANAAS - HC)",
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
                "signal_expiry": "24h max / خروج عند فتور الزخم والسيولة",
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
            "timeframe": "15m (GANAAS - HC)",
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
