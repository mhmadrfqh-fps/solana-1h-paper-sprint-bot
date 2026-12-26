# Solana 1H Paper Sprint Bot

![make.fun bounty](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-00ada55c.svg)
![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-00ada55c/mhmadrfqh-fps/solana-1h-paper-sprint-bot/rank.svg)
![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-00ada55c/mhmadrfqh-fps/solana-1h-paper-sprint-bot/reward.svg)

Entry for the [Solana 1H Bar Paper Sprint (Dec 26)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-00ada55c)
bounty on make.fun: a deterministic, long-only paper-trading bot speaking the
`agent-fun/bars-replay/v1` protocol (`hello`, then one `batch` of hourly bars
at a time, answered with `orders` that fill at the next bar's open).

## Strategy

`main.py` (Python standard library only, no network, no randomness) runs
three sleeves:

- **Liquid core** — SOL/WETH/JITOSOL at moderate weight from the first bar,
  held while the tape is neutral, so an immediate rally is not missed.
- **Trend sleeve** — when the median symbol's 12-bar return and breadth
  confirm an uptrend and the 24-bar leg agrees, exposure stages up toward
  fully invested in the strongest names (6/12/24-bar momentum per unit of
  volatility, capped under the 25% per-symbol limit). In a confirmed
  downtrend the core is sold and the bot sits in cash.
- **Dip sleeve** — a symbol down more than 4% over 12 bars is bought at
  moderate weight and sold into the bounce, with a stop 8% below the
  trigger price; hourly moves mean-revert more often than they trend.

Decisions are made every 12 bars with a wide no-trade band, because fees,
slippage and pool impact make churn expensive. An emergency exit, a
drawdown brake, and small late-window probe trades (to satisfy the minimum
trade count in a flat tape) complete the risk controls.

## Local check

Replayed against the kit's dev dataset with a local simulator of the
protocol (1-bar latency, 10 bps fee, 5 bps slippage, pool-depth impact):
net PnL about **+$2** over the 136-bar dev window versus about **-$869**
for equal-weight buy-and-hold, 29 trades, max drawdown about 1.5%.
