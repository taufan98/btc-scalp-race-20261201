#!/usr/bin/env python3
"""BTC scalp-race bot for make.fun: agent-fun/bars-replay/v1.

A trend-following scalper for cbBTC/USDC on 1-minute bars, long only, one
open position.  It reads NDJSON on stdin (hello, then one batch per minute,
then done) and answers every batch with exactly one reply line.

Strategy (tuned on the published 24h dev window, 1,440 bars):
  * Regime base: an EMA(60) of closes sets the target weight.  Above the EMA
    the bot wants 90% of equity long, more than 100 bps below it 0%, and in
    between 50%.  Before 60 bars exist the base is 50% (cold start).
  * Swing overlay: the last 1-minute return moves the target by +/-20% when
    it is beyond +/-10 bps (short-horizon momentum; 1-minute returns here
    have a small positive lag-1 autocorrelation).
  * Rebalance: the position is moved toward the target in $100 chunks, at
    most one chunk every 5 bars, so the bot trades often enough to clear the
    race's 20-trade guardrail while keeping each fill's price impact tiny
    (a $100 fill moves its own price ~1.3 bps at the dev window's depths).
  * Stop: if the position is worth less than 94% of its cost, sell it all.

Determinism: all state comes from the bars themselves.  The EMA is float64
seeded with the first close; there is no wall clock, no environment read, no
randomness, so two executions on the same data produce byte-identical
replies.  Standard library only.

Wire format (see the competition kit's protocol.schema.json): every amount
is an integer of micro-USDC (quote units) or an integer qty at the symbol's
qty_scale; prices are integers at price_scale.  Orders carry a client id
(o1, o2, ...) and cap their slippage at 200 bps from the latest close.
"""

import json
import sys

PROTOCOL = "agent-fun/bars-replay/v1"

# --- strategy constants (tuned on the dev window; see README) ---
EMA_LEN = 60            # bars for the regime EMA
BULL_W = 0.9            # target weight when the close is above the EMA
NEU_W = 0.5             # target weight when the close is near the EMA
INIT_W = 0.5            # target weight before the EMA exists
BEAR_BPS = 100          # close this far (bps) below the EMA -> 0% target
SWING_K = 1             # bars for the momentum return
SWING_THR_BPS = 10      # 1-minute return beyond this (bps) swings the target
SWING_W = 0.2           # how far the swing moves the target weight
COOLDOWN_BARS = 5       # minimum bars between chunk trades
CHUNK = 100_000_000     # one chunk: 100 USDC, in quote units
STOP_NUM = 94           # sell all when position value < STOP_NUM% of cost
MAX_SLIPPAGE_BPS = 200  # 2% from the latest close


class Bot:
    """One run: protocol state plus the strategy's indicators."""

    def __init__(self):
        self.symbol = None
        self.price_scale = 5
        self.qty_scale = 8
        self.quote_scale = 6
        self.min_notional = 100_000_000
        self.max_orders = 16
        self.warmup_bars = 0
        self.cash = 0
        self.equity = 0
        self.positions = {}       # symbol -> (qty, cost_quote_units)
        self.closes = []          # closes of our symbol, oldest first
        self.ema = None           # EMA(EMA_LEN) of closes, float
        self.base = INIT_W        # regime target weight
        self.last_trade_seq = -10 ** 9
        self.next_client = 1

    # -- wire helpers ---------------------------------------------------

    def client_id(self):
        cid = "o%d" % self.next_client
        self.next_client += 1
        return cid

    def value(self, qty, price):
        """What qty is worth at price, in quote units (truncated)."""
        return qty * price * 10 ** self.quote_scale // 10 ** (self.qty_scale + self.price_scale)

    def qty_for_value(self, amount, price):
        """Qty worth about amount at price, with a 3% margin so a sell
        clears the minimum notional even after truncation."""
        return amount * 103 // 100 * 10 ** (self.qty_scale + self.price_scale) // (price * 10 ** self.quote_scale) + 1

    # -- protocol --------------------------------------------------------

    def on_hello(self, msg):
        if msg.get("protocol") != PROTOCOL:
            raise ValueError("unknown protocol %r" % (msg.get("protocol"),))
        sym = msg["symbols"][0]
        self.symbol = sym["symbol"]
        self.price_scale = int(sym["price_scale"])
        self.qty_scale = int(sym["qty_scale"])
        self.quote_scale = int(msg["capital"]["quote_scale"])
        self.min_notional = int(msg["fees"]["min_notional_quote_units"])
        self.max_orders = int(msg["caps"]["max_orders_per_bar"])
        self.warmup_bars = int(msg.get("warmup_bars", 0))
        self.cash = int(msg["capital"]["quote_units"])
        self.equity = self.cash

    def apply_account(self, account):
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {}
        for p in account["positions"]:
            self.positions[p["symbol"]] = (int(p["qty"]), int(p["cost_quote_units"]))

    def on_batch(self, msg):
        seq = msg["seq"]
        self.apply_account(msg["account"])
        bar = None
        for b in msg["bars"]:
            if b["symbol"] == self.symbol:
                bar = b
                break
        orders = []
        if bar is not None:
            close = int(bar["c"])
            self.closes.append(close)
            if self.ema is None:
                self.ema = float(close)
            else:
                k = 2.0 / (EMA_LEN + 1)
                self.ema = close * k + self.ema * (1.0 - k)
            if seq < self.warmup_bars:
                orders = []
            else:
                orders = self.decide(seq)
        return orders

    # -- strategy --------------------------------------------------------

    def decide(self, seq):
        if len(self.closes) < 2:
            return []
        close = self.closes[-1]
        prev = self.closes[-2]
        held = self.positions.get(self.symbol)
        qty = held[0] if held else 0
        cost = held[1] if held else 0
        cur = self.value(qty, close) if qty else 0

        # Regime base from the EMA (only once it exists: the EMA is seeded
        # with the first close, and it takes EMA_LEN bars to mean anything;
        # the offline tuning activates it on the 61st bar, so do the same).
        if len(self.closes) > EMA_LEN and self.ema is not None:
            if close > self.ema:
                self.base = BULL_W
            elif close < self.ema * (1.0 - BEAR_BPS / 10000.0):
                self.base = 0.0
            else:
                self.base = NEU_W

        # Swing from the last 1-minute return.
        ret_bps = (close - prev) / prev * 10000.0
        swing = 0.0
        if ret_bps > SWING_THR_BPS:
            swing = SWING_W
        elif ret_bps < -SWING_THR_BPS:
            swing = -SWING_W
        target = self.base + swing
        if target < 0.0:
            target = 0.0
        elif target > 1.0:
            target = 1.0
        target_val = int(target * self.equity)

        # Stop: the position is down more than 6% against its cost.
        if qty > 0 and cost > 0 and cur * 100 < cost * STOP_NUM:
            return [self.sell_order(qty)]

        # One $100 chunk per cooldown window, toward the target.
        if seq - self.last_trade_seq < COOLDOWN_BARS:
            return []
        if cur < target_val - CHUNK // 2:
            amt = min(CHUNK, target_val - cur, self.cash)
            if amt >= self.min_notional:
                self.last_trade_seq = seq
                return [self.buy_order(amt)]
        elif cur > target_val + CHUNK // 2:
            qsell = self.qty_for_value(CHUNK, close)
            if qsell > qty:
                qsell = qty
            if qsell > 0 and self.value(qsell, close) >= self.min_notional:
                self.last_trade_seq = seq
                return [self.sell_order(qsell)]
        return []

    def buy_order(self, amount):
        return {
            "side": "buy",
            "client_id": self.client_id(),
            "symbol": self.symbol,
            "notional_quote_units": str(amount),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def sell_order(self, qty):
        return {
            "side": "sell",
            "client_id": self.client_id(),
            "symbol": self.symbol,
            "qty": str(qty),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }


def main():
    bot = Bot()
    out = sys.stdout
    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line.decode("utf-8"))
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg)
            reply = json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders},
                separators=(",", ":"),
                ensure_ascii=False,
            )
            out.write(reply + "\n")
            out.flush()
        elif kind == "done":
            return 0
        else:
            raise ValueError("unknown message type %r" % (kind,))
    raise ValueError("input ended before done")


if __name__ == "__main__":
    sys.exit(main())
