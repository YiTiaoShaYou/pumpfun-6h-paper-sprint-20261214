# Strategy notes

## Objective

Finish the 6-hour paper window (10 SOL simulated capital) with the best final equity, subject to the sprint bars: at least 20 coins round-tripped at 0.01 SOL or more, and maximum drawdown of 50% or less. Paper only; no real funds are ever at risk.

## Entry (momentum)

- Curve not complete, real quote reserves between 1.5 and 400 SOL, at least 8 observed trades, at least 20 slots old.
- 60-slot momentum between +8% and +150%; 15-slot momentum not already rolling over (< -2% rejects).
- Reject coins already up 3x from the first price we saw (late chasing is where paper sprints die).
- Rank candidates by momentum plus small liquidity/activity bonuses; take the best that fit the position cap.
- At most 2 entries per mint, with a 3000-slot cooldown after a full exit.

## Position sizing

- Ticket = 1.2% of equity, clamped to 0.05–0.20 SOL (~0.12 SOL at the start).
- At most 12 open positions (or the harness cap if lower), 0.25 SOL cash reserve kept for fees/exits.
- Orders respect the harness caps: max orders per batch and max order size as bps of real reserves.
- A single -18% stop-out costs roughly 0.2% of equity, so no one coin can sink the run.

## Exits

- Stop-loss at -18% from entry price.
- Take-profit at +45%: sell 60%, then trail the remainder with a -20% stop from the peak.
- Time stop: exit after ~4500 slots (~30 min) if up less than 10%.
- Hard exit after ~9000 slots (~60 min), or immediately if the curve completes.

## Drawdown guard

Equity is marked to curve prices each batch. If it falls below 82% of its peak, new buys stop entirely and only exits run. That caps a bad streak well above the 50% drawdown bar while still letting winners run early.

## Breadth fallback

Round trips are counted from fills (bought and sold at least 0.01 SOL on the same mint). If late in the window fewer than 20–25 coins have round-tripped, entry filters relax in two steps (smaller liquidity/momentum thresholds, then 0.03 SOL tickets on any active curve) so the minimum-activity bar is met.

## Risks / limitations

- Momentum on brand-new memecoins is noisy; many entries will stop out. The sizing assumes that.
- Entry price is the mark at order time, so slippage makes realised PnL worse than the bot's estimate; the 12% slippage cap on orders bounds the worst fills.
- The bot is defensive by design: it will likely underperform a concentrated degen strategy in a euphoric window, in exchange for a much smaller chance of breaching the drawdown bar.
