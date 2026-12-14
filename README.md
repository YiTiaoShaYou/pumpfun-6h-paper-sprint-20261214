# Pump.fun 6H Paper Sprint — Momentum Bot

[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/YiTiaoShaYou/pumpfun-6h-paper-sprint-20261214/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/YiTiaoShaYou/pumpfun-6h-paper-sprint-20261214/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)

A Python paper-trading bot for the [make.fun Pump.fun 6H Paper Sprint (Dec 14)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2). It trades a simulated 10 SOL account over a 6-hour replay window (`pumpfun-replay/v2`). **Paper only — no wallet, no network, no real trades.**

## Run

```bash
python3 main.py
```

`main.py` is the entrypoint. It speaks the harness JSON-lines protocol on stdin/stdout (`hello` / `batch` / `done` in, one `reply` per batch out) using only the Python standard library, so there is nothing to install.

## Strategy

- **Momentum entries**: young curves with real reserves of 1.5–400 SOL, at least 8 trades, 60-slot momentum between +8% and +150%, no chasing a coin already up 3x from first sight.
- **Position sizing**: ~1.2% of equity per ticket (0.05–0.20 SOL), at most 12 open positions, 0.25 SOL cash reserve, harness order/reserve caps respected.
- **Exits**: -18% stop-loss; +45% take-profit sells 60%, then a -20% trailing stop on the rest; time stop after ~30 min if not working; hard exit after ~60 min or on curve completion.
- **Drawdown guard**: if equity falls below 82% of its peak, new buys stop and only exits run — keeping max drawdown far from the 50% limit.
- **Breadth**: filters relax late in the window if fewer than 20 coins have round-tripped at least 0.01 SOL, so the minimum-activity bar is met without oversizing.

See `STRATEGY.md` for parameter notes and risks.

## License

MIT — see `LICENSE`.
