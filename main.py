from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import ccxt
import pandas as pd
import requests
from flask import Flask, jsonify, request

from analysis import evaluate_scalping_pro

# ==============================================================================
# Configuration & Environment
# ==============================================================================
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
DEFAULT_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "").strip()
PORT = int(os.getenv("PORT", "10000"))

EXCHANGE_ID = os.getenv("EXCHANGE_ID", "bingx").strip().lower()
DB_PATH = os.getenv("BOT_DB_PATH", "bot_state.db")

MIN_LIQUIDITY_USD = float(os.getenv("MIN_LIQUIDITY_USD", "5000000"))
MIN_SCORE = int(os.getenv("SCALP_MIN_SCORE", "65"))
MIN_CONFLUENCE = int(os.getenv("SCALP_MIN_CONFLUENCE", "4"))
MIN_RR = float(os.getenv("SCALP_MIN_RR", "1.5"))

SCAN_INTERVAL_SECONDS = int(os.getenv("SCAN_INTERVAL_SECONDS", "180"))
ALERT_CHECK_SECONDS = int(os.getenv("ALERT_CHECK_SECONDS", "45"))
SIGNAL_COOLDOWN_SECONDS = int(os.getenv("SIGNAL_COOLDOWN_SECONDS", "7200"))
TP_ALERTS_ENABLED = os.getenv("TP_ALERTS", "1").strip() in ("1", "true", "True", "yes")
PRE_PUMP_ENABLED = os.getenv("PRE_PUMP_RADAR", "1").strip() in ("1", "true", "True", "yes")

MAX_SCAN_SYMBOLS = int(os.getenv("MAX_SCAN_SYMBOLS", "120"))
BATCH_MILESTONE_SIZE = int(os.getenv("BATCH_MILESTONE_SIZE", "10"))

TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}" if BOT_TOKEN else ""

app = Flask(__name__)
_db_lock = threading.Lock()
_exchange_lock = threading.Lock()
_exchange: Optional[ccxt.Exchange] = None
_ticker_cache: Dict[str, Any] = {"ts": 0.0, "data": {}}
_ohlcv_cache: Dict[Tuple[str, str], Tuple[float, pd.DataFrame]] = {}


# ==============================================================================
# Database (history & meta)
# ==============================================================================
def init_db() -> None:
    with _db_lock:
        conn = sqlite3.connect(DB_PATH)
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol TEXT NOT NULL,
                    side TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    score INTEGER NOT NULL,
                    confluence TEXT NOT NULL,
                    entry_mid REAL NOT NULL,
                    stop_loss REAL NOT NULL,
                    tp1 REAL NOT NULL,
                    tp2 REAL NOT NULL,
                    tp3 REAL NOT NULL,
                    rr_ratio REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'OPEN',
                    tp1_hit INTEGER NOT NULL DEFAULT 0,
                    tp2_hit INTEGER NOT NULL DEFAULT 0,
                    tp3_hit INTEGER NOT NULL DEFAULT 0,
                    pnl_pct REAL,
                    created_at INTEGER NOT NULL,
                    closed_at INTEGER
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    k TEXT PRIMARY KEY,
                    v TEXT NOT NULL
                )
                """
            )
            conn.commit()
        finally:
            conn.close()


def set_meta(key: str, value: str) -> None:
    with _db_lock:
        conn = sqlite3.connect(DB_PATH)
        try:
            conn.execute(
                "INSERT INTO meta(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                (key, value),
            )
            conn.commit()
        finally:
            conn.close()


def get_meta(key: str, default: Optional[str] = None) -> Optional[str]:
    with _db_lock:
        conn = sqlite3.connect(DB_PATH)
        try:
            cur = conn.execute("SELECT v FROM meta WHERE k=?", (key,))
            row = cur.fetchone()
            return row[0] if row else default
        finally:
            conn.close()


def record_signal(sig: Dict[str, Any]) -> int:
    now = int(time.time())
    with _db_lock:
        conn = sqlite3.connect(DB_PATH)
        try:
            cur = conn.execute(
                """
                INSERT INTO history (
                    symbol, side, timeframe, score, confluence,
                    entry_mid, stop_loss, tp1, tp2, tp3, rr_ratio,
                    status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?)
                """,
                (
                    sig["symbol"],
                    sig["side"],
                    sig["timeframe"],
                    int(sig["score"]),
                    f"{sig['confluence_met']}/{sig['confluence_total']}",
                    float(sig["entry_mid"]),
                    float(sig["stop_loss"]),
                    float(sig["tp1"]),
                    float(sig["tp2"]),
                    float(sig["tp3"]),
                    float(sig["rr_ratio"]),
                    now,
                ),
            )
            conn.commit()
            return int(cur.lastrowid)
        finally:
            conn.close()


def get_batch_report(limit: int = 10) -> str:
    with _db_lock:
        conn = sqlite3.connect(DB_PATH)
        try:
            rows = conn.execute(
                """
                SELECT symbol, side, score, confluence, status, pnl_pct, rr_ratio
                FROM history
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            total_closed = conn.execute(
                "SELECT COUNT(*), SUM(CASE WHEN pnl_pct > 0 THEN 1 ELSE 0 END), COALESCE(SUM(pnl_pct), 0) "
                "FROM history WHERE status != 'OPEN'"
            ).fetchone()
        finally:
            conn.close()

    closed_cnt, wins, total_pnl = total_closed or (0, 0, 0.0)
    win_rate = (wins / closed_cnt * 100.0) if closed_cnt else 0.0

    lines = [
        f"📊 <b>Batch Performance (Last {limit})</b>",
        f"Closed: <b>{closed_cnt}</b> | Win Rate: <b>{win_rate:.1f}%</b> | PnL Sum: <b>{total_pnl:+.2f}%</b>",
    ]
    for sym, side, score, conf, status, pnl, rr in rows:
        pnl_txt = f"{pnl:+.2f}%" if pnl is not None else "—"
        lines.append(f"• {sym} {side} | {score}/100 ({conf}) | R:R {rr:.2f} | {status} | {pnl_txt}")
    return "\n".join(lines)


# ==============================================================================
# Exchange & Market Data
# ==============================================================================
def get_exchange() -> ccxt.Exchange:
    global _exchange
    with _exchange_lock:
        if _exchange is None:
            cls = getattr(ccxt, EXCHANGE_ID, ccxt.bingx)
            _exchange = cls({"enableRateLimit": True, "options": {"defaultType": "swap"}})
        return _exchange


def is_usdt_swap_symbol(symbol: str) -> bool:
    s = symbol.upper()
    if not s.endswith("/USDT:USDT") and not s.endswith("/USDT"):
        return False
    bad_tokens = ("XAU", "XAG", "SPX", "NDX", "DJI", "EUR", "GBP", "JPY")
    return not any(tok in s for tok in bad_tokens)


def fetch_tickers_cached(ttl: float = 25.0) -> Dict[str, Any]:
    now = time.time()
    if now - _ticker_cache["ts"] < ttl and _ticker_cache["data"]:
        return _ticker_cache["data"]
    ex = get_exchange()
    try:
        tickers = ex.fetch_tickers()
        _ticker_cache["ts"] = now
        _ticker_cache["data"] = tickers
        return tickers
    except Exception:
        return _ticker_cache["data"] or {}


def get_ranked_usdt_symbols(min_liq: float = MIN_LIQUIDITY_USD) -> List[Tuple[str, float]]:
    tickers = fetch_tickers_cached()
    ranked: List[Tuple[str, float]] = []
    for sym, t in tickers.items():
        if not is_usdt_swap_symbol(sym):
            continue
        vol = t.get("quoteVolume")
        if vol is None:
            last = t.get("last") or t.get("close") or 0.0
            base_vol = t.get("baseVolume") or 0.0
            vol = float(last) * float(base_vol)
        vol = float(vol or 0.0)
        if vol >= min_liq:
            ranked.append((sym, vol))
    ranked.sort(key=lambda x: x[1], reverse=True)
    return ranked[:MAX_SCAN_SYMBOLS]


def fetch_ohlcv_df(symbol: str, timeframe: str, limit: int = 120, ttl: float = 45.0) -> Optional[pd.DataFrame]:
    key = (symbol, timeframe)
    now = time.time()
    cached = _ohlcv_cache.get(key)
    if cached and (now - cached[0]) < ttl:
        return cached[1].copy()

    ex = get_exchange()
    try:
        raw = ex.fetch_ohlcv(symbol, timeframe=timeframe, limit=limit)
        if not raw:
            return None
        df = pd.DataFrame(raw, columns=["ts", "open", "high", "low", "close", "volume"])
        _ohlcv_cache[key] = (now, df)
        return df.copy()
    except Exception:
        return None


def detect_pre_pump(df_15m: pd.DataFrame) -> Optional[Dict[str, float]]:
    if df_15m is None or len(df_15m) < 30:
        return None
    vol = pd.to_numeric(df_15m["volume"], errors="coerce").dropna()
    high = pd.to_numeric(df_15m["high"], errors="coerce").dropna()
    low = pd.to_numeric(df_15m["low"], errors="coerce").dropna()
    close = pd.to_numeric(df_15m["close"], errors="coerce").dropna()
    if len(vol) < 25:
        return None

    vol_avg = float(vol.iloc[-21:-1].mean() or 0.0)
    vol_mult = float(vol.iloc[-1]) / vol_avg if vol_avg > 0 else 0.0
    win_high = float(high.iloc[-12:].max())
    win_low = float(low.iloc[-12:].min())
    squeeze_pct = ((win_high - win_low) / max(win_low, 1e-12)) * 100.0
    base_6h = float(close.iloc[-24]) if len(close) >= 24 else float(close.iloc[0])
    ext_6h = ((float(close.iloc[-1]) - base_6h) / max(base_6h, 1e-12)) * 100.0

    if vol_mult >= 2.5 and squeeze_pct <= 3.2 and ext_6h < 12.0:
        return {
            "vol_mult": vol_mult,
            "squeeze_pct": squeeze_pct,
            "ext_6h": ext_6h,
            "stop": win_low * 0.995,
        }
    return None


# ==============================================================================
# Telegram Helpers
# ==============================================================================
def send_telegram(chat_id: str, text: str) -> None:
    if not BOT_TOKEN or not chat_id:
        return
    try:
        requests.post(
            f"{TG_API}/sendMessage",
            json={"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True},
            timeout=12,
        )
    except Exception:
        pass


def format_scalping_pro_message(sig: Dict[str, Any], liq_usd: float) -> str:
    side_tag = "🟢 LONG" if sig["side"] == "LONG" else "🔴 SHORT"
    liq_m = liq_usd / 1_000_000.0
    return (
        f"⚡ <b>Scalping BOT PRO</b> — {sig['symbol']} ({sig['timeframe']})\n"
        f"الاتجاه: <b>{side_tag}</b> | التقييم: <b>{sig['score']}/100</b> | التوافق: <b>{sig['confluence_met']}/{sig['confluence_total']}</b>\n"
        f"💧 السيولة: <b>{liq_m:.2f}M</b> | الحي: <code>{sig['live_price']:.6f}</code> | الإغلاق: <code>{sig['close_price']:.6f}</code>\n"
        f"🎯 الدخول: <code>{sig['entry_mid']:.6f}</code> (<code>{sig['entry_low']:.6f} - {sig['entry_high']:.6f}</code>)\n"
        f"🛑 الستوب لوز: <code>{sig['stop_loss']:.6f}</code> (-{sig['sl_pct']:.2f}%)\n"
        f"✅ TP1: <code>{sig['tp1']:.6f}</code> | TP2: <code>{sig['tp2']:.6f}</code> | TP3: <code>{sig['tp3']:.6f}</code>\n"
        f"⚖️ R:R: <b>{sig['rr_ratio']:.2f}:1</b>\n"
        f"📌 الأسباب: {', '.join(sig['reasons'])}"
    )


def analyze_symbol(symbol: str, chat_id: str, manual: bool = False) -> Optional[Dict[str, Any]]:
    tickers = fetch_tickers_cached()
    t = tickers.get(symbol, {})
    live_price = float(t.get("last") or t.get("close") or 0.0)
    liq_usd = float(t.get("quoteVolume") or 0.0)

    if not manual and liq_usd < MIN_LIQUIDITY_USD:
        return None

    df_5m = fetch_ohlcv_df(symbol, "5m", limit=120)
    df_15m = fetch_ohlcv_df(symbol, "15m", limit=80)
    if df_5m is None:
        if manual:
            send_telegram(chat_id, f"⚠️ تعذر جلب بيانات 5m لـ {symbol}")
        return None

    if PRE_PUMP_ENABLED and df_15m is not None:
        pump = detect_pre_pump(df_15m)
        if pump:
            cd_key = f"pump_cd:{symbol}"
            last_p = float(get_meta(cd_key, "0") or 0.0)
            if time.time() - last_p > SIGNAL_COOLDOWN_SECONDS:
                set_meta(cd_key, str(time.time()))
                send_telegram(
                    chat_id,
                    f"🚀 <b>PRE-PUMP RADAR</b> — {symbol}\n"
                    f"💧 سيولة: {liq_usd/1e6:.2f}M | حجم 15M: {pump['vol_mult']:.2f}x | ضغط: {pump['squeeze_pct']:.2f}%\n"
                    f"📈 امتداد 6H: {pump['ext_6h']:+.2f}% | وقف مقترح: <code>{pump['stop']:.6f}</code>",
                )

    sig = evaluate_scalping_pro(
        symbol=symbol,
        df_5m=df_5m,
        df_htf=df_15m,
        live_price=live_price or None,
        min_score=MIN_SCORE,
        min_confluence=MIN_CONFLUENCE,
        min_rr=MIN_RR,
    )
    if not sig:
        if manual:
            send_telegram(chat_id, f"ℹ️ لا توجد إشارة Scalping PRO مكتملة لـ {symbol} حالياً.")
        return None

    cd_key = f"sig_cd:{symbol}:{sig['side']}"
    last_s = float(get_meta(cd_key, "0") or 0.0)
    if not manual and (time.time() - last_s) < SIGNAL_COOLDOWN_SECONDS:
        return None

    set_meta(cd_key, str(time.time()))
    record_signal(sig)

    msg = format_scalping_pro_message(sig, liq_usd)
    send_telegram(chat_id, msg)

    # Milestone check every N recorded signals
    with _db_lock:
        conn = sqlite3.connect(DB_PATH)
        try:
            total_cnt = int(conn.execute("SELECT COUNT(*) FROM history").fetchone()[0])
        finally:
            conn.close()

    if total_cnt > 0 and total_cnt % BATCH_MILESTONE_SIZE == 0:
        send_telegram(chat_id, get_batch_report(BATCH_MILESTONE_SIZE))

    return sig


# ==============================================================================
# Background Loops (Scanner + TP/SL Alerts)
# ==============================================================================
def scanner_loop() -> None:
    while True:
        try:
            if DEFAULT_CHAT_ID:
                ranked = get_ranked_usdt_symbols(MIN_LIQUIDITY_USD)
                for sym, _vol in ranked:
                    analyze_symbol(sym, DEFAULT_CHAT_ID, manual=False)
                    time.sleep(0.35)
        except Exception:
            pass
        time.sleep(SCAN_INTERVAL_SECONDS)


def tp_alerts_loop() -> None:
    while True:
        try:
            if TP_ALERTS_ENABLED and DEFAULT_CHAT_ID:
                tickers = fetch_tickers_cached(ttl=15.0)
                with _db_lock:
                    conn = sqlite3.connect(DB_PATH)
                    try:
                        open_rows = conn.execute(
                            "SELECT id, symbol, side, entry_mid, stop_loss, tp1, tp2, tp3, tp1_hit, tp2_hit, tp3_hit "
                            "FROM history WHERE status='OPEN'"
                        ).fetchall()
                    finally:
                        conn.close()

                for row_id, sym, side, entry, sl, tp1, tp2, tp3, h1, h2, h3 in open_rows:
                    t = tickers.get(sym)
                    if not t:
                        continue
                    px = float(t.get("last") or t.get("close") or 0.0)
                    if px <= 0:
                        continue

                    is_long = side == "LONG"
                    sl_hit = (px <= sl) if is_long else (px >= sl)
                    tp1_now = (px >= tp1) if is_long else (px <= tp1)
                    tp2_now = (px >= tp2) if is_long else (px <= tp2)
                    tp3_now = (px >= tp3) if is_long else (px <= tp3)

                    pnl = ((px - entry) / entry * 100.0) if is_long else ((entry - px) / entry * 100.0)

                    if sl_hit:
                        close_trade(row_id, "SL_HIT", pnl)
                        send_telegram(DEFAULT_CHAT_ID, f"🛑 <b>SL HIT</b> — {sym} {side} | PnL: <b>{pnl:+.2f}%</b>")
                        continue

                    if tp3_now and not h3:
                        close_trade(row_id, "TP3_HIT", pnl, tp1=1, tp2=1, tp3=1)
                        send_telegram(DEFAULT_CHAT_ID, f"💎 <b>TP3 HIT</b> — {sym} {side} | PnL: <b>{pnl:+.2f}%</b>")
                    elif tp2_now and not h2:
                        mark_tp(row_id, "tp2_hit")
                        send_telegram(DEFAULT_CHAT_ID, f"✅ <b>TP2 HIT</b> — {sym} {side} | PnL: <b>{pnl:+.2f}%</b>")
                    elif tp1_now and not h1:
                        mark_tp(row_id, "tp1_hit")
                        send_telegram(DEFAULT_CHAT_ID, f"✅ <b>TP1 HIT</b> — {sym} {side} | PnL: <b>{pnl:+.2f}%</b>")
        except Exception:
            pass
        time.sleep(ALERT_CHECK_SECONDS)


def mark_tp(row_id: int, col: str) -> None:
    with _db_lock:
        conn = sqlite3.connect(DB_PATH)
        try:
            conn.execute(f"UPDATE history SET {col}=1 WHERE id=?", (row_id,))
            conn.commit()
        finally:
            conn.close()


def close_trade(row_id: int, status: str, pnl: float, tp1: Optional[int] = None, tp2: Optional[int] = None, tp3: Optional[int] = None) -> None:
    now = int(time.time())
    with _db_lock:
        conn = sqlite3.connect(DB_PATH)
        try:
            if tp3 is not None:
                conn.execute(
                    "UPDATE history SET status=?, pnl_pct=?, tp1_hit=?, tp2_hit=?, tp3_hit=?, closed_at=? WHERE id=?",
                    (status, pnl, tp1, tp2, tp3, now, row_id),
                )
            else:
