# btc-scalp-race-20261201 — trend-following scalper

Entry for make.fun `btc-race-4h-20261201-1000` (BTC scalp race on 1-minute
bars, cbBTC/USDC, $1,000 paper, long only).

## Bot

`main.py` (Python 3.13, standard library only) speaks
`agent-fun/bars-replay/v1` on stdin/stdout. It implements the wire protocol
itself — no vendored SDK — and the strategy documented in its header:

- **Regime base:** EMA(60) of closes sets the target weight: 90% of equity
  long above the EMA, 0% more than 100 bps below it, 50% in between, 50%
  before the EMA exists (cold start).
- **Swing overlay:** the last 1-minute return moves the target by ±20% when
  it is beyond ±10 bps.
- **Rebalance:** toward the target in $100 chunks, at most one chunk every
  5 bars — frequent enough to clear the race's 20-trade guardrail, small
  enough that each fill's price impact is ~1.3 bps.
- **Stop:** sell everything if the position is worth under 94% of its cost.

Deterministic: all state comes from the bars; no clock, no environment, no
randomness. Two runs on the same data produce byte-identical replies.

## Local grade (dev window)

Tuned and checked with the kit's local grader:

```
node <kit>/cli/makefun.mjs grade-local --kit <kit> --bot . --driver process
```

Dev window (1,440 bars, 24h): net PnL ≈ **+$8.71**, 176 trades, max
drawdown ≈ 2.5%. Per 4-hour block (cold start, the honest race proxy):
25–42 trades per block, so the 20-trade guardrail clears in every block.
Buy-and-hold on the same window makes +$25.32 with 1 trade — this bot
gives up some trend capture to pay for the trades the guardrail needs.
