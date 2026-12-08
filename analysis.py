import uuid
import numpy as np
import pandas as pd


class StrategyEngine:
    """Institutional Trend, SMC/FVG, Volume-Structure & Early Ignition System — Signal-Only Engine."""

    def __init__(
        self,
        capital=10000.0,
        risk_per_trade=0.01,
        min_score=70,
        max_stop_pct=4.5,
        auto_min_score=74,
        max_auto_risk_pct=6.5,
    ):
        self.capital = float(capital) if capital and float(capital) > 0 else 10000.0
        risk_val = float(risk_per_trade) if risk_per_trade else 0.01
        if risk_val > 0.02:
            risk_val = 0.02
        elif risk_val < 0.005:
            risk_val = 0.005
        self.risk_per_trade = risk_val
        self.min_score = int(min_score) if min_score is not None else 70
        self.max_stop_pct = float(max_stop_pct) if max_stop_pct and float(max_stop_pct) > 1.0 else 4.5
        self.auto_min_score = int(auto_min_score) if auto_min_score is not None else 74
        self.max_auto_risk_pct = (
            float(max_auto_risk_pct) if max_auto_risk_pct and float(max_auto_risk_pct) > 1.0 else 6.5
        )

    def prepare_dataframe(self, ohlcv):
        cols = ["timestamp", "open", "high", "low", "close", "volume"]
        if not ohlcv:
            return pd.DataFrame(columns=cols)
        try:
            df = pd.DataFrame(ohlcv, columns=cols[: len(ohlcv[0])])
            for c in cols:
                if c not in df.columns:
                    df[c] = 0.0 if c != "volume" else 1000.0
            df = df[cols].copy()
            for c in ["open", "high", "low", "close", "volume"]:
                df[c] = pd.to_numeric(df[c], errors="coerce")
            df["timestamp"] = pd.to_numeric(df["timestamp"], errors="coerce")
            df = df.dropna(subset=["open", "high", "low", "close"]).reset_index(drop=True)
            if df.empty:
                return pd.DataFrame(columns=cols)
            df["volume"] = df["volume"].fillna(1000.0)
            df.loc[df["volume"] <= 0, "volume"] = 1000.0
            df["high"] = np.maximum.reduce([df["high"].values, df["open"].values, df["close"].values])
            df["low"] = np.minimum.reduce([df["low"].values, df["open"].values, df["close"].values])
            return df
        except Exception:
            return pd.DataFrame(columns=cols)

    def _closed_df(self, df):
        """Exclude the still-forming last bar when enough closed bars exist."""
        if df is None or df.empty:
            return pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"])
        if len(df) >= 8:
            return df.iloc[:-1].copy().reset_index(drop=True)
        return df.copy().reset_index(drop=True)

    def calculate_ema(self, series, period):
        s = pd.to_numeric(series, errors="coerce").ffill().fillna(0.0)
        p = max(1, int(period))
        return s.ewm(span=p, adjust=False).mean()

    def calculate_sma(self, series, period):
        s = pd.to_numeric(series, errors="coerce").ffill().fillna(0.0)
        p = max(1, int(period))
        return s.rolling(window=p, min_periods=1).mean()

    def calculate_atr(self, df, period=14):
        if df is None or len(df) < 2:
            return pd.Series([0.0] * (0 if df is None else len(df)), index=getattr(df, "index", None))
        high = df["high"]
        low = df["low"]
        prev_close = df["close"].shift(1).fillna(df["open"])
        tr = pd.concat(
            [
                (high - low).abs(),
                (high - prev_close).abs(),
                (low - prev_close).abs(),
            ],
            axis=1,
        ).max(axis=1)
        p = max(1, min(int(period), len(df)))
        return tr.ewm(alpha=1.0 / p, adjust=False).mean()

    def calculate_adx(self, df, period=14):
        n = 0 if df is None else len(df)
        neutral = {
            "adx": pd.Series([15.0] * n),
            "plus_di": pd.Series([20.0] * n),
            "minus_di": pd.Series([20.0] * n),
        }
        if df is None or n < 5:
            return neutral
        p = max(2, min(int(period), max(2, n - 1)))
        high = df["high"].astype(float)
        low = df["low"].astype(float)

        up_move = high.diff()
        down_move = -low.diff()

        plus_dm = pd.Series(
            np.where((up_move > down_move) & (up_move > 0), up_move, 0.0),
            index=df.index,
        )
        minus_dm = pd.Series(
            np.where((down_move > up_move) & (down_move > 0), down_move, 0.0),
            index=df.index,
        )

        atr = self.calculate_atr(df, p).replace(0, np.nan)
        plus_di = (100.0 * plus_dm.ewm(alpha=1.0 / p, adjust=False).mean() / atr).fillna(20.0)
        minus_di = (100.0 * minus_dm.ewm(alpha=1.0 / p, adjust=False).mean() / atr).fillna(20.0)

        di_sum = (plus_di + minus_di).replace(0, np.nan)
        dx = (100.0 * (plus_di - minus_di).abs() / di_sum).fillna(15.0)
        adx = dx.ewm(alpha=1.0 / p, adjust=False).mean().fillna(15.0)
        return {"adx": adx, "plus_di": plus_di, "minus_di": minus_di}

    def calculate_donchian(self, df, lengths=(20, 40, 55, 100)):
        out = {}
        if df is None or df.empty:
            for l in lengths:
                out[int(l)] = {"upper": 0.0, "lower": 0.0, "mid": 0.0}
            return out
        for l in lengths:
            w = max(2, min(int(l), len(df)))
            ref_df = df.iloc[:-1] if len(df) > w else df
            win = max(2, min(int(l), len(ref_df)))
            upper = float(ref_df["high"].tail(win).max())
            lower = float(ref_df["low"].tail(win).min())
            out[int(l)] = {
                "upper": upper,
                "lower": lower,
                "mid": (upper + lower) / 2.0,
            }
        return out

    def calculate_obv_and_vwap(self, df):
        if df is None or df.empty:
            return {
                "obv_trend": "FLAT",
                "vwap": 0.0,
                "rvol_20": 1.0,
                "rvol_50": 1.0,
                "healthy_pullback_vol": False,
                "heavy_sell_vol": False,
            }
        close = df["close"].astype(float)
        open_p = df["open"].astype(float)
        vol = df["volume"].astype(float).replace(0, 1.0)
        typical = ((df["high"] + df["low"] + df["close"]) / 3.0).astype(float)

        delta = close.diff().fillna(0.0)
        signed_vol = np.where(delta > 0, vol, np.where(delta < 0, -vol, 0.0))
        obv = pd.Series(signed_vol, index=df.index).cumsum()
        obv_slope = 0.0
        if len(obv) >= 6:
            obv_slope = float(obv.iloc[-1] - obv.iloc[-6]) / (abs(float(obv.iloc[-6])) + 1.0)

        obv_trend = "RISING" if obv_slope > 0.025 else ("FALLING" if obv_slope < -0.025 else "FLAT")

        cum_pv = (typical * vol).cumsum()
        cum_v = vol.cumsum().replace(0, np.nan)
        vwap = float((cum_pv / cum_v).iloc[-1] or close.iloc[-1])

        sma20 = float(self.calculate_sma(vol, 20).iloc[-1] or 1.0)
        sma50 = float(self.calculate_sma(vol, 50).iloc[-1] or 1.0)
        curr_vol = float(vol.iloc[-1] or 1.0)
        rvol_20 = round(curr_vol / max(sma20, 1e-9), 2)
        rvol_50 = round(curr_vol / max(sma50, 1e-9), 2)

        healthy_pullback_vol = False
        heavy_sell_vol = False
        if len(df) >= 4:
            red_vols = [
                float(vol.iloc[i])
                for i in range(len(df) - 4, len(df) - 1)
                if float(close.iloc[i]) < float(open_p.iloc[i])
            ]
            last_is_green = float(close.iloc[-1]) > float(open_p.iloc[-1])
            last_is_red = float(close.iloc[-1]) < float(open_p.iloc[-1])
            if red_vols and (np.mean(red_vols) < sma20 * 0.90) and (last_is_green and curr_vol >= sma20 * 1.10):
                healthy_pullback_vol = True
            if last_is_red and curr_vol >= sma20 * 1.45:
                heavy_sell_vol = True

        return {
            "obv_trend": obv_trend,
            "vwap": vwap,
            "rvol_20": rvol_20,
            "rvol_50": rvol_50,
            "sma20": sma20,
            "sma50": sma50,
            "healthy_pullback_vol": healthy_pullback_vol,
            "heavy_sell_vol": heavy_sell_vol,
        }

    def calculate_ts_momentum(self, df):
        if df is None or len(df) < 5:
            return {"score_long": 0.5, "score_short": 0.5, "summary": "TSMOM: N/A"}
        close = df["close"].astype(float)
        last_p = float(close.iloc[-1])
        if last_p <= 0:
            return {"score_long": 0.5, "score_short": 0.5, "summary": "TSMOM: N/A"}

        horizons = [
            ("1M", 21, 0.40),
            ("3M", 63, 0.30),
            ("6M", 126, 0.20),
            ("12M", 252, 0.10),
        ]
        weighted_ret = 0.0
        total_w = 0.0
        parts = []
        n = len(close)
        for label, bars_back, w in horizons:
            if n > bars_back:
                past_p = float(close.iloc[-(bars_back + 1)])
                if past_p > 0:
                    r = (last_p - past_p) / past_p
                    weighted_ret += r * w
                    total_w += w
                    parts.append(f"{label}:{r*100:+.1f}%")

        if total_w == 0 and n >= 6:
            past_p = float(close.iloc[0])
            if past_p > 0:
                weighted_ret = (last_p - past_p) / past_p
                total_w = 1.0
                parts.append(f"BASE:{weighted_ret*100:+.1f}%")

        norm_ret = weighted_ret / max(total_w, 1e-6)
        long_m = max(0.0, min(1.0, 0.5 + norm_ret * 2.5))
        short_m = max(0.0, min(1.0, 0.5 - norm_ret * 2.5))
        return {
            "score_long": long_m,
            "score_short": short_m,
            "weighted_return_pct": round(norm_ret * 100.0, 2),
            "summary": " | ".join(parts) if parts else "TSMOM: NEUTRAL",
        }

    def _series_return(self, arr, lookbacks):
        rets = []
        n = len(arr)
        last_v = float(arr[-1])
        if last_v <= 0 or n < 2:
            return 0.0
        for lb in lookbacks:
            if n > lb:
                prev_v = float(arr[-(lb + 1)])
                if prev_v > 0:
                    rets.append((last_v - prev_v) / prev_v)
        if not rets and n >= 2:
            first_v = float(arr[0])
            if first_v > 0:
                rets.append((last_v - first_v) / first_v)
        return float(np.mean(rets)) if rets else 0.0

    def calculate_relative_strength(
        self, df_asset, df_4h_asset=None, benchmark_closes=None, btc_bullish=True, asset_type="crypto"
    ):
        if df_asset is None or len(df_asset) < 6:
            return {"rs_long": 5.0, "rs_short": 5.0, "spread_pct": 0.0}

        closes_d = df_asset["close"].astype(float).values
        asset_d_ret = self._series_return(closes_d, (21, 10, 5))

        asset_4h_ret = asset_d_ret
        if df_4h_asset is not None and len(df_4h_asset) >= 12:
            closes_4h = df_4h_asset["close"].astype(float).values
            asset_4h_ret = self._series_return(closes_4h, (30, 12, 6))

        asset_blended_ret = 0.65 * asset_d_ret + 0.35 * asset_4h_ret

        bench_ret = None
        if benchmark_closes is not None:
            try:
                b_arr = np.asarray(benchmark_closes, dtype=float)
                b_arr = b_arr[np.isfinite(b_arr) & (b_arr > 0)]
                if len(b_arr) >= 6:
                    bench_ret = self._series_return(b_arr, (21, 10, 5))
            except Exception:
                bench_ret = None

        if bench_ret is None:
            bench_ret = (0.03 if btc_bullish else -0.03) if asset_type == "crypto" else (0.015 if btc_bullish else -0.015)

        spread = asset_blended_ret - bench_ret
        rs_long = max(1.0, min(10.0, round(5.5 + spread * 22.0, 1)))
        rs_short = max(1.0, min(10.0, round(5.5 - spread * 22.0, 1)))

        return {
            "rs_long": rs_long,
            "rs_short": rs_short,
            "spread_pct": round(spread * 100.0, 2),
        }

    def analyze_market_structure_smc(self, df, atr_val=0.0):
        if df is None or len(df) < 8:
            return {
                "structure": "NEUTRAL",
                "bos_bull": False,
                "bos_bear": False,
                "choch_bull": False,
                "choch_bear": False,
                "sweep_low": False,
                "sweep_high": False,
                "consolidation_break_bull": False,
                "consolidation_break_bear": False,
                "discount_mid": None,
                "premium_mid": None,
                "support": float(df["low"].min()) if df is not None and not df.empty else 0.0,
                "resistance": float(df["high"].max()) if df is not None and not df.empty else 0.0,
                "swing_low": float(df["low"].min()) if df is not None and not df.empty else 0.0,
                "swing_high": float(df["high"].max()) if df is not None and not df.empty else 0.0,
                "bull_ob_zone": None,
                "bear_ob_zone": None,
                "bull_fvg_zone": None,
                "bear_fvg_zone": None,
                "ob_zone": None,
                "fvg_zone": None,
            }

        highs = df["high"].astype(float).values
        lows = df["low"].astype(float).values
        closes = df["close"].astype(float).values
        opens = df["open"].astype(float).values
        last_close = float(closes[-1])
        atr_ref = max(float(atr_val or 0.0), last_close * 0.004)
        min_move = 0.25 * atr_ref

        recent_n = min(30, len(df) - 1)
        prev_high = float(np.max(highs[-(recent_n + 1) : -1]))
        prev_low = float(np.min(lows[-(recent_n + 1) : -1]))
        prev_close = float(closes[-2])
        last_low = float(lows[-1])
        last_high = float(highs[-1])

        sw_n = min(14, len(df) - 1)
        h1 = float(np.max(highs[-(sw_n + 1) : -(sw_n // 2 + 1)])) if sw_n >= 4 else prev_high
        h2 = float(np.max(highs[-(sw_n // 2 + 1) : -1])) if sw_n >= 4 else prev_high
        l1 = float(np.min(lows[-(sw_n + 1) : -(sw_n // 2 + 1)])) if sw_n >= 4 else prev_low
        l2 = float(np.min(lows[-(sw_n // 2 + 1) : -1])) if sw_n >= 4 else prev_low

        swing_low = min(prev_low, l2, last_low)
        swing_high = max(prev_high, h2, last_high)

        hh_hl = (h2 > h1 + min_move * 0.5) and (l2 > l1 + min_move * 0.5)
        lh_ll = (h2 < h1 - min_move * 0.5) and (l2 < l1 - min_move * 0.5)

        bos_bull = (last_close > h2 + min_move * 0.4) and (prev_close <= h2)
        bos_bear = (last_close < l2 - min_move * 0.4) and (prev_close >= l2)
        choch_bull = lh_ll and (last_close > h2 + min_move * 0.4)
        choch_bear = hh_hl and (last_close < l2 - min_move * 0.4)

        sweep_low = (last_low < prev_low - min_move * 0.35) and (last_close > prev_low)
        sweep_high = (last_high > prev_high + min_move * 0.35) and (last_close < prev_high)

        consolidation_break_bull = False
        consolidation_break_bear = False
        if len(df) >= 10:
            box_high = float(np.max(highs[-9:-2]))
            box_low = float(np.min(lows[-9:-2]))
            box_span_pct = ((box_high - box_low) / max(last_close, 1e-9)) * 100.0
            if box_span_pct <= 4.5:
                if float(closes[-2]) > box_high and last_close >= box_high * 0.996:
                    consolidation_break_bull = True
                if float(closes[-2]) < box_low and last_close <= box_low * 1.004:
                    consolidation_break_bear = True

        discount_mid = None
        premium_mid = None
        if len(df) >= 3:
            c_prev_low = float(lows[-2])
            c_prev_high = float(highs[-2])
            if c_prev_high > c_prev_low:
                mid_p = c_prev_low + 0.5 * (c_prev_high - c_prev_low)
                discount_mid = mid_p
                premium_mid = mid_p

        bull_ob_zone = None
        bear_ob_zone = None
        for idx in range(len(df) - 2, max(0, len(df) - 12), -1):
            if bull_ob_zone is None and closes[idx] < opens[idx] and closes[idx + 1] > highs[idx]:
                bull_ob_zone = (float(lows[idx]), float(highs[idx]))
            if bear_ob_zone is None and closes[idx] > opens[idx] and closes[idx + 1] < lows[idx]:
                bear_ob_zone = (float(lows[idx]), float(highs[idx]))
            if bull_ob_zone and bear_ob_zone:
                break

        bull_fvg_zone = None
        bear_fvg_zone = None
        for idx in range(len(df) - 1, max(1, len(df) - 10), -1):
            if bull_fvg_zone is None and lows[idx] > highs[idx - 2]:
                bull_fvg_zone = (float(highs[idx - 2]), float(lows[idx]))
            if bear_fvg_zone is None and highs[idx] < lows[idx - 2]:
                bear_fvg_zone = (float(highs[idx]), float(lows[idx - 2]))
            if bull_fvg_zone and bear_fvg_zone:
                break

        if hh_hl or bos_bull or choch_bull or consolidation_break_bull:
            structure = "BULLISH_SMC"
        elif lh_ll or bos_bear or choch_bear or consolidation_break_bear:
            structure = "BEARISH_SMC"
        else:
            structure = "RANGE_SMC"

        ob_zone = bull_ob_zone if structure == "BULLISH_SMC" else (bear_ob_zone or bull_ob_zone)
        fvg_zone = bull_fvg_zone if structure == "BULLISH_SMC" else (bear_fvg_zone or bull_fvg_zone)

        return {
            "structure": structure,
            "bos_bull": bool(bos_bull),
            "bos_bear": bool(bos_bear),
            "choch_bull": bool(choch_bull),
            "choch_bear": bool(choch_bear),
            "sweep_low": bool(sweep_low),
            "sweep_high": bool(sweep_high),
            "consolidation_break_bull": bool(consolidation_break_bull),
            "consolidation_break_bear": bool(consolidation_break_bear),
            "discount_mid": discount_mid,
            "premium_mid": premium_mid,
            "support": prev_low,
            "resistance": prev_high,
            "swing_low": swing_low,
            "swing_high": swing_high,
            "bull_ob_zone": bull_ob_zone,
            "bear_ob_zone": bear_ob_zone,
            "bull_fvg_zone": bull_fvg_zone,
            "bear_fvg_zone": bear_fvg_zone,
            "ob_zone": ob_zone,
            "fvg_zone": fvg_zone,
        }

    def detect_market_regime(self, df, adx_val, plus_di, minus_di, atr_pct):
        if df is None or len(df) < 10:
            return "Sideways"
        close = df["close"].astype(float)
        ema20 = float(self.calculate_ema(close, 20).iloc[-1])
        ema50 = float(self.calculate_ema(close, 50).iloc[-1])
        last_c = float(close.iloc[-1])

        recent_high = float(close.tail(min(25, len(close))).max())
        recent_low = float(close.tail(min(25, len(close))).min())
        span = max(recent_high - recent_low, 1e-9)
        pos_in_range = (last_c - recent_low) / span

        if atr_pct >= 5.2:
            return "High Volatility"
        if atr_pct <= 0.60:
            return "Low Volatility"

        if adx_val >= 24.0:
            if last_c > ema20 and ema20 >= ema50 and plus_di > minus_di:
                return "Strong Bullish Trend"
            if last_c < ema20 and ema20 <= ema50 and minus_di > plus_di:
                return "Strong Bearish Trend"

        if adx_val < 20.0 and span / max(last_c, 1e-9) < 0.065:
            if pos_in_range <= 0.35 and last_c >= ema20:
                return "Accumulation"
            if pos_in_range >= 0.65 and last_c <= ema20:
                return "Distribution"

        return "Sideways"

    def _tf_trend_state(self, ohlcv_bars, label):
        df = self._closed_df(self.prepare_dataframe(ohlcv_bars))
        if df is None or len(df) < 5:
            return {"bias": "NEUTRAL", "text": f"{label}:N/A", "points": 0.0}
        close = df["close"].astype(float)
        ema20 = float(self.calculate_ema(close, 20).iloc[-1])
        ema50 = float(self.calculate_ema(close, min(50, len(df))).iloc[-1])
        c = float(close.iloc[-1])
        prev_c = float(close.iloc[-2])

        if c > ema20 and c >= ema50:
            return {"bias": "BULLISH", "text": f"{label}:BULL", "points": 1.0}
        if c > ema20 and c > prev_c:
            return {"bias": "IMPROVING", "text": f"{label}:IMP_BULL", "points": 0.65}
        if c < ema20 and c <= ema50:
            return {"bias": "BEARISH", "text": f"{label}:BEAR", "points": 1.0}
        if c < ema20 and c < prev_c:
            return {"bias": "WEAKENING", "text": f"{label}:WEAK_BEAR", "points": 0.65}
        return {"bias": "NEUTRAL", "text": f"{label}:NEUT", "points": 0.25}

    def _detect_early_ignition(self, direction, df_4h, df_1h, df_15m, vol_info, smc_info, atr_val):
        """Detect coins right at the start of LONG or SHORT move before an extended trend move."""
        if df_1h is None or len(df_1h) < 8:
            return False, 0.0

        closes_1h = df_1h["close"].astype(float)
        c_1h = float(closes_1h.iloc[-1])
        prev_c_1h = float(closes_1h.iloc[-2])
        ema20_1h = float(self.calculate_ema(closes_1h, 20).iloc[-1])
        atr_1h_series = self.calculate_atr(df_1h, 14)
        atr_1h = max(float(atr_1h_series.iloc[-1] or 0.0), c_1h * 0.004)
        lookback_move = min(6, len(closes_1h) - 1)
        base_6 = float(closes_1h.iloc[-(lookback_move + 1)])
        rvol = float(vol_info.get("rvol_20") or 1.0)

        if direction == "LONG":
            recent_pump_pct = ((c_1h - base_6) / max(base_6, 1e-9)) * 100.0
            if recent_pump_pct > 8.5 or (c_1h - ema20_1h) > 1.55 * atr_1h:
                return False, 0.0
            high_15_1h = float(df_1h["high"].iloc[:-1].tail(min(15, len(df_1h) - 1)).max())
            structure_spark = bool(
                smc_info.get("choch_bull")
                or smc_info.get("sweep_low")
                or smc_info.get("consolidation_break_bull")
                or (smc_info.get("bos_bull") and c_1h <= high_15_1h * 1.025)
            )
            m15_spark = True
            if df_15m is not None and len(df_15m) >= 5:
                c_15 = float(df_15m["close"].iloc[-1])
                prev_15 = float(df_15m["close"].iloc[-2])
                m15_spark = (c_15 > prev_15) and (c_15 >= float(df_15m["open"].iloc[-1]) * 0.999)
            obv_ok = (vol_info.get("obv_trend") == "RISING") or bool(vol_info.get("healthy_pullback_vol"))
            spark_ok = bool(structure_spark and m15_spark and (rvol >= 1.25) and obv_ok and (c_1h > prev_c_1h))
        else:
            recent_dump_pct = ((base_6 - c_1h) / max(base_6, 1e-9)) * 100.0
            if recent_dump_pct > 8.5 or (ema20_1h - c_1h) > 1.55 * atr_1h:
                return False, 0.0
            low_15_1h = float(df_1h["low"].iloc[:-1].tail(min(15, len(df_1h) - 1)).min())
            structure_spark = bool(
                smc_info.get("choch_bear")
                or smc_info.get("sweep_high")
                or smc_info.get("consolidation_break_bear")
                or (smc_info.get("bos_bear") and c_1h >= low_15_1h * 0.975)
            )
            m15_spark = True
            if df_15m is not None and len(df_15m) >= 5:
                c_15 = float(df_15m["close"].iloc[-1])
                prev_15 = float(df_15m["close"].iloc[-2])
                m15_spark = (c_15 < prev_15) and (c_15 <= float(df_15m["open"].iloc[-1]) * 1.001)
            obv_ok = vol_info.get("obv_trend") == "FALLING"
            spark_ok = bool(structure_spark and m15_spark and (rvol >= 1.25) and obv_ok and (c_1h < prev_c_1h))

        bonus = 9.0 if (spark_ok and rvol >= 1.50) else (6.5 if spark_ok else 0.0)
        return spark_ok, bonus

    def _detect_early_breakout(self, direction, df_4h, df_1h, df_15m, vol_info, smc_info, regime):
        """Selective early launch radar on 1H & 15M backed by confirmed breakout/CHoCH + volume + OBV alignment."""
        if df_1h is None or len(df_1h) < 8:
            return False, 0.0

        c_1h = float(df_1h["close"].iloc[-1])
        ema20_1h = float(self.calculate_ema(df_1h["close"], 20).iloc[-1])
        high_20_1h = float(df_1h["high"].iloc[:-1].tail(min(20, len(df_1h) - 1)).max())
        low_20_1h = float(df_1h["low"].iloc[:-1].tail(min(20, len(df_1h) - 1)).min())

        if df_15m is not None and len(df_15m) >= 6:
            c_15m = float(df_15m["close"].iloc[-1])
            prev_15m = float(df_15m["close"].iloc[-2])
            ema20_15m = float(self.calculate_ema(df_15m["close"], 20).iloc[-1])
            if direction == "LONG":
                m15_ok = (c_15m > prev_15m) and (c_15m >= ema20_15m * 0.997)
            else:
                m15_ok = (c_15m < prev_15m) and (c_15m <= ema20_15m * 1.003)
        else:
            m15_ok = True

        rvol = float(vol_info.get("rvol_20") or 1.0)
        obv_t = vol_info.get("obv_trend", "FLAT")
        vol_surge = rvol >= 1.25

        if direction == "LONG":
            breakout_or_pivot = (c_1h >= high_20_1h * 1.001) or (
                c_1h > ema20_1h
                and (
                    smc_info.get("bos_bull")
                    or smc_info.get("choch_bull")
                    or smc_info.get("sweep_low")
                    or smc_info.get("consolidation_break_bull")
                )
            )
            obv_ok = obv_t == "RISING" or bool(vol_info.get("healthy_pullback_vol"))
        else:
            breakout_or_pivot = (c_1h <= low_20_1h * 0.999) or (
                c_1h < ema20_1h
                and (
                    smc_info.get("bos_bear")
                    or smc_info.get("choch_bear")
                    or smc_info.get("sweep_high")
                    or smc_info.get("consolidation_break_bear")
                )
            )
            obv_ok = obv_t == "FALLING"

        allowed_regimes = (
            "Accumulation",
            "Distribution",
            "Low Volatility",
            "Sideways",
            "Strong Bullish Trend",
            "Strong Bearish Trend",
        )
        ready = bool(breakout_or_pivot and m15_ok and vol_surge and obv_ok and (regime in allowed_regimes))
        bonus = 7.5 if (ready and rvol >= 1.50) else (5.5 if ready else 0.0)
        return ready, bonus

    def _extract_ltf_zones(self, direction, df, price):
        """Find valid, unmitigated FVG and Order Block zones for LONG or SHORT."""
        if df is None or len(df) < 5:
            return []
        highs = df["high"].astype(float).values
        lows = df["low"].astype(float).values
        closes = df["close"].astype(float).values
        opens = df["open"].astype(float).values

        zones = []
        lookback = min(18, len(df) - 2)

        if direction == "LONG":
            for idx in range(len(df) - 1, len(df) - lookback, -1):
                if idx < 2:
                    break
                if lows[idx] > highs[idx - 2]:
                    z_low = float(highs[idx - 2])
                    z_high = float(lows[idx])
                    subsequent_closes = closes[idx + 1 :]
                    invalidated = any(c < z_low for c in subsequent_closes) if len(subsequent_closes) > 0 else False
                    if not invalidated and z_low >= price * 0.945 and z_high <= price * 1.008:
                        zones.append(("FVG", z_low, z_high))
                        break

            for idx in range(len(df) - 2, len(df) - lookback, -1):
                if idx < 1:
                    break
                if closes[idx] < opens[idx] and closes[idx + 1] > highs[idx]:
                    z_low = float(lows[idx])
                    z_high = float(highs[idx])
                    subsequent_closes = closes[idx + 1 :]
                    invalidated = any(c < z_low for c in subsequent_closes) if len(subsequent_closes) > 0 else False
                    if not invalidated and z_low >= price * 0.945 and z_high <= price * 1.008:
                        zones.append(("OB", z_low, z_high))
                        break
        else:
            for idx in range(len(df) - 1, len(df) - lookback, -1):
                if idx < 2:
                    break
                if highs[idx] < lows[idx - 2]:
                    z_low = float(highs[idx])
                    z_high = float(lows[idx - 2])
                    subsequent_closes = closes[idx + 1 :]
                    invalidated = any(c > z_high for c in subsequent_closes) if len(subsequent_closes) > 0 else False
                    if not invalidated and z_low >= price * 0.992 and z_high <= price * 1.055:
                        zones.append(("FVG", z_low, z_high))
                        break

            for idx in range(len(df) - 2, len(df) - lookback, -1):
                if idx < 1:
                    break
                if closes[idx] > opens[idx] and closes[idx + 1] < lows[idx]:
                    z_low = float(lows[idx])
                    z_high = float(highs[idx])
                    subsequent_closes = closes[idx + 1 :]
                    invalidated = any(c > z_high for c in subsequent_closes) if len(subsequent_closes) > 0 else False
                    if not invalidated and z_low >= price * 0.992 and z_high <= price * 1.055:
                        zones.append(("OB", z_low, z_high))
                        break

        return zones

    def _zone_entry_bounds(self, direction, price, atr, smc_info, df_1h=None, df_15m=None):
        """Anchor entry zone to nearby FVG / OB / confluence for both LONG and SHORT and return source tag."""
        default_low = price - 0.24 * atr
        default_high = price + 0.16 * atr
        candidates = []

        if direction == "LONG":
            for tf_df in (df_1h, df_15m):
                for z_type, z_low, z_high in self._extract_ltf_zones("LONG", tf_df, price):
                    candidates.append((z_type, z_low, z_high))

            if smc_info:
                for z_type, key in (("FVG", "bull_fvg_zone"), ("OB", "bull_ob_zone")):
                    z = smc_info.get(key)
                    if z and len(z) == 2:
                        z_low, z_high = min(float(z[0]), float(z[1])), max(float(z[0]), float(z[1]))
                        if z_low >= price * 0.945 and z_high <= price * 1.008:
                            candidates.append((z_type, z_low, z_high))

            if not candidates:
                disc_mid = (smc_info or {}).get("discount_mid")
                if disc_mid and price * 0.95 <= float(disc_mid) <= price * 1.005:
                    return (
                        min(float(disc_mid) - 0.15 * atr, price - 0.20 * atr),
                        min(float(disc_mid) + 0.10 * atr, price),
                        "DISCOUNT_MID",
                    )
                return default_low, default_high, "ATR_STRUCTURE"

            fvg_list = [(lo, hi) for t, lo, hi in candidates if t == "FVG"]
            ob_list = [(lo, hi) for t, lo, hi in candidates if t == "OB"]
            for f_lo, f_hi in fvg_list:
                for o_lo, o_hi in ob_list:
                    overlap_low = max(f_lo, o_lo)
                    overlap_high = min(f_hi, o_hi)
                    if overlap_low <= overlap_high:
                        return overlap_low, min(overlap_high, price), "BULL_FVG+OB_CONFLUENCE"

            candidates.sort(key=lambda item: abs(price - item[2]))
            best_type, best_low, best_high = candidates[0]
            return best_low, min(best_high, price), f"BULL_{best_type}"

        else:
            for tf_df in (df_1h, df_15m):
                for z_type, z_low, z_high in self._extract_ltf_zones("SHORT", tf_df, price):
                    candidates.append((z_type, z_low, z_high))

            if smc_info:
                for z_type, key in (("FVG", "bear_fvg_zone"), ("OB", "bear_ob_zone")):
                    z = smc_info.get(key)
                    if z and len(z) == 2:
                        z_low, z_high = min(float(z[0]), float(z[1])), max(float(z[0]), float(z[1]))
                        if z_low >= price * 0.992 and z_high <= price * 1.055:
                            candidates.append((z_type, z_low, z_high))

            if not candidates:
                prem_mid = (smc_info or {}).get("premium_mid")
                if prem_mid and price * 0.995 <= float(prem_mid) <= price * 1.05:
                    return (
                        max(float(prem_mid) - 0.10 * atr, price),
                        max(float(prem_mid) + 0.15 * atr, price + 0.20 * atr),
                        "PREMIUM_MID",
                    )
                return default_low, default_high, "ATR_STRUCTURE"

            fvg_list = [(lo, hi) for t, lo, hi in candidates if t == "FVG"]
            ob_list = [(lo, hi) for t, lo, hi in candidates if t == "OB"]
            for f_lo, f_hi in fvg_list:
                for o_lo, o_hi in ob_list:
                    overlap_low = max(f_lo, o_lo)
                    overlap_high = min(f_hi, o_hi)
                    if overlap_low <= overlap_high:
                        return max(overlap_low, price), overlap_high, "BEAR_FVG+OB_CONFLUENCE"

            candidates.sort(key=lambda item: abs(item[1] - price))
            best_type, best_low, best_high = candidates[0]
            return max(best_low, price), best_high, f"BEAR_{best_type}"

    def _suggest_leverage(self, risk_pct, regime):
        try:
            r = float(risk_pct or 0.0)
        except Exception:
            r = 4.5
        if str(regime) == "High Volatility" or r >= 4.0:
            lev = 3
        elif r >= 2.5:
            lev = 5
        else:
            lev = 7
        if str(regime) in ("Sideways", "Low Volatility") and lev > 5:
            lev = 5
        label = "متحفظة" if lev <= 3 else ("معتدلة" if lev <= 5 else "حذرة")
        return f"{lev}x ({label})"

    def _estimate_time_window(self, atr_pct, regime, entry_mode):
        try:
            a = float(atr_pct or 1.5)
        except Exception:
            a = 1.5
        mode = str(entry_mode or "")
        reg = str(regime or "")

        if mode in ("IGNITION_START", "EARLY_BREAKOUT", "CONSOLIDATION_BREAK") or a >= 3.5:
            hours = 12
            bars = 12
        elif reg in ("Strong Bullish Trend", "Strong Bearish Trend") or a >= 1.8:
            hours = 18
            bars = 18
        elif reg in ("Sideways", "Low Volatility", "Accumulation", "Distribution"):
            hours = 28
            bars = 28
        else:
            hours = 24
            bars = 24

        return f"خلال {hours}.0 ساعة ({bars} شمعة 1h)"

    def calculate_risk_management(
        self,
        direction,
        current_price,
        atr_val,
        support,
        resistance,
        regime,
        entry_low=None,
        entry_high=None,
        smc_info=None,
        df_1h=None,
        df_15m=None,
        atr_pct=None,
        entry_mode=None,
    ):
        """Place stop loss behind structure/liquidity buffer to reduce premature stop-outs."""
        price = float(current_price)
        atr = max(float(atr_val or 0.0), price * 0.0035)
        zone_source = "MANUAL_ZONE"

        if entry_low is None or entry_high is None:
            auto_low, auto_high, zone_source = self._zone_entry_bounds(
                direction, price, atr, smc_info, df_1h=df_1h, df_15m=df_15m
            )
            e_low = float(entry_low) if entry_low and float(entry_low) > 0 else auto_low
            e_high = float(entry_high) if entry_high and float(entry_high) > 0 else auto_high
        else:
            e_low = float(entry_low)
            e_high = float(entry_high)

        if e_low > e_high:
            e_low, e_high = e_high, e_low
        entry_ref = (e_low + e_high) / 2.0
        max_stop_dist = entry_ref * (self.max_stop_pct / 100.0)

        eff_risk_pct = self.risk_per_trade * 100.0
        if regime == "High Volatility":
            eff_risk_pct = max(0.5, round(eff_risk_pct * 0.65, 2))
        elif regime in ("Sideways", "Low Volatility"):
            eff_risk_pct = max(0.5, round(eff_risk_pct * 0.80, 2))
        eff_risk_pct = min(2.0, max(0.5, eff_risk_pct))

        swing_low = float((smc_info or {}).get("swing_low") or 0.0)
        swing_high = float((smc_info or {}).get("swing_high") or 0.0)
        liquidity_buffer = 0.45 * atr if regime == "High Volatility" else 0.35 * atr

        if direction == "LONG":
            ref_low = min([v for v in (support, swing_low) if v and float(v) < entry_ref] or [entry_ref - 1.5 * atr])
            struct_sl = float(ref_low) - liquidity_buffer
            atr_sl = entry_ref - (1.65 * atr)
            sl = min(struct_sl, atr_sl)
            if sl >= entry_ref:
                sl = entry_ref * 0.982
            if (entry_ref - sl) > max_stop_dist:
                sl = entry_ref - max_stop_dist
            risk_per_unit = max(entry_ref - sl, price * 0.0025)

            tp1 = entry_ref + 1.5 * risk_per_unit
            tp2 = entry_ref + 2.5 * risk_per_unit
            if resistance and float(resistance) > tp1 * 1.03:
                tp2 = min(float(resistance) * 0.994, entry_ref + 3.5 * risk_per_unit)
            tp3 = max(tp2 + 1.2 * risk_per_unit, entry_ref + 4.0 * risk_per_unit)
            safe_sl = min(sl - 0.55 * atr, float(ref_low) - 0.80 * atr)
        else:
            ref_high = max([v for v in (resistance, swing_high) if v and float(v) > entry_ref] or [entry_ref + 1.5 * atr])
            struct_sl = float(ref_high) + liquidity_buffer
            atr_sl = entry_ref + (1.65 * atr)
            sl = max(struct_sl, atr_sl)
            if sl <= entry_ref:
                sl = entry_ref * 1.018
            if (sl - entry_ref) > max_stop_dist:
                sl = entry_ref + max_stop_dist
            risk_per_unit = max(sl - entry_ref, price * 0.0025)

            tp1 = entry_ref - 1.5 * risk_per_unit
            tp2 = entry_ref - 2.5 * risk_per_unit
            if support and float(support) < tp1 * 0.97:
                tp2 = max(float(support) * 1.006, entry_ref - 3.5 * risk_per_unit)
            tp3 = min(tp2 - 1.2 * risk_per_unit, entry_ref - 4.0 * risk_per_unit)
            safe_sl = max(sl + 0.55 * atr, float(ref_high) + 0.80 * atr)

        risk_pct = round((risk_per_unit / max(entry_ref, 1e-9)) * 100.0, 2)
        risk_amount_usd = self.capital * (eff_risk_pct / 100.0)
        units = risk_amount_usd / max(risk_per_unit, 1e-9)
        pos_units_str = f"{units:.4f}" if units < 10 else f"{units:.2f}"
        calc_atr_pct = float(atr_pct) if atr_pct is not None else ((atr / max(price, 1e-9)) * 100.0)

        return {
            "entry_low": round(e_low, 8),
            "entry_high": round(e_high, 8),
            "entry_price": round(entry_ref, 8),
            "zone_source": zone_source,
            "stop_loss": round(sl, 8),
            "stop_loss_far": round(max(safe_sl, 0.0), 8),
            "take_profits": [round(max(tp1, 0.0), 8), round(max(tp2, 0.0), 8), round(max(tp3, 0.0), 8)],
            "risk_pct": risk_pct,
            "effective_risk_budget_pct": eff_risk_pct,
            "position_size_units": pos_units_str,
            "suggested_leverage": self._suggest_leverage(risk_pct, regime),
            "time_window": self._estimate_time_window(calc_atr_pct, regime, entry_mode),
        }

    def _score_direction(
        self,
        direction,
        tf_1w,
        tf_1d,
        tf_4h,
        tf_1h,
        tf_15m,
        df_4h,
        df_1h,
        df_15m,
        atr_val,
        adx_info,
        vol_info,
        tsmom_info,
        rs_info,
        smc_info,
        regime,
        donchian=None,
    ):
        last_close = float(df_4h["close"].iloc[-1])
        if donchian is None:
            donchian = self.calculate_donchian(df_4h, lengths=(20, 40, 55, 100))

        ignition_ready, ignition_bonus = self._detect_early_ignition(
            direction, df_4h, df_1h, df_15m, vol_info, smc_info, atr_val
        )

        early_ready, early_bonus = self._detect_early_breakout(
            direction, df_4h, df_1h, df_15m, vol_info, smc_info, regime
        )
        if ignition_ready:
            early_ready = True
            early_bonus = max(early_bonus, ignition_bonus)

        if direction == "LONG":
            w_ok = tf_1w["bias"] in ("BULLISH", "IMPROVING")
            d_ok = tf_1d["bias"] in ("BULLISH", "IMPROVING")
            h4_ok = tf_4h["bias"] in ("BULLISH", "IMPROVING")
            h1_ok = tf_1h["bias"] in ("BULLISH", "IMPROVING")
            h1_opposed = tf_1h["bias"] in ("BEARISH", "WEAKENING")
            m15_ok = tf_15m["bias"] in ("BULLISH", "IMPROVING", "NEUTRAL")
            m15_counter_rebound = tf_15m["bias"] in ("BEARISH", "WEAKENING")
        else:
            w_ok = tf_1w["bias"] in ("BEARISH", "WEAKENING")
            d_ok = tf_1d["bias"] in ("BEARISH", "WEAKENING")
            h4_ok = tf_4h["bias"] in ("BEARISH", "WEAKENING")
            h1_ok = tf_1h["bias"] in ("BEARISH", "WEAKENING")
            h1_opposed = tf_1h["bias"] in ("BULLISH", "IMPROVING")
            m15_ok = tf_15m["bias"] in ("BEARISH", "WEAKENING", "NEUTRAL")
            m15_counter_rebound = tf_15m["bias"] in ("BULLISH", "IMPROVING")

        mtf_pts = (
            (6.0 if w_ok else (2.5 if early_ready else 0.0))
            + (5.0 if d_ok else (2.5 if early_ready else 0.0))
            + (5.0 if h4_ok else (2.5 if early_ready else 0.0))
            + (2.5 if h1_ok else (-2.0 if h1_opposed else 1.0))
            + (1.5 if m15_ok else (-3.0 if m15_counter_rebound else 0.0))
        )
        core_trend_ok = ((w_ok and (d_ok or h4_ok)) or (early_ready and (d_ok or h4_ok or h1_ok))) and not h1_opposed
        mtf_pts = max(0.0, min(20.0, mtf_pts))

        dc_hits = 0
        for length in (20, 40, 55, 100):
            ch = donchian[length]
            if direction == "LONG":
                if last_close > ch["upper"] or (last_close >= ch["mid"] and tf_4h["bias"] in ("BULLISH", "IMPROVING")):
                    dc_hits += 1
            else:
                if last_close < ch["lower"] or (last_close <= ch["mid"] and tf_4h["bias"] in ("BEARISH", "WEAKENING")):
                    dc_hits += 1

        ref_level = donchian[20]["upper"] if direction == "LONG" else donchian[20]["lower"]
        dist_atr = abs(last_close - ref_level) / max(atr_val, 1e-9)
        if direction == "LONG":
            max_atr_dist = 1.65 if ignition_ready else (1.75 if early_ready else 1.50)
        else:
            max_atr_dist = 1.85 if ignition_ready else (2.20 if early_ready else 1.75)
        anti_chase_ok = dist_atr <= max_atr_dist

        retest_ok = False
        if df_1h is not None and len(df_1h) >= 4 and ref_level > 0:
            lows_1h = df_1h["low"].tail(4)
            highs_1h = df_1h["high"].tail(4)
            c_1h = float(df_1h["close"].iloc[-1])
            if direction == "LONG":
                retest_ok = (float(lows_1h.min()) <= ref_level * 1.008) and (c_1h >= ref_level * 0.995)
            else:
                retest_ok = (float(highs_1h.max()) >= ref_level * 0.992) and (c_1h <= ref_level * 1.005)

        early_dir_boost = (
            3.5
            if (
                anti_chase_ok
                and (
                    (direction == "LONG" and (smc_info.get("choch_bull") or smc_info.get("sweep_low") or smc_info.get("consolidation_break_bull")))
                    or (direction == "SHORT" and (smc_info.get("choch_bear") or smc_info.get("sweep_high") or smc_info.get("consolidation_break_bear")))
                )
            )
            else 0.0
        )

        dc_pts = min(
            20.0,
            dc_hits * 3.5
            + (4.0 if retest_ok else 1.5)
            + (2.0 if anti_chase_ok else -4.0)
            + (early_bonus if early_ready and anti_chase_ok else 0.0)
            + early_dir_boost,
        )
        dc_pts = max(0.0, dc_pts)

        ts_raw = tsmom_info["score_long"] if direction == "LONG" else tsmom_info["score_short"]
        ts_pts = round(max(0.0, min(15.0, ts_raw * 15.0 + (2.0 if early_ready else 0.0))), 2)

        rvol = float(vol_info.get("rvol_20") or 1.0)
        obv_t = vol_info.get("obv_trend", "FLAT")
        vwap = float(vol_info.get("vwap") or last_close)
        vol_pts = 0.0
        if rvol >= 1.35:
            vol_pts += 7.0
        elif rvol >= 1.05:
            vol_pts += 4.5
        elif rvol >= 0.75:
            vol_pts += 2.5
        else:
            vol_pts += 0.5

        obv_aligned = False
        obv_opposed = False
        if direction == "LONG":
            if obv_t == "RISING":
                vol_pts += 4.5
                obv_aligned = True
            elif obv_t == "FALLING":
                obv_opposed = True
                vol_pts -= 2.0
            else:
                vol_pts += 1.5
            if last_close >= vwap * 0.995:
                vol_pts += 3.5
            if vol_info.get("healthy_pullback_vol"):
                vol_pts += 1.5
            if vol_info.get("heavy_sell_vol"):
                vol_pts -= 2.5
        else:
            if obv_t == "FALLING":
                vol_pts += 4.5
                obv_aligned = True
            elif obv_t == "RISING":
                obv_opposed = True
                vol_pts -= 2.0
            else:
                vol_pts += 1.5
            if last_close <= vwap * 1.005:
                vol_pts += 3.5
            if vol_info.get("heavy_sell_vol"):
                vol_pts += 1.0
        vol_pts = max(0.0, min(15.0, round(vol_pts, 2)))

        adx_v = float(adx_info["adx"].iloc[-1])
        p_di = float(adx_info["plus_di"].iloc[-1])
        m_di = float(adx_info["minus_di"].iloc[-1])
        adx_pts = 0.0
        if adx_v >= 24.0:
            adx_pts += 6.5
        elif adx_v >= 18.0:
            adx_pts += 4.5
        else:
            adx_pts += 3.0 if early_ready else 1.5

        if direction == "LONG" and p_di > m_di:
            adx_pts += 3.5
        elif direction == "SHORT" and m_di > p_di:
            adx_pts += 3.5
        adx_pts = min(10.0, round(adx_pts, 2))

        rs_pts = float(rs_info["rs_long"] if direction == "LONG" else rs_info["rs_short"])
        if early_ready and rs_pts < 5.5:
            rs_pts = min(10.0, rs_pts + 1.5)
        rs_pts = max(0.0, min(10.0, round(rs_pts, 1)))

        smc_pts = 2.0
        has_fvg = False
        has_ob = False
        struct_aligned = False
        if direction == "LONG":
            if smc_info["structure"] == "BULLISH_SMC":
                smc_pts += 3.5
                struct_aligned = True
            elif smc_info["structure"] == "BEARISH_SMC":
                smc_pts -= 1.5
            if smc_info["bos_bull"] or smc_info["choch_bull"] or smc_info.get("consolidation_break_bull"):
                smc_pts += 2.0
            if smc_info["sweep_low"]:
                smc_pts += 1.0
            if smc_info.get("bull_fvg_zone") is not None:
                has_fvg = True
                smc_pts += 0.75
            if smc_info.get("bull_ob_zone") is not None:
                has_ob = True
                smc_pts += 0.75
        else:
            if smc_info["structure"] == "BEARISH_SMC":
                smc_pts += 3.5
                struct_aligned = True
            elif smc_info["structure"] == "BULLISH_SMC":
                smc_pts -= 1.5
            if smc_info["bos_bear"] or smc_info["choch_bear"] or smc_info.get("consolidation_break_bear"):
                smc_pts += 2.0
            if smc_info["sweep_high"]:
                smc_pts += 1.0
            if smc_info.get("bear_fvg_zone") is not None:
                has_fvg = True
                smc_pts += 0.75
            if smc_info.get("bear_ob_zone") is not None:
                has_ob = True
                smc_pts += 0.75
        smc_pts = max(0.0, min(10.0, round(smc_pts, 2)))

        total_score = int(round(mtf_pts + dc_pts + ts_pts + vol_pts + adx_pts + rs_pts + smc_pts))
        total_score = max(0, min(100, total_score))

        already_extended = False
        too_close_to_barrier = False
        if direction == "LONG":
            res_val = float(smc_info.get("resistance") or 0.0)
            if res_val > last_close and ((res_val - last_close) / max(last_close, 1e-9)) < 0.022 and not ignition_ready:
                too_close_to_barrier = True
            if df_1h is not None and len(df_1h) >= 7:
                c1 = float(df_1h["close"].iloc[-1])
                c6 = float(df_1h["close"].iloc[-7])
                if ((c1 - c6) / max(c6, 1e-9)) * 100.0 > 9.0 and not ignition_ready:
                    already_extended = True
        else:
            sup_val = float(smc_info.get("support") or 0.0)
            if sup_val > 0 and last_close > sup_val and ((last_close - sup_val) / max(last_close, 1e-9)) < 0.022 and not ignition_ready:
                too_close_to_barrier = True
            if df_1h is not None and len(df_1h) >= 7:
                c1 = float(df_1h["close"].iloc[-1])
                c6 = float(df_1h["close"].iloc[-7])
                if ((c6 - c1) / max(c6, 1e-9)) * 100.0 > 9.0 and not ignition_ready:
                    already_extended = True

        block_reasons = []
        if already_extended:
            block_reasons.append("Already extended move (waiting early base)")
        if too_close_to_barrier:
            block_reasons.append("Too close to key S/R barrier")
        if not anti_chase_ok:
            block_reasons.append("Anti-Chase extended")
        if m15_counter_rebound:
            block_reasons.append("15M counter-rebound active")
        if h1_opposed and not early_ready:
            block_reasons.append("1H trend opposed")
        if not core_trend_ok and total_score < 85 and not ignition_ready:
            block_reasons.append("Core trend misalignment")
        if obv_opposed and rvol < 0.85 and not early_ready:
            block_reasons.append("Opposed OBV with weak RVOL")
        if direction == "LONG" and vol_info.get("heavy_sell_vol") and not early_ready:
            block_reasons.append("Heavy sell volume warning")
        if regime == "Sideways" and adx_v < 16.0 and not early_ready:
            block_reasons.append("Sideways weak ADX")
        if regime == "High Volatility" and (not obv_aligned) and rvol < 0.90 and not ignition_ready:
            block_reasons.append("High Volatility weak OBV/RVOL")

        hard_block = len(block_reasons) > 0
        if ignition_ready and not hard_block:
            mode = "IGNITION_START"
        elif early_ready and not hard_block:
            mode = "EARLY_BREAKOUT"
        elif (smc_info.get("consolidation_break_bull") and direction == "LONG") or (
            smc_info.get("consolidation_break_bear") and direction == "SHORT"
        ):
            mode = "CONSOLIDATION_BREAK"
        elif retest_ok and (has_fvg or has_ob):
            mode = "SMC_FVG_RETEST"
        elif retest_ok:
            mode = "BREAKOUT_RETEST"
        elif dc_hits >= 2:
            mode = "DONCHIAN_BREAKOUT"
        else:
            mode = "TREND_PULLBACK"

        return {
            "score": total_score,
            "hard_block": hard_block,
            "block_reason": " | ".join(block_reasons),
            "anti_chase_ok": anti_chase_ok,
            "retest_ok": retest_ok,
            "early_ready": early_ready,
            "ignition_ready": ignition_ready,
            "obv_aligned": obv_aligned,
            "obv_opposed": obv_opposed,
            "struct_aligned": struct_aligned,
            "rvol": rvol,
            "entry_mode": mode,
            "dc_hits": dc_hits,
            "adx": round(adx_v, 1),
            "breakdown": {
                "mtf": round(mtf_pts, 1),
                "donchian": round(dc_pts, 1),
                "tsmom": ts_pts,
                "volume": vol_pts,
                "adx": adx_pts,
                "rs": round(rs_pts, 1),
                "smc": smc_pts,
            },
        }

    def analyze_multi_timeframe(
        self,
        ohlcv_daily,
        ohlcv_4h=None,
        ohlcv_1h=None,
        ohlcv_15m=None,
        ohlcv_weekly=None,
        asset_type="crypto",
        btc_bullish=True,
        btc_closes=None,
    ):
        df_1d = self._closed_df(self.prepare_dataframe(ohlcv_daily))
        df_4h = self._closed_df(self.prepare_dataframe(ohlcv_4h)) if ohlcv_4h else df_1d
        df_1h = self._closed_df(self.prepare_dataframe(ohlcv_1h)) if ohlcv_1h else df_4h
        df_15m = self._closed_df(self.prepare_dataframe(ohlcv_15m)) if ohlcv_15m else df_1h

        primary_df = df_4h if (df_4h is not None and len(df_4h) >= 8) else df_1d
        if primary_df is None or len(primary_df) < 5:
            return None, 0.0, {
                "direction": "WAIT",
                "score": 0,
                "reason": "WAIT — NO TRADE (بيانات غير كافية)",
                "details": {"risk_pct": 0.0, "diagnostics": {"LONG": {}}},
            }

        current_price = float(primary_df["close"].iloc[-1])
        if not np.isfinite(current_price) or current_price <= 0:
            return None, 0.0, {
                "direction": "WAIT",
                "score": 0,
                "reason": "WAIT — NO TRADE (سعر غير صالح)",
                "details": {"risk_pct": 0.0, "diagnostics": {"LONG": {}}},
            }

        atr_series = self.calculate_atr(primary_df, 14)
        atr_val = float(atr_series.iloc[-1] or (current_price * 0.01))
        if not np.isfinite(atr_val) or atr_val <= 0:
            atr_val = current_price * 0.01
        atr_pct = (atr_val / max(current_price, 1e-9)) * 100.0

        adx_info = self.calculate_adx(primary_df, 14)
        vol_info = self.calculate_obv_and_vwap(primary_df)
        donchian = self.calculate_donchian(primary_df, lengths=(20, 40, 55, 100))
        tsmom_info = self.calculate_ts_momentum(df_1d if len(df_1d) >= 6 else primary_df)
        rs_df = df_1d if len(df_1d) >= 6 else primary_df
        rs_info = self.calculate_relative_strength(
            rs_df,
            df_4h_asset=df_4h,
            benchmark_closes=btc_closes,
            btc_bullish=btc_bullish,
            asset_type=asset_type,
        )
        smc_info = self.analyze_market_structure_smc(primary_df, atr_val=atr_val)

        regime = self.detect_market_regime(
            primary_df,
            float(adx_info["adx"].iloc[-1]),
            float(adx_info["plus_di"].iloc[-1]),
            float(adx_info["minus_di"].iloc[-1]),
            atr_pct,
        )

        tf_1w = self._tf_trend_state(ohlcv_weekly if ohlcv_weekly else ohlcv_daily, "1W")
        tf_1d = self._tf_trend_state(ohlcv_daily, "1D")
        tf_4h = self._tf_trend_state(ohlcv_4h if ohlcv_4h else ohlcv_daily, "4H")
        tf_1h = self._tf_trend_state(ohlcv_1h if ohlcv_1h else (ohlcv_4h or ohlcv_daily), "1H")
        tf_15m = self._tf_trend_state(ohlcv_15m if ohlcv_15m else (ohlcv_1h or ohlcv_4h or ohlcv_daily), "15M")

        long_eval = self._score_direction(
            "LONG",
            tf_1w, tf_1d, tf_4h, tf_1h, tf_15m,
            primary_df, df_1h, df_15m, atr_val, adx_info, vol_info, tsmom_info, rs_info, smc_info, regime,
            donchian=donchian,
        )
        short_eval = self._score_direction(
            "SHORT",
            tf_1w, tf_1d, tf_4h, tf_1h, tf_15m,
            primary_df, df_1h, df_15m, atr_val, adx_info, vol_info, tsmom_info, rs_info, smc_info, regime,
            donchian=donchian,
        )

        best_dir = "LONG" if long_eval["score"] >= short_eval["score"] else "SHORT"
        best_eval = long_eval if best_dir == "LONG" else short_eval
        best_score = best_eval["score"]

        if best_score >= 85:
            quality = "VERY_STRONG"
        elif best_score >= 80:
            quality = "STRONG"
        elif best_score >= 70:
            quality = "WATCH_CONFIRMED"
        else:
            quality = "NO_TRADE"

        vol_extra = " | PB_VOL_OK" if vol_info.get("healthy_pullback_vol") else (" | HEAVY_SELL" if vol_info.get("heavy_sell_vol") else "")
        vol_label = f"RVOL {vol_info['rvol_20']}x | OBV {vol_info['obv_trend']}{vol_extra}"
        rs_summary = f"RSvsBTC:{rs_info['spread_pct']:+.1f}%"
        smc_tag = f"{smc_info['structure']}({'ALIGNED' if best_eval['struct_aligned'] else 'MIXED'})"
        diagnostics = {
            "LONG": {
                "1m": f"Regime: {regime} | ADX: {best_eval['adx']}",
                "1w": f"{tf_1w['text']} | {tf_1d['text']} | {tf_4h['text']}",
                "1d": f"{vol_label} | {tsmom_info['summary']} | {rs_summary}",
                "15m": f"{tf_1h['text']} | {tf_15m['text']} | Mode: {best_eval['entry_mode']}",
            }
        }

        rm = self.calculate_risk_management(
            direction=best_dir,
            current_price=current_price,
            atr_val=atr_val,
            support=smc_info["support"],
            resistance=smc_info["resistance"],
            regime=regime,
            smc_info=smc_info,
            df_1h=df_1h,
            df_15m=df_15m,
            atr_pct=atr_pct,
            entry_mode=best_eval["entry_mode"],
        )

        details = {
            "risk_pct": rm["risk_pct"],
            "effective_risk_budget_pct": rm["effective_risk_budget_pct"],
            "position_size_units": rm["position_size_units"],
            "suggested_leverage": rm.get("suggested_leverage", "3x (متحفظة)"),
            "time_window": rm.get("time_window", "خلال 24.0 ساعة (24 شمعة 1h)"),
            "stop_loss_far": rm["stop_loss_far"],
            "zone_source": rm["zone_source"],
            "quality": quality,
            "regime": regime,
            "tf_1d": tf_1d["text"],
            "tf_4h": tf_4h["text"],
            "tf_1h": tf_1h["text"],
            "tf_15m": tf_15m["text"],
            "entry_mode": best_eval["entry_mode"],
            "volume_label": vol_label,
            "rvol": vol_info["rvol_20"],
            "obv_aligned": best_eval["obv_aligned"],
            "obv_opposed": best_eval["obv_opposed"],
            "early_ready": best_eval["early_ready"],
            "ignition_ready": best_eval["ignition_ready"],
            "anti_chase_ok": best_eval["anti_chase_ok"],
            "rs_spread_pct": rs_info["spread_pct"],
            "demand_candle": f"DC({best_eval['dc_hits']}/4) | SMC:{smc_tag}",
            "liquidity_pool": smc_info["resistance"] if best_dir == "LONG" else smc_info["support"],
            "support": smc_info["support"],
            "resistance": smc_info["resistance"],
            "supply_pool": rm["take_profits"][1],
            "best_candidate": f"{best_dir}-INST-SAFE ({best_score}/100)",
            "breakdown": best_eval["breakdown"],
            "diagnostics": diagnostics,
        }

        min_req_score = (self.min_score - 2) if best_eval["ignition_ready"] else self.min_score
        eligible = (
            best_score >= min_req_score
            and not best_eval["hard_block"]
            and rm["risk_pct"] > 0
            and rm["risk_pct"] <= 12.0
        )

        if not eligible:
            if best_eval["hard_block"]:
                reason_note = best_eval["block_reason"] or "Filter guard active"
            elif best_score < min_req_score:
                reason_note = f"Score {best_score}/100 below threshold {min_req_score}"
            else:
                reason_note = f"Risk {rm['risk_pct']}% outside allowed range"
            return None, current_price, {
                "direction": "WAIT",
                "score": best_score,
                "entry_low": rm["entry_low"],
                "entry_high": rm["entry_high"],
                "zone_source": rm["zone_source"],
                "stop_loss": rm["stop_loss"],
                "take_profits": rm["take_profits"],
                "reason": f"WAIT — NO TRADE ({reason_note} | {regime})",
                "details": details,
            }

        bd = best_eval["breakdown"]
        tag_mode = best_eval["entry_mode"]
        reason_txt = (
            f"{tag_mode} {best_dir} [{quality}] in {regime} | Zone:{rm['zone_source']} | "
            f"MTF:{bd['mtf']}/20, DC:{bd['donchian']}/20, TSMOM:{bd['tsmom']}/15, "
            f"Vol:{bd['volume']}/15, ADX:{bd['adx']}/10, RS:{bd['rs']}/10, SMC:{bd['smc']}/10"
        )

        signal = {
            "signal_id": uuid.uuid4().hex[:16],
            "direction": best_dir,
            "score": best_score,
            "entry_low": rm["entry_low"],
            "entry_high": rm["entry_high"],
            "entry_price": rm["entry_price"],
            "zone_source": rm["zone_source"],
            "stop_loss": rm["stop_loss"],
            "take_profits": rm["take_profits"],
            "reason": reason_txt,
            "details": details,
        }
        return best_dir, current_price, signal

    def analyze_market_structure(
        self,
        ohlcv_daily,
        ohlcv_4h=None,
        ohlcv_1h=None,
        asset_type="crypto",
        ohlcv_15m=None,
        btc_bullish=True,
        btc_closes=None,
    ):
        return self.analyze_multi_timeframe(
            ohlcv_daily=ohlcv_daily,
            ohlcv_4h=ohlcv_4h,
            ohlcv_1h=ohlcv_1h,
            ohlcv_15m=ohlcv_15m,
            asset_type=asset_type,
            btc_bullish=btc_bullish,
            btc_closes=btc_closes,
        )

    def evaluate_open_position(
        self,
        direction,
        entry_price,
        stop_loss,
        take_profits,
        current_price,
        candles_15m=None,
    ):
        side = str(direction or "LONG").upper()
        ep = float(entry_price or 0.0)
        cp = float(current_price or 0.0)
        sl = float(stop_loss or 0.0)
        tps = list(take_profits or [])
        while len(tps) < 3:
            tps.append(0.0)
        tp1, tp2, tp3 = float(tps[0] or 0.0), float(tps[1] or 0.0), float(tps[2] or 0.0)

        if cp <= 0:
            return {"action": "HOLD", "message": "⏳ بانتظار تحديث السعر."}

        be_sl = ep if ep > 0 else sl

        if side == "LONG":
            if sl > 0 and cp <= sl:
                return {"action": "STOP_HIT", "new_stop_loss": sl, "message": "🛑 تم ضرب وقف الخسارة وإغلاق متابعة الصفقة."}
            if tp3 > 0 and cp >= tp3:
                return {"action": "TP3_REACHED", "new_stop_loss": tp2 if tp2 > 0 else be_sl, "message": "🥉 تم تحقيق الهدف الثالث (TP3) بالكامل."}
            if tp2 > 0 and cp >= tp2:
                return {"action": "TP2_REACHED", "new_stop_loss": tp1 if tp1 > 0 else be_sl, "message": "🥈 تم تحقيق الهدف الثاني (TP2) وتفعيل تتبع الوقف."}
            if tp1 > 0 and cp >= tp1:
                return {"action": "TP1_REACHED", "move_to_breakeven": True, "new_stop_loss": be_sl, "message": "🥇 تم تحقيق الهدف الأول (TP1) ونقل الوقف إلى نقطة الدخول (Breakeven)."}
        else:
            if sl > 0 and cp >= sl:
                return {"action": "STOP_HIT", "new_stop_loss": sl, "message": "🛑 تم ضرب وقف الخسارة وإغلاق متابعة الصفقة."}
            if tp3 > 0 and cp <= tp3:
                return {"action": "TP3_REACHED", "new_stop_loss": tp2 if tp2 > 0 else be_sl, "message": "🥉 تم تحقيق الهدف الثالث (TP3) بالكامل."}
            if tp2 > 0 and cp <= tp2:
                return {"action": "TP2_REACHED", "new_stop_loss": tp1 if tp1 > 0 else be_sl, "message": "🥈 تم تحقيق الهدف الثاني (TP2) وتفعيل تتبع الوقف."}
            if tp1 > 0 and cp <= tp1:
                return {"action": "TP1_REACHED", "move_to_breakeven": True, "new_stop_loss": be_sl, "message": "🥇 تم تحقيق الهدف الأول (TP1) ونقل الوقف إلى نقطة الدخول (Breakeven)."}

        return {"action": "HOLD", "new_stop_loss": sl, "message": "⏳ الصفقة قيد المتابعة."}
