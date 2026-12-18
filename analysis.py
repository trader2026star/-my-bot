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
    GANAAS - HC Swing Engine (1D + 4H + 1H + 15m):
    - 1D: الاتجاه العام والمستويات المحورية.
    - 4H: تأكيد الإغلاق أو سحب السيولة.
    - 1H: تأكيد الاتجاه ولمسات المناطق.
    - 15m: BOS/CHoCH + Retest + فلاتر السيولة والوقف قبل القصّ.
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
            return {"name": "جلسة لندن", "code": "LONDON", "active": True, "timing_pts": "3 / 3", "note": "جلسة لندن نشطة"}
        if 13 <= h < 16:
            return {"name": "تداخل لندن ونيويورك", "code": "LONDON_NY", "active": True, "timing_pts": "3 / 3", "note": "نافذة سيولة عالية (لندن + نيويورك)"}
        if 16 <= h < 22:
            return {"name": "جلسة نيويورك", "code": "NY", "active": True, "timing_pts": "3 / 2", "note": "جلسة نيويورك نشطة"}
        if 22 <= h or h < 2:
            return {"name": "بعد نيويورك - سيولة متراجعة", "code": "POST_NY", "active": False, "timing_pts": "3 / 0", "note": "بعد نيويورك — سيولة أضعف خارج نافذة الافتتاح الرئيسية"}
        return {"name": "جلسة آسيا", "code": "ASIA", "active": True, "timing_pts": "3 / 1", "note": "جلسة آسيا"}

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
                [high - low, (high - close.shift(1)).abs(), (low - close.shift(1)).abs()],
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

            tr = pd.concat(
                [high - low, (high - close.shift(1)).abs(), (low - close.shift(1)).abs()],
                axis=1,
            ).max(axis=1).replace(0.0, np.nan)

            atr = tr.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
            plus_di = 100.0 * (
                pd.Series(plus_dm, index=df.index)
                .ewm(alpha=1.0 / period, adjust=False, min_periods=period)
                .mean()
                / atr
            )
            minus_di = 100.0 * (
                pd.Series(minus_dm, index=df.
