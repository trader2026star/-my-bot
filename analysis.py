import uuid
import numpy as np
import pandas as pd


class StrategyEngine:
    """Institutional Trend & Momentum System (V1.3 + Selective Early Breakout) — Signal-Only Engine."""

    def __init__(
        self,
        capital=10000.0,
        risk_per_trade=0.01,
        min_score=70,
        max_stop_pct=5.5,
        auto_min_score=78,
        max_auto_risk_pct=6.0,
    ):
        self.capital = float(capital) if capital and float(capital) > 0 else 10000.0
        risk_val = float(risk_per_trade) if risk_per_trade else 0.01
        if risk_val > 0.02:
            risk_val = 0.02
        elif risk_val < 0.005:
            risk_val = 0.005
        self.risk_per_trade = risk_val
        self.min_score = int(min_score) if min_score is not None else 70
        self.max_stop_pct = float(max_stop_pct) if max_stop_pct and float(max_stop_pct) > 1.0 else 5.5
        self.auto_min_score = int(auto_min_score) if auto_min_score is not None else 78
        self.max_auto_risk_pct = (
            float(max_auto_risk_pct) if max_auto_risk_pct and float(max_auto_risk_pct) > 1.0 else 6.0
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
        s = pd.to_numeric(series, errors="coerce")
        p = max(1, int(period))
        return s.ewm(span=p, adjust=False).mean()

    def calculate_sma(self, series, period):
        s = pd.to_numeric(series, errors="coerce")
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
                out[l] = {"upper": 0.0, "lower": 0.0, "mid": 0.0}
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
            return {"obv_trend": "FLAT", "vwap": 0.0, "rvol_20": 1.0, "rvol_50": 1.0}
        close = df["close"].astype(float)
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

        return {
            "obv_trend": obv_trend,
            "vwap": vwap,
            "rvol_20": rvol_20,
            "rvol_50": rvol_50,
            "sma20": sma20,
            "sma50": sma50,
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
                "support": float(df["low"].min()) if df is not None and not df.empty else 0.0,
                "resistance": float(df["high"].max()) if df is not None and not df.empty else 0.0,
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

        hh_hl = (h2 > h1 + min_move * 0.5) and (l2 > l1 + min_move * 0.5)
        lh_ll = (h2 < h1 - min_move * 0.5) and (l2 < l1 - min_move * 0.5)

        bos_bull = (last_close > h2 + min_move * 0.4) and (prev_close <= h2)
        bos_bear = (last_close < l2 - min_move * 0.4) and (prev_close >= l2)
        choch_bull = lh_ll and (last_close > h2 + min_move * 0.4)
        choch_bear = hh_hl and (last_close < l2 - min_move * 0.4)

        sweep_low = (last_low < prev_low - min_move * 0.35) and (last_close > prev_low)
        sweep_high = (last_high > prev_high + min_move * 0.35) and (last_close < prev_high)

        ob_zone = None
        for idx in range(len(df) - 2, max(0, len(df) - 10), -1):
            if closes[idx] < opens[idx] and closes[idx + 1] > highs[idx]:
                ob_zone = (float(lows[idx]), float(highs[idx]))
                break
            if closes[idx] > opens[idx] and closes[idx + 1] < lows[idx]:
                ob_zone = (float(lows[idx]), float(highs[idx]))
                break

        fvg_zone = None
        for idx in range(len(df) - 1, max(1, len(df) - 8), -1):
            if lows[idx] > highs[idx - 2]:
                fvg_zone = (float(highs[idx - 2]), float(lows[idx]))
                break
            if highs[idx] < lows[idx - 2]:
                fvg_zone = (float(highs[idx]), float(lows[idx - 2]))
                break

        if hh_hl or bos_bull or choch_bull:
            structure = "BULLISH_SMC"
        elif lh_ll or bos_bear or choch_bear:
            structure = "BEARISH_SMC"
        else:
            structure = "RANGE_SMC"

        return {
            "structure": structure,
            "bos_bull": bool(bos_bull),
            "bos_bear": bool(bos_bear),
            "choch_bull": bool(choch_bull),
            "choch_bear": bool(choch_bear),
            "sweep_low": bool(sweep_low),
            "sweep_high": bool(sweep_high),
            "support": prev_low,
            "resistance": prev_high,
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

    def _detect_early_breakout(self, direction, df_4h, df_1h, df_15m, vol_info, smc_info, regime):
        """Selective early launch radar on 1H & 15M backed by confirmed breakout + volume + OBV alignment."""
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
        vol_surge = rvol >= 1.30

        if direction == "LONG":
            breakout_or_pivot = (c_1h >= high_20_1h * 1.001) or (
                c_1h > ema20_1h and (smc_info.get("bos_bull") or smc_info.get("choch_bull"))
            )
            obv_ok = obv_t == "RISING"
        else:
            breakout_or_pivot = (c_1h <= low_20_1h * 0.999) or (
                c_1h < ema20_1h and (smc_info.get("bos_bear") or smc_info.get("choch_bear"))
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
        bonus = 7.0 if (ready and rvol >= 1.55) else (5.0 if ready else 0.0)
        return ready, bonus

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
    ):
        price = float(current_price)
        atr = max(float(atr_val or 0.0), price * 0.003)

        e_low = float(entry_low) if entry_low and float(entry_low) > 0 else price - 0.18 * atr
        e_high = float(entry_high) if entry_high and float(entry_high) > 0 else price + 0.18 * atr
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

        if direction == "LONG":
            struct_sl = float(support) - 0.25 * atr if support and float(support) < entry_ref else entry_ref - 1.3 * atr
            atr_sl = entry_ref - 1.35 * atr
            sl = max(struct_sl, atr_sl)
            if sl >= entry_ref:
                sl = entry_ref * 0.985
            if (entry_ref - sl) > max_stop_dist:
                sl = entry_ref - max_stop_dist
            risk_per_unit = max(entry_ref - sl, price * 0.002)

            tp1 = entry_ref + 1.5 * risk_per_unit
            tp2 = entry_ref + 2.5 * risk_per_unit
            if resistance and float(resistance) > tp1 * 1.03:
                tp2 = min(float(resistance) * 0.995, entry_ref + 3.5 * risk_per_unit)
            tp3 = max(tp2 + 1.2 * risk_per_unit, entry_ref + 4.0 * risk_per_unit)
            far_sl = min(sl - 0.65 * atr, float(support) - 0.75 * atr) if support else sl - 0.65 * atr
        else:
            struct_sl = float(resistance) + 0.25 * atr if resistance and float(resistance) > entry_ref else entry_ref + 1.3 * atr
            atr_sl = entry_ref + 1.35 * atr
            sl = min(struct_sl, atr_sl)
            if sl <= entry_ref:
                sl = entry_ref * 1.015
            if (sl - entry_ref) > max_stop_dist:
                sl = entry_ref + max_stop_dist
            risk_per_unit = max(sl - entry_ref, price * 0.002)

            tp1 = entry_ref - 1.5 * risk_per_unit
            tp2 = entry_ref - 2.5 * risk_per_unit
            if support and float(support) < tp1 * 0.97:
                tp2 = max(float(support) * 1.005, entry_ref - 3.5 * risk_per_unit)
            tp3 = min(tp2 - 1.2 * risk_per_unit, entry_ref - 4.0 * risk_per_unit)
            far_sl = max(sl + 0.65 * atr, float(resistance) + 0.75 * atr) if resistance else sl + 0.65 * atr

        risk_pct = round((risk_per_unit / max(entry_ref, 1e-9)) * 100.0, 2)
        risk_amount_usd = self.capital * (eff_risk_pct / 100.0)
        units = risk_amount_usd / max(risk_per_unit, 1e-9)
        pos_units_str = f"{units:.4f}" if units < 10 else f
