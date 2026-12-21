def _get_hot_crypto_symbols(valid_crypto):
    hot = []
    try:
        tickers = ex_call(bingx.fetch_tickers)
        if isinstance(tickers, dict):
            scored = []
            valid_set = set(valid_crypto)
            for sym, t in tickers.items():
                if sym not in valid_set or _is_excluded_crypto(sym):
                    continue
                q_vol = float(t.get("quoteVolume") or 0.0)
                if q_vol < MIN_LIQUIDITY_USD:
                    continue
                chg = abs(float(t.get("percentage") or 0.0))
                if chg > 45.0:
                    continue
                scored.append((min(q_vol / 1e7, 60.0) + chg * 5.0, sym))
            scored.sort(key=lambda x: x[0], reverse=True)
            hot = [sym for _, sym in scored[:80]]
    except Exception as exc:
        logger.debug("Hot tickers rank fallback: %s", exc)
    return hot
