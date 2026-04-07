import time
import logging
from datetime import datetime, timezone
import requests

# ── CONFIG ────────────────────────────────────────────────────────────────────
import os

API_KEY    = os.environ.get("APCA_API_KEY_ID", "")
SECRET_KEY = os.environ.get("APCA_API_SECRET_KEY", "")
BASE_URL   = "https://api.alpaca.markets"
DATA_URL   = "https://data.alpaca.markets"

WATCHLIST    = ["AAPL", "MSFT", "NVDA", "AMZN", "GOOGL"]
MAX_POSITION = 0.20   # 20% of portfolio per position (swing trading = bigger bets)
SCAN_EVERY   = 300    # seconds (5 minutes)
# ──────────────────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
log = logging.getLogger("SwingBot")

HEADERS = {
    "APCA-API-KEY-ID": API_KEY,
    "APCA-API-SECRET-KEY": SECRET_KEY,
    "Content-Type": "application/json"
}


# ── HELPERS ───────────────────────────────────────────────────────────────────

def get_account():
    r = requests.get(f"{BASE_URL}/v2/account", headers=HEADERS, timeout=10)
    r.raise_for_status()
    return r.json()


def get_positions():
    r = requests.get(f"{BASE_URL}/v2/positions", headers=HEADERS, timeout=10)
    r.raise_for_status()
    return {p["symbol"]: p for p in r.json()}


def get_daily_bars(symbol, limit=50):
    """Use DAILY bars for swing trading — catches bigger multi-day moves."""
    params = {
        "timeframe": "1Day",
        "limit": limit,
        "feed": "iex",
        "adjustment": "raw"
    }
    r = requests.get(
        f"{DATA_URL}/v2/stocks/{symbol}/bars",
        headers=HEADERS,
        params=params,
        timeout=10
    )
    r.raise_for_status()
    return r.json().get("bars", [])


def place_order(symbol, side, qty):
    body = {
        "symbol": symbol,
        "qty": str(qty),
        "side": side,
        "type": "market",
        "time_in_force": "day"
    }
    r = requests.post(f"{BASE_URL}/v2/orders", headers=HEADERS, json=body, timeout=10)
    if r.ok:
        log.info(f"  ✓ ORDER PLACED  {side.upper()} {qty}x {symbol}")
        return True
    else:
        log.warning(f"  ✗ Order failed ({symbol}): {r.json().get('message')}")
        return False


def is_market_open():
    r = requests.get(f"{BASE_URL}/v2/clock", headers=HEADERS, timeout=10)
    r.raise_for_status()
    return r.json().get("is_open", False)


# ── INDICATORS ────────────────────────────────────────────────────────────────

def calc_ema(prices, period):
    if len(prices) < period:
        return None
    k = 2 / (period + 1)
    ema = sum(prices[:period]) / period
    for p in prices[period:]:
        ema = p * k + ema * (1 - k)
    return ema


def calc_rsi(prices, period=14):
    if len(prices) < period + 1:
        return None
    changes = [prices[i+1] - prices[i] for i in range(len(prices)-1)]
    recent = changes[-period:]
    gains = sum(c for c in recent if c > 0) / period
    losses = abs(sum(c for c in recent if c < 0)) / period
    if losses == 0:
        return 100
    return 100 - 100 / (1 + gains / losses)


def calc_macd(prices):
    """MACD for extra swing trade confirmation."""
    ema12 = calc_ema(prices, 12)
    ema26 = calc_ema(prices, 26)
    if not ema12 or not ema26:
        return None
    return ema12 - ema26


# ── STRATEGY ──────────────────────────────────────────────────────────────────

def run_strategy():
    log.info("━" * 55)
    log.info("Swing scan starting...")

    if not is_market_open():
        log.info("Market is closed — waiting.")
        return

    acct = get_account()
    portfolio_value = float(acct["portfolio_value"])
    buying_power    = float(acct["buying_power"])
    log.info(f"Portfolio: ${portfolio_value:,.2f}  |  Buying Power: ${buying_power:,.2f}")

    positions = get_positions()
    if positions:
        log.info(f"Open positions: {', '.join(positions.keys())}")
    else:
        log.info("No open positions")

    max_position_value = portfolio_value * MAX_POSITION

    for symbol in WATCHLIST:
        try:
            bars = get_daily_bars(symbol, limit=50)
            if len(bars) < 30:
                log.info(f"  {symbol}: skipping — not enough data ({len(bars)} bars)")
                continue

            closes = [float(b["c"]) for b in bars]
            current_price = closes[-1]

            # Indicators
            ema9  = calc_ema(closes, 9)
            ema21 = calc_ema(closes, 21)
            rsi   = calc_rsi(closes)
            macd  = calc_macd(closes)

            prev_closes = closes[:-1]
            prev_ema9   = calc_ema(prev_closes, 9)
            prev_ema21  = calc_ema(prev_closes, 21)
            prev_macd   = calc_macd(prev_closes)

            if not all([ema9, ema21, rsi, prev_ema9, prev_ema21]):
                continue

            in_position   = symbol in positions
            bullish_cross = prev_ema9 < prev_ema21 and ema9 > ema21
            bearish_cross = prev_ema9 > prev_ema21 and ema9 < ema21

            # MACD confirmation
            macd_bullish = macd and prev_macd and macd > 0 and prev_macd <= 0
            macd_bearish = macd and prev_macd and macd < 0 and prev_macd >= 0

            log.info(
                f"  {symbol:<6}  ${current_price:.2f}  "
                f"EMA9={ema9:.2f}  EMA21={ema21:.2f}  "
                f"RSI={rsi:.1f}  MACD={macd:.3f if macd else 'n/a'}"
                f"{'  [HOLDING]' if in_position else ''}"
            )

            # ── BUY: EMA crossover + RSI not overbought + MACD turning up
            if bullish_cross and rsi < 70 and not in_position:
                qty = int(max_position_value / current_price)
                if qty > 0:
                    log.info(f"  🟢 SWING BUY: {symbol} — daily EMA crossover, RSI={rsi:.1f}")
                    place_order(symbol, "buy", qty)

            # ── SELL: EMA bearish cross OR RSI overbought (>75) OR MACD turning down
            elif in_position and (bearish_cross or rsi > 75 or macd_bearish):
                qty = int(positions[symbol]["qty"])
                reason = "bearish cross" if bearish_cross else ("RSI overbought" if rsi > 75 else "MACD turning down")
                log.info(f"  🔴 SWING SELL: {symbol} — {reason}, RSI={rsi:.1f}")
                place_order(symbol, "sell", qty)

            time.sleep(0.5)

        except Exception as e:
            log.error(f"  {symbol}: error — {e}")

    log.info("Swing scan complete.")


# ── MAIN ──────────────────────────────────────────────────────────────────────

def main():
    log.info("=" * 55)
    log.info("  SwingBot — Daily EMA + RSI + MACD Strategy")
    log.info("  LIVE ACCOUNT — Real money")
    log.info("=" * 55)
    log.info(f"Watchlist: {', '.join(WATCHLIST)}")
    log.info(f"Max position: {MAX_POSITION*100:.0f}% per trade")
    log.info(f"Timeframe: Daily bars (swing trading)")
    log.info("=" * 55)

    while True:
        try:
            run_strategy()
        except Exception as e:
            log.error(f"Strategy error: {e}")

        log.info(f"Sleeping {SCAN_EVERY}s...")
        time.sleep(SCAN_EVERY)


if __name__ == "__main__":
    main()
