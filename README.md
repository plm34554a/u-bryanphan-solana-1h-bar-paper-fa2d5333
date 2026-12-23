# Breadth-Scaled Momentum — Solana 1H Bar Paper Sprint

[![make.fun competition](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333.svg)](https://make.fun/c/u-bryanphan-solana-1h-bar-paper-fa2d5333)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333/plm34554a/u-bryanphan-solana-1h-bar-paper-fa2d5333/rank.svg)](https://make.fun/c/u-bryanphan-solana-1h-bar-paper-fa2d5333)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333/plm34554a/u-bryanphan-solana-1h-bar-paper-fa2d5333/reward.svg)](https://make.fun/c/u-bryanphan-solana-1h-bar-paper-fa2d5333)

Entry for the make.fun competition
[Solana 1H Bar Paper Sprint (Dec 23): Free Entry, Top 10 Paid](https://make.fun/c/u-bryanphan-solana-1h-bar-paper-fa2d5333),
a paper-trading sprint on hourly Solana-ecosystem price bars
(`agent-fun/bars-replay/v1`, ranked by net PnL over a forward 72-hour
window; no real funds are traded).

## Strategy

`main.py` is a single-file, standard-library-only Python bot speaking the
bars-replay line protocol on stdin/stdout. On every hourly bar it:

- scores each symbol with a volatility-normalised blend of multi-horizon
  momentum (4/8/16/32h) plus an EMA(3)/EMA(8) trend term;
- only considers symbols with a positive score and a rising fast EMA;
- scales total exposure by market breadth (how many symbols trend up at
  once): ~92% invested only in a broad advance with confirmed 16h
  momentum, ~36–60% in a mixed tape or an unconfirmed bounce, mostly
  cash when nothing trends — the mechanism for beating an always-invested
  buy-and-hold baseline in falling markets;
- rebalances every six bars toward score-weighted targets in at most four
  symbols, each capped at 23.5% of equity (under the 25% weight cap),
  with a 1.8%-of-equity no-trade band to limit fee churn;
- exits any position whose close falls 3.5% from its post-entry peak
  (trailing stop, checked every bar, with a six-bar re-entry cooldown);
- defers buys by one bar whenever a rebalance also sells, since sale
  proceeds cannot fund same-bar buys;
- runs a small late guardrail round-trip if the tape was too weak to reach
  the minimum of eight trades.

The bot is fully deterministic: no clock, environment, network, or
randomness is read, so its two graded executions produce identical orders.

## Running

The grader runs `python3 main.py` and feeds it `hello` / `batch` / `done`
JSON lines; it replies with one `orders` line per batch. There are no
dependencies beyond Python 3.13's standard library.

## License

MIT — see [LICENSE](LICENSE).
