def _extract_quote_volume_usd(ticker: Dict[str, Any]) -> float:
    for k in ("quoteVolume",):
        v = ticker.get(k)
        if v is not None:
            try:
                fv = float(v)
                if fv > 0:
                    return fv
            except (TypeError, ValueError):
                pass
    info = ticker.get("info") or {}
    for k in ("turnover", "quoteVolume", "volume24h", "volValue"):
        v = info.get(k)
        if v is not None:
            try:
                fv = float(v)
                if fv > 0:
                    return fv
            except (TypeError, ValueError):
                pass
    last = ticker.get("last") or info.get("lastPrice")
    base_vol = ticker.get("baseVolume") or info.get("volume")
    try:
        if last and base_vol:
            return float(last) * float(base_vol)
    except (TypeError, ValueError):
        pass
    return 0.0
