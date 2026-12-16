import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
import uuid
import warnings
from collections import deque

import ccxt
import requests
from flask import Flask, jsonify, request

from analysis import StrategyEngine

warnings.filterwarnings("ignore", category=FutureWarning)
warnings.filterwarnings("ignore", category=DeprecationWarning)
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s"
)
logger = logging.getLogger("GanaasHcBot")
app = Flask(__name__)

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
ALLOWED_CHAT_IDS = {
    c.strip() for c in os.environ.get("ALLOWED_CHAT_IDS", "").split(",") if c.strip()
}
if TELEGRAM_CHAT_ID:
    ALLOWED_CHAT_IDS.add(TELEGRAM_CHAT_ID)

DB_PATH = os.environ.get("DB_PATH", "/tmp/bot_state.db")
WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "").strip().rstrip("/")
if not WEBHOOK_URL:
    WEBHOOK_URL = os.environ.get("RENDER_EXTERNAL_URL", "").strip().rstrip("/")

bingx = ccxt.bingx(
    {
        "enableRateLimit": True,
        "timeout": 15000,
        "options": {"defaultType": "swap"},
    }
)

_http_session = requests.Session()
_http_session.headers.update(
    {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        )
    }
)

BASE_MIN_SCORE = min(max(int(os.environ.get("MIN_SIGNAL_SCORE", "70")), 50), 95)
AUTO_MIN_SCORE = min(max(int(os.environ.get("AUTO_MIN_SCORE", "70")), 50), 95)
MAX_STOP_PCT = min(max(float(os.environ.get("MAX_STOP_PCT", "9.5")), 0.3), 35.0)
BOT_CAPITAL = float(os.environ.get("BOT_CAPITAL", "10000.0"))
BOT_RISK_PER_TRADE = min(
    max(float(os.environ.get("BOT_RISK_PER_TRADE", "0.015")), 0.01), 0.02
)
MAX_FUNDING_RATE_8H = float(os.environ.get("MAX_FUNDING_RATE_8H", "0.0015"))
ALLOW_COUNTER_TREND = os.environ.get("ALLOW_COUNTER_TREND", "false").strip().lower() in (
    "1",
    "true",
    "yes",
)
MIN_ADX = float(os.environ.get("MIN_ADX", "16.0"))
MIN_RVOL = float(os.environ.get("MIN_RVOL", "1.15"))
MAX_24H_CHASE_PCT = float(os.environ.get("MAX_24H_CHASE_PCT", "80.0"))

DAILY_REPORT_SECONDS = int(os.environ.get("DAILY_REPORT_SECONDS", str(86400)))
FIVE_DAY_REPORT_SECONDS = int(os.environ.get("FIVE_DAY_REPORT_SECONDS", str(86400 * 5)))

engine = StrategyEngine(
    capital=BOT_CAPITAL,
    risk_per_trade=BOT_RISK_PER_TRADE,
    min_score=BASE_MIN_SCORE,
    max_stop_pct=MAX_STOP_PCT,
    auto_min_score=AUTO_MIN_SCORE,
    max_auto_risk_pct=2.0,
    allow_counter_trend=ALLOW_COUNTER_TREND,
    min_adx=MIN_ADX,
    min_rvol=MIN_RVOL,
    max_24h_chase_pct=MAX_24H_CHASE_PCT,
)

db_lock = threading.RLock()
exchange_lock = threading.RLock()
scan_lock = threading.Lock()
cache_lock = threading.Lock()
stats_lock = threading.Lock()

scan_stats = {
    "scanned_pairs": 0,
    "signals_sent": 0,
    "guard_alerts_sent": 0,
    "errors": 0,
}

_seen_updates = deque(maxlen=500)
_seen_lock = threading.Lock()
_all_markets_cache = []
_markets_cache_time = 0.0
_sent_signals_cache = {}
_symbol_cooldown_cache = {}
_last_symbol_direction_cache = {}  # {base_sym: {"dir": "LONG"/"SHORT", "ts": float}}
_active_pos_cache = {"items": [], "ts": 0.0}
_ohlcv_cache = {}
_ticker_cache = {}
_funding_cache = {}
_ob_cache = {}
OHLCV_CACHE_TTL_SECONDS = int(os.environ.get("OHLCV_CACHE_TTL_SECONDS", "30"))

SIGNAL_COOLDOWN_SECONDS = int(os.environ.get("SIGNAL_COOLDOWN_SECONDS", "5400"))
SYMBOL_COOLDOWN_SECONDS = int(os.environ.get("SYMBOL_COOLDOWN_SECONDS", "7200"))
OPPOSITE_FLIP_COOLDOWN_SECONDS = int(
    os.environ.get("OPPOSITE_FLIP_COOLDOWN_SECONDS", "7200")
)
MAX_TOTAL_SIGNALS_PER_SCAN = int(os.environ.get("MAX_TOTAL_SIGNALS_PER_SCAN", "6"))
MAX_PER_DIRECTION_PER_SCAN = int(os.environ.get("MAX_PER_DIRECTION_PER_SCAN", "4"))
MAX_AUTO_SCAN_SYMBOLS = int(os.environ.get("MAX_AUTO_SCAN_SYMBOLS", "0"))
MAX_MANUAL_SCAN_SYMBOLS = int(os.environ.get("MAX_MANUAL_SCAN_SYMBOLS", "0"))
MAX_POSITIONS_PER_SYMBOL = 2
POSITION_TTL_SECONDS = 86400
SCAN_INTERVAL_SECONDS = int(os.environ.get("SCAN_INTERVAL_SECONDS", "600"))

EXCLUDED_CRYPTO_PREFIXES = ("NCSK",)
EXCLUDED_CRYPTO_SUFFIXES = ("2USD", "2CHF", "2EUR", "2GBP", "2JPY")

PRIORITY_SYMBOLS = [
    "BTC/USDT:USDT",
    "ETH/USDT:USDT",
    "SOL/USDT:USDT",
    "BNB/USDT:USDT",
    "XRP/USDT:USDT",
    "SUI/USDT:USDT",
    "LINK/USDT:USDT",
    "AAVE/USDT:USDT",
    "ADA/USDT:USDT",
    "LTC/USDT:USDT",
    "NEAR/USDT:USDT",
    "RENDER/USDT:USDT",
    "TAO/USDT:USDT",
    "DOGE/USDT:USDT",
    "PEPE/USDT:USDT",
    "WLD/USDT:USDT",
    "ONDO/USDT:USDT",
    "PENDLE/USDT:USDT",
    "INJ/USDT:USDT",
    "TIA/USDT:USDT",
    "AVAX/USDT:USDT",
    "TRX/USDT:USDT",
    "TON/USDT:USDT",
    "ARB/USDT:USDT",
    "OP/USDT:USDT",
    "SEI/USDT:USDT",
    "KAS/USDT:USDT",
]


def _extract_base_symbol(symbol):
    up = str(symbol or "").strip().upper()
    base = up.split(":")[0].split("/")[0]
    if base.endswith("USDT") and len(base) > 4:
        base = base[:-4]
    return base


def _is_excluded_crypto(symbol):
    base = _extract_base_symbol(symbol)
    if any(base.startswith(p) for p in EXCLUDED_CRYPTO_PREFIXES):
        return True
    if base.startswith("NC") and any(base.endswith(s) for s in EXCLUDED_CRYPTO_SUFFIXES):
        return True
    return False


def _passes_strategy_filters(direction, signal, details, manual=False):
    if direction not in ("LONG", "SHORT") or not signal or not details:
        return False
    try:
        score = int(signal.get("score") or 0)
    except Exception:
        score = 0
    req_score = BASE_MIN_SCORE if manual else AUTO_MIN_SCORE
    if score < req_score:
        return False
    try:
        stop_pct = float(details.get("risk_pct") or 0.0)
    except Exception:
        stop_pct = 999.0
    if stop_pct <= 0 or stop_pct > MAX_STOP_PCT:
        return False
    return True


def _is_signal_stale_by_live_price(direction, live_price, signal):
    try:
        lp = float(live_price or 0.0)
        if lp <= 0:
            return False
        sl = float(signal.get("stop_loss") or 0.0)
        tps = [float(x) for x in (signal.get("take_profits") or []) if float(x or 0.0) > 0]
        tp2 = tps[1] if len(tps) >= 2 else 0.0
        tp3 = tps[2] if len(tps) >= 3 else 0.0
        entry_high = float(signal.get("entry_high") or 0.0)
        entry_low = float(signal.get("entry_low") or 0.0)

        if direction == "LONG":
            if sl > 0 and lp <= sl:
                return True
            if tp2 > 0 and lp >= tp2:
                return True
            if tp3 > 0 and lp >= tp3:
                return True
            if entry_high > 0 and lp > entry_high * 1.035:
                return True
        elif direction == "SHORT":
            if sl > 0 and lp >= sl:
                return True
            if tp2 > 0 and lp <= tp2:
                return True
            if tp3 > 0 and lp <= tp3:
                return True
            if entry_low > 0 and lp < entry_low * 0.965:
                return True
        return False
    except Exception:
        return False


def _inc_stat(key, delta=1):
    with stats_lock:
        scan_stats[key] = scan_stats.get(key, 0) + delta


def _db():
    db_dir = os.path.dirname(DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def db_query(sql, params=(), one=False):
    with db_lock:
        conn = _db()
        try:
            cur = conn.execute(sql, params)
            rows
