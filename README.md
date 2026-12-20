# Hourly Solana Momentum — selective, breadth-scaled, cash when it should be

[![make.fun bounty](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b)
[![rank](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/adithyafarhan182-bot/u-vinzsenzo-hourly-solana-trading-5475075b/rank.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b)
[![reward](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/adithyafarhan182-bot/u-vinzsenzo-hourly-solana-trading-5475075b/reward.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b)

Entry for the make.fun bounty
[Hourly Solana Trading Bot Sprint](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b):
$10,000 of paper money, seven Solana assets (FARTCOIN, JITOSOL, POPCAT, RAY,
SOL, WETH, WIF), hourly bars, ranked by net PnL over the three UTC days after
entries close — a window that does not exist yet, so the bot is built for
regime robustness, not fitted to the development data. Nothing is traded for
real; orders are protocol messages to the replay harness.

New to make.fun? Join with my referral: https://make.fun/r/mgwpv082

## Strategy

- **Score** each asset by volatility-normalised momentum: log returns over
  6h/12h/24h, weighted toward the shorter horizons, divided by realised
  hourly volatility. Short horizons matter in a 72-bar window; the
  normalisation stops the wildest memecoin from always winning the ranking.
- **Select** only assets clearing a demanding score bar with a positive 12h
  return and price above its 12h mean (at most five, incumbents get a ranking
  bonus so the portfolio does not churn on noise). In a broad downtrend
  nothing qualifies and the bot holds cash — the reliable way to beat a fully
  invested buy-and-hold baseline there. In a broad uptrend, breadth scales
  exposure up toward 94% invested.
- **Size** by inverse realised volatility under a 23.5% per-asset target cap
  (harness cap 25%), rebalance at most every six bars, ignore drift inside a
  4.5% band, and skip buys whose pool price impact alone exceeds 40 bps — so
  the 10 bps fee plus 5 bps slippage per side is paid rarely.
- **Protect** between rebalances with a 6% hard stop, a 7.5% trailing stop
  and a momentum-collapse exit, each followed by an 8-bar re-entry cooldown.
  Buys refuse to chase a gap-up open (300 bps slippage bound); exits use a
  wide bound so they fill.
- **Guardrails**: drawdown is bounded by the exposure caps and stops; if the
  trade count is still short late in the window, small $350 probe round
  trips in the deepest pools (SOL/WETH/JITOSOL) guarantee the 8-trade
  minimum at a bounded few-dollars fee cost. A normally active run never
  pays for probes.

## Layout and running

- `main.py` — the whole strategy, written from scratch (Python 3.13,
  standard library only, deterministic: no clock, network, environment or
  randomness; the two grader executions produce identical action logs).
- `vendor/makefun_bars.py` — the kit's `agent-fun/bars-replay/v1` SDK,
  vendored unmodified as the kit instructs.
- `LICENSE` — MIT.

The harness runs `python3 -P -s main.py` and speaks the bars-replay line
protocol on stdin/stdout. Locally, from the kit directory:

```sh
node cli/makefun.mjs grade-local --kit . --bot <this-repository>
```

## Development-window grade

Grade-local result on the kit's dev window (136 hourly bars, a broad
downtrend in which every asset fell 3–14%), graded with the process driver
(no Docker on the build machine; the server grades in its pinned image):

| entry | net PnL (USDC) | trades | max drawdown |
| --- | ---: | ---: | ---: |
| this bot | **-201.59** | 18 | 2.29% |
| buy-and-hold baseline | -869.34 | 7 | 10.92% |
| hold-cash baseline | 0.00 | 0 | 0.00% |

Guardrails met (trades, symbols, drawdown), zero rejected orders, and the
two executions reproduced byte for byte. The dev window is evidence the bot
behaves as designed — mostly cash in a falling tape (6.4% average exposure),
losses held to a quarter of buy-and-hold's, guardrails met — not a
prediction for the final three days, where a rising tape flips it toward
fully invested.
