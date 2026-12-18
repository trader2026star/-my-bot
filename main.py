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
    GANAAS - HC Swing Engine (1D Trend + 4H Close Confirmation + 1H Shift + 15m Retest & BOS/CHoCH):
    - 1D: General market trend & daily key levels context.
    - 4H: Breakout/rejection confirmed by closed candle (avoids mid-candle wick traps).
    - 1H: Trend / shift confirmation and retest level context.
    - 15m: Entry refinement after BOS or CHoCH + retest, with stop-loss beyond liquidity sweep
      and volatility-aware buffer.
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
        """Determines higher-timeframe trend ('BULL', 'BEAR', 'NEUTRAL') from closed candles."""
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
        """Evaluates daily support/resistance context from closed 1D candles."""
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
            dist_to_sup_pct = ((px - daily_low) / max(daily_low, 1e-12)) * 100.0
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
            dist_to_retest_pct = abs(px - retest_level) / max(retest_level, 1e-12) * 100.0
            retest_ready = bool(
                (closed_breakout or sweep_detected)
                and px >= retest_level * 0.992
                and dist_to_retest_pct <= 4.5
            )
            confirmed = bool(closed_breakout or (sweep_detected and prev_close <= ref_low * 1.005))
            sweep_stop = min(sweep_low, ref_low) if sweep_detected else sweep_low
            note = (
                f"إغلاق 4H مؤكد أعلى {ref_high:.6f} (إعادة اختبار حول {retest_level:.6f})"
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
            dist_to_retest_pct = abs(px - retest_level) / max(retest_level, 1e-12) * 100.0
            retest_ready = bool(
                (closed_breakdown or sweep_detected)
                and px <= retest_level * 1.008
                and dist_to_retest_pct <= 4.5
            )
            confirmed = bool(closed_breakdown or (sweep_detected and prev_close >= ref_high * 0.995))
            sweep_stop = max(sweep_high, ref_high) if sweep_detected else sweep_high
            note = (
                f"إغلاق 4H مؤكد أسفل {ref_low:.6f} (إعادة اختبار حول {retest_level:.6f})"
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

        h4_bias = str(h4_info.get("h4_bias") or "NEUTRAL")
        h4_closed_ok = bool(h4_info.get("h4_closed_confirmed"))
        h4_sweep = bool(h4_info.get("h4_sweep_detected"))
        retest_ready = bool(h4_info.get("retest_ready")) or bool(m15_struct.get("retest_confirmed"))
        struct_ok = bool(m15_struct.get("structure_confirmed"))
        struct_lbl = str(m15_struct.get("structure_signal") or "NONE")
        sweep_stop = h4_info.get("sweep_stop_level")

        reasons: List[str] = []
        rejects: List[str] = []

        d1_aligned = (is_long and d1_bias == "BULL") or ((not is_long) and d1_bias == "BEAR")
        d1_opposed = (is_long and d1_bias == "BEAR") or ((not is_long) and d1_bias == "BULL")

        h4_aligned = (is_long and h4_bias == "BULL") or ((not is_long) and h4_bias == "BEAR")
        h4_opposed = (is_long and h4_bias == "BEAR") or ((not is_long) and h4_bias == "BULL")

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

        if h4_aligned:
            trend_score += 8
            reasons.append(f"توافق إطار 4 ساعات (4H: {h4_bias})")
        elif h4_opposed:
            trend_score = max(0, trend_score - 12)
            if not self.allow_counter_trend:
                rejects.append(f"مخالفة إطار 4 ساعات (4H: {h4_bias})")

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
            rejects.append("تع
