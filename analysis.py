from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional
import numpy as np
import pandas as pd


@dataclass
class ScalpingSignal:
    symbol: str
    side: str  # "LONG" or "SHORT"
    timeframe: str
    live_price: float
    close_price: float
    entry_low: float
    entry_high: float
    entry_mid: float
    stop_loss: float
    sl_pct: float
    tp1: float
    tp2: float
    tp3: float
    rr_ratio: float
    score: int
    confluence_met: int
    confluence_total: int
    reasons: List[str]


def _ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False).mean()


def _vwap(df: pd.DataFrame) -> pd.Series:
    typical = (df["high"] + df["low"] + df["close"]) / 3.0
    vol = df["volume"].replace(0, np.nan)
    cum_pv = (typical * df["volume"]).cumsum()
    cum_v = vol.cumsum()
    return (cum_pv / cum_v).bfill().ffill()


def _rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0).rolling(period).mean()
    loss = (-delta.clip(upper=0)).rolling(period).mean()
    rs = gain / loss.replace(0, np.nan)
    return (100 - (100 / (1 + rs))).fillna(50.0)


def _atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    high_low = df["high"] - df["low"]
    high_close = (df["high"] - df["close"].shift(1)).abs()
    low_close = (df["low"] - df["close"].shift(1)).abs()
    tr = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
    return tr.rolling(period).mean().bfill().ffill()


def _bbands(close: pd.Series, period: int = 20, mult: float = 2.0):
    mid = close.rolling(period).mean()
    std = close.rolling(period).std().fillna(0.0)
    upper = mid + mult * std
    lower = mid - mult * std
    return lower, mid, upper


def evaluate_scalping_pro(
    symbol: str,
    df_5m: pd.DataFrame,
    df_htf: Optional[pd.DataFrame] = None,
    live_price: Optional[float] = None,
    min_score: int = 65,
    min_confluence: int = 4,
    min_rr: float = 1.5,
) -> Optional[Dict[str, Any]]:
    """
    Scalping BOT PRO engine:
    - 5M setup with HTF (15M/1H) trend alignment
    - 8-point confluence + 0..100 score
    - Entry zone, SL, TP1/TP2/TP3, and R:R calculation
    """
    if df_5m is None or len(df_5m) < 60:
        return None

    df = df_5m.copy().reset_index(drop=True)
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["open", "high", "low", "close", "volume"])
    if len(df) < 60:
        return None

    close = df["close"]
    high = df["high"]
    low = df["low"]
    vol = df["volume"]

    ema9 = _ema(close, 9)
    ema21 = _ema(close, 21)
    ema50 = _ema(close, 50)
    vwap = _vwap(df)
    rsi = _rsi(close, 14)
    atr = _atr(df, 14)
    bb_low, bb_mid, bb_high = _bbands(close, 20, 2.0)

    macd_line = _ema(close, 12) - _ema(close, 26)
    macd_sig = _ema(macd_line, 9)
    macd_hist = macd_line - macd_sig

    vol_sma = vol.rolling(20).mean().replace(0, np.nan)
    vol_ratio = (vol / vol_sma).fillna(1.0)

    last_close = float(close.iloc[-1])
    cur_price = float(live_price) if live_price and live_price > 0 else last_close
    cur_atr = float(atr.iloc[-1])
    if cur_atr <= 0:
        return None

    # HTF bias
    htf_bias = "NEUTRAL"
    if df_htf is not None and len(df_htf) >= 30:
        h_close = pd.to_numeric(df_htf["close"], errors="coerce").dropna()
        if len(h_close) >= 30:
            h_fast = _ema(h_close, 20).iloc[-1]
            h_slow = _ema(h_close, 50).iloc[-1] if len(h_close) >= 50 else h_close.mean()
            if h_close.iloc[-1] > h_fast and h_fast >= h_slow:
                htf_bias = "LONG"
            elif h_close.iloc[-1] < h_fast and h_fast <= h_slow:
                htf_bias = "SHORT"

    def score_side(side: str) -> tuple[int, int, List[str]]:
        pts = 0.0
        met = 0
        reasons: List[str] = []

        is_long = side == "LONG"

        # 1. EMA stack (9 > 21 > 50 or inverse)
        c1 = (ema9.iloc[-1] > ema21.iloc[-1] > ema50.iloc[-1]) if is_long else (
            ema9.iloc[-1] < ema21.iloc[-1] < ema50.iloc[-1]
        )
        if c1:
            met += 1
            pts += 14
            reasons.append("EMA Stack")

        # 2. Price vs VWAP
        c2 = (last_close > vwap.iloc[-1]) if is_long else (last_close < vwap.iloc[-1])
        if c2:
            met += 1
            pts += 13
            reasons.append("VWAP Bias")

        # 3. HTF alignment
        c3 = htf_bias == side
        if c3:
            met += 1
            pts += 15
            reasons.append("HTF Aligned")

        # 4. RSI momentum zone
        r = float(rsi.iloc[-1])
        c4 = (50 <= r <= 74) if is_long else (26 <= r <= 50)
        if c4:
            met += 1
            pts += 12
            reasons.append(f"RSI {r:.1f}")

        # 5. MACD histogram expansion
        c5 = (macd_hist.iloc[-1] > 0 and macd_hist.iloc[-1] >= macd_hist.iloc[-2]) if is_long else (
            macd_hist.iloc[-1] < 0 and macd_hist.iloc[-1] <= macd_hist.iloc[-2]
        )
        if c5:
            met += 1
            pts += 12
            reasons.append("MACD Momentum")

        # 6. Volume confirmation
        vr = float(vol_ratio.iloc[-1])
        c6 = vr >= 1.35
        if c6:
            met += 1
            pts += 12
            reasons.append(f"Vol {vr:.2f}x")

        # 7. Structure breakout / reclaim (last 12 bars)
        recent_high = float(high.iloc[-13:-1].max())
        recent_low = float(low.iloc[-13:-1].min())
        c7 = (last_close > recent_high * 0.999) if is_long else (last_close < recent_low * 1.001)
        if c7:
            met += 1
            pts += 12
            reasons.append("Structure Break")

        # 8. Bollinger Band room (avoid extreme exhaustion)
        bb_pos = (last_close - bb_low.iloc[-1]) / max(bb_high.iloc[-1] - bb_low.iloc[-1], 1e-12)
        c8 = (0.35 <= bb_pos <= 0.92) if is_long else (0.08 <= bb_pos <= 0.65)
        if c8:
            met += 1
            pts += 10
            reasons.append("BB Room")

        return int(min(100, round(pts))), met, reasons

    long_score, long_met, long_reasons = score_side("LONG")
    short_score, short_met, short_reasons = score_side("SHORT")

    if long_score >= short_score:
        side, score, met, reasons = "LONG", long_score, long_met, long_reasons
    else:
        side, score, met, reasons = "SHORT", short_score, short_met, short_reasons

    if score < min_score or met < min_confluence:
        return None

    # Entry zone, SL, TP1/TP2/TP3
    pad = cur_atr * 0.25
    if side == "LONG":
        entry_low = min(cur_price, last_close) - pad
        entry_high = max(cur_price, last_close) + pad * 0.35
        entry_mid = (entry_low + entry_high) / 2.0
        swing_low = float(low.iloc[-8:].min())
        stop_loss = min(entry_mid - cur_atr * 1.2, swing_low - cur_atr * 0.15)
        risk = max(entry_mid - stop_loss, 1e-12)
        tp1 = entry_mid + risk * 1.2
        tp2 = entry_mid + risk * 2.0
        tp3 = entry_mid + risk * 3.0
    else:
        entry_low = min(cur_price, last_close) - pad * 0.35
        entry_high = max(cur_price, last_close) + pad
        entry_mid = (entry_low + entry_high) / 2.0
        swing_high = float(high.iloc[-8:].max())
        stop_loss = max(entry_mid + cur_atr * 1.2, swing_high + cur_atr * 0.15)
        risk = max(stop_loss - entry_mid, 1e-12)
        tp1 = entry_mid - risk * 1.2
        tp2 = entry_mid - risk * 2.0
        tp3 = entry_mid - risk * 3.0

    sl_pct = (abs(entry_mid - stop_loss) / max(entry_mid, 1e-12)) * 100.0
    rr_ratio = abs(tp2 - entry_mid) / risk
    if rr_ratio < min_rr:
        return None

    sig = ScalpingSignal(
        symbol=symbol,
        side=side,
        timeframe="5M",
        live_price=cur_price,
        close_price=last_close,
        entry_low=entry_low,
        entry_high=entry_high,
        entry_mid=entry_mid,
        stop_loss=stop_loss,
        sl_pct=sl_pct,
        tp1=tp1,
        tp2=tp2,
        tp3=tp3,
        rr_ratio=rr_ratio,
        score=score,
        confluence_met=met,
        confluence_total=8,
        reasons=reasons,
    )
    return sig.__dict__
