"""
╔══════════════════════════════════════════════════════════════╗
║     SHIB SHORT BOT — Manual Telegram Control                ║
║     You decide. Bot executes instantly.                     ║
╚══════════════════════════════════════════════════════════════╝

TELEGRAM COMMANDS:
  /short        → Opens SHORT at current market price
  /tp 0.00650   → Sets Take Profit at your price
  /close        → Emergency close position NOW
  /status       → Show position & PnL
  /balance      → Show wallet balance
  /help         → Show all commands
"""

import time
import math
import json
import logging
import threading
import requests
from datetime import datetime
from binance.client import Client
from binance.enums import *
from binance.exceptions import BinanceAPIException

# ─────────────────────────────────────────────────────
#  ★ FILL IN YOUR 4 KEYS HERE ★
# ─────────────────────────────────────────────────────
BINANCE_API_KEY    = "YOUR_BINANCE_API_PUBLIC_KEY"
BINANCE_API_SECRET = "YOUR_BINANCE_API_SECRET_KEY"
TELEGRAM_BOT_TOKEN = "YOUR_TELEGRAM_BOT_TOKEN"
TELEGRAM_CHAT_ID   = "YOUR_TELEGRAM_CHAT_ID"

# ─────────────────────────────────────────────────────
#  FIXED SETTINGS (never changes)
# ─────────────────────────────────────────────────────
SYMBOL       = "1000SHIBUSDT"
LEVERAGE     = 5       # Fixed 5x
CAPITAL_PCT  = 10      # Fixed 10% of wallet
TRADES_FILE  = "trades.json"   # Persistent trade history

# ─────────────────────────────────────────────────────
#  LOGGING
# ─────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)s  %(message)s",
    handlers=[
        logging.FileHandler("bot_log.txt"),
        logging.StreamHandler()
    ]
)
log = logging.getLogger(__name__)

# Global client
client = None

# State — tracks pending TP after /short
state = {
    "waiting_for_tp": False,   # True after /short, waiting for /tp
    "open_qty":       0,       # Qty of open position
    "entry_price":    0,       # Entry price of open position
    "tp_set":         False,   # Whether TP has been set
    "entry_time":     None,    # Datetime when position was opened
    "trade_history":  [],      # List of completed trades (in-memory)
}


# ═══════════════════════════════════════════════════
#  TELEGRAM HELPERS
# ═══════════════════════════════════════════════════

def send_telegram(message):
    """Send message to your Telegram."""
    try:
        url  = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        data = {
            "chat_id":    TELEGRAM_CHAT_ID,
            "text":       message,
            "parse_mode": "HTML"
        }
        requests.post(url, json=data, timeout=10)
    except Exception as e:
        log.error(f"Telegram send error: {e}")


def get_updates(offset=None):
    """Poll Telegram for new messages."""
    try:
        url    = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates"
        params = {"timeout": 10, "offset": offset}
        resp   = requests.get(url, params=params, timeout=15)
        return resp.json().get("result", [])
    except Exception as e:
        log.error(f"Telegram poll error: {e}")
        return []


# ═══════════════════════════════════════════════════
#  BINANCE HELPERS
# ═══════════════════════════════════════════════════

def connect():
    global client
    client = Client(BINANCE_API_KEY, BINANCE_API_SECRET)
    client.futures_ping()
    client.futures_change_leverage(symbol=SYMBOL, leverage=LEVERAGE)
    log.info("✅ Connected to Binance | Leverage set to 5x")


def get_balance():
    account = client.futures_account()
    for asset in account["assets"]:
        if asset["asset"] == "USDT":
            return float(asset["availableBalance"])
    return 0.0


def get_price():
    ticker = client.futures_symbol_ticker(symbol=SYMBOL)
    return float(ticker["price"])


def get_symbol_filters():
    """Return tick_size, lot_step, min_qty for SHIB."""
    info = client.futures_exchange_info()
    for s in info["symbols"]:
        if s["symbol"] == SYMBOL:
            tick_size = lot_step = min_qty = None
            for f in s["filters"]:
                if f["filterType"] == "PRICE_FILTER":
                    tick_size = float(f["tickSize"])
                if f["filterType"] == "LOT_SIZE":
                    lot_step = float(f["stepSize"])
                    min_qty  = float(f["minQty"])
            return tick_size, lot_step, min_qty
    return None, None, None


def round_step(value, step):
    precision = int(round(-math.log10(step)))
    return round(math.floor(value / step) * step, precision)


def get_open_short():
    """Return (has_position, qty, entry_price)."""
    positions = client.futures_position_information(symbol=SYMBOL)
    for p in positions:
        amt = float(p["positionAmt"])
        if amt < 0:
            return True, abs(amt), float(p["entryPrice"])
    return False, 0, 0


def cancel_all_open_orders():
    """Cancel any existing TP/SL orders."""
    try:
        client.futures_cancel_all_open_orders(symbol=SYMBOL)
    except Exception:
        pass


# ═══════════════════════════════════════════════════
#  MA INDICATOR FUNCTIONS
# ═══════════════════════════════════════════════════

def get_closes(limit=220):
    """Fetch closing prices from last N 1H candles."""
    klines = client.futures_klines(
        symbol   = SYMBOL,
        interval = Client.KLINE_INTERVAL_1HOUR,
        limit    = limit
    )
    return [float(k[4]) for k in klines[:-1]]


def calc_sma(closes, period=50):
    """Simple Moving Average."""
    if len(closes) < period:
        return None
    return sum(closes[-period:]) / period


def calc_ema(closes, period=50):
    """Exponential Moving Average."""
    if len(closes) < period:
        return None
    multiplier = 2 / (period + 1)
    ema = sum(closes[:period]) / period
    for price in closes[period:]:
        ema = (price - ema) * multiplier + ema
    return ema


def get_ma_data():
    """Returns SMA50, EMA50, EMA200, slopes and signal analysis."""
    closes     = get_closes(limit=220)
    price      = closes[-1]
    prev_close = closes[-2]

    sma50      = calc_sma(closes, 50)
    ema50      = calc_ema(closes, 50)
    ema200     = calc_ema(closes, 200)

    # Slope: compare current MA vs MA 3 candles ago
    closes_3ago  = closes[:-3]
    sma50_prev   = calc_sma(closes_3ago, 50)
    ema50_prev   = calc_ema(closes_3ago, 50)
    ema200_prev  = calc_ema(closes_3ago, 200)
    sma50_slope  = (sma50  - sma50_prev)  if sma50  and sma50_prev  else 0
    ema50_slope  = (ema50  - ema50_prev)  if ema50  and ema50_prev  else 0
    ema200_slope = (ema200 - ema200_prev) if ema200 and ema200_prev else 0

    # Distance from price to MA (positive = price is BELOW MA)
    sma_dist_pct  = ((sma50  - price) / sma50  * 100) if sma50  else None
    ema_dist_pct  = ((ema50  - price) / ema50  * 100) if ema50  else None
    ema200_dist_pct = ((ema200 - price) / ema200 * 100) if ema200 else None

    # MA acting as resistance: price is below MA but within 0.8%
    sma_near_resistance  = (0 < sma_dist_pct  <= 0.8) if sma_dist_pct  is not None else False
    ema_near_resistance  = (0 < ema_dist_pct  <= 0.8) if ema_dist_pct  is not None else False
    ema200_near_resistance = (0 < ema200_dist_pct <= 1.0) if ema200_dist_pct is not None else False  # wider zone — EMA200 is major

    # Bearish crossover: price just crossed below MA this candle
    sma_crossed_below  = (prev_close >= sma50  and price < sma50)  if sma50  else False
    ema_crossed_below  = (prev_close >= ema50  and price < ema50)  if ema50  else False
    ema200_crossed_below = (prev_close >= ema200 and price < ema200) if ema200 else False

    # Price position vs MA
    below_sma  = (price < sma50)  if sma50  else False
    below_ema  = (price < ema50)  if ema50  else False
    below_ema200 = (price < ema200) if ema200 else False

    # Death cross: EMA50 below EMA200 (bearish macro)
    death_cross = (ema50 < ema200) if (ema50 and ema200) else False

    return {
        "price":                 price,
        "sma50":                 sma50,
        "ema50":                 ema50,
        "ema200":                ema200,
        "sma50_slope":           sma50_slope,
        "ema50_slope":           ema50_slope,
        "ema200_slope":          ema200_slope,
        "sma_dist_pct":          sma_dist_pct,
        "ema_dist_pct":          ema_dist_pct,
        "ema200_dist_pct":       ema200_dist_pct,
        "sma_near_resistance":   sma_near_resistance,
        "ema_near_resistance":   ema_near_resistance,
        "ema200_near_resistance":ema200_near_resistance,
        "sma_crossed_below":     sma_crossed_below,
        "ema_crossed_below":     ema_crossed_below,
        "ema200_crossed_below":  ema200_crossed_below,
        "below_sma":             below_sma,
        "below_ema":             below_ema,
        "below_ema200":          below_ema200,
        "death_cross":           death_cross,
    }


def slope_arrow(slope):
    if slope > 0.000001:    return "↗ Rising"
    elif slope < -0.000001: return "↘ Falling"
    else:                   return "→ Flat"


# ═══════════════════════════════════════════════════
#  RSI INDICATOR FUNCTIONS
# ═══════════════════════════════════════════════════

def calc_rsi(closes, period=14):
    """
    RSI 14 using Wilder's smoothing method (same as TradingView).
    Returns RSI value between 0-100.
    """
    if len(closes) < period + 1:
        return None

    # Calculate price changes
    deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]

    # Separate gains and losses
    gains  = [d if d > 0 else 0.0 for d in deltas]
    losses = [abs(d) if d < 0 else 0.0 for d in deltas]

    # First average gain/loss (simple average over first period)
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    # Wilder's smoothing for remaining values
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period

    if avg_loss == 0:
        return 100.0

    rs  = avg_gain / avg_loss
    rsi = 100 - (100 / (1 + rs))
    return round(rsi, 2)


def get_rsi_data():
    """Fetch candles and return full RSI analysis."""
    closes     = get_closes(limit=120)   # 120 candles is plenty for RSI 14
    rsi        = calc_rsi(closes, 14)
    prev_rsi   = calc_rsi(closes[:-1], 14)  # RSI one candle ago

    if rsi is None:
        return None

    # ── RSI zones ──
    overbought      = rsi >= 70
    oversold        = rsi <= 30
    neutral_bearish = 50 < rsi < 70   # Rising but not extreme — good short zone
    neutral_bullish = 30 < rsi <= 50  # Falling — momentum weakening

    # ── Momentum direction ──
    rsi_falling = (prev_rsi is not None and rsi < prev_rsi)
    rsi_rising  = (prev_rsi is not None and rsi > prev_rsi)

    # ── Short signal from RSI ──
    # Best short: RSI overbought (≥70) and starting to fall
    # Good short: RSI in 60-70 range and falling (approaching overbought rejection)
    # Caution: RSI below 50 shorting into weakness (less reliable)
    if overbought and rsi_falling:
        rsi_signal = "STRONG"
        rsi_emoji  = "🔥"
        rsi_label  = "Overbought & falling — strong short zone"
    elif overbought:
        rsi_signal = "STRONG"
        rsi_emoji  = "🔥"
        rsi_label  = "Overbought (≥70) — prime short zone"
    elif 60 <= rsi < 70 and rsi_falling:
        rsi_signal = "MODERATE"
        rsi_emoji  = "⚡"
        rsi_label  = "Approaching overbought & falling"
    elif 60 <= rsi < 70:
        rsi_signal = "MODERATE"
        rsi_emoji  = "⚡"
        rsi_label  = "Elevated RSI — watch for rejection"
    elif neutral_bullish and rsi_falling:
        rsi_signal = "WEAK"
        rsi_emoji  = "⚠️"
        rsi_label  = "RSI 30-50 & falling — momentum weakening"
    elif neutral_bearish:
        rsi_signal = "WEAK"
        rsi_emoji  = "⚠️"
        rsi_label  = "RSI 50-60 — neutral zone, be cautious"
    elif oversold:
        rsi_signal = "AVOID"
        rsi_emoji  = "❌"
        rsi_label  = "Oversold (≤30) — risky to short here"
    else:
        rsi_signal = "NEUTRAL"
        rsi_emoji  = "➖"
        rsi_label  = "Neutral RSI"

    # ── RSI bar visual (10 blocks) ──
    filled = int(rsi / 10)
    bar    = "█" * filled + "░" * (10 - filled)

    return {
        "rsi":          rsi,
        "prev_rsi":     prev_rsi,
        "overbought":   overbought,
        "oversold":     oversold,
        "rsi_falling":  rsi_falling,
        "rsi_rising":   rsi_rising,
        "rsi_signal":   rsi_signal,
        "rsi_emoji":    rsi_emoji,
        "rsi_label":    rsi_label,
        "bar":          bar,
    }


# ═══════════════════════════════════════════════════
#  VWAP INDICATOR FUNCTIONS
# ═══════════════════════════════════════════════════

def get_vwap_data():
    """
    Calculate VWAP using today's 1H candles (resets at UTC midnight).
    VWAP = Sum(Typical Price × Volume) / Sum(Volume)
    Typical Price = (High + Low + Close) / 3
    """
    # Fetch enough candles — we only use today's candles (UTC)
    klines = client.futures_klines(
        symbol   = SYMBOL,
        interval = Client.KLINE_INTERVAL_1HOUR,
        limit    = 48    # 2 days to ensure we always have today's full session
    )

    # Filter to today's UTC candles only
    from datetime import timezone
    now_utc       = datetime.now(timezone.utc)
    midnight_utc  = now_utc.replace(hour=0, minute=0, second=0, microsecond=0)
    midnight_ms   = int(midnight_utc.timestamp() * 1000)

    today_klines  = [k for k in klines if int(k[0]) >= midnight_ms]

    # Fallback: use last 24 candles if today's session just started
    if len(today_klines) < 2:
        today_klines = klines[-24:]

    # ── Calculate VWAP ──
    cum_tp_vol = 0.0
    cum_vol    = 0.0
    for k in today_klines:
        high   = float(k[2])
        low    = float(k[3])
        close  = float(k[4])
        volume = float(k[5])
        tp     = (high + low + close) / 3      # Typical price
        cum_tp_vol += tp * volume
        cum_vol    += volume

    if cum_vol == 0:
        return None

    vwap       = cum_tp_vol / cum_vol
    price      = float(today_klines[-1][4])    # Current close
    dist_pct   = ((price - vwap) / vwap) * 100 # + = above VWAP, - = below

    # ── VWAP bands (1 std dev approximation using price range) ──
    tp_values  = []
    for k in today_klines:
        high  = float(k[2])
        low   = float(k[3])
        close = float(k[4])
        tp_values.append((high + low + close) / 3)

    mean_tp    = sum(tp_values) / len(tp_values)
    variance   = sum((tp - mean_tp) ** 2 for tp in tp_values) / len(tp_values)
    std_dev    = variance ** 0.5
    upper_band = vwap + std_dev      # VWAP + 1σ
    lower_band = vwap - std_dev      # VWAP - 1σ

    # ── Signal logic for SHORT ──
    # Price above VWAP = selling pressure zone — good for short
    # Price near upper band = extended — best short zone
    # Price below VWAP = below fair value — avoid shorting
    above_vwap       = price > vwap
    near_upper_band  = price >= upper_band * 0.998   # within 0.2% of upper band
    near_vwap_resist = above_vwap and (0 < dist_pct <= 0.5)  # just above VWAP

    if near_upper_band:
        vwap_signal = "STRONG"
        vwap_emoji  = "🔥"
        vwap_label  = "Price at upper VWAP band — extended, prime short"
    elif above_vwap and dist_pct > 1.0:
        vwap_signal = "STRONG"
        vwap_emoji  = "🔥"
        vwap_label  = f"Price {dist_pct:.2f}% above VWAP — sell pressure zone"
    elif above_vwap and dist_pct > 0.3:
        vwap_signal = "MODERATE"
        vwap_emoji  = "⚡"
        vwap_label  = f"Price above VWAP — bearish bias"
    elif near_vwap_resist:
        vwap_signal = "MODERATE"
        vwap_emoji  = "⚡"
        vwap_label  = "Price just above VWAP — testing resistance"
    elif not above_vwap and dist_pct > -0.3:
        vwap_signal = "WEAK"
        vwap_emoji  = "⚠️"
        vwap_label  = "Price just below VWAP — wait for reclaim"
    else:
        vwap_signal = "AVOID"
        vwap_emoji  = "❌"
        vwap_label  = f"Price {abs(dist_pct):.2f}% BELOW VWAP — avoid short"

    candles_used = len(today_klines)

    return {
        "vwap":           round(vwap, 6),
        "price":          price,
        "upper_band":     round(upper_band, 6),
        "lower_band":     round(lower_band, 6),
        "dist_pct":       round(dist_pct, 3),
        "above_vwap":     above_vwap,
        "near_upper":     near_upper_band,
        "vwap_signal":    vwap_signal,
        "vwap_emoji":     vwap_emoji,
        "vwap_label":     vwap_label,
        "candles_used":   candles_used,
    }




# ═══════════════════════════════════════════════════
#  PIVOT HIGH DETECTION — SWING + CLUSTER + STRENGTH
# ═══════════════════════════════════════════════════

def get_pivot_data(left=3, right=3, lookback=50):
    """
    Advanced Pivot High Detection:
      1. Scan last 50 candles for swing highs
         (candle HIGH > left AND right neighbours)
      2. Cluster nearby pivots within 0.5% of each other
      3. Score each cluster by touches + recency + magnitude
      4. Mark the STRONGEST cluster as the key resistance level
    """
    # Fetch lookback + buffer for left/right confirmation
    klines = client.futures_klines(
        symbol   = SYMBOL,
        interval = Client.KLINE_INTERVAL_1HOUR,
        limit    = lookback + left + right + 1
    )
    # Drop the current open candle
    klines = klines[:-1]
    # Use only the last 'lookback' confirmed candles
    klines = klines[-(lookback + left):]

    highs         = [float(k[2]) for k in klines]
    lows          = [float(k[3]) for k in klines]
    closes        = [float(k[4]) for k in klines]
    timestamps    = [int(k[0])   for k in klines]
    current_price = closes[-1]
    n             = len(highs)

    # ── STEP 1: Detect swing highs ──
    swing_highs = []
    for i in range(left, n - right):
        h = highs[i]
        if (all(h >= highs[i - j] for j in range(1, left + 1)) and
                all(h >= highs[i + j] for j in range(1, right + 1)) and
                h > highs[i - 1]):          # ensure strict high on at least one side
            swing_highs.append({
                "price":       round(h, 6),
                "index":       i,
                "candles_ago": n - 1 - i,
                "timestamp":   timestamps[i],
                "low":         lows[i],
                "magnitude":   h - min(lows[max(0, i-3):i+4]),  # height above local lows
            })

    if not swing_highs:
        return {
            "swing_highs":      [],
            "clusters":         [],
            "strongest":        None,
            "nearest_above":    None,
            "nearest_below":    None,
            "current_price":    current_price,
            "pivot_signal":     "NEUTRAL",
            "pivot_emoji":      "➖",
            "pivot_label":      "No swing highs found in last 50 candles",
            "left":             left,
            "right":            right,
            "lookback":         lookback,
        }

    # ── STEP 2: Cluster nearby swing highs (within 0.5% of each other) ──
    CLUSTER_PCT = 0.005   # 0.5% tolerance
    sorted_swings = sorted(swing_highs, key=lambda x: x["price"])
    clusters = []
    used     = set()

    for i, s in enumerate(sorted_swings):
        if i in used:
            continue
        cluster = [s]
        used.add(i)
        for j in range(i + 1, len(sorted_swings)):
            if j in used:
                continue
            other = sorted_swings[j]
            if abs(other["price"] - s["price"]) / s["price"] <= CLUSTER_PCT:
                cluster.append(other)
                used.add(j)

        # Cluster representative = average price of members
        avg_price    = sum(m["price"] for m in cluster) / len(cluster)
        max_price    = max(m["price"] for m in cluster)
        most_recent  = min(m["candles_ago"] for m in cluster)
        touches      = len(cluster)
        avg_mag      = sum(m["magnitude"] for m in cluster) / len(cluster)

        # ── STEP 3: Score this cluster ──
        # Score = touches (more = stronger) + recency bonus + magnitude bonus
        recency_bonus = max(0, (50 - most_recent) / 50)   # 0–1, higher = more recent
        mag_bonus     = min(avg_mag / current_price, 0.02) * 10  # cap at 0.2

        score = (touches * 2) + (recency_bonus * 2) + mag_bonus

        clusters.append({
            "level":        round(avg_price, 6),
            "high":         round(max_price, 6),
            "touches":      touches,
            "most_recent":  most_recent,
            "score":        round(score, 2),
            "members":      cluster,
            "avg_mag":      avg_mag,
        })

    # ── STEP 4: Mark the strongest cluster ──
    clusters.sort(key=lambda x: x["score"], reverse=True)
    strongest = clusters[0] if clusters else None

    # Tag strongest
    for c in clusters:
        c["is_strongest"] = (c is strongest)

    # ── Classify relative to current price ──
    above_clusters = [c for c in clusters if c["level"] > current_price]
    below_clusters = [c for c in clusters if c["level"] <= current_price]

    nearest_above = min(above_clusters, key=lambda c: c["level"] - current_price) if above_clusters else None
    nearest_below = max(below_clusters, key=lambda c: c["level"])                  if below_clusters else None

    # ── Signal logic ──
    pivot_signal = "NEUTRAL"
    pivot_emoji  = "➖"
    pivot_label  = "No key resistance nearby"

    if nearest_above:
        dist_pct = ((nearest_above["level"] - current_price) / current_price) * 100
        strength = "★★★" if nearest_above["is_strongest"] else f"({nearest_above['touches']} touch{'es' if nearest_above['touches'] > 1 else ''})"

        if dist_pct <= 0.3:
            pivot_signal = "STRONG"
            pivot_emoji  = "🔥"
            pivot_label  = (f"AT cluster {nearest_above['level']} {strength} — "
                            f"{nearest_above['most_recent']}H ago, score {nearest_above['score']}")
        elif dist_pct <= 0.8:
            pivot_signal = "MODERATE"
            pivot_emoji  = "⚡"
            pivot_label  = (f"Approaching cluster {nearest_above['level']} {strength} — "
                            f"{dist_pct:.2f}% away")
        elif dist_pct <= 2.0:
            pivot_signal = "WEAK"
            pivot_emoji  = "⚠️"
            pivot_label  = (f"Cluster {nearest_above['level']} {strength} — "
                            f"{dist_pct:.2f}% above")
        else:
            pivot_signal = "NEUTRAL"
            pivot_emoji  = "➖"
            pivot_label  = (f"Nearest cluster {nearest_above['level']} is "
                            f"{dist_pct:.2f}% away")
    elif nearest_below:
        pivot_signal = "AVOID"
        pivot_emoji  = "❌"
        pivot_label  = (f"Price broke above cluster {nearest_below['level']} — "
                        f"avoid short, momentum up")

    return {
        "swing_highs":      swing_highs,
        "clusters":         clusters,
        "strongest":        strongest,
        "nearest_above":    nearest_above,
        "nearest_below":    nearest_below,
        "current_price":    current_price,
        "pivot_signal":     pivot_signal,
        "pivot_emoji":      pivot_emoji,
        "pivot_label":      pivot_label,
        "left":             left,
        "right":            right,
        "lookback":         lookback,
    }


def signal_strength(ma, rsi_data=None, vwap_data=None, pivot_data=None):
    """Score the short signal strength from MA + RSI + VWAP + Pivot data."""
    score   = 0
    reasons = []

    # ── MA scoring ──
    if ma["sma_near_resistance"]:
        score += 1
        reasons.append("SMA50 acting as resistance")
    if ma["ema_near_resistance"]:
        score += 1
        reasons.append("EMA50 acting as resistance")
    if ma.get("ema200_near_resistance"):
        score += 2                                   # EMA200 is major — double weight
        reasons.append(f"EMA200 acting as key resistance ({ma['ema200']:.6f})")
    if ma["sma_crossed_below"]:
        score += 1
        reasons.append("Price crossed below SMA50")
    if ma["ema_crossed_below"]:
        score += 1
        reasons.append("Price crossed below EMA50")
    if ma.get("ema200_crossed_below"):
        score += 2
        reasons.append("Price crossed below EMA200 — major bearish signal")
    if ma.get("death_cross"):
        score += 1
        reasons.append("Death Cross: EMA50 < EMA200 — macro bearish")
    if ma["sma50_slope"] < 0:
        score += 0.5
    if ma["ema50_slope"] < 0:
        score += 0.5
    if ma.get("ema200_slope", 0) < 0:
        score += 0.5
        reasons.append("EMA200 sloping down — long-term downtrend")

    # ── RSI scoring ──
    if rsi_data:
        if rsi_data["rsi_signal"] == "STRONG":
            score   += 2
            reasons.append(f"RSI {rsi_data['rsi']} — {rsi_data['rsi_label']}")
        elif rsi_data["rsi_signal"] == "MODERATE":
            score   += 1
            reasons.append(f"RSI {rsi_data['rsi']} — {rsi_data['rsi_label']}")
        elif rsi_data["rsi_signal"] == "WEAK":
            score   += 0.5
            reasons.append(f"RSI {rsi_data['rsi']} — {rsi_data['rsi_label']}")
        elif rsi_data["rsi_signal"] == "AVOID":
            score   -= 1
            reasons.append(f"⚠️ RSI {rsi_data['rsi']} oversold — avoid shorting")

    # ── VWAP scoring ──
    if vwap_data:
        if vwap_data["vwap_signal"] == "STRONG":
            score += 2
            reasons.append(f"VWAP {vwap_data['vwap']:.6f} — {vwap_data['vwap_label']}")
        elif vwap_data["vwap_signal"] == "MODERATE":
            score += 1
            reasons.append(f"VWAP {vwap_data['vwap']:.6f} — {vwap_data['vwap_label']}")
        elif vwap_data["vwap_signal"] == "WEAK":
            score += 0.5
            reasons.append(f"VWAP {vwap_data['vwap']:.6f} — {vwap_data['vwap_label']}")
        elif vwap_data["vwap_signal"] == "AVOID":
            score -= 1
            reasons.append(f"⚠️ VWAP — {vwap_data['vwap_label']}")

    # ── Pivot High scoring ──
    if pivot_data:
        if pivot_data["pivot_signal"] == "STRONG":
            score += 2
            reasons.append(f"Pivot: {pivot_data['pivot_label']}")
        elif pivot_data["pivot_signal"] == "MODERATE":
            score += 1
            reasons.append(f"Pivot: {pivot_data['pivot_label']}")
        elif pivot_data["pivot_signal"] == "WEAK":
            score += 0.5
            reasons.append(f"Pivot: {pivot_data['pivot_label']}")
        elif pivot_data["pivot_signal"] == "AVOID":
            score -= 1
            reasons.append(f"⚠️ Pivot: {pivot_data['pivot_label']}")

    if score >= 3:     return score, "STRONG SHORT SIGNAL", "🔥", reasons
    elif score >= 1.5: return score, "MODERATE SIGNAL",     "⚡", reasons
    elif score >= 0.5: return score, "WEAK SIGNAL",         "⚠️", reasons
    else:              return score, "NO SIGNAL / AVOID",   "❌", reasons


# ═══════════════════════════════════════════════════
#  MULTI-TIMEFRAME ENGINE
#  Logic: 1H trend → 15m momentum → 5m entry
# ═══════════════════════════════════════════════════

def get_tf_closes(interval, limit):
    """Fetch closing prices for any Binance interval."""
    klines = client.futures_klines(
        symbol   = SYMBOL,
        interval = interval,
        limit    = limit + 1
    )
    return [float(k[4]) for k in klines[:-1]]   # drop open candle


def get_tf_candles(interval, limit):
    """Return full OHLCV candle data for a timeframe."""
    klines = client.futures_klines(
        symbol   = SYMBOL,
        interval = interval,
        limit    = limit + 1
    )
    klines = klines[:-1]   # drop open candle
    return [{
        "open":   float(k[1]),
        "high":   float(k[2]),
        "low":    float(k[3]),
        "close":  float(k[4]),
        "volume": float(k[5]),
    } for k in klines]


def calc_tf_rsi(closes, period=14):
    """RSI using Wilder smoothing — reused for any timeframe."""
    if len(closes) < period + 1:
        return None
    deltas   = [closes[i] - closes[i-1] for i in range(1, len(closes))]
    gains    = [d if d > 0 else 0.0 for d in deltas]
    losses   = [abs(d) if d < 0 else 0.0 for d in deltas]
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return round(100 - (100 / (1 + rs)), 2)


def calc_tf_vwap(candles):
    """VWAP from a list of candle dicts."""
    cum_tp_vol = cum_vol = 0.0
    for c in candles:
        tp          = (c["high"] + c["low"] + c["close"]) / 3
        cum_tp_vol += tp * c["volume"]
        cum_vol    += c["volume"]
    return cum_tp_vol / cum_vol if cum_vol else None


def analyse_1h_trend():
    """
    1H trend analysis — answers: is the macro trend bearish?
    Uses: EMA50, EMA200, RSI, death cross.
    Returns trend verdict + score (higher = more bearish).
    """
    closes   = get_tf_closes(Client.KLINE_INTERVAL_1HOUR, 220)  # need 200+ for EMA200
    price    = closes[-1]
    ema50    = calc_ema(closes, 50)
    ema50_3  = calc_ema(closes[:-3], 50)
    ema200   = calc_ema(closes, 200)
    rsi      = calc_tf_rsi(closes, 14)

    if not ema50:
        return None

    slope        = ema50 - ema50_3 if ema50_3 else 0
    below_ema50  = price < ema50
    below_ema200 = (price < ema200) if ema200 else False
    ema_falling  = slope < -0.000001
    death_cross  = (ema50 < ema200) if ema200 else False

    score = 0
    notes = []

    if below_ema50:
        score += 2
        notes.append(f"Price below EMA50 ({ema50:.6f}) ✅")
    else:
        dist = ((price - ema50) / ema50) * 100
        notes.append(f"Price {dist:.2f}% above EMA50 ⚠️")

    if ema200:
        if below_ema200:
            score += 2
            notes.append(f"Price below EMA200 ({ema200:.6f}) ✅ — macro bearish")
        else:
            dist200 = ((price - ema200) / ema200) * 100
            notes.append(f"Price {dist200:.2f}% above EMA200 ⚠️")
        if death_cross:
            score += 1
            notes.append("💀 Death Cross: EMA50 < EMA200 ✅")

    if ema_falling:
        score += 1
        notes.append("EMA50 sloping down ✅")
    else:
        notes.append("EMA50 flat/rising ⚠️")

    if rsi:
        if rsi >= 60:
            score += 2
            notes.append(f"RSI {rsi} elevated — bearish zone ✅")
        elif rsi >= 50:
            score += 1
            notes.append(f"RSI {rsi} neutral-bearish ⚠️")
        else:
            notes.append(f"RSI {rsi} below 50 — caution ❌")

    if score >= 5:
        verdict = "BEARISH"
        emoji   = "🔴"
        label   = "Strong downtrend — good to short"
    elif score >= 3:
        verdict = "NEUTRAL-BEARISH"
        emoji   = "🟡"
        label   = "Mild bearish — check entry carefully"
    else:
        verdict = "BULLISH / AVOID"
        emoji   = "🟢"
        label   = "Trend not bearish — avoid shorting"

    return {
        "verdict":      verdict,
        "emoji":        emoji,
        "label":        label,
        "score":        score,
        "notes":        notes,
        "price":        price,
        "ema50":        round(ema50, 6),
        "ema200":       round(ema200, 6) if ema200 else None,
        "rsi":          rsi,
        "below_ema50":  below_ema50,
        "below_ema200": below_ema200,
        "ema_falling":  ema_falling,
        "death_cross":  death_cross,
    }


def analyse_entry_tf(interval, label):
    """
    Entry timeframe analysis (5m or 15m).
    Entry signals: RSI overbought + VWAP rejection.
    Returns entry quality score and details.
    """
    # Need enough candles for RSI 14 + VWAP
    candles  = get_tf_candles(interval, 60)
    closes   = [c["close"] for c in candles]
    price    = closes[-1]
    prev     = closes[-2]

    # ── RSI ──
    rsi      = calc_tf_rsi(closes, 14)
    prev_rsi = calc_tf_rsi(closes[:-1], 14)
    rsi_fall = (rsi is not None and prev_rsi is not None and rsi < prev_rsi)

    # ── Intraday VWAP (use all candles fetched for this TF) ──
    vwap     = calc_tf_vwap(candles)
    above_vwap   = (price > vwap) if vwap else False
    # VWAP rejection: price was above VWAP last candle but turning down
    prev_above   = (prev > vwap) if vwap else False
    vwap_reject  = above_vwap and rsi_fall   # above VWAP + RSI turning down

    # ── Score entry ──
    score  = 0
    signals = []

    if rsi and rsi >= 70:
        score += 3
        signals.append(f"RSI {rsi} overbought 🔥")
    elif rsi and rsi >= 60:
        score += 2
        if rsi_fall:
            signals.append(f"RSI {rsi} elevated & falling ⚡")
        else:
            signals.append(f"RSI {rsi} elevated ⚡")
    elif rsi and rsi >= 50:
        score += 1
        signals.append(f"RSI {rsi} — weak signal ⚠️")
    elif rsi:
        signals.append(f"RSI {rsi} — no entry signal ❌")

    if vwap and above_vwap:
        if vwap_reject:
            score += 3
            signals.append(f"VWAP rejection — above {vwap:.6f} & RSI falling 🔥")
        else:
            score += 1
            signals.append(f"Price above VWAP {vwap:.6f} ⚠️")
    elif vwap:
        signals.append(f"Price below VWAP {vwap:.6f} — no rejection ❌")

    if score >= 5:
        quality = "STRONG ENTRY"
        emoji   = "🔥"
    elif score >= 3:
        quality = "MODERATE ENTRY"
        emoji   = "⚡"
    elif score >= 1:
        quality = "WEAK / WAIT"
        emoji   = "⚠️"
    else:
        quality = "NO ENTRY SIGNAL"
        emoji   = "❌"

    return {
        "tf":          label,
        "price":       price,
        "rsi":         rsi,
        "prev_rsi":    prev_rsi,
        "rsi_fall":    rsi_fall,
        "vwap":        round(vwap, 6) if vwap else None,
        "above_vwap":  above_vwap,
        "vwap_reject": vwap_reject,
        "score":       score,
        "quality":     quality,
        "emoji":       emoji,
        "signals":     signals,
    }


def get_mtf_data():
    """Run full top-down MTF analysis: 1H trend + 15m + 5m entry."""
    trend  = analyse_1h_trend()
    tf_15m = analyse_entry_tf(Client.KLINE_INTERVAL_15MINUTE, "15m")
    tf_5m  = analyse_entry_tf(Client.KLINE_INTERVAL_5MINUTE,  "5m")

    # ── Combined verdict ──
    # 1H must be at least neutral-bearish, then entry TF adds confirmation
    best_entry   = max(tf_15m["score"], tf_5m["score"])
    trend_score  = trend["score"] if trend else 0

    if trend_score >= 4 and best_entry >= 5:
        mtf_signal = "🔥 FULL CONFIRMATION — SHORT NOW"
        mtf_color  = "STRONG"
    elif trend_score >= 2 and best_entry >= 3:
        mtf_signal = "⚡ PARTIAL — WAIT FOR BETTER ENTRY"
        mtf_color  = "MODERATE"
    elif trend_score < 2:
        mtf_signal = "❌ 1H TREND NOT BEARISH — SKIP TRADE"
        mtf_color  = "AVOID"
    else:
        mtf_signal = "⚠️ SETUP FORMING — NOT YET"
        mtf_color  = "WEAK"

    return {
        "trend":      trend,
        "tf_15m":     tf_15m,
        "tf_5m":      tf_5m,
        "mtf_signal": mtf_signal,
        "mtf_color":  mtf_color,
    }


# ═══════════════════════════════════════════════════
#  TRADE HISTORY — Persistent (trades.json)
# ═══════════════════════════════════════════════════

def save_trades():
    """
    Write trade_history to trades.json.
    Datetimes are serialised to ISO strings for JSON compatibility.
    """
    try:
        records = []
        for t in state["trade_history"]:
            r = t.copy()
            # Convert datetime objects → ISO strings
            if isinstance(r.get("entry_time"), datetime):
                r["entry_time"] = r["entry_time"].isoformat()
            if isinstance(r.get("close_time"), datetime):
                r["close_time"] = r["close_time"].isoformat()
            records.append(r)
        with open(TRADES_FILE, "w") as f:
            json.dump(records, f, indent=2)
        log.info(f"💾 Saved {len(records)} trades to {TRADES_FILE}")
    except Exception as e:
        log.error(f"Failed to save trades: {e}")


def load_trades():
    """
    Load trade_history from trades.json on startup.
    Converts ISO date strings back to datetime objects.
    """
    try:
        with open(TRADES_FILE, "r") as f:
            records = json.load(f)
        trades = []
        for r in records:
            # Convert ISO strings → datetime objects
            for key in ("entry_time", "close_time"):
                if isinstance(r.get(key), str):
                    r[key] = datetime.fromisoformat(r[key])
            trades.append(r)
        state["trade_history"] = trades
        log.info(f"📂 Loaded {len(trades)} trades from {TRADES_FILE}")
    except FileNotFoundError:
        log.info(f"📂 No {TRADES_FILE} found — starting fresh")
        state["trade_history"] = []
    except Exception as e:
        log.error(f"Failed to load trades: {e}")
        state["trade_history"] = []


def record_trade(entry_price, close_price, qty, entry_time, close_time, close_type):
    """
    Save a completed trade to history + persist to trades.json.
    close_type = "TP" | "MANUAL"
    """
    # ── Calculate duration ──
    duration_secs = (close_time - entry_time).total_seconds()
    hours         = int(duration_secs // 3600)
    minutes       = int((duration_secs % 3600) // 60)
    if hours > 0:
        duration_str = f"{hours}h {minutes}m"
    else:
        duration_str = f"{minutes}m"

    # ── Calculate PnL (fees included: 0.04% per side) ──
    fee_rate  = 0.0004
    raw_pnl   = (entry_price - close_price) * qty
    entry_fee = entry_price * qty * fee_rate
    close_fee = close_price * qty * fee_rate
    net_pnl   = raw_pnl - entry_fee - close_fee
    pnl_pct   = ((entry_price - close_price) / entry_price) * 100

    trade = {
        "num":          len(state["trade_history"]) + 1,
        "entry_price":  entry_price,
        "close_price":  close_price,
        "qty":          qty,
        "entry_time":   entry_time,
        "close_time":   close_time,
        "duration":     duration_str,
        "net_pnl":      round(net_pnl, 2),
        "pnl_pct":      round(pnl_pct, 2),
        "close_type":   close_type,
    }

    state["trade_history"].append(trade)
    save_trades()    # ← persist immediately after every trade
    log.info(f"Trade #{trade['num']} recorded & saved: {net_pnl:+.2f} USDT | {close_type}")
    return trade


def format_trade(t):
    """Format a single trade as a Telegram message block."""
    pnl_emoji  = "✅" if t["net_pnl"] >= 0 else "❌"
    type_tag   = "🎯 TP Hit" if t["close_type"] == "TP" else "🔴 Manual Close"

    # Handle both datetime objects and ISO strings (loaded from JSON)
    et = t["entry_time"]
    ct = t["close_time"]
    if isinstance(et, str):
        et = datetime.fromisoformat(et)
    if isinstance(ct, str):
        ct = datetime.fromisoformat(ct)

    entry_str = et.strftime("%d %b %H:%M")
    close_str = ct.strftime("%d %b %H:%M")

    return (
        f"━━━━━━━━━━━━━━━━━━\n"
        f"📋 <b>Trade #{t['num']}</b>  {type_tag}\n"
        f"📌 Entry:  <b>{t['entry_price']}</b>  |  {entry_str}\n"
        f"🏁 Close:  <b>{t['close_price']}</b>  |  {close_str}\n"
        f"⏱ Duration: <b>{t['duration']}</b>\n"
        f"{pnl_emoji} PnL: <b>{t['net_pnl']:+.2f} USDT  ({t['pnl_pct']:+.2f}%)</b>"
    )


def cmd_history():
    """Show last 5 completed trades + summary stats."""
    history = state["trade_history"]

    if not history:
        send_telegram(
            "📋 <b>Trade History</b>\n\n"
            "No completed trades yet.\n"
            "Open your first position with /short"
        )
        return

    # ── Last 5 trades (most recent first) ──
    recent    = list(reversed(history[-5:]))
    total     = len(history)
    wins      = sum(1 for t in history if t["net_pnl"] > 0)
    losses    = total - wins
    total_pnl = sum(t["net_pnl"] for t in history)
    win_rate  = (wins / total * 100) if total > 0 else 0
    best      = max(history, key=lambda t: t["net_pnl"])
    worst     = min(history, key=lambda t: t["net_pnl"])

    # ── Build trade blocks ──
    trades_text = "\n\n".join(format_trade(t) for t in recent)

    # ── Summary footer ──
    summary_emoji = "💰" if total_pnl >= 0 else "📉"
    summary = (
        f"━━━━━━━━━━━━━━━━━━\n"
        f"📊 <b>Summary  ({total} trades)</b>\n"
        f"   Win rate:   <b>{win_rate:.0f}%</b>  ({wins}W / {losses}L)\n"
        f"   {summary_emoji} Total PnL: <b>{total_pnl:+.2f} USDT</b>\n"
        f"   🏆 Best:    <b>{best['net_pnl']:+.2f} USDT</b>  (Trade #{best['num']})\n"
        f"   💀 Worst:   <b>{worst['net_pnl']:+.2f} USDT</b>  (Trade #{worst['num']})\n"
        f"   💾 <i>Saved in trades.json</i>"
    )

    showing = f"last {len(recent)} of {total}" if total > 5 else f"{total} trade{'s' if total > 1 else ''}"

    send_telegram(
        f"📋 <b>Trade History</b>  <i>({showing})</i>\n\n"
        f"{trades_text}\n\n"
        f"{summary}"
    )


# ═══════════════════════════════════════════════════
#  COMMAND HANDLERS
# ═══════════════════════════════════════════════════

def cmd_mtf():
    """Multi-timeframe analysis: 1H trend → 15m + 5m entry signals."""
    try:
        send_telegram("⏳ Running multi-timeframe analysis (1H + 15m + 5m)... please wait.")
        d    = get_mtf_data()
        t    = d["trend"]
        m15  = d["tf_15m"]
        m5   = d["tf_5m"]

        # ── 1H Trend block ──
        if t:
            trend_notes = "\n".join(f"   • {n}" for n in t["notes"])
            ema200_str  = f" | EMA200: {t['ema200']:.6f}" if t.get("ema200") else ""
            dc_str      = "  💀 DEATH CROSS" if t.get("death_cross") else ""
            trend_block = (
                f"🕐 <b>1H Trend — {t['emoji']} {t['verdict']}</b>{dc_str}\n"
                f"   Price: {t['price']:.6f} | EMA50: {t['ema50']:.6f}{ema200_str}\n"
                f"   RSI: {t['rsi']} | Score: {t['score']}/7\n"
                f"{trend_notes}"
            )
        else:
            trend_block = "🕐 1H Trend: Not enough data"

        # ── 15m Entry block ──
        m15_sigs = "\n".join(f"   • {s}" for s in m15["signals"]) if m15["signals"] else "   • No signals"
        m15_block = (
            f"⏱ <b>15m Entry — {m15['emoji']} {m15['quality']}</b>\n"
            f"   Price: {m15['price']:.6f} | "
            f"RSI: {m15['rsi']} {'↘' if m15['rsi_fall'] else '↗'} | "
            f"VWAP: {m15['vwap']:.6f if m15['vwap'] else 'N/A'}\n"
            f"{m15_sigs}"
        )

        # ── 5m Entry block ──
        m5_sigs = "\n".join(f"   • {s}" for s in m5["signals"]) if m5["signals"] else "   • No signals"
        m5_block = (
            f"⚡ <b>5m Entry — {m5['emoji']} {m5['quality']}</b>\n"
            f"   Price: {m5['price']:.6f} | "
            f"RSI: {m5['rsi']} {'↘' if m5['rsi_fall'] else '↗'} | "
            f"VWAP: {m5['vwap']:.6f if m5['vwap'] else 'N/A'}\n"
            f"{m5_sigs}"
        )

        # ── Best entry TF highlight ──
        if m5["score"] >= m15["score"] and m5["score"] >= 3:
            best_tf = f"⚡ Use <b>5m</b> for entry — stronger signal (score {m5['score']})"
        elif m15["score"] >= 3:
            best_tf = f"⏱ Use <b>15m</b> for entry — stronger signal (score {m15['score']})"
        elif m5["score"] >= 1 or m15["score"] >= 1:
            best_tf = "⚠️ Both timeframes weak — wait for better setup"
        else:
            best_tf = "❌ No entry signal on either timeframe"

        # ── Action tip based on combined verdict ──
        if d["mtf_color"] == "STRONG":
            action = "✅ All aligned — send /short when ready"
        elif d["mtf_color"] == "MODERATE":
            action = "⏳ Setup forming — watch for RSI ≥70 or VWAP rejection"
        elif d["mtf_color"] == "AVOID":
            action = "🚫 1H trend not bearish — skip this trade"
        else:
            action = "👀 Monitor — not ready yet"

        send_telegram(
            f"📊 <b>Multi-Timeframe Analysis — 1000SHIB/USDT</b>\n\n"
            f"{trend_block}\n\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"{m15_block}\n\n"
            f"{m5_block}\n"
            f"━━━━━━━━━━━━━━━━━━\n\n"
            f"🏆 <b>Best Entry:</b> {best_tf}\n\n"
            f"{d['mtf_signal']}\n"
            f"💡 {action}"
        )

    except Exception as e:
        send_telegram(f"❌ Error in MTF analysis: {e}")


def cmd_help():
    send_telegram(
        "📋 <b>SHIB Short Bot — Commands</b>\n\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "🔴 <b>/short</b>  — Open SHORT at market\n"
        "🎯 <b>/tp 0.0065</b>  — Set Take Profit\n"
        "❌ <b>/close</b>  — Emergency close\n\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "📊 <b>ANALYSIS</b>\n"
        "🕐 <b>/mtf</b>  — 1H trend + 5m/15m entry signals\n"
        "📊 <b>/ma</b>   — SMA50 + EMA50 + RSI + VWAP + Pivot\n"
        "📉 <b>/rsi</b>  — RSI 14 detailed\n"
        "📐 <b>/vwap</b> — VWAP + bands detailed\n"
        "🔺 <b>/pivot</b> — Swing high clusters\n\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "💰 <b>POSITION</b>\n"
        "💵 <b>/pnl</b>  — Profit if closed NOW\n"
        "📐 <b>/calc 0.0064 0.0065</b>  — Multi-price analysis\n"
        "📊 <b>/status</b>  — Position & PnL\n"
        "💰 <b>/balance</b>  — Wallet balance\n"
        "₿  <b>/btc</b>  — Bitcoin price + 1D high/low\n"
        "📋 <b>/history</b>  — Last 5 trades + total PnL\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "⚙️ Fixed: 5x leverage | 10% capital"
    )


def cmd_ma():
    """Show SMA50 + EMA50 + RSI14 + VWAP + Pivot High combined analysis."""
    try:
        send_telegram("⏳ Calculating indicators... please wait.")
        ma          = get_ma_data()
        rsi_data    = get_rsi_data()
        vwap_data   = get_vwap_data()
        pivot_data  = get_pivot_data()
        score, label, emoji, reasons = signal_strength(ma, rsi_data, vwap_data, pivot_data)

        price = ma["price"]

        # ── SMA50 ──
        if ma["sma50"]:
            sma_pos  = "price BELOW SMA ✅" if ma["below_sma"] else "price ABOVE SMA ⚠️"
            sma_tag  = " ← 🎯 RESISTANCE ZONE" if ma["sma_near_resistance"] else \
                       " ← 🔴 JUST CROSSED BELOW" if ma["sma_crossed_below"] else ""
            sma_line = (f"📊 SMA 50: <b>{ma['sma50']:.6f}</b>\n"
                        f"   {slope_arrow(ma['sma50_slope'])} | {sma_pos} | "
                        f"{abs(ma['sma_dist_pct']):.2f}%{sma_tag}")
        else:
            sma_line = "📊 SMA 50: Not enough data"

        # ── EMA50 ──
        if ma["ema50"]:
            ema_pos  = "price BELOW EMA ✅" if ma["below_ema"] else "price ABOVE EMA ⚠️"
            ema_tag  = " ← 🎯 RESISTANCE ZONE" if ma["ema_near_resistance"] else \
                       " ← 🔴 JUST CROSSED BELOW" if ma["ema_crossed_below"] else ""
            ema_line = (f"📈 EMA 50:  <b>{ma['ema50']:.6f}</b>\n"
                        f"   {slope_arrow(ma['ema50_slope'])} | {ema_pos} | "
                        f"{abs(ma['ema_dist_pct']):.2f}%{ema_tag}")
        else:
            ema_line = "📈 EMA 50: Not enough data"

        # ── EMA200 ──
        if ma["ema200"]:
            ema200_pos = "price BELOW EMA200 ✅" if ma["below_ema200"] else "price ABOVE EMA200 ⚠️"
            if ma["ema200_near_resistance"]:
                ema200_tag = " ← 🎯🎯 KEY RESISTANCE"
            elif ma["ema200_crossed_below"]:
                ema200_tag = " ← 🔴🔴 MAJOR CROSS BELOW"
            else:
                ema200_tag = ""
            death_str   = "  💀 DEATH CROSS" if ma["death_cross"] else ""
            ema200_line = (f"📉 EMA 200: <b>{ma['ema200']:.6f}</b>{death_str}\n"
                           f"   {slope_arrow(ma['ema200_slope'])} | {ema200_pos} | "
                           f"{abs(ma['ema200_dist_pct']):.2f}%{ema200_tag}")
        else:
            ema200_line = "📉 EMA 200: Not enough data (need 200+ candles)"

        # ── RSI14 ──
        if rsi_data:
            rsi_dir  = "↘ Falling" if rsi_data["rsi_falling"] else \
                       "↗ Rising"  if rsi_data["rsi_rising"]  else "→ Flat"
            rsi_line = (f"📉 RSI 14: <b>{rsi_data['rsi']}</b>  [{rsi_data['bar']}]\n"
                        f"   {rsi_dir} | {rsi_data['rsi_emoji']} {rsi_data['rsi_label']}")
        else:
            rsi_line = "📉 RSI 14: Not enough data"

        # ── VWAP ──
        if vwap_data:
            pos_str   = f"↑ {vwap_data['dist_pct']:+.2f}% above" if vwap_data["above_vwap"] \
                        else f"↓ {abs(vwap_data['dist_pct']):.2f}% below"
            vwap_line = (f"📐 VWAP:   <b>{vwap_data['vwap']:.6f}</b>  "
                         f"(upper: {vwap_data['upper_band']:.6f})\n"
                         f"   {pos_str} | {vwap_data['vwap_emoji']} {vwap_data['vwap_label']}")
        else:
            vwap_line = "📐 VWAP: Not enough data"

        # ── Pivot High (cluster summary) ──
        if pivot_data and pivot_data["clusters"]:
            na = pivot_data["nearest_above"]
            nb = pivot_data["nearest_below"]
            st = pivot_data["strongest"]
            above_str = f"{na['level']} ({na['most_recent']}H ago, score {na['score']})" if na else "none"
            strong_str = f"★★★ {st['level']} (score {st['score']})" if st else "none"
            pivot_line = (f"🔺 Pivot:  {pivot_data['pivot_emoji']} {pivot_data['pivot_label']}\n"
                          f"   Nearest ↑ {above_str}\n"
                          f"   Strongest: {strong_str}")
        else:
            pivot_line = "🔺 Pivot: No clusters detected"

        # ── Reasons & suggestion ──
        reasons_text = ("\n🔍 <b>Why:</b>\n" + "\n".join(f"   • {r}" for r in reasons)) if reasons else ""
        if score >= 3:    suggestion = "💡 Strong confirmation — good time to /short"
        elif score >= 1.5: suggestion = "💡 Partial confirmation — check resistance level"
        elif score >= 0.5: suggestion = "💡 Weak signal — wait for better setup"
        else:              suggestion = "💡 No signal / avoid shorting right now"

        send_telegram(
            f"📊 <b>Indicator Analysis — 1000SHIB/USDT (1H)</b>\n\n"
            f"💲 Price: <b>{price:.6f}</b>\n\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"{sma_line}\n\n"
            f"{ema_line}\n\n"
            f"{ema200_line}\n\n"
            f"{rsi_line}\n\n"
            f"{vwap_line}\n\n"
            f"{pivot_line}\n"
            f"━━━━━━━━━━━━━━━━━━\n\n"
            f"{emoji} <b>{label}</b>"
            f"{reasons_text}\n\n"
            f"{suggestion}"
        )

    except Exception as e:
        send_telegram(f"❌ Error calculating indicators: {e}")


def cmd_rsi():
    """Show RSI 14 only — detailed breakdown."""
    try:
        send_telegram("⏳ Calculating RSI 14... please wait.")
        rsi_data = get_rsi_data()

        if not rsi_data:
            send_telegram("❌ Not enough candle data for RSI 14.")
            return

        rsi      = rsi_data["rsi"]
        prev_rsi = rsi_data["prev_rsi"]
        change   = rsi - prev_rsi if prev_rsi else 0

        # ── Zone description ──
        if rsi >= 70:
            zone     = "🔴 OVERBOUGHT ZONE (≥70)"
            zone_tip = "Price likely to reverse down — ideal short area"
        elif rsi >= 60:
            zone     = "🟠 ELEVATED (60-70)"
            zone_tip = "Approaching overbought — watch for rejection"
        elif rsi >= 50:
            zone     = "🟡 NEUTRAL BEARISH (50-60)"
            zone_tip = "Mild bullish momentum — wait for better entry"
        elif rsi >= 30:
            zone     = "🟢 NEUTRAL BULLISH (30-50)"
            zone_tip = "Bearish momentum — but risky to short"
        else:
            zone     = "🔵 OVERSOLD ZONE (≤30)"
            zone_tip = "Bounce likely — avoid shorting here"

        direction = f"↘ Falling ({change:+.1f})" if rsi_data["rsi_falling"] else \
                    f"↗ Rising ({change:+.1f})"  if rsi_data["rsi_rising"]  else "→ Flat"

        send_telegram(
            f"📉 <b>RSI 14 — 1000SHIB/USDT (1H)</b>\n\n"
            f"💲 Current Price: <b>{get_price():.6f}</b>\n\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"📊 RSI Value: <b>{rsi}</b>\n"
            f"   [{rsi_data['bar']}]\n"
            f"   0          50         100\n\n"
            f"📍 Zone: <b>{zone}</b>\n"
            f"   {zone_tip}\n\n"
            f"📈 Momentum: <b>{direction}</b>\n"
            f"   Previous RSI: {prev_rsi}\n"
            f"━━━━━━━━━━━━━━━━━━\n\n"
            f"{rsi_data['rsi_emoji']} <b>Short Signal: {rsi_data['rsi_signal']}</b>\n"
            f"   {rsi_data['rsi_label']}\n\n"
            f"💡 <i>RSI ≥ 70 = best short zone\n"
            f"   RSI ≤ 30 = avoid shorting</i>"
        )

    except Exception as e:
        send_telegram(f"❌ Error calculating RSI: {e}")




def cmd_vwap():
    """Show VWAP detailed breakdown."""
    try:
        send_telegram("⏳ Calculating VWAP... please wait.")
        v = get_vwap_data()

        if not v:
            send_telegram("❌ Not enough candle data for VWAP.")
            return

        price    = get_price()
        pos_str  = f"↑ {v['dist_pct']:+.3f}% ABOVE VWAP" if v["above_vwap"] \
                   else f"↓ {v['dist_pct']:+.3f}% BELOW VWAP"

        # ── Visual price vs VWAP band gauge ──
        # Show where price sits between lower and upper band
        band_range = v["upper_band"] - v["lower_band"]
        if band_range > 0:
            ratio  = (price - v["lower_band"]) / band_range
            ratio  = max(0.0, min(1.0, ratio))
            filled = int(ratio * 10)
            gauge  = "░" * filled + "▓" + "░" * (9 - filled)
        else:
            gauge  = "░░░░░▓░░░░"

        send_telegram(
            f"📐 <b>VWAP Analysis — 1000SHIB/USDT</b>\n"
            f"<i>(Resets daily at UTC 00:00 | {v['candles_used']}H candles used)</i>\n\n"
            f"💲 Price:  <b>{price:.6f}</b>\n\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"📐 VWAP:         <b>{v['vwap']:.6f}</b>\n"
            f"📈 Upper Band:   <b>{v['upper_band']:.6f}</b>  ← short zone\n"
            f"📉 Lower Band:   <b>{v['lower_band']:.6f}</b>  ← support\n\n"
            f"   Lower [{gauge}] Upper\n\n"
            f"📍 Position: <b>{pos_str}</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n\n"
            f"{v['vwap_emoji']} <b>Short Signal: {v['vwap_signal']}</b>\n"
            f"   {v['vwap_label']}\n\n"
            f"💡 <i>Price above VWAP = sellers in control\n"
            f"   Near upper band = overextended, best short\n"
            f"   Price below VWAP = avoid shorting</i>"
        )

    except Exception as e:
        send_telegram(f"❌ Error calculating VWAP: {e}")


def cmd_pivot():
    """Show advanced Pivot High analysis — swing highs, clusters, strongest level."""
    try:
        send_telegram("⏳ Scanning swing highs & clustering... please wait.")
        p     = get_pivot_data(left=3, right=3, lookback=50)
        price = p["current_price"]

        if not p["clusters"]:
            send_telegram(
                f"🔺 <b>Pivot High Analysis — 1000SHIB/USDT (1H)</b>\n\n"
                f"💲 Price: <b>{price:.6f}</b>\n\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"No swing highs detected in last 50 candles.\n"
                f"Market may be in a trending phase."
            )
            return

        # ── Split clusters above and below ──
        above_cl = sorted([c for c in p["clusters"] if c["level"] >  price], key=lambda x: x["level"])
        below_cl = sorted([c for c in p["clusters"] if c["level"] <= price], key=lambda x: x["level"], reverse=True)

        strongest = p["strongest"]

        # ── Build resistance lines (up to 4 above) ──
        resist_lines = []
        for c in above_cl[:4]:
            dist_pct  = ((c["level"] - price) / price) * 100
            star      = "★★★ STRONGEST" if c["is_strongest"] else f"{'★★' if c['score'] >= 4 else '★'} score {c['score']}"
            touches   = f"{c['touches']} touch{'es' if c['touches'] > 1 else ''}"
            recency   = f"{c['most_recent']}H ago"
            nearest_tag = " ← 🎯 NEAREST" if c is above_cl[0] else ""
            resist_lines.append(
                f"   🔺 <b>{c['level']}</b>  +{dist_pct:.2f}%  {star}{nearest_tag}\n"
                f"      {touches} | {recency} | range up to {c['high']}"
            )

        # ── Build support lines (up to 3 below) ──
        support_lines = []
        for c in below_cl[:3]:
            dist_pct = ((price - c["level"]) / price) * 100
            star     = "★★★" if c["is_strongest"] else f"{'★★' if c['score'] >= 4 else '★'}"
            support_lines.append(
                f"   🔻 <b>{c['level']}</b>  -{dist_pct:.2f}%  {star}  "
                f"{c['touches']} touch{'es' if c['touches'] > 1 else ''} | {c['most_recent']}H ago"
            )

        resist_block  = "\n".join(resist_lines)  if resist_lines  else "   None detected above"
        support_block = "\n".join(support_lines) if support_lines else "   None detected below"

        # ── Strongest level box ──
        if strongest:
            pos = "ABOVE" if strongest["level"] > price else "BELOW"
            dist_to_strong = abs((strongest["level"] - price) / price * 100)
            strong_block = (
                f"━━━━━━━━━━━━━━━━━━\n"
                f"★★★ <b>STRONGEST LEVEL: {strongest['level']}</b>\n"
                f"   Score: {strongest['score']} | "
                f"{strongest['touches']} touches | "
                f"{strongest['most_recent']}H ago\n"
                f"   {dist_to_strong:.2f}% {pos} current price\n"
            )
        else:
            strong_block = ""

        # ── Nearest resistance tip ──
        na = p["nearest_above"]
        if na:
            dist_pct = ((na["level"] - price) / price) * 100
            if dist_pct <= 0.3:
                zone_tip = "🔥 Price AT resistance — short zone active!"
            elif dist_pct <= 0.8:
                zone_tip = "⚡ Approaching — prepare to /short"
            elif dist_pct <= 2.0:
                zone_tip = "⚠️ Resistance nearby — stay alert"
            else:
                zone_tip = "➖ Resistance still far — wait"
        else:
            zone_tip = "❌ No resistance above — possible breakout"

        send_telegram(
            f"🔺 <b>Swing High Analysis — 1000SHIB/USDT (1H)</b>\n"
            f"<i>50 candles | L{p['left']}/R{p['right']} swing | "
            f"{len(p['swing_highs'])} highs → {len(p['clusters'])} clusters</i>\n\n"
            f"💲 Current Price: <b>{price:.6f}</b>\n\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"📈 <b>Resistance Clusters Above:</b>\n"
            f"{resist_block}\n\n"
            f"📉 <b>Support Clusters Below:</b>\n"
            f"{support_block}\n\n"
            f"{strong_block}"
            f"━━━━━━━━━━━━━━━━━━\n\n"
            f"{p['pivot_emoji']} <b>Signal: {p['pivot_signal']}</b>\n"
            f"   {p['pivot_label']}\n\n"
            f"💡 {zone_tip}"
        )

    except Exception as e:
        send_telegram(f"❌ Error in Pivot analysis: {e}")


def cmd_short():
    """Open a SHORT position at market price."""
    # ── Check no existing position ──
    in_pos, existing_qty, existing_entry = get_open_short()
    if in_pos:
        price    = get_price()
        pnl      = (existing_entry - price) * existing_qty
        pnl_pct  = ((existing_entry - price) / existing_entry) * 100
        send_telegram(
            f"⚠️ <b>Already in a SHORT position!</b>\n\n"
            f"📌 Entry: <b>{existing_entry}</b>\n"
            f"💲 Current: <b>{price}</b>\n"
            f"📈 PnL: <b>{pnl:+.2f} USDT ({pnl_pct:+.2f}%)</b>\n\n"
            f"Use /close to close it first."
        )
        return

    try:
        # ── Calculate quantity ──
        price        = get_price()
        balance      = get_balance()
        trade_usdt   = balance * (CAPITAL_PCT / 100) * LEVERAGE
        _, lot_step, min_qty = get_symbol_filters()
        qty          = round_step(trade_usdt / price, lot_step)
        qty          = max(qty, min_qty)

        # ── Place SHORT market order ──
        order = client.futures_create_order(
            symbol    = SYMBOL,
            side      = SIDE_SELL,
            type      = ORDER_TYPE_MARKET,
            quantity  = qty,
            reduceOnly= False
        )

        # ── Update state ──
        state["waiting_for_tp"] = True
        state["open_qty"]       = qty
        state["entry_price"]    = price
        state["tp_set"]         = False
        state["entry_time"]     = datetime.now()

        # ── Quick indicator snapshot ──
        try:
            ma                             = get_ma_data()
            rsi_data                       = get_rsi_data()
            vwap_data                      = get_vwap_data()
            pivot_data                     = get_pivot_data()
            score, label, emoji, _         = signal_strength(ma, rsi_data, vwap_data, pivot_data)
            sma_tag    = "🎯 RESIST" if ma["sma_near_resistance"] else ("🔴 CROSSED" if ma["sma_crossed_below"] else ("✅ below" if ma["below_sma"] else "⚠️ above"))
            ema_tag    = "🎯 RESIST" if ma["ema_near_resistance"] else ("🔴 CROSSED" if ma["ema_crossed_below"] else ("✅ below" if ma["below_ema"] else "⚠️ above"))
            if ma.get("ema200"):
                e200_tag  = "🎯🎯 KEY RESIST" if ma["ema200_near_resistance"] else ("🔴🔴 CROSSED" if ma["ema200_crossed_below"] else ("✅ below" if ma["below_ema200"] else "⚠️ above"))
                dc_str    = " 💀DC" if ma["death_cross"] else ""
                ema200_ln = f"   EMA200: <b>{ma['ema200']:.6f}</b>{dc_str} — {e200_tag}\n"
            else:
                ema200_ln = ""
            rsi_line   = f"   RSI 14:  <b>{rsi_data['rsi']}</b> — {rsi_data['rsi_emoji']} {rsi_data['rsi_label']}\n" if rsi_data else ""
            if vwap_data:
                vwap_pos  = f"↑ {vwap_data['dist_pct']:+.2f}% above" if vwap_data["above_vwap"] else f"↓ {abs(vwap_data['dist_pct']):.2f}% below"
                vwap_line = f"   VWAP:    <b>{vwap_data['vwap']:.6f}</b> — {vwap_data['vwap_emoji']} {vwap_pos}\n"
            else:
                vwap_line = ""
            if pivot_data and pivot_data["nearest_above"]:
                na        = pivot_data["nearest_above"]
                pdist     = ((na["level"] - price) / price) * 100
                st_tag    = " ★★★" if na["is_strongest"] else f" score {na['score']}"
                pivot_line = f"   Pivot ↑: <b>{na['level']}</b> (+{pdist:.2f}%){st_tag} — {pivot_data['pivot_emoji']} {pivot_data['pivot_signal']}\n"
            else:
                pivot_line = ""
            ma_block = (
                f"━━━━━━━━━━━━━━━━━━\n"
                f"📊 <b>Indicators</b>\n"
                f"   SMA 50: <b>{ma['sma50']:.6f}</b> — {sma_tag}\n"
                f"   EMA 50: <b>{ma['ema50']:.6f}</b> — {ema_tag}\n"
                f"{ema200_ln}"
                f"{rsi_line}"
                f"{vwap_line}"
                f"{pivot_line}"
                f"   Signal: {emoji} <b>{label}</b>\n"
            )
        except Exception:
            ma_block = ""

        send_telegram(
            f"🔴 <b>SHORT OPENED!</b>\n\n"
            f"💲 Entry price: <b>~{price}</b>\n"
            f"📊 Quantity: <b>{qty} contracts</b>\n"
            f"💼 Capital: <b>{balance * CAPITAL_PCT / 100:.2f} USDT ({CAPITAL_PCT}%)</b>\n"
            f"⚡ Leverage: <b>{LEVERAGE}x</b>\n"
            f"🆔 Order ID: <code>{order['orderId']}</code>\n\n"
            f"{ma_block}"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"⏳ Now send your TP:\n"
            f"<b>/tp 0.00650</b>"
        )

    except BinanceAPIException as e:
        send_telegram(f"❌ <b>Failed to open short!</b>\n{e.message}")
    except Exception as e:
        send_telegram(f"❌ <b>Error:</b> {e}")


def cmd_tp(args):
    """Set Take Profit on the open position."""
    # ── Validate input ──
    if not args:
        send_telegram(
            "❌ Please include your TP price.\n\n"
            "Example: <b>/tp 0.00650</b>"
        )
        return

    try:
        tp_price = float(args[0])
    except ValueError:
        send_telegram("❌ Invalid price.\nExample: <b>/tp 0.00650</b>")
        return

    # ── Check position exists ──
    in_pos, qty, entry_price = get_open_short()
    if not in_pos:
        send_telegram(
            "⚠️ No open position found.\n"
            "Use <b>/short</b> to open one first."
        )
        state["waiting_for_tp"] = False
        return

    # ── Validate TP is below current price ──
    current_price = get_price()
    if tp_price >= current_price:
        send_telegram(
            f"❌ <b>Invalid TP!</b>\n\n"
            f"Your TP <b>{tp_price}</b> must be BELOW current price <b>{current_price}</b>\n"
            f"(You're shorting — profit is when price goes down)\n\n"
            f"Try a lower price."
        )
        return

    try:
        # ── Cancel any existing TP orders first ──
        cancel_all_open_orders()
        time.sleep(0.5)

        # ── Get tick size for rounding ──
        tick_size, _, _ = get_symbol_filters()
        tp_rounded = round_step(tp_price, tick_size)

        # ── Place Take Profit order ──
        client.futures_create_order(
            symbol      = SYMBOL,
            side        = SIDE_BUY,
            type        = "TAKE_PROFIT_MARKET",
            stopPrice   = tp_rounded,
            quantity    = qty,
            reduceOnly  = True,
            timeInForce = "GTC",
            workingType = "MARK_PRICE"
        )

        # ── Calculate potential profit ──
        potential_profit = (entry_price - tp_rounded) * qty * LEVERAGE
        profit_pct       = ((entry_price - tp_rounded) / entry_price) * 100

        # ── Update state ──
        state["waiting_for_tp"] = False
        state["tp_set"]         = True
        state["tp_price"]       = tp_rounded

        send_telegram(
            f"✅ <b>Take Profit SET!</b>\n\n"
            f"📌 Entry: <b>{entry_price}</b>\n"
            f"🎯 TP: <b>{tp_rounded}</b>\n"
            f"💲 Current price: <b>{current_price}</b>\n\n"
            f"💰 Potential profit: <b>~{potential_profit:.2f} USDT</b>\n"
            f"📈 TP move: <b>{profit_pct:.2f}%</b>\n\n"
            f"⏳ Waiting for TP to hit...\n"
            f"Use /status to check anytime."
        )

    except BinanceAPIException as e:
        send_telegram(f"❌ <b>Failed to set TP!</b>\n{e.message}")
    except Exception as e:
        send_telegram(f"❌ <b>Error:</b> {e}")


def cmd_status():
    """Show current position and PnL."""
    try:
        price    = get_price()
        balance  = get_balance()
        in_pos, qty, entry_price = get_open_short()

        if not in_pos:
            send_telegram(
                f"📊 <b>Bot Status</b>\n\n"
                f"📌 Position: <b>None</b>\n"
                f"💰 Balance: <b>{balance:.2f} USDT</b>\n"
                f"💲 SHIB price: <b>{price}</b>\n\n"
                f"Ready for your next trade!\n"
                f"Send <b>/short</b> when you see your setup."
            )
            return

        pnl     = (entry_price - price) * qty
        pnl_pct = ((entry_price - price) / entry_price) * 100
        tp_info = "✅ Set" if state["tp_set"] else "⚠️ NOT SET — send /tp now!"

        send_telegram(
            f"📊 <b>Position Status</b>\n\n"
            f"📌 Side: <b>SHORT</b>\n"
            f"💲 Entry: <b>{entry_price}</b>\n"
            f"💲 Current: <b>{price}</b>\n"
            f"📊 Quantity: <b>{qty} contracts</b>\n"
            f"🎯 Take Profit: <b>{tp_info}</b>\n\n"
            f"{'📈' if pnl >= 0 else '📉'} Unrealized PnL: "
            f"<b>{pnl:+.2f} USDT ({pnl_pct:+.2f}%)</b>\n\n"
            f"💰 Balance: <b>{balance:.2f} USDT</b>"
        )

    except Exception as e:
        send_telegram(f"❌ Error getting status: {e}")


def cmd_balance():
    """Show wallet balance."""
    try:
        balance = get_balance()
        price   = get_price()
        trade   = balance * (CAPITAL_PCT / 100)
        send_telegram(
            f"💰 <b>Wallet Balance</b>\n\n"
            f"Available: <b>{balance:.2f} USDT</b>\n"
            f"Trade size (10%): <b>{trade:.2f} USDT</b>\n"
            f"With 5x leverage: <b>{trade * LEVERAGE:.2f} USDT</b>\n\n"
            f"💲 SHIB price: <b>{price}</b>"
        )
    except Exception as e:
        send_telegram(f"❌ Error: {e}")


def cmd_btc():
    """Show Bitcoin current price + today's 1D candle high and low."""
    try:
        # ── Fetch BTC 1D candle (current day) ──
        klines = client.get_klines(
            symbol   = "BTCUSDT",
            interval = Client.KLINE_INTERVAL_1DAY,
            limit    = 2          # today + yesterday
        )

        today     = klines[-1]    # current open candle
        yesterday = klines[-2]    # fully closed candle

        day_open  = float(today[1])
        day_high  = float(today[2])
        day_low   = float(today[3])
        day_close = float(today[4])   # latest price (updates live)
        prev_close = float(yesterday[4])

        # ── Price change from yesterday's close ──
        change_usd = day_close - prev_close
        change_pct = (change_usd / prev_close) * 100
        change_emoji = "🟢" if change_usd >= 0 else "🔴"
        change_sign  = "+" if change_usd >= 0 else ""

        # ── Distance from high and low ──
        dist_from_high = ((day_high - day_close) / day_close) * 100
        dist_from_low  = ((day_close - day_low)  / day_close) * 100

        # ── Day range size ──
        day_range     = day_high - day_low
        day_range_pct = (day_range / day_low) * 100

        # ── Position in range (0% = at low, 100% = at high) ──
        if day_range > 0:
            range_pos = ((day_close - day_low) / day_range) * 100
            filled    = int(range_pos / 10)
            gauge     = "░" * filled + "▓" + "░" * (9 - filled)
        else:
            range_pos = 50
            gauge     = "░░░░░▓░░░░"

        # ── BTC context for SHIB trading ──
        if change_pct <= -2:
            btc_context = "🔴 BTC dumping — good environment for SHIB shorts"
        elif change_pct <= -0.5:
            btc_context = "🟠 BTC slightly down — supports short bias"
        elif change_pct <= 0.5:
            btc_context = "⚪ BTC flat — neutral for SHIB"
        elif change_pct <= 2:
            btc_context = "🟡 BTC slightly up — be careful with shorts"
        else:
            btc_context = "🟢 BTC pumping — avoid shorting SHIB"

        send_telegram(
            f"₿ <b>Bitcoin — 1D Candle</b>\n\n"
            f"💲 Price: <b>${day_close:,.2f}</b>  "
            f"{change_emoji} {change_sign}{change_pct:.2f}% ({change_sign}${change_usd:,.0f})\n\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"📈 Day High:  <b>${day_high:,.2f}</b>  ({dist_from_high:.2f}% above)\n"
            f"📉 Day Low:   <b>${day_low:,.2f}</b>   ({dist_from_low:.2f}% below)\n"
            f"🔓 Day Open:  <b>${day_open:,.2f}</b>\n"
            f"📏 Range:     <b>${day_range:,.0f}</b>  ({day_range_pct:.2f}%)\n\n"
            f"   Low  [{gauge}]  High\n"
            f"   Position in range: <b>{range_pos:.0f}%</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n\n"
            f"💡 {btc_context}"
        )

    except Exception as e:
        send_telegram(f"❌ Error fetching BTC data: {e}")


def cmd_calc(args):
    """
    Simulate closing at multiple prices.
    Usage: /calc 0.0064 0.0065 0.0063
    """
    if not args:
        send_telegram(
            "❌ Please provide prices to analyse.\n\n"
            "Example: <b>/calc 0.0064 0.0065 0.0063</b>\n"
            "I'll show profit/loss for each price."
        )
        return

    # Parse prices
    prices = []
    for arg in args:
        try:
            prices.append(float(arg))
        except ValueError:
            send_telegram(f"❌ Invalid price: <b>{arg}</b>\nExample: /calc 0.0064 0.0065 0.0063")
            return

    in_pos, qty, entry_price = get_open_short()

    if not in_pos:
        send_telegram(
            "⚠️ No open position found.\n"
            "Open one with <b>/short</b> first.\n\n"
            "You can still simulate with a hypothetical entry — "
            "open a position first then use /calc."
        )
        return

    current_price = get_price()
    fee_rate      = 0.0004  # Binance taker fee 0.04% per side

    # ── Entry fee (already paid) ──
    entry_fee = entry_price * qty * fee_rate

    # ── Build analysis for each price ──
    lines = []
    for close_price in sorted(prices, reverse=True):
        raw_pnl    = (entry_price - close_price) * qty
        close_fee  = close_price * qty * fee_rate
        net_pnl    = raw_pnl - entry_fee - close_fee
        pnl_pct    = ((entry_price - close_price) / entry_price) * 100
        vs_current = ((current_price - close_price) / current_price) * 100

        # Emoji based on result
        if net_pnl > 0:
            result_emoji = "✅"
            label        = "PROFIT"
        elif net_pnl == 0:
            result_emoji = "➖"
            label        = "BREAKEVEN"
        else:
            result_emoji = "❌"
            label        = "LOSS"

        # How far from current price
        if close_price < current_price:
            direction = f"↓ {abs(vs_current):.2f}% below now"
        elif close_price > current_price:
            direction = f"↑ {abs(vs_current):.2f}% above now"
        else:
            direction = "= current price"

        lines.append(
            f"{result_emoji} <b>{close_price}</b> → "
            f"<b>{net_pnl:+.2f} USDT</b> {label}\n"
            f"   Move: {pnl_pct:+.2f}% | {direction}"
        )

    # ── Best and worst ──
    results     = []
    for close_price in prices:
        raw_pnl   = (entry_price - close_price) * qty
        close_fee = close_price * qty * fee_rate
        net_pnl   = raw_pnl - entry_fee - close_fee
        results.append((close_price, net_pnl))

    best  = max(results, key=lambda x: x[1])
    worst = min(results, key=lambda x: x[1])

    # ── Current PnL ──
    cur_raw     = (entry_price - current_price) * qty
    cur_fee     = current_price * qty * fee_rate
    cur_net     = cur_raw - entry_fee - cur_fee

    analysis_text = "\n\n".join(lines)

    send_telegram(
        f"📊 <b>Close Price Analysis</b>\n\n"
        f"📌 Entry: <b>{entry_price}</b>\n"
        f"💲 Current: <b>{current_price}</b> "
        f"({cur_net:+.2f} USDT if closed now)\n"
        f"📦 Qty: <b>{qty} contracts</b>\n\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"{analysis_text}\n"
        f"━━━━━━━━━━━━━━━━━━\n\n"
        f"🏆 Best:  <b>{best[0]}</b> → {best[1]:+.2f} USDT\n"
        f"⚠️ Worst: <b>{worst[0]}</b> → {worst[1]:+.2f} USDT\n\n"
        f"💸 <i>Fees included (0.04% per side)</i>"
    )


def cmd_pnl():
    """Show exact USDT profit/loss if position closed right now."""
    try:
        in_pos, qty, entry_price = get_open_short()

        if not in_pos:
            send_telegram(
                "ℹ️ No open position.\n"
                "Send <b>/short</b> to open one."
            )
            return

        current_price = get_price()

        # ── Raw PnL (price difference × qty) ──
        raw_pnl     = (entry_price - current_price) * qty

        # ── PnL percentage on entry capital ──
        pnl_pct     = ((entry_price - current_price) / entry_price) * 100

        # ── Estimate fee (Binance taker fee ~0.04% per side) ──
        fee_rate    = 0.0004
        entry_fee   = entry_price * qty * fee_rate
        close_fee   = current_price * qty * fee_rate
        total_fee   = entry_fee + close_fee

        # ── Net PnL after fees ──
        net_pnl     = raw_pnl - total_fee

        # ── Distance to TP if set ──
        tp_orders   = client.futures_get_open_orders(symbol=SYMBOL)
        tp_price    = None
        for o in tp_orders:
            if o.get("type") == "TAKE_PROFIT_MARKET":
                tp_price = float(o.get("stopPrice", 0))
                break

        tp_line = ""
        if tp_price:
            tp_pnl      = (entry_price - tp_price) * qty
            tp_net_pnl  = tp_pnl - total_fee
            tp_pct      = ((entry_price - tp_price) / entry_price) * 100
            remaining   = ((current_price - tp_price) / current_price) * 100
            tp_line = (
                f"\n━━━━━━━━━━━━━━━━━━\n"
                f"🎯 <b>Your TP: {tp_price}</b>\n"
                f"   Profit at TP: <b>~{tp_net_pnl:+.2f} USDT</b>\n"
                f"   TP move needed: <b>{remaining:.2f}% more</b>"
            )

        emoji = "📈" if net_pnl >= 0 else "📉"

        send_telegram(
            f"💵 <b>PnL — Close Right Now</b>\n\n"
            f"📌 Entry: <b>{entry_price}</b>\n"
            f"💲 Current: <b>{current_price}</b>\n"
            f"📊 Qty: <b>{qty} contracts</b>\n\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"{emoji} Raw PnL: <b>{raw_pnl:+.2f} USDT</b>\n"
            f"💸 Est. fees: <b>-{total_fee:.2f} USDT</b>\n"
            f"✅ <b>Net profit: {net_pnl:+.2f} USDT</b>\n"
            f"📈 Return: <b>{pnl_pct:+.2f}%</b>"
            f"{tp_line}"
        )

    except Exception as e:
        send_telegram(f"❌ Error calculating PnL: {e}")


def cmd_close():
    """Emergency close the open position."""
    in_pos, qty, entry_price = get_open_short()
    if not in_pos:
        send_telegram("ℹ️ No open position to close.")
        return

    try:
        price = get_price()

        # Cancel TP orders first
        cancel_all_open_orders()
        time.sleep(0.5)

        # Close with market buy
        client.futures_create_order(
            symbol    = SYMBOL,
            side      = SIDE_BUY,
            type      = ORDER_TYPE_MARKET,
            quantity  = qty,
            reduceOnly= True
        )

        pnl     = (entry_price - price) * qty
        pnl_pct = ((entry_price - price) / entry_price) * 100

        # ── Record trade in history ──
        if state.get("entry_time"):
            record_trade(
                entry_price = entry_price,
                close_price = price,
                qty         = qty,
                entry_time  = state["entry_time"],
                close_time  = datetime.now(),
                close_type  = "MANUAL"
            )

        # Reset state
        state["waiting_for_tp"] = False
        state["open_qty"]       = 0
        state["entry_price"]    = 0
        state["tp_set"]         = False
        state["entry_time"]     = None

        send_telegram(
            f"🔴 <b>Position CLOSED!</b>\n\n"
            f"📌 Entry: <b>{entry_price}</b>\n"
            f"💲 Closed at: <b>~{price}</b>\n"
            f"{'📈' if pnl >= 0 else '📉'} PnL: <b>{pnl:+.2f} USDT ({pnl_pct:+.2f}%)</b>"
        )

    except BinanceAPIException as e:
        send_telegram(f"❌ Failed to close: {e.message}")
    except Exception as e:
        send_telegram(f"❌ Error: {e}")


# ═══════════════════════════════════════════════════
#  TP HIT MONITOR — Watches for position to close
# ═══════════════════════════════════════════════════

def tp_monitor():
    """
    Background thread — checks every 30 seconds if
    the position has been closed (TP hit).
    Sends Telegram notification when it happens.
    """
    was_in_position = False

    while True:
        try:
            in_pos, qty, entry_price = get_open_short()

            # Detect when position closes (TP hit or manual close)
            if was_in_position and not in_pos:
                close_time  = datetime.now()
                saved_entry = state.get("entry_price", 0)
                saved_qty   = state.get("open_qty", 0)
                saved_time  = state.get("entry_time")

                # ── Record trade in history ──
                trade = None
                if saved_entry and saved_qty and saved_time:
                    tp_price = state.get("tp_price", saved_entry)   # use TP price if set
                    trade = record_trade(
                        entry_price = saved_entry,
                        close_price = tp_price,
                        qty         = saved_qty,
                        entry_time  = saved_time,
                        close_time  = close_time,
                        close_type  = "TP"
                    )

                # ── Build notification ──
                if trade:
                    pnl_emoji = "💰" if trade["net_pnl"] >= 0 else "📉"
                    send_telegram(
                        f"✅ <b>Take Profit HIT!</b>\n\n"
                        f"📌 Entry:  <b>{trade['entry_price']}</b>\n"
                        f"🎯 Closed: <b>{trade['close_price']}</b>\n"
                        f"⏱ Duration: <b>{trade['duration']}</b>\n"
                        f"{pnl_emoji} PnL: <b>{trade['net_pnl']:+.2f} USDT  ({trade['pnl_pct']:+.2f}%)</b>\n\n"
                        f"Trade #{trade['num']} recorded. Send /history to review.\n"
                        f"Ready for next trade! Send /short when ready."
                    )
                else:
                    send_telegram(
                        f"✅ <b>Take Profit HIT!</b>\n\n"
                        f"Position closed automatically.\n"
                        f"Check /balance for updated wallet.\n\n"
                        f"Ready for next trade! Send /short when ready."
                    )

                # Reset state
                state["waiting_for_tp"] = False
                state["open_qty"]       = 0
                state["entry_price"]    = 0
                state["tp_set"]         = False
                state["entry_time"]     = None
                state["tp_price"]       = None

            was_in_position = in_pos

            # Remind if short open but no TP set
            if in_pos and not state["tp_set"] and state["waiting_for_tp"]:
                price   = get_price()
                elapsed = time.time()
                send_telegram(
                    f"⚠️ <b>Reminder: No TP set!</b>\n\n"
                    f"You have an open SHORT with no Take Profit.\n"
                    f"Current price: <b>{price}</b>\n\n"
                    f"Send: <b>/tp 0.00XXX</b> now!"
                )
                state["waiting_for_tp"] = False  # Only remind once

        except Exception as e:
            log.error(f"TP monitor error: {e}")

        time.sleep(30)


# ═══════════════════════════════════════════════════
#  TELEGRAM LISTENER
# ═══════════════════════════════════════════════════

def telegram_listener():
    log.info("📱 Telegram listener running...")
    last_update_id = None

    while True:
        try:
            updates = get_updates(offset=last_update_id)

            for update in updates:
                last_update_id = update["update_id"] + 1
                msg     = update.get("message", {})
                text    = msg.get("text", "").strip()
                chat_id = str(msg.get("chat", {}).get("id", ""))

                # Only accept YOUR chat ID
                if chat_id != str(TELEGRAM_CHAT_ID):
                    continue

                if not text or not text.startswith("/"):
                    # If waiting for TP, guide the user
                    if state["waiting_for_tp"]:
                        send_telegram(
                            "⏳ Waiting for your TP price.\n"
                            "Example: <b>/tp 0.00650</b>"
                        )
                    continue

                parts   = text.split()
                command = parts[0].lower().split("@")[0]
                args    = parts[1:]

                log.info(f"📱 Command: {command} {args}")

                if command == "/short":    cmd_short()
                elif command == "/tp":     cmd_tp(args)
                elif command == "/mtf":    cmd_mtf()
                elif command == "/ma":     cmd_ma()
                elif command == "/rsi":    cmd_rsi()
                elif command == "/vwap":   cmd_vwap()
                elif command == "/pivot":  cmd_pivot()
                elif command == "/close":  cmd_close()
                elif command == "/pnl":    cmd_pnl()
                elif command == "/calc":   cmd_calc(args)
                elif command == "/status": cmd_status()
                elif command == "/balance":cmd_balance()
                elif command == "/btc":    cmd_btc()
                elif command == "/history":cmd_history()
                elif command in ("/help", "/start"):
                    cmd_help()
                else:
                    send_telegram(
                        f"❓ Unknown: <b>{command}</b>\n"
                        f"Send /help to see all commands."
                    )

        except Exception as e:
            log.error(f"Listener error: {e}")

        time.sleep(0.5)


# ═══════════════════════════════════════════════════
#  MAIN
# ═══════════════════════════════════════════════════

def main():
    if "PASTE" in BINANCE_API_KEY or "PASTE" in TELEGRAM_BOT_TOKEN:
        print("❌ Fill in your API keys before running!")
        return

    log.info("=" * 55)
    log.info("  SHIB SHORT BOT — Manual Telegram Control")
    log.info(f"  Fixed: {LEVERAGE}x leverage | {CAPITAL_PCT}% capital")
    log.info("=" * 55)

    connect()

    # Load trade history from disk
    load_trades()
    trade_count = len(state["trade_history"])

    send_telegram(
        "🚀 <b>SHIB Short Bot is Ready!</b>\n\n"
        f"⚙️ Fixed settings:\n"
        f"   ⚡ Leverage: <b>{LEVERAGE}x</b>\n"
        f"   💼 Capital: <b>{CAPITAL_PCT}% of wallet</b>\n\n"
        f"📋 Trade history: <b>{trade_count} trade{'s' if trade_count != 1 else ''} loaded</b>\n\n"
        "When you see your setup on the chart:\n"
        "1️⃣ Send <b>/short</b> → Opens position\n"
        "2️⃣ Send <b>/tp 0.00650</b> → Sets your TP\n\n"
        "Send /help for all commands."
    )

    # Start TP monitor thread
    monitor = threading.Thread(target=tp_monitor, daemon=True)
    monitor.start()

    # Start Telegram listener (main blocking thread)
    try:
        telegram_listener()
    except KeyboardInterrupt:
        send_telegram("👋 Bot stopped.")
        log.info("Bot stopped.")


if __name__ == "__main__":
    main()
