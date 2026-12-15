# Pump.fun 6H Paper Sprint — Momentum Bot

[![make.fun competition](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2.svg)](https://make.fun)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/YiTiaoShaYou/pumpfun-6h-paper-sprint-20261214/rank.svg)](https://make.fun)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/YiTiaoShaYou/pumpfun-6h-paper-sprint-20261214/reward.svg)](https://make.fun)

A paper-trading bot for the [make.fun](https://make.fun) Pump.fun 6H Paper
Sprint. It trades no real funds: it answers the replay harness over the
`agent-fun/replay/v2` line protocol and is scored on simulated net PnL.

## How it runs

`main.py` is the entrypoint (Python 3.13, standard library only). The harness
sends newline-delimited JSON on stdin — a `hello` message carrying the
starting capital (`capital.lamports`) and risk caps, then `batch` messages,
each with a `seq`, chain `slot`, trade events, price marks, fills and the
authoritative account state — and the bot replies on stdout with one
`{"type": "reply", "seq": ..., "orders": [...]}` line per batch. Buy orders
carry `quote_lamports` and sell orders `token_amount`, both as decimal
strings.

## Strategy summary

- **Entries:** short-window price momentum confirmed by buy-side flow —
  buyers must dominate traded SOL, net inflow must clear a floor, several
  distinct buyers must be involved, and the bonding curve must hold real
  liquidity without being near graduation. Coins that already ran too far
  in-window, or pulled back hard from the window high, are skipped.
- **Staged relaxation:** the longer the bot sits idle, the looser the entry
  filters get, in four stages, so capital does not sit untouched through a
  quiet tape.
- **Exits:** stop-loss at -15%, take-profit at +50% (relaxing to +35% / +20%
  the longer a position is held), a trailing stop once a winner is up 30%,
  an exit for stale positions, and an immediate exit if flow flips to
  sellers while underwater or the coin completes.
- **Risk caps:** at most 8 open positions (or the harness cap if lower),
  5–7.5% of starting capital per position, a 5% cash reserve, order size
  kept under the harness cap relative to real reserves, per-mint rebuy
  cooldowns (longer after a stop-out), and no new buys near the end of the
  session with a self-flatten shortly after.

See [STRATEGY.md](STRATEGY.md) for the full parameter list and reasoning.

## License

MIT — see [LICENSE](LICENSE).
