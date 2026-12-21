import datetime
import html
import json
import logging
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional

import ccxt
from flask import Flask
import requests

from analysis import StrategyEngine

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("QuantBotMain")

# ====== إعدادات البيئة (Render Env Vars) ======
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
SCAN_INTERVAL_SEC = int(os.getenv("SCAN_INTERVAL_SEC", "300"))
MAX_PAIRS_PER_SCAN = int(os.getenv("MAX_PAIRS_PER_SCAN", "12"))
MIN_24H_VOLUME_USD = float(os.getenv("MIN_24H_VOLUME_USD", "20000000"))
JOURNAL_FILE = os.getenv("JOURNAL_FILE", "trade_journal.json")
PORT = int(os.getenv("PORT", "10000"))
USE_BINGX_OHLCV = os.getenv("USE_BINGX_OHLCV", "0").strip() == "1"

# ====== محرك الاستراتيجية ======
engine = StrategyEngine(
    capital=float(os.getenv("CAPITAL", "10000")),
    risk_per_trade=float(os.getenv("RISK_PER_TRADE", "0.015")),
    min_score=100,
    max_stop_pct=3.0,
    max_auto_risk_pct=3.0,
    min_adx=25.0,
    min_liquidity_usd=MIN_24H_VOLUME_USD,
)

# ====== منصة BingX العامة (بدون مفاتيح API) ======
exchange = ccxt.bingx(
    {
        "enableRateLimit": True,
        "rateLimit": 1200,
        "timeout": 12000,
        "options": {"defaultType": "swap"},
    }
)

# ====== كاش + حماية سريعة ======
cache_lock = threading.Lock()
_tickers_cache: Dict[str, Any] = {"ts": 0.0, "data": {}}
_ohlcv_cache: Dict[tuple, tuple] = {}
_rate_limit_until: float = 0.0
_scan_running = False
_scan_lock = threading.Lock()
_last_cycle_info: str = "لم تبدأ بعد"
_active_source: str = "Bybit-V5"


def _is_rate_limit_err(err: Exception) -> bool:
    s = str(err)
    return "100410" in s or "Too many requests" in s or "429" in s


def _trip_rate_limit(seconds: float = 15.0) -> None:
    global _rate_limit_until
    with cache_lock:
        _rate_limit_until = max(_rate_limit_until, time.time() + seconds)
    logger.warning("Rate limit hit; backing off for %.0fs", seconds)


def _rate_limit_remaining() -> float:
    with cache_lock:
        return max(0.0, _rate_limit_until - time.time())


# ====== مصادر عامة للبيانات (Bybit -> OKX -> Binance -> BingX) ======
def _fetch_bybit_tickers() -> Dict[str, Any]:
    r = requests.get(
        "https://api.bybit.com/v5/market/tickers",
        params={"category": "linear"},
        timeout=12,
    )
    r.raise_for_status()
    rows = ((r.json().get("result") or {}).get("list")) or []
    out: Dict[str, Any] = {}
    for row in rows:
        sym_raw = str(row.get("symbol") or "")
        if not sym_raw.endswith("USDT"):
            continue
        base = sym_raw[:-4]
        if not base or not re.fullmatch(r"[A-Z0-9]{2,12}", base):
            continue
        sym = f"{base}/USDT:USDT"
        out[sym] = {
            "last": float(row.get("lastPrice") or 0.0),
            "quoteVolume": float(row.get("turnover24h") or 0.0),
            "baseVolume": float(row.get("volume24h") or 0.0),
        }
    return out


def _fetch_bybit_ohlcv(symbol: str, timeframe: str, limit: int = 230) -> List[Any]:
    base = symbol.split("/")[0].upper()
    pair = f"{base}USDT"
    interval = "240" if timeframe == "4h" else "60"
    r = requests.get(
        "https://api.bybit.com/v5/market/kline",
        params={
            "category": "linear",
            "symbol": pair,
            "interval": interval,
            "limit": min(max(limit, 50), 500),
        },
        timeout=12,
    )
    r.raise_for_status()
    rows = ((r.json().get("result") or {}).get("list")) or []
    # Bybit يرجع الأحدث أولاً؛ نعكس الترتيب ليصبح تصاعدياً
    rows = list(reversed(rows))
    out: List[Any] = []
    for row in rows:
        if len(row) < 6:
            continue
        out.append([
            int(row[0]),
            float(row[1]),
            float(row[2]),
            float(row[3]),
            float(row[4]),
            float(row[5]),
        ])
    return out


def _fetch_okx_tickers() -> Dict[str, Any]:
    r = requests.get(
        "https://www.okx.com/api/v5/market/tickers",
        params={"instType": "SWAP"},
        timeout=12,
    )
    r.raise_for_status()
    rows = r.json().get("data") or []
    out: Dict[str, Any] = {}
    for row in rows:
        inst = str(row.get("instId") or "")
        if not inst.endswith("-USDT-SWAP"):
            continue
        base = inst.split("-")[0].upper()
        if not base or not re.fullmatch(r"[A-Z0-9]{2,12}", base):
            continue
        sym = f"{base}/USDT:USDT"
        last_px = float(row.get("last") or 0.0)
        vol_ccy = float(row.get("volCcy24h") or 0.0)
        out[sym] = {
            "last": last_px,
            "quoteVolume": vol_ccy,
            "baseVolume": float(row.get("vol24h") or 0.0),
        }
    return out


def _fetch_okx_ohlcv(symbol: str, timeframe: str, limit: int = 230) -> List[Any]:
    base = symbol.split("/")[0].upper()
    inst = f"{base}-USDT-SWAP"
    bar = "4H" if timeframe == "4h" else "1H"
    r = requests.get(
        "https://www.okx.com/api/v5/market/candles",
        params={"instId": inst, "bar": bar, "limit": str(min(max(limit, 50), 300))},
        timeout=12,
    )
    r.raise_for_status()
    rows = list(reversed(r.json().get("data") or []))
    out: List[Any] = []
    for row in rows:
        if len(row) < 6:
            continue
        out.append([
            int(row[0]),
            float(row[1]),
            float(row[2]),
            float(row[3]),
            float(row[4]),
            float(row[5]),
        ])
    return out


def _fetch_binance_fapi_tickers() -> Dict[str, Any]:
    r = requests.get("https://fapi.binance.com/fapi/v1/ticker/24hr", timeout=12)
    r.raise_for_status()
    rows = r.json()
    out: Dict[str, Any] = {}
    for row in rows:
        sym_raw = str(row.get("symbol") or "")
        if not sym_raw.endswith("USDT"):
            continue
        base = sym_raw[:-4]
        if not base or not re.fullmatch(r"[A-Z0-9]{2,12}", base):
            continue
        sym = f"{base}/USDT:USDT"
        out[sym] = {
            "last": float(row.get("lastPrice") or 0.0),
            "quoteVolume": float(row.get("quoteVolume") or 0.0),
            "baseVolume": float(row.get("volume") or 0.0),
        }
    return out


def _fetch_binance_fapi_ohlcv(symbol: str, timeframe: str, limit: int = 230) -> List[Any]:
    base = symbol.split("/")[0].upper()
    pair = f"{base}USDT"
    interval = "4h" if timeframe == "4h" else "1h"
    r = requests.get(
        "https://fapi.binance.com/fapi/v1/klines",
        params={"symbol": pair, "interval": interval, "limit": min(limit, 500)},
        timeout=12,
    )
    r.raise_for_status()
    rows = r.json()
    return [
        [
            int(row[0]),
            float(row[1]),
            float(row[2]),
            float(row[3]),
            float(row[4]),
            float(row[5]),
        ]
        for row in rows
    ]


def _fetch_tickers_cached(ttl: float = 180.0) -> Dict[str, Any]:
    global _active_source
    now = time.time()
    with cache_lock:
        if _tickers_cache["data"] and (now - _tickers_cache["ts"]) < ttl:
            return _tickers_cache["data"]

    for name, fn in (
        ("Bybit-V5", _fetch_bybit_tickers),
        ("OKX-SWAP", _fetch_okx_tickers),
        ("Binance-FAPI", _fetch_binance_fapi_tickers),
    ):
        try:
            data = fn()
            if data:
                with cache_lock:
                    _tickers_cache["ts"] = time.time()
                    _tickers_cache["data"] = data
                _active_source = name
                return data
        except Exception as e:
            logger.warning("Tickers source %s failed: %s", name, e)

    if USE_BINGX_OHLCV and _rate_limit_remaining() <= 0:
        try:
            data = exchange.fetch_tickers()
            with cache_lock:
                _tickers_cache["ts"] = time.time()
                _tickers_cache["data"] = data
            _active_source = "BingX"
            return data
        except Exception as e:
            if _is_rate_limit_err(e):
                _trip_rate_limit(20.0)
            logger.error("fetch_tickers error: %s", e)

    with cache_lock:
        return _tickers_cache["data"] or {}


def _fetch_ohlcv_cached(symbol: str, timeframe: str, limit: int = 230, ttl: float = 300.0) -> List[Any]:
    global _active_source
    key = (symbol, timeframe)
    now = time.time()
    with cache_lock:
        cached = _ohlcv_cache.get(key)
        if cached and (now - cached[0]) < ttl:
            return cached[1]

    errors: List[str] = []
    sources = (
        [("BingX", lambda: exchange.fetch_ohlcv(symbol, timeframe=timeframe, limit=limit))]
        if USE_BINGX_OHLCV
        else []
    ) + [
        ("Bybit-V5", lambda: _fetch_bybit_ohlcv(symbol, timeframe=timeframe, limit=limit)),
        ("OKX-SWAP", lambda: _fetch_okx_ohlcv(symbol, timeframe=timeframe, limit=limit)),
        ("Binance-FAPI", lambda: _fetch_binance_fapi_ohlcv(symbol, timeframe=timeframe, limit=limit)),
    ]

    for name, fn in sources:
        if name == "BingX" and _rate_limit_remaining() > 0:
            continue
        try:
            data = fn()
            if data and len(data) >= 60:
                with cache_lock:
                    _ohlcv_cache[key] = (time.time(), data)
                _active_source = name
                return data
        except Exception as e:
            if name == "BingX" and _is_rate_limit_err(e):
                _trip_rate_limit(20.0)
            errors.append(f"{name}: {e}")

    raise RuntimeError(" | ".join(errors[-2:]) if errors else "All OHLCV sources failed")


# ====== Flask لإبقاء الخدمة حيّة على Render ======
app = Flask(__name__)


@app.route("/")
@app.route("/health")
def health() -> tuple[str, int]:
    return "OK - Quant EMA/ADX Bot Running", 200


# ====== إدارة سجل الصفقات (Journal) ======
journal_lock = threading.Lock()


def _load_journal() -> Dict[str, Any]:
    if not os.path.exists(JOURNAL_FILE):
        return {"open": [], "closed": [], "last_alert_count": 0}
    try:
        with open(JOURNAL_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("invalid journal")
            data.setdefault("open", [])
            data.setdefault("closed", [])
            data.setdefault("last_alert_count", 0)
            return data
    except Exception as e:
        logger.warning("Failed to load journal: %s", e)
        return {"open": [], "closed": [], "last_alert_count": 0}


def _save_journal(data: Dict[str, Any]) -> None:
    try:
        with open(JOURNAL_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.warning("Failed to save journal: %s", e)


# ====== إرسال رسائل تليجرام ======
def send_telegram(text: str, chat_id: Optional[str] = None, plain: bool = False) -> None:
    cid = (chat_id or TELEGRAM_CHAT_ID).strip()
    if not TELEGRAM_BOT_TOKEN or not cid:
        logger.info("[TELEGRAM DRY-RUN]\n%s", text)
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload: Dict[str, Any] = {"chat_id": cid, "text": text}
    if not plain:
        payload["parse_mode"] = "HTML"
    try:
        r = requests.post(url, json=payload, timeout=12)
        if r.status_code == 400 and not plain and "parse entities" in r.text:
            plain_text = re.sub(r"<[^>]+>", "", text)
            r = requests.post(url, json={"chat_id": cid, "text": plain_text}, timeout=12)
        if not r.ok:
            logger.warning("Telegram non-200: %s %s", r.status_code, r.text[:200])
    except Exception as e:
        logger.error("Telegram send error: %s", e)


def clear_webhook_if_any() -> None:
    if not TELEGRAM_BOT_TOKEN:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/deleteWebhook"
    try:
        r = requests.post(url, json={"drop_pending_updates": True}, timeout=12)
        logger.info("deleteWebhook response: %s", r.text)
    except Exception as e:
        logger.warning("deleteWebhook failed: %s", e)


# ====== قالب رسالة الإشارة ======
def format_signal_message(symbol: str, payload: Dict[str, Any]) -> str:
    direction = payload.get("direction", "WAIT")
    dir_ar = "شراء LONG" if direction == "LONG" else "بيع SHORT"
    entry = payload.get("entry_price", 0)
    sl = payload.get("stop_loss", 0)
    tps = payload.get("take_profits", [0, 0])
    tp1 = tps[0] if len(tps) > 0 else 0
    tp2 = tps[1] if len(tps) > 1 else 0
    risk_pct = payload.get("details", {}).get("risk_pct", 0)
    reason = html.escape(str(payload.get("reason", "")))

    return (
        f"• <b>العملة:</b> {html.escape(symbol)}\n"
        f"• <b>نوع الصفقة:</b> {dir_ar}\n"
        f"• <b>الفريم الزمني:</b> 1H (مؤكد من 4H)\n"
        f"• <b>منطقة الدخول:</b> {entry}\n"
        f"• <b>وقف الخسارة (SL):</b> {sl} ({risk_pct}%)\n"
        f"• <b>الهدف الأول (TP1):</b> {tp1} (تأمين الصفقة Break-Even وحجز 50%)\n"
        f"• <b>الهدف الثاني (TP2):</b> {tp2}\n"
        f"• <b>سبب الدخول الفني:</b> {reason}"
    )


# ====== تقارير الجورنال وتنبيه كل 10 صفقات ======
def build_summary_report(closed: List[Dict[str, Any]], title: str) -> str:
    if not closed:
        return f"<b>{html.escape(title)}</b>\nلا توجد صفقات مغلقة حتى الآن."

    wins = sum(1 for t in closed if t.get("result") == "WIN")
    losses = sum(1 for t in closed if t.get("result") == "LOSS")
    bes = sum(1 for t in closed if t.get("result") == "BE")
    total = len(closed)
    win_rate = (wins / total) * 100.0 if total else 0.0

    lines = [
        f"📊 <b>{html.escape(title)}</b>",
        f"• إجمالي الصفقات: <b>{total}</b>",
        f"• الكسبانة (WIN): <b>{wins}</b>",
        f"• الخاسرة (LOSS): <b>{losses}</b>",
        f"• التعادل/التأمين (BE): <b>{bes}</b>",
        f"• نسبة الفوز: <b>{win_rate:.1f}%</b>",
        "",
        "<b>آخر الصفقات:</b>",
    ]
    for t in closed[-10:]:
        icon = "✅" if t["result"] == "WIN" else ("❌" if t["result"] == "LOSS" else "⚖️")
        lines.append(
            f"{icon} {html.escape(str(t['symbol']))} | {t['direction']} | {t['result']} | {t.get('pnl_pct', 0):+.2f}%"
        )
    return "\n".join(lines)


def check_and_send_10_trade_alert(data: Dict[str, Any]) -> None:
    closed = data.get("closed", [])
    total = len(closed)
    last_alert = int(data.get("last_alert_count", 0))

    if total >= 10 and (total // 10) > (last_alert // 10):
        batch = closed[-10:]
        report = build_summary_report(
            batch, f"تنبيه كل 10 صفقات (العينة #{total - 9} إلى #{total})"
        )
        send_telegram(report)
        data["last_alert_count"] = (total // 10) * 10
        _save_journal(data)


# ====== تحديث الصفقات المفتوحة (TP1/BE/TP2/SL) ======
def monitor_open_positions() -> None:
    with journal_lock:
        data = _load_journal()
        open_trades = data.get("open", [])
        if not open_trades:
            return

        tickers = _fetch_tickers_cached(ttl=60.0)
        still_open = []
        changed = False

        for trade in open_trades:
            sym = trade["symbol"]
            t = tickers.get(sym) or {}
            px = float(t.get("last") or 0)
            if px <= 0:
                still_open.append(trade)
                continue

            is_long = trade["direction"] == "LONG"
            entry = float(trade["entry"])
            sl = float(trade["sl"])
            tp1 = float(trade["tp1"])
            tp2 = float(trade["tp2"])
            tp1_hit = bool(trade.get("tp1_hit", False))

            if not tp1_hit:
                if (is_long and px >= tp1) or ((not is_long) and px <= tp1):
                    trade["tp1_hit"] = True
                    trade["sl"] = entry
                    tp1_hit = True
                    changed = True
                    send_telegram(
                        f"🎯 <b>TP1 تحقق — تأمين الصفقة Break-Even</b>\n{html.escape(sym)} | {trade['direction']} | السعر: {px}"
                    )

            if (is_long and px >= tp2) or ((not is_long) and px <= tp2):
                pnl = ((tp2 - entry) / entry * 100.0) if is_long else ((entry - tp2) / entry * 100.0)
                trade["result"] = "WIN"
                trade["exit_price"] = tp2
                trade["pnl_pct"] = round(pnl, 2)
                trade["closed_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                data["closed"].append(trade)
                changed = True
                send_telegram(f"✅ <b>إغلاق على ربح (TP2)</b>\n{html.escape(sym)} | {trade['direction']} | {pnl:+.2f}%")
                continue

            if (is_long and px <= sl) or ((not is_long) and px >= sl):
                if tp1_hit:
                    trade["result"] = "BE"
                    trade["pnl_pct"] = 0.0
                    send_telegram(f"⚖️ <b>إغلاق على الدخول (Break-Even)</b>\n{html.escape(sym)} | {trade['direction']}")
                else:
                    pnl = ((sl - entry) / entry * 100.0) if is_long else ((entry - sl) / entry * 100.0)
                    trade["result"] = "LOSS"
                    trade["pnl_pct"] = round(pnl, 2)
                    send_telegram(f"❌ <b>ضرب وقف الخسارة (SL)</b>\n{html.escape(sym)} | {trade['direction']} | {pnl:+.2f}%")
                trade["exit_price"] = sl
                trade["closed_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                data["closed"].append(trade)
                changed = True
                continue

            still_open.append(trade)

        if changed:
            data["open"] = still_open
            _save_journal(data)
            check_and_send_10_trade_alert(data)


# ====== فلترة الأزواج القياسية واستبعاد العقود المرمّزة ======
def is_valid_crypto_swap_symbol(symbol: str) -> bool:
    sym = (symbol or "").upper().strip()
    if not sym.endswith("/USDT:USDT"):
        return False
    base = sym.split("/")[0]
    if not base or not re.fullmatch(r"[A-Z0-9]{2,12}", base):
        return False
    blocked_prefixes = ("NCSK", "STOCK", "ETF", "2USD", "3L", "3S", "5L", "5S")
    if base.startswith(blocked_prefixes) or "USD" in base:
        return False
    return True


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
    return 0.0


def get_liquid_usdt_pairs() -> List[Dict[str, Any]]:
    tickers = _fetch_tickers_cached(ttl=180.0)
    if not tickers:
        return []

    pairs = []
    for sym, t in tickers.items():
        if not is_valid_crypto_swap_symbol(sym):
            continue
        qvol = _extract_quote_volume_usd(t)
        if qvol >= MIN_24H_VOLUME_USD:
            pairs.append({"symbol": sym, "vol": qvol})
    pairs.sort(key=lambda x: x["vol"], reverse=True)
    limit_n = min(max(MAX_PAIRS_PER_SCAN, 1), 25)
    return pairs[:limit_n]


# ====== فحص زوج واحد ======
def scan_symbol_with_diag(
    symbol: str, vol_24h_usd: Optional[float] = None
) -> tuple[Optional[Dict[str, Any]], List[str]]:
    try:
        ohlcv_1h = _fetch_ohlcv_cached(symbol, "1h", limit=230, ttl=300.0)
        time.sleep(0.15)
        ohlcv_4h = _fetch_ohlcv_cached(symbol, "4h", limit=230, ttl=480.0)
    except Exception as e:
        logger.warning("OHLCV error %s: %s", symbol, e)
        return None, [f"OHLCV error: {e}"]

    try:
        direction, _, payload = engine.analyze_multi_timeframe(
            ohlcv_4h=ohlcv_4h,
            ohlcv_1h=ohlcv_1h,
            asset_type="crypto",
            volume_24h_usd=vol_24h_usd,
        )
    except Exception as e:
        logger.error("Engine error %s: %s", symbol, e)
        return None, [f"Engine error: {e}"]

    reasons = payload.get("reasons") or payload.get("details", {}).get("reasons") or []
    if direction in ("LONG", "SHORT"):
        return payload, [str(r) for r in reasons]
    return None, [str(r) for r in reasons]


# ====== حلقة الفحص التلقائي ======
def scanner_loop() -> None:
    global _last_cycle_info
    logger.info("Scanner loop started (interval=%ss, bingx_ohlcv=%s)", SCAN_INTERVAL_SEC, USE_BINGX_OHLCV)
    time.sleep(4)
    while True:
        try:
            monitor_open_positions()
            pairs = get_liquid_usdt_pairs()
            logger.info("Scanner cycle: %d liquid pairs (source=%s)", len(pairs), _active_source)
            with journal_lock:
                open_syms = {t["symbol"] for t in _load_journal().get("open", [])}

            reject_counts: Dict[str, int] = {}
            signals_sent = 0
            for item in pairs:
                sym = item["symbol"]
                if sym in open_syms:
                    continue
                payload, reasons = scan_symbol_with_diag(sym, vol_24h_usd=item["vol"])
                if payload:
                    send_telegram(format_signal_message(sym, payload))
                    signals_sent += 1
                    with journal_lock:
                        data = _load_journal()
                        data["open"].append(
                            {
                                "id": payload.get("signal_id"),
                                "symbol": sym,
                                "direction": payload["direction"],
                                "entry": payload["entry_price"],
                                "sl": payload["stop_loss"],
                                "tp1": payload["take_profits"][0],
                                "tp2": payload["take_profits"][1],
                                "tp1_hit": False,
                                "opened_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                            }
                        )
                        _save_journal(data)
                        open_syms.add(sym)
                else:
                    key = reasons[0] if reasons else "WAIT"
                    reject_counts[key] = reject_counts.get(key, 0) + 1
                time.sleep(0.2)

            top_rejects = sorted(reject_counts.items(), key=lambda x: x[1], reverse=True)[:5]
            _last_cycle_info = f"{datetime.datetime.now(datetime.timezone.utc).strftime('%H:%M:%S')} UTC | pairs={len(pairs)} | signals={signals_sent}"
            logger.info("Top rejects: %s", top_rejects)
        except Exception as e:
            logger.error("Scanner loop error: %s", e)
        time.sleep(SCAN_INTERVAL_SEC)


def _run_manual_scan(chat_id: str) -> None:
    global _scan_running
    with _scan_lock:
        if _scan_running:
            send_telegram("⏳ الفحص اليدوي شغال بالفعل، انتظر ثواني...", chat_id, plain=True)
            return
        _scan_running = True

    try:
        pairs = get_liquid_usdt_pairs()[:8]
        found = 0
        diag_lines = []
        for item in pairs:
            payload, reasons = scan_symbol_with_diag(item["symbol"], vol_24h_usd=item["vol"])
            if payload:
                send_telegram(format_signal_message(item["symbol"], payload), chat_id)
                found += 1
            elif len(diag_lines) < 5:
                diag_lines.append(f"{item['symbol']}: {', '.join(reasons[:2]) or 'WAIT'}")
            time.sleep(0.2)
        if found == 0:
            diag_txt = "\n".join(diag_lines) if diag_lines else "لا توجد أزواج مطابقة"
            send_telegram(
                "لا توجد صفقات آمنة حالياً - السوق في حالة تذبذب أو عدم وضوح اتجاه\n" + diag_txt,
                chat_id,
                plain=True,
            )
    finally:
        with _scan_lock:
            _scan_running = False


# ====== معالجة أوامر تليجرام ======
def handle_command(text: str, chat_id: str) -> None:
    clean = re.sub(r"[:\s]+$", "", text.strip())
    cmd = clean.split()[0].lower() if clean else ""

    if cmd in ("/start", "/help"):
        send_telegram(
            "<b>أوامر البوت:</b>\n"
            "• <code>/ping</code> — فحص سرعة استجابة البوت\n"
            "• <code>/status</code> — حالة آخر دورة فحص\n"
            "• <code>/scan</code> — فحص فوري لأعلى 8 أزواج سيولة\n"
            "• <code>/journal</code> — ملخص الصفقات المغلقة\n"
            "• <code>/open</code> — الصفقات المفتوحة\n"
            "• أو اكتب اسم أي عملة مثل <code>BTC</code> أو <code>SOL</code>.",
            chat_id,
        )
        return

    if cmd == "/ping":
        send_telegram("🏓 شغال وجاهز.", chat_id, plain=True)
        return

    if cmd == "/status":
        send_telegram(f"📡 {_last_cycle_info} | source={_active_source}", chat_id, plain=True)
        return

    with journal_lock:
        data = _load_journal()

    if cmd == "/journal":
        send_telegram(build_summary_report(data["closed"], "سجل الصفقات (Journal)"), chat_id)
        return

    if cmd == "/report5":
        send_telegram(build_summary_report(data["closed"][-5:], "تقرير آخر 5 صفقات"), chat_id)
        return

    if cmd == "/report10":
        send_telegram(build_summary_report(data["closed"][-10:], "تقرير آخر 10 صفقات"), chat_id)
        return

    if cmd == "/open":
        op = data.get("open", [])
        if not op:
            send_telegram("لا توجد صفقات مفتوحة حالياً.", chat_id, plain=True)
            return
        lines = ["الصفقات المفتوحة:"]
        for t in op:
            be = " (BE)" if t.get("tp1_hit") else ""
            lines.append(f"• {t['symbol']} | {t['direction']}{be} | Entry: {t['entry']} | SL: {t['sl']}")
        send_telegram("\n".join(lines), chat_id, plain=True)
        return

    if cmd == "/clearpos":
        with journal_lock:
            _save_journal({"open": [], "closed": [], "last_alert_count": 0})
        send_telegram("تم مسح سجل الصفقات والبدء من الصفر.", chat_id, plain=True)
        return

    if cmd == "/scan":
        send_telegram("🔎 جاري فحص أعلى 8 أزواج سيولة...", chat_id, plain=True)
        threading.Thread(target=_run_manual_scan, args=(chat_id,), daemon=True).start()
        return

    if cmd.startswith("/"):
        send_telegram("الأمر غير معروف. اكتب /help لعرض الأوامر.", chat_id, plain=True)
        return

    base = clean.upper().replace("/USDT:USDT", "").replace("/USDT", "").replace("USDT", "")
    sym = f"{base}/USDT:USDT"
    if not is_valid_crypto_swap_symbol(sym):
        send_telegram(f"❌ الأصل {clean}: غير مدعوم كزوج كريبتو قياسي.", chat_id, plain=True)
        return

    tickers = _fetch_tickers_cached(ttl=120.0)
    t = tickers.get(sym)
    qvol = _extract_quote_volume_usd(t) if t else MIN_24H_VOLUME_USD

    payload, reasons = scan_symbol_with_diag(sym, vol_24h_usd=qvol)
    if payload:
        send_telegram(format_signal_message(sym, payload), chat_id)
    else:
        diag = " | ".join(reasons[:4]) if reasons else "شروط الدخول غير مكتملة"
        send_telegram(
            "لا توجد صفقات آمنة حالياً - السوق في حالة تذبذب أو عدم وضوح اتجاه\n"
            f"تشخيص {base}: {diag}",
            chat_id,
            plain=True,
        )


def telegram_polling_loop() -> None:
    if not TELEGRAM_BOT_TOKEN:
        logger.warning("TELEGRAM_BOT_TOKEN not set; polling disabled.")
        return
    clear_webhook_if_any()
    offset = 0
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates"
    while True:
        try:
            r = requests.get(url, params={"offset": offset, "timeout": 25}, timeout=35)
            body = r.json()
            for upd in body.get("result", []):
                offset = upd["update_id"] + 1
                msg = upd.get("message") or {}
                txt = msg.get("text") or ""
                cid = str((msg.get("chat") or {}).get("id") or "")
                if txt and cid:
                    threading.Thread(target=handle_command, args=(txt, cid), daemon=True).start()
        except Exception as e:
            logger.debug("Polling error: %s", e)
            time.sleep(2)


def start_background_workers() -> None:
    try:
        threading.Thread(target=scanner_loop, daemon=True).start()
        threading.Thread(target=telegram_polling_loop, daemon=True).start()
    except Exception as e:
        logger.error("Failed to start background threads: %s", e)


start_background_workers()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT)
