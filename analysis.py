Import datetime
import logging
import math
import uuid
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

logger = logging.getLogger("GanaasHcEngine")


class StrategyEngine:
    """
    GANAAS - HC Swing Engine (1D Trend + 4H Close Confirmation + 1H Shift & Zones + 15m Retest & BOS/CHoCH):
    - 1D: General market trend & daily key levels context.
    - 4H: Breakout/rejection confirmed by closed candle (avoids mid-candle wick traps).
    - 1H: Trend / shift confirmation, close breakout/rejection, and zone touch count.
    - 15m: Entry refinement after BOS or CHoCH + retest, impulse guard, liquidity floor,
      wide-stop penalty, dynamic chase-liquidity gate, and stop-loss beyond liquidity sweep.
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
        require_4h_close_confirm: bool = True,
        require_retest_and_structure: bool = True,
        max_extension_from_close_pct: float = 10.0,
        min_liquidity_usd: float = 50000.0,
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
        self.min_adx = max(float(min_adx or 0.0), 0.0)
        self.min_rvol = max(float(min_rvol or 1.15), 0.3)
        self.max_24h_chase_pct = max(float(max_24h_chase_pct or 80.0), 15.0)
        self.require_4h_close_confirm = bool(require_4h_close_confirm)
        self.require_retest_and_structure = bool(require_retest_and_structure)
        self.max_extension_from_close_pct = max(
            float(max_extension_from_close_pct or 10.0), 1.0
        )
        self.min_liquidity_usd = max(float(min_liquidity_usd or 50000.0), 0.0)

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

    def calculate_atr_pct(self, df: pd.DataFrame, period: int = 14) -> float:
        try:
            if df is None or len(df) < 3:
                return 1.5
            high = df["high"].astype(float)
            low = df["low"].astype(float)
            close = df["close"].astype(float)
            tr = pd.concat(
                [
                    high - low,
                    (high - close.shift(1)).abs(),
                    (low - close.shift(1)).abs(),
                ],
                axis=1,
            ).max(axis=1)
            atr = float(tr.rolling(min(period, len(tr)), min_periods=1).mean().iloc[-1])
            px = max(float(close.iloc[-1]), 1e-12)
            return round(max((atr / px) * 100.0, 0.2), 2)
        except Exception:
            return 1.5

    def calculate_adx(self, df: pd.DataFrame, period: int = 14) -> float:
        try:
            if df is None or len(df) < period + 2:
                return 0.0
            high = df["high"].astype(float)
            low = df["low"].astype(float)
            close = df["close"].astype(float)

            plus_dm = high.diff().clip(lower=0.0)
            minus_dm = (-low.diff()).clip(lower=0.0)

            plus_dm = np.where(plus_dm > minus_dm, plus_dm, 0.0)
            minus_dm = np.where(minus_dm > plus_dm, minus_dm, 0.0)

            tr1 = high - low
            tr2 = (high - close.shift(1)).abs()
            tr3 = (low - close.shift(1)).abs()
            tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1).replace(0.0, np.nan)

            atr = tr.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
            plus_di = 100.0 * (
                pd.Series(plus_dm, index=df.index)
                .ewm(alpha=1.0 / period, adjust=False, min_periods=period)
                .mean()
                / atr
            )
            minus_di = 100.0 * (
                pd.Series(minus_dm, index=df.index)
                .ewm(alpha=1.0 / period, adjust=False, min_periods=period)
                .mean()
                / atr
            )

            dx = (
                (plus_di - minus_di).abs()
                / (plus_di + minus_di).replace(0.0, np.nan)
            ) * 100.0
            adx_val = dx.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean().iloc[-1]
            return round(float(adx_val), 2) if math.isfinite(float(adx_val)) else 0.0
        except Exception:
            return 0.0

    def _htf_bias(self, df_htf: pd.DataFrame, min_bars: int = 15) -> str:
        closed = self._closed_df(df_htf)
        if len(closed) < min_bars:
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

    def _evaluate_daily_key_levels(
        self, df_1d: pd.DataFrame, direction: str, ref_price: float
    ) -> Dict[str, Any]:
        is_long = direction == "LONG"
        closed_1d = self._closed_df(df_1d)
        px = max(float(ref_price or 0.0), 1e-12)
        if len(closed_1d) < 5:
            return {
                "daily_high": None,
                "daily_low": None,
                "key_level_bonus": 0,
                "key_level_reject": None,
                "key_level_reason": None,
            }

        h = closed_1d["high"].astype(float).to_numpy()
        l = closed_1d["low"].astype(float).to_numpy()
        c = closed_1d["close"].astype(float).to_numpy()

        lookback = min(len(closed_1d) - 1, 20)
        daily_high = (
            float(np.max(h[-(lookback + 1) : -1])) if lookback >= 1 else float(h[-1])
        )
        daily_low = (
            float(np.min(l[-(lookback + 1) : -1])) if lookback >= 1 else float(l[-1])
        )
        last_d_close = float(c[-1])

        bonus = 0
        reject = None
        reason = None

        if is_long:
            dist_to_res_pct = ((daily_high - px) / max(px, 1e-12)) * 100.0
            dist_to_sup_pct = ((px - daily_low) / max(daily_low, 1e-12)) * 100.0
            if last_d_close > daily_high * 0.998:
                bonus = 5
                reason = f"اختراق/إغلاق يومي فوق مستوى {daily_high:.6f}"
            elif 0.0 <= dist_to_res_pct <= 1.8:
                reject = f"قرب مقاومة يومية ({daily_high:.6f}) بدون اختراق مؤكد"
            elif dist_to_sup_pct <= 3.5:
                bonus = 3
                reason = f"قرب منطقة دعم/تجميع يومية ({daily_low:.6f})"
        else:
            dist_to_sup_pct = ((px - daily_low) / max(px, 1e-12)) * 100.0
            dist_to_res_pct = ((daily_high - px) / max(daily_high, 1e-12)) * 100.0
            if last_d_close < daily_low * 1.002:
                bonus = 5
                reason = f"كسر/إغلاق يومي أسفل مستوى {daily_low:.6f}"
            elif 0.0 <= dist_to_sup_pct <= 1.8:
                reject = f"قرب دعم يومي ({daily_low:.6f}) بدون كسر مؤكد"
            elif dist_to_res_pct <= 3.5:
                bonus = 3
                reason = f"قرب منطقة مقاومة/توزيع يومية ({daily_high:.6f})"

        return {
            "daily_high": round(daily_high, 10),
            "daily_low": round(daily_low, 10),
            "key_level_bonus": bonus,
            "key_level_reject": reject,
            "key_level_reason": reason,
        }

    def _evaluate_1h_zone_touches(
        self, df_1h: pd.DataFrame, direction: str, ref_price: float
    ) -> Dict[str, Any]:
        is_long = direction == "LONG"
        closed_1h = self._closed_df(df_1h)
        px = max(float(ref_price or 0.0), 1e-12)
        if len(closed_1h) < 10:
            return {
                "h1_zone_state": "NONE",
                "h1_touches": 0,
                "h1_bonus": 0,
                "h1_warning": None,
                "h1_reason": None,
            }

        h = closed_1h["high"].astype(float).to_numpy()
        l = closed_1h["low"].astype(float).to_numpy()
        c = closed_1h["close"].astype(float).to_numpy()

        win = min(len(closed_1h) - 1, 36)
        zone_high = float(np.max(h[-(win + 1) : -1]))
        zone_low = float(np.min(l[-(win + 1) : -1]))
        last_close = float(c[-1])
        tol = 0.008

        if is_long:
            res_touches = int(np.sum(h[-(win + 1) : -1] >= zone_high * (1.0 - tol)))
            sup_touches = int(np.sum(l[-(win + 1) : -1] <= zone_low * (1.0 + tol)))
            if last_close > zone_high:
                state = "H1_BREAKOUT_CLOSE"
                touches = res_touches
                bonus = 4 if touches <= 5 else 1
                reason = f"إغلاق 1H فوق مقاومة ({zone_high:.6f}) | لمسات: {touches}"
                warn = "منطقة مقاومة 1H مستنزفة بكثرة لمسات" if touches >= 6 else None
            elif px <= zone_low * (1.0 + tol * 1.5) and last_close >= zone_low * 0.996:
                state = "H1_SUPPORT_ZONE"
                touches = sup_touches
                bonus = 3 if 2 <= touches <= 5 else 0
                reason = f"وصول لدعم 1H ({zone_low:.6f}) | لمسات: {touches}"
                warn = "كثرة لمسات دعم 1H ترفع خطر الكسر" if touches >= 6 else None
            else:
                state = "NONE"
                touches = max(res_touches, sup_touches)
                bonus = 0
                reason = None
                warn = None
        else:
            sup_touches = int(np.sum(l[-(win + 1) : -1] <= zone_low * (1.0 + tol)))
            res_touches = int(np.sum(h[-(win + 1) : -1] >= zone_high * (1.0 - tol)))
            if last_close < zone_low:
                state = "H1_BREAKDOWN_CLOSE"
                touches = sup_touches
                bonus = 4 if touches <= 5 else 1
                reason = f"إغلاق 1H أسفل دعم ({zone_low:.6f}) | لمسات: {touches}"
                warn = "منطقة دعم 1H مستنزفة بكثرة لمسات" if touches >= 6 else None
            elif px >= zone_high * (1.0 - tol * 1.5) and last_close <= zone_high * 1.004:
                state = "H1_RESISTANCE_ZONE"
                touches = res_touches
                bonus = 3 if 2 <= touches <= 5 else 0
                reason = f"وصول لمقاومة 1H ({zone_high:.6f}) | لمسات: {touches}"
                warn = "كثرة لمسات مقاومة 1H ترفع خطر الاختراق" if touches >= 6 else None
            else:
                state = "NONE"
                touches = max(res_touches, sup_touches)
                bonus = 0
                reason = None
                warn = None

        return {
            "h1_zone_state": state,
            "h1_touches": touches,
            "h1_bonus": bonus,
            "h1_warning": warn,
            "h1_reason": reason,
        }

    def _evaluate_4h_confirmation(
        self, df_4h: pd.DataFrame, direction: str, live_price: float = 0.0
    ) -> Dict[str, Any]:
        is_long = direction == "LONG"
        closed_4h = self._closed_df(df_4h)
        raw_4h = df_4h if df_4h is not None else pd.DataFrame()

        if len(closed_4h) < 6:
            return {
                "h4_bias": "NEUTRAL",
                "h4_closed_confirmed": False,
                "h4_sweep_detected": False,
                "retest_level": None,
                "retest_ready": False,
                "sweep_stop_level": None,
                "h4_note": "بيانات 4H المغلقة غير كافية لتأكيد الإغلاق",
            }

        h4_bias = self._htf_bias(df_4h, min_bars=12)
        c = closed_4h["close"].astype(float).to_numpy()
        h = closed_4h["high"].astype(float).to_numpy()
        l = closed_4h["low"].astype(float).to_numpy()

        last_close = float(c[-1])
        prev_close = float(c[-2]) if len(c) >= 2 else last_close
        px = float(live_price) if float(live_price or 0.0) > 0 else last_close

        lookback = min(len(closed_4h) - 1, 10)
        ref_high = float(np.max(h[-(lookback + 1) : -1])) if lookback >= 1 else float(h[-1])
        ref_low = float(np.min(l[-(lookback + 1) : -1])) if lookback >= 1 else float(l[-1])

        sweep_low = float(np.min(l[-4:]))
        sweep_high = float(np.max(h[-4:]))

        if is_long:
            closed_breakout = last_close > ref_high
            sweep_detected = bool(np.any(l[-4:] < ref_low) and last_close > ref_low)
            retest_level = ref_high if closed_breakout else (ref_low if sweep_detected else ref_high)
            dist_to_retest_pct = ((px - retest_level) / max(retest_level, 1e-12)) * 100.0
            retest_ready = bool(
                (closed_breakout or sweep_detected)
                and px >= retest_level * 0.992
                and abs(dist_to_retest_pct) <= 4.5
            )
            confirmed = bool(closed_breakout or (sweep_detected and prev_close <= ref_low * 1.005))
            sweep_stop = min(sweep_low, ref_low) if sweep_detected else sweep_low
            note = (
                f"إغلاق 4H مؤكد أعلى {ref_high:.6f} (يبعد {dist_to_retest_pct:+.2f}% عن الاختراق)"
                if closed_breakout
                else (
                    f"سحب سيولة سفلي على 4H وإغلاق أعلى {ref_low:.6f}"
                    if sweep_detected
                    else f"بانتظار إغلاق 4H مؤكد فوق {ref_high:.6f}"
                )
            )
        else:
            closed_breakdown = last_close < ref_low
            sweep_detected = bool(np.any(h[-4:] > ref_high) and last_close < ref_high)
            retest_level = ref_low if closed_breakdown else (ref_high if sweep_detected else ref_low)
            dist_to_retest_pct = ((px - retest_level) / max(retest_level, 1e-12)) * 100.0
            retest_ready = bool(
                (closed_breakdown or sweep_detected)
                and px <= retest_level * 1.008
                and abs(dist_to_retest_pct) <= 4.5
            )
            confirmed = bool(closed_breakdown or (sweep_detected and prev_close >= ref_high * 0.995))
            sweep_stop = max(sweep_high, ref_high) if sweep_detected else sweep_high
            note = (
                f"إغلاق 4H مؤكد أسفل {ref_low:.6f} (يبعد {dist_to_retest_pct:+.2f}% عن الكسر)"
                if closed_breakdown
                else (
                    f"سحب سيولة علوي على 4H وإغلاق أسفل {ref_high:.6f}"
                    if sweep_detected
                    else f"بانتظار إغلاق 4H مؤكد تحت {ref_low:.6f}"
                )
            )

        forming_opposed = False
        if len(raw_4h) > len(closed_4h):
            cur_4h_open = float(raw_4h["open"].iloc[-1])
            cur_4h_px = float(raw_4h["close"].iloc[-1])
            if is_long and cur_4h_px < cur_4h_open * 0.994:
                forming_opposed = True
            elif (not is_long) and cur_4h_px > cur_4h_open * 1.006:
                forming_opposed = True

        return {
            "h4_bias": h4_bias,
            "h4_closed_confirmed": confirmed and (not forming_opposed),
            "h4_sweep_detected": sweep_detected,
            "retest_level": round(retest_level, 10) if retest_level else None,
            "retest_ready": retest_ready and (not forming_opposed),
            "sweep_stop_level": round(sweep_stop, 10) if sweep_stop else None,
            "h4_note": note,
        }

    def _evaluate_15m_structure_and_retest(
        self, df_15m: pd.DataFrame, direction: str, retest_level: Optional[float] = None
    ) -> Dict[str, Any]:
        is_long = direction == "LONG"
        closed = self._closed_df(df_15m) if len(df_15m) >= 9 else df_15m
        if closed is None or len(closed) < 8:
            return {
                "structure_signal": "NONE",
                "structure_confirmed": False,
                "retest_confirmed": False,
                "recent_swing_low": None,
                "recent_swing_high": None,
                "note": "بيانات 15m غير كافية لتأكيد BOS/CHoCH",
            }

        c = closed["close"].astype(float).to_numpy()
        h = closed["high"].astype(float).to_numpy()
        l = closed["low"].astype(float).to_numpy()
        o = closed["open"].astype(float).to_numpy()

        prev_swing_high = float(np.max(h[-8:-2]))
        prev_swing_low = float(np.min(l[-8:-2]))
        recent_swing_low = float(np.min(l[-6:]))
        recent_swing_high = float(np.max(h[-6:]))

        last_c = float(c[-1])
        prev_c = float(c[-2])
        last_o = float(o[-1])
        last_l = float(l[-1])
        last_h = float(h[-1])

        bos_bull = last_c > prev_swing_high and prev_c <= prev_swing_high
        choch_bull = (
            last_c > float(np.max(h[-5:-1]))
            and float(np.min(l[-5:-2])) <= float(np.min(l[-8:-5]))
            and last_c > last_o
        )

        bos_bear = last_c < prev_swing_low and prev_c >= prev_swing_low
        choch_bear = (
            last_c < float(np.min(l[-5:-1]))
            and float(np.max(h[-5:-2])) >= float(np.max(h[-8:-5]))
            and last_c < last_o
        )

        if is_long:
            struct_type = "BOS" if bos_bull else ("CHoCH" if choch_bull else "NONE")
            struct_ok = bos_bull or choch_bull or (last_c > prev_swing_high and last_c > last_o)
            ref_lvl = float(retest_level) if retest_level else prev_swing_high
            retest_ok = bool(
                (min(last_l, float(np.min(l[-3:]))) <= ref_lvl * 1.008 and last_c >= ref_lvl * 0.994)
                or (last_l <= recent_swing_low * 1.005 and last_c > last_o)
            )
        else:
            struct_type = "BOS" if bos_bear else ("CHoCH" if choch_bear else "NONE")
            struct_ok = bos_bear or choch_bear or (last_c < prev_swing_low and last_c < last_o)
            ref_lvl = float(retest_level) if retest_level else prev_swing_low
            retest_ok = bool(
                (max(last_h, float(np.max(h[-3:]))) >= ref_lvl * 0.992 and last_c <= ref_lvl * 1.006)
                or (last_h >= recent_swing_high * 0.995 and last_c < last_o)
            )

        return {
            "structure_signal": struct_type,
            "structure_confirmed": struct_ok,
            "retest_confirmed": retest_ok,
            "recent_swing_low": recent_swing_low,
            "recent_swing_high": recent_swing_high,
            "note": (
                f"15m {struct_type if struct_type != 'NONE' else 'هيكل'} مؤكد | "
                f"إعادة اختبار: {'نعم' if retest_ok else 'بانتظارها'}"
            ),
        }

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
        closed_px = float(c[-1])
        px = float(live_price) if float(live_price or 0.0) > 0 else closed_px

        win_start = max(0, len(o) - 4)
        base_open = float(o[win_start]) if float(o[win_start]) > 0 else float(o[-1])
        frame_move_pct = ((closed_px - base_open) / max(base_open, 1e-12)) * 100.0

        last_4_closes = c[max(0, len(c) - 4) :]
        last_4_opens = o[max(0, len(o) - 4) :]
        bull_candles_4 = int(np.sum(last_4_closes > last_4_opens))
        bear_candles_4 = int(np.sum(last_4_closes < last_4_opens))

        avg_v = float(np.mean(v[max(0, len(v) - 21) : -1])) if len(v) > 1 else 0.0
        rvol = float(v[-1] / avg_v) if avg_v > 0 else 1.0

        cur_open = float(o[-1]) if float(o[-1]) > 0 else closed_px
        cur_high = max(float(h[-1]), closed_px, cur_open)
        cur_low = min(float(l[-1]), closed_px, cur_open)
        rng = max(cur_high - cur_low, 1e-12)
        delta_ratio = float((closed_px - cur_open) / rng)

        upper_wick_ratio = float((cur_high - max(closed_px, cur_open)) / rng)
        lower_wick_ratio = float((min(closed_px, cur_open) - cur_low) / rng)

        start_i = max(0, len(c) - 4)
        candle_usd = v[start_i:] * c[start_i:]
        recent_quote_vol = float(np.sum(candle_usd))

        sw_start = max(0, len(l) - 16)
        swing_low = float(np.min(l[sw_start:]))
        swing_high = float(np.max(h[sw_start:]))

        ema20_15m = float(self.calculate_ema(pd.Series(c), 20).iloc[-1])
        ema_dist_pct = ((closed_px - ema20_15m) / max(ema20_15m, 1e-12)) * 100.0
        adx_val = self.calculate_adx(df_m15, period=14)
        atr_pct = self.calculate_atr_pct(df_m15, period=14)
        impulse_spike = bool(rvol >= 3.5 and abs(frame_move_pct) >= 2.5)

        return {
            "price": px,
            "closed_price": closed_px,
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
            "adx": adx_val,
            "atr_pct": atr_pct,
            "impulse_spike": impulse_spike,
        }

    def _signal_label(self, direction: str, score: int, accepted: bool = True) -> str:
        if not accepted:
            return "انتظار - عدم اكتمال شروط الإغلاق/الدخول"
        if direction == "LONG":
            return "GANAAS سوينج شراء قوي 🚀" if score >= 85 else "GANAAS سوينج شراء 🟢"
        if direction == "SHORT":
            return "GANAAS سوينج بيع قوي 🔻" if score >= 85 else "GANAAS سوينج بيع 🔴"
        return "انتظار - عدم اكتمال شروط السوينج والإغلاق"

    def _evaluate_swing_direction(
        self,
        direction: str,
        m15_metrics: Dict[str, Any],
        m15_struct: Dict[str, Any],
        h4_info: Dict[str, Any],
        session_info: Dict[str, Any],
        d1_bias: str = "NEUTRAL",
        h1_bias: str = "NEUTRAL",
        btc_bullish: Optional[bool] = None,
        change_24h_pct: Optional[float] = None,
        obi_val: Optional[float] = None,
        funding_rate: Optional[float] = None,
        oi_change_pct: Optional[float] = None,
    ) -> Dict[str, Any]:
        is_long = direction == "LONG"
        px = max(float(m15_metrics.get("price") or 0.0), 1e-12)
        closed_px = max(float(m15_metrics.get("closed_price") or px), 1e-12)
        frame_move = float(m15_metrics.get("frame_move_pct") or 0.0)
        bull_4 = int(m15_metrics.get("bull_candles_4") or 0)
        bear_4 = int(m15_metrics.get("bear_candles_4") or 0)
        rvol = float(m15_metrics.get("rvol") or 0.0)
        delta_ratio = float(m15_metrics.get("delta_ratio") or 0.0)
        upper_wick = float(m15_metrics.get("upper_wick_ratio") or 0.0)
        lower_wick = float(m15_metrics.get("lower_wick_ratio") or 0.0)
        liq_usd = float(m15_metrics.get("instant_liquidity_usd") or 0.0)
        swing_low = float(m15_metrics.get("swing_low") or closed_px * 0.96)
        swing_high = float(m15_metrics.get("swing_high") or closed_px * 1.04)
        ema_dist_pct = float(m15_metrics.get("ema_dist_pct") or 0.0)
        adx_val = float(m15_metrics.get("adx") or 0.0)
        atr_pct = float(m15_metrics.get("atr_pct") or 1.5)
        impulse_spike = bool(m15_metrics.get("impulse_spike"))

        h4_bias = str(h4_info.get("h4_bias") or "NEUTRAL")
        h4_closed_ok = bool(h4_info.get("h4_closed_confirmed"))
        h4_sweep = bool(h4_info.get("h4_sweep_detected"))
        retest_ready = bool(h4_info.get("retest_ready")) or bool(m15_struct.get("retest_confirmed"))
        struct_ok = bool(m15_struct.get("structure_confirmed"))
        struct_lbl = str(m15_struct.get("structure_signal") or "NONE")
        sweep_stop = h4_info.get("sweep_stop_level")

        reasons: List[str] = []
        rejects: List[str] = []
        penalty_score = 0

        d1_aligned = (is_long and d1_bias == "BULL") or ((not is_long) and d1_bias == "BEAR")
        d1_opposed = (is_long and d1_bias == "BEAR") or ((not is_long) and d1_bias == "BULL")

        h4_aligned = (is_long and h4_bias == "BULL") or ((not is_long) and h4_bias == "BEAR")
        h4_opposed = (is_long and h4_bias == "BEAR") or ((not is_long) and h4_bias == "BULL")
        h4_neutral = h4_bias == "NEUTRAL"

        h1_aligned = (is_long and h1_bias == "BULL") or ((not is_long) and h1_bias == "BEAR")
        h1_opposed = (is_long and h1_bias == "BEAR") or ((not is_long) and h1_bias == "BULL")

        btc_aligned = (btc_bullish is True and is_long) or (
            btc_bullish is False and (not is_long)
        )
        btc_opposed = (btc_bullish is False and is_long) or (
            btc_bullish is True and (not is_long)
        )

        aligned_move = (frame_move > 0.35) if is_long else (frame_move < -0.35)
        consistent_candles = (bull_4 >= 2) if is_long else (bear_4 >= 2)

        trend_score = 8
        if d1_aligned:
            trend_score += 7
            reasons.append(f"الاتجاه العام اليومي داعم (1D: {d1_bias})")
        elif d1_opposed:
            trend_score = max(0, trend_score - 8)
            if not self.allow_counter_trend:
                rejects.append(f"مخالفة الاتجاه العام اليومي (1D: {d1_bias})")
        else:
            penalty_score += 4
            reasons.append("تنبيه: الإطار اليومي محايد (1D: NEUTRAL)")

        if h4_aligned:
            trend_score += 8
            reasons.append(f"توافق إطار 4 ساعات (4H: {h4_bias})")
        elif h4_opposed:
            trend_score = max(0, trend_score - 12)
            if not self.allow_counter_trend:
                rejects.append(f"مخالفة إطار 4 ساعات (4H: {h4_bias})")
        elif h4_neutral:
            penalty_score += 10
            reasons.append("تنبيه: إطار 4 ساعات محايد (4H: NEUTRAL) — خصم نقاط")

        if h1_aligned:
            trend_score += 5
            reasons.append(f"تأكيد الاتجاه على فريم الساعة (1H: {h1_bias})")
        elif h1_opposed:
            trend_score = max(0, trend_score - 7)
            if not self.allow_counter_trend:
                rejects.append(f"مخالفة فريم الساعة (1H: {h1_bias})")

        if self.require_4h_close_confirm:
            if h4_closed_ok:
                reasons.append(str(h4_info.get("h4_note") or "إغلاق 4H مؤكد"))
            else:
                rejects.append(str(h4_info.get("h4_note") or "بانتظار إغلاق شمعة 4H للتأكيد"))

        if self.require_retest_and_structure:
            if retest_ready:
                reasons.append("إعادة اختبار المستوى (Retest) محققة")
            else:
                rejects.append("بانتظار إعادة اختبار المستوى (Retest)")
            if struct_ok:
                reasons.append(f"ظهور {struct_lbl if struct_lbl != 'NONE' else 'BOS/CHoCH'} على 15m")
            else:
                rejects.append("بانتظار ظهور BOS أو CHoCH على 15m")

        if self.min_adx > 0 and adx_val <= 0:
            trend_score = max(0, trend_score - 5)
            rejects.append("تعذر تأكيد ADX على الشموع المغلقة")
        elif self.min_adx > 0 and adx_val < self.min_adx:
            trend_score = max(0, trend_score - 4)
            rejects.append(f"ضعف قوة الاتجاه ADX ({adx_val:.1f} < {self.min_adx:.1f})")

        ext_from_close_pct = ((px - closed_px) / max(closed_px, 1e-12)) * 100.0
        extended_late = False
        if is_long and ext_from_close_pct > self.max_extension_from_close_pct:
            extended_late = True
            rejects.append(
                f"تأخر الدخول: السعر صعد {ext_from_close_pct:+.2f}% عن الشمعة المغلقة (> {self.max_extension_from_close_pct:.1f}%)"
            )
        if (not is_long) and (-ext_from_close_pct) > self.max_extension_from_close_pct:
            extended_late = True
            rejects.append(
                f"تأخر الدخول: السعر هبط {-ext_from_close_pct:+.2f}% عن الشمعة المغلقة (> {self.max_extension_from_close_pct:.1f}%)"
            )

        d1_levels = m15_metrics.get("d1_levels") or {}
        d1_bonus = int(d1_levels.get("key_level_bonus") or 0)
        d1_reject = d1_levels.get("key_level_reject")
        d1_reason = d1_levels.get("key_level_reason")
        if d1_reason:
            reasons.append(str(d1_reason))
        if d1_reject:
            rejects.append(str(d1_reject))

        h1_zones = m15_metrics.get("h1_zones") or {}
        h1_bonus = int(h1_zones.get("h1_bonus") or 0)
        h1_reason = h1_zones.get("h1_reason")
        h1_warn = h1_zones.get("h1_warning")
        if h1_reason:
            reasons.append(str(h1_reason))
        if h1_warn:
            reasons.append(f"تنبيه: {h1_warn}")

        if impulse_spike:
            reasons.append(f"اندفاع/بامب مبكر (IMPULSE_SPIKE): RVOL {rvol:.2f}x")

        if btc_bullish is not None:
            if btc_aligned:
                reasons.append("اتجاه BTC داعم للصفقة")
            elif btc_opposed:
                rejects.append("اتجاه BTC معاكس للصفقة")

        if is_long and ema_dist_pct > 4.2:
            rejects.append(f"السعر ممتد أعلى EMA20 على 15m ({ema_dist_pct:+.2f}%)")
        if (not is_long) and ema_dist_pct < -4.2:
            rejects.append(f"السعر ممتد أسفل EMA20 على 15m ({ema_dist_pct:+.2f}%)")

        if is_long and upper_wick > 0.60 and delta_ratio < 0.10:
            rejects.append("ذيل علوي طويل يوضح ضغط بيع/رفض سعري")
        if (not is_long) and lower_wick > 0.60 and delta_ratio > -0.10:
            rejects.append("ذيل سفلي طويل يوضح ارتداد/رفض هبوطي")

        dir_delta = delta_ratio if is_long else (-delta_ratio)
        delta_bonus = max(-10.0, min(15.0, dir_delta * 20.0))
        mom_pct = min(
            100,
            max(
                0,
                int(
                    round(
                        abs(frame_move) * 10.0
                        + max(rvol - 0.5, 0.0) * 22.0
                        + delta_bonus
                        + (10.0 if (struct_ok and retest_ready) else 0.0)
                    )
                ),
            ),
        )
        if mom_pct >= 75:
            mom_pts = "5 / 5"
            mom_score = 22
        elif mom_pct >= 45:
            mom_pts = "5 / 3"
            mom_score = 13
        else:
            mom_pts = "5 / 1"
            mom_score = 5

        timing_pts = session_info.get("timing_pts", "3 / 1")
        timing_score = 12 if session_info.get("active") else 4

        liq_inflow = (
            (
                is_long
                and (
                    delta_ratio > 0.08
                    or (obi_val is not None and obi_val > 0.05)
                    or h4_sweep
                )
            )
            or (
                (not is_long)
                and (
                    delta_ratio < -0.08
                    or (obi_val is not None and obi_val < -0.05)
                    or h4_sweep
                )
            )
        )
        liq_pct = min(
            100,
            max(
                5,
                int(round(max(rvol, 0.25) * (58 if liq_inflow else 25))),
            ),
        )
        liq_dir_txt = "داخلة / سحب سيولة" if liq_inflow else "خارجة / ضعيفة"
        if liq_inflow:
            liq_score = 18 + (10 if rvol >= self.min_rvol else 3)
        else:
            liq_score = 3 if rvol >= self.min_rvol else 1

        if self.min_liquidity_usd > 0 and liq_usd < self.min_liquidity_usd:
            penalty_score += 14
            rejects.append(
                f"سيولة لحظية ضعيفة (${liq_usd:,.0f} < ${self.min_liquidity_usd:,.0f})"
            )

        if change_24h_pct is not None and is_long and change_24h_pct >= 12.0:
            liq_floor_surge = max(self.min_liquidity_usd * 1.5, 75000.0)
            if liq_usd < liq_floor_surge:
                penalty_score += 8
                rejects.append(
                    f"سيولة محدودة مع قفزة 24h ({change_24h_pct:+.2f}%) — خطر انزلاق سعري"
                )
            if not d1_aligned:
                penalty_score += 6
                reasons.append("تنبيه: صعود 24h قوي بدون دعم الإطار اليومي 1D")

        struct_bonus = (8 if struct_ok else 0) + (7 if retest_ready else 0)

        entry = closed_px
        vol_buffer_pct = min(max(atr_pct * 0.45, 0.45), 2.5)
        buf_mult = vol_buffer_pct / 100.0

        if is_long:
            sweep_ref = float(sweep_stop) if sweep_stop else swing_low
            raw_sl = min(sweep_ref, swing_low) * (1.0 - buf_mult)
            if raw_sl >= entry:
                raw_sl = entry * (1.0 - max(atr_pct * 1.5, 2.5) / 100.0)
            sl_pct = min(
                max(((entry - raw_sl) / max(entry, 1e-12)) * 100.0, 1.2),
                self.max_stop_pct,
            )
            sl = entry * (1.0 - sl_pct / 100.0)
            risk_dist = max(entry - sl, entry * 0.004)
            tp1 = entry + risk_dist * 1.0
            tp2 = entry + risk_dist * 1.75
            tp3 = entry + risk_dist * 2.5
            tp4 = entry + risk_dist * 3.25
        else:
            sweep_ref = float(sweep_stop) if sweep_stop else swing_high
            raw_sl = max(sweep_ref, swing_high) * (1.0 + buf_mult)
            if raw_sl <= entry:
                raw_sl = entry * (1.0 + max(atr_pct * 1.5, 2.5) / 100.0)
            sl_pct = min(
                max(((raw_sl - entry) / max(entry, 1e-12)) * 100.0, 1.2),
                self.max_stop_pct,
            )
            sl = entry * (1.0 + sl_pct / 100.0)
            risk_dist = max(sl - entry, entry * 0.004)
            tp1 = entry - risk_dist * 1.0
            tp2 = entry - risk_dist * 1.75
            tp3 = entry - risk_dist * 2.5
            tp4 = entry - risk_dist * 3.25

        risk_pct = (risk_dist / max(entry, 1e-12)) * 100.0
        rr3 = abs(tp3 - entry) / max(risk_dist, 1e-12)

        # تشديد عقوبة الوقف الواسع ورفض التلقائي الحرج (> 7.5%)
        if risk_pct > 6.0:
            stop_pen = int(min(18, round((risk_pct - 6.0) * 4.5)))
            penalty_score += stop_pen
            reasons.append(f"تنبيه: وقف واسع ({risk_pct:.2f}%) — خصم {stop_pen} نقاط")
        if risk_pct > min(self.max_stop_pct * 0.8, 7.5):
            rejects.append(f"الوقف قريب من الحد الأقصى الخطير ({risk_pct:.2f}%)")

        score = min(
            100,
            max(
                0,
                6
                + trend_score
                + mom_score
                + timing_score
                + liq_score
                + struct_bonus
                + d1_bonus
                + h1_bonus
                - penalty_score,
            ),
        )

        trend_pts = (
            "3 / 3"
            if (d1_aligned and h4_aligned and h1_aligned)
            else ("3 / 2" if (h4_aligned and h1_aligned) else "3 / 1")
        )

        reasons.append(
            f"حركة 15m المغلقة: {frame_move:+.2f}% | شموع متوافقة: {bull_4 if is_long else bear_4}/4"
        )
        if change_24h_pct is not None:
            reasons.append(f"تغير 24h: {change_24h_pct:+.2f}%")
            if is_long and change_24h_pct > self.max_24h_chase_pct:
                rejects.append(
                    f"ارتفاع 24h مرتفع ({change_24h_pct:+.2f}%) — تجنب مطاردة القمة"
                )
        reasons.append(
            f"نقاط الترند: {trend_pts} | نقاط الزخم: {mom_pts} | نقاط التوقيت: {timing_pts}"
        )
        reasons.append(f"الجلسة: {session_info.get('name')} ({session_info.get('note')})")

        if not liq_inflow:
            rejects.append("السيولة ليست داخلة بوضوح في اتجاه الصفقة")

        if funding_rate is not None:
            fr = float(funding_rate)
            if is_long and fr > self.max_funding_rate:
                rejects.append("Funding مرتفع ضد صفقة LONG")
            if (not is_long) and fr < self.min_funding_rate:
                rejects.append("Funding سلبي بشدة ضد صفقة SHORT")

        if oi_change_pct is not None:
            reasons.append(f"تغير OI المرجعي: {float(oi_change_pct):+.2f}%")

        if risk_pct > self.max_stop_pct:
            rejects.append(f"الوقف أعلى من الحد ({risk_pct:.2f}% > {self.max_stop_pct:.2f}%)")
        if score < self.min_score:
            rejects.append(f"النتيجة أقل من الحد الأدنى ({score}/{self.min_score})")

        band = entry * 0.0025
        chg_24h_str = f"{change_24h_pct:+.2f}%" if change_24h_pct is not None else "N/A"
        liq_m_str = (
            f"${liq_usd / 1_000_000:.2f}M"
            if liq_usd >= 1_000_000
            else f"${liq_usd:,.0f}"
        )

        aligned_count = (
            (1 if d1_aligned else 0)
            + (1 if h4_aligned else 0)
            + (1 if h1_aligned else 0)
            + (1 if (aligned_move and consistent_candles) else 0)
            + (1 if btc_aligned else 0)
        )

        entry_status = (
            "GANAAS_SWING_EXTENDED_WAIT"
            if extended_late
            else (
                "GANAAS_SWING_CONFIRMED"
                if (h4_closed_ok and struct_ok and retest_ready)
                else "GANAAS_SWING_WATCH"
            )
        )

        return {
            "direction": direction,
            "score": score,
            "setup_type": "GANAAS-HC-SWING",
            "signal_label": self._signal_label(direction, score, accepted=not rejects),
            "entry_low": round(max(entry - band, 1e-12), 10),
            "entry_high": round(entry + band, 10),
            "entry_price": round(entry, 10),
            "poc_price": round(entry, 10),
            "mtf_aligned_count": max(1, aligned_count),
            "mtf_summary": (
                f"1D:{d1_bias} | 4H:{h4_bias} | 1H:{h1_bias} | 15m:{frame_move:+.2f}% | "
                f"24h:{chg_24h_str} | زخم:{mom_pct}% | سيولة:{liq_pct}% ({liq_dir_txt}) | {session_info.get('code')}"
            ),
            "entry_status": entry_status,
            "alignment_status": "ALIGNED" if (d1_aligned and h4_aligned and h1_aligned) else ("PARTIAL" if (h4_aligned or h1_aligned) else "NEUTRAL"),
            "stop_loss": round(max(sl, 1e-12), 10),
            "tp1": round(max(tp1, 1e-12), 10),
            "tp2": round(max(tp2, 1e-12), 10),
            "tp3": round(max(tp3, 1e-12), 10),
            "tp4": round(max(tp4, 1e-12), 10),
            "final_target": round(max(tp4, 1e-12), 10),
            "rr_ratio_num": round(rr3, 2),
            "rr_ratio": f"1 : {rr3:.2f}",
            "risk_pct": round(risk_pct, 2),
            "adx": adx_val,
            "window_candles": 96,
            "window_hours": 24.0,
            "leverage_range": "3x - 5x",
            "zone_source": "GANAAS_SWING_1D_4H_1H_15M",
            "trend_counter": d1_opposed or h4_opposed or h1_opposed or btc_opposed,
            "filter_path": f"GANAAS_SWING[{direction}|1D:{d1_bias}|4H:{h4_bias}|1H:{h1_bias}|Score:{score}|Liq:{liq_m_str}]",
            "chase_reasons": rejects,
            "reasons": reasons
            + [
                f"الوقف خلف سحب السيولة/الذيل مع هامش تذبذب ({vol_buffer_pct:.2f}%)",
                f"السيولة اللحظية: {liq_m_str} ({liq_dir_txt})",
            ],
            "breakdown": {
                "Momentum_15m_24h": mom_pct,
                "Liquidity_Flow": liq_pct,
                "Session_Timing": 100 if session_info.get("active") else 40,
                "Risk_Reward": int(min(100, rr3 * 40)),
                "Daily_Key_Levels": d1_levels,
                "H1_Zone_Touches": h1_zones,
                "Impulse_Spike": impulse_spike,
                "Penalty_Score": penalty_score,
                "Trend_Pts": trend_pts,
                "Momentum_Pts": mom_pts,
                "Timing_Pts": timing_pts,
                "Session_Name": session_info.get("name", ""),
                "Liquidity_USD": round(liq_usd, 2),
                "Liquidity_Dir": liq_dir_txt,
                "Extension_From_Close_Pct": round(ext_from_close_pct, 2),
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
        regime="GANAAS - HC SWING",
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
            if r >= 0.6 and len(df_m15) >= 4:
                v_prev = float(df_m15["volume"].iloc[-4:-1].mean())
                v_last = float(df_m15["volume"].iloc[-1])
                c_last = float(df_m15["close"].iloc[-1])
                o_last = float(df_m15["open"].iloc[-1])
                if c_last < o_last and v_prev > 0 and v_last < v_prev * 0.55:
                    return {
                        "action": "LIQUIDITY_EXIT",
                        "new_stop_loss": max(sl, entry),
                        "r_result": round(r, 2),
                        "message": "💧 خروج/فتور سيولة بعد ربح — يُنصح بتأمين الربح أو الخروج الجزئي.",
                    }
        else:
            r = (entry - cur) / risk
            if sl > 0 and cur >= sl:
                moved_down = sl <= entry * 0.999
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
            if r >= 0.6 and len(df_m15) >= 4:
                v_prev = float(df_m15["volume"].iloc[-4:-1].mean())
                v_last = float(df_m15["volume"].iloc[-1])
                c_last = float(df_m15["close"].iloc[-1])
                o_last = float(df_m15["open"].iloc[-1])
                if c_last > o_last and v_prev > 0 and v_last < v_prev * 0.55:
                    return {
                        "action": "LIQUIDITY_EXIT",
                        "new_stop_loss": min(sl, entry) if sl else entry,
                        "r_result": round(r, 2),
                        "message": "💧 خروج/فتور سيولة بعد ربح — يُنصح بتأمين الربح أو الخروج الجزئي.",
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
        btc_bullish: Optional[bool] = None,
        btc_closes: Optional[List[float]] = None,
        funding_rate: Optional[float] = None,
        oi_change_pct: Optional[float] = None,
        order_book: Optional[Dict[str, Any]] = None,
        change_24h_pct: Optional[float] = None,
    ) -> Tuple[str, float, Dict[str, Any]]:
        raw_15m = self.prepare_dataframe(ohlcv_15m)
        closed_15m = self._closed_df(raw_15m)

        if len(closed_15m) < 8:
            return (
                "WAIT",
                0.0,
                {
                    "direction": "WAIT",
                    "score": 0,
                    "reason": "WAIT — NO TRADE (بانتظار إغلاق شموع 15m كافية)",
                    "details": {
                        "quality": "WEAK",
                        "regime": "GANAAS - HC SWING",
                        "best_candidate": "GANAAS-WAIT",
                        "diagnostics": {},
                    },
                },
            )

        live_px = (
            float(raw_15m["close"].iloc[-1])
            if not raw_15m.empty
            else float(closed_15m["close"].iloc[-1])
        )
        closed_px = float(closed_15m["close"].iloc[-1])
        session_info = self.get_session_status()
        obi_val, obi_lbl = self._order_book_imbalance(order_book)

        m15_metrics = self._m15_momentum_metrics(closed_15m, live_price=closed_px)
        m15_metrics["price"] = live_px
        m15_metrics["closed_price"] = closed_px

        df_1d = self.prepare_dataframe(ohlcv_daily)
        df_4h = self.prepare_dataframe(ohlcv_4h)
        df_1h = self.prepare_dataframe(ohlcv_1h)

        d1_bias = self._htf_bias(df_1d, min_bars=10)
        h1_bias = self._htf_bias(df_1h, min_bars=12)

        long_d1_levels = self._evaluate_daily_key_levels(df_1d, "LONG", closed_px)
        short_d1_levels = self._evaluate_daily_key_levels(df_1d, "SHORT", closed_px)

        long_h1_zones = self._evaluate_1h_zone_touches(df_1h, "LONG", closed_px)
        short_h1_zones = self._evaluate_1h_zone_touches(df_1h, "SHORT", closed_px)

        m15_metrics_long = dict(m15_metrics)
        m15_metrics_long["d1_levels"] = long_d1_levels
        m15_metrics_long["h1_zones"] = long_h1_zones

        m15_metrics_short = dict(m15_metrics)
        m15_metrics_short["d1_levels"] = short_d1_levels
        m15_metrics_short["h1_zones"] = short_h1_zones

        long_4h = self._evaluate_4h_confirmation(df_4h, "LONG", live_price=closed_px)
        short_4h = self._evaluate_4h_confirmation(df_4h, "SHORT", live_price=closed_px)

        long_15m = self._evaluate_15m_structure_and_retest(
            closed_15m, "LONG", retest_level=long_4h.get("retest_level")
        )
        short_15m = self._evaluate_15m_structure_and_retest(
            closed_15m, "SHORT", retest_level=short_4h.get("retest_level")
        )

        long_res = self._evaluate_swing_direction(
            "LONG",
            m15_metrics_long,
            long_15m,
            long_4h,
            session_info,
            d1_bias=d1_bias,
            h1_bias=h1_bias,
            btc_bullish=btc_bullish,
            change_24h_pct=change_24h_pct,
            obi_val=obi_val,
            funding_rate=funding_rate,
            oi_change_pct=oi_change_pct,
        )
        short_res = self._evaluate_swing_direction(
            "SHORT",
            m15_metrics_short,
            short_15m,
            short_4h,
            session_info,
            d1_bias=d1_bias,
            h1_bias=h1_bias,
            btc_bullish=btc_bullish,
            change_24h_pct=change_24h_pct,
            obi_val=obi_val,
            funding_rate=funding_rate,
            oi_change_pct=oi_change_pct,
        )

        candidates = [long_res, short_res]
        qualified = [
            x for x in candidates if x["score"] >= self.min_score and not x["chase_reasons"]
        ]
        if qualified:
            best = max(qualified, key=lambda x: x["score"])
        else:
            if h1_bias == "BULL" and not self.allow_counter_trend:
                best = long_res
            elif h1_bias == "BEAR" and not self.allow_counter_trend:
                best = short_res
            else:
                best = max(candidates, key=lambda x: x["score"])

        chosen, score = best["direction"], int(best["score"])
        tier = self._quality_tier(score)
        is_crypto = str(asset_type or "crypto").lower() == "crypto"
        accepted = is_crypto and best in qualified

        risk = self.calculate_risk_management(
            best["entry_price"],
            best["stop_loss"],
            self.default_risk_pct,
            "GANAAS - HC SWING",
            False,
        )

        regime_str = f"{session_info.get('name')} | {best['mtf_summary']}"
        layer_intel_summary = (
            f"{obi_lbl} | 1D:{d1_bias} | 4H:{long_4h['h4_bias'] if chosen == 'LONG' else short_4h['h4_bias']} | "
            f"1H:{h1_bias} | ADX:{m15_metrics.get('adx', 0.0):.1f} | "
            f"Liq:${m15_metrics.get('instant_liquidity_usd', 0.0):,.0f}"
        )

        details = {
            "quality": tier,
            "signal_label": best["signal_label"] if accepted else "انتظار - عدم اكتمال شروط الإغلاق/الدخول",
            "setup_type": best["setup_type"],
            "timeframe": "1D + 4H + 1H + 15m (GANAAS - HC SWING)",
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
            "adx": m15_metrics.get("adx", 0.0),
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
                "timeframe": "1D + 4H + 1H + 15m (GANAAS - HC SWING)",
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
            "signal_label": "انتظار - عدم اكتمال شروط الإغلاق/الدخول",
            "timeframe": "1D + 4H + 1H + 15m (GANAAS - HC SWING)",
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
