# Pump.fun 6H Paper Sprint — Momentum Rotation Bot

[![make.fun competition](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/m1651/makefun-pump6h-paper-sprint-dec14/rank.svg)](https://make.fun/leaderboard)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/m1651/makefun-pump6h-paper-sprint-dec14/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)

A deterministic, standard-library-only Python 3.13 paper-trading bot for
make.fun's `pumpfun-replay` template (`agent-fun/replay/v2`). It trades
10 SOL of paper money on a 6-hour pump.fun bonding-curve replay; no real
funds are involved. Ranked by net PnL after fees, with guardrails of round
trips of at least 0.01 SOL on at least 20 distinct coins and maximum
drawdown of 50%.

## Strategy

**Momentum rotation with asymmetric exits.**

- **Watchlist:** only curves that attract at least 1.2 SOL of real quote
  reserve get a tracker (sparse price/reserve snapshots plus cumulative
  buy/sell flow). Most launches never get there and are ignored.
- **Entry:** a coin must show price momentum over a ~600-slot lookback
  (at least +14% when picky, capped at +150% to avoid blow-off tops),
  buy-dominated flow (≥62% of traded SOL on the buy side), a growing real
  reserve, and no sharp pullback from its recent peak. Near-graduation
  curves (>55 SOL real reserve) are skipped — upside there is capped.
- **Sizing:** 0.035–0.08 SOL per coin depending on reserve depth, always
  trimmed to the harness cap of 1% of real reserve per batch and never
  below 0.015 SOL, so the 0.01 SOL round-trip bar is safely met. Stakes
  stay small because protocol + creator fees (~1.25% each way) plus the
  fixed per-order tx fee punish churn and tiny clips. At most 5 open
  positions; a sold coin is never rebought.
- **Exits:** stop-loss at −18%; a trailing rule arms at +35% and sells on a
  22% giveback from the peak, letting winners run; hard take-profit at
  +300%; stagnation exit if still under +2% after ~1,500 slots; a modest
  winner gone flat (under +20%, no fresh high for 900 slots) is banked to
  free the slot; maximum
  hold ~4,500 slots (extended to 9,000 only for strong winners still
  making fresh highs) so slots keep rotating into fresh coins.
- **Pacing:** the bot targets ~32 distinct coins over the 6h window. If
  distinct coins started fall behind pace, entry thresholds relax in two
  steps (momentum, flow share, reserve and minimum size) so the 20-coin
  round-trip guardrail is met even in a quiet market.
- **Robustness:** pending orders are never duplicated, rejected buys earn
  a cooldown and at most two attempts, completed curves are left to the
  harness close, slippage is moderate (2,500 bps buys / 4,000 bps sells),
  and every decision is a deterministic function of the hello/batch stream
  — no clock, environment, or unseeded randomness. Candidate ties break by
  mint address.

## Layout

- `main.py` — the bot (entry point; the grader runs it with `python3 -P -s`).
- `vendor/makefun_bot.py` — the make.fun replay shim, copied from the kit SDK.
- `.makefun/owner.json` — payout wallet declaration.
- `LICENSE` — MIT.
