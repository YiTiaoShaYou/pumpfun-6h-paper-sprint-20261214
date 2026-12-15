# Strategy

Paper money only. The bot speaks `agent-fun/replay/v2`: it reads the
`hello` message for starting capital (`capital.lamports`) and the caps
(max open positions, max order size in bps of real reserves, max orders per
batch), then answers every `batch` (identified by `seq`, timestamped by
chain `slot`) with a reply carrying its `orders`. All amounts it sends —
`quote_lamports` on buys, `token_amount` on sells — are decimal strings.

## Signal

For every mint seen in trade events the bot keeps a rolling window of the
last 400 slots (about two and a half minutes): buy SOL, sell SOL, trade count,
distinct buyers, and one price point per batch, where price is virtual
quote reserves divided by virtual token reserves. Only coins that traded in
the current batch are evaluated for entry, which keeps per-batch work
proportional to activity rather than to the whole universe.

A coin is buyable when all of these hold in the window:

- momentum (last price vs window-start price) clears the stage threshold
  but is at most +80% — past that the move is chased, not followed;
- price still holds within 6% of the window high (no buying a rollover);
- buy-side share of traded SOL clears the stage threshold;
- net inflow (buy minus sell SOL) clears the stage floor;
- enough trades and distinct buyers that one wallet is not painting the
  tape;
- real reserves between 3 and 75 SOL — some real money behind the curve,
  but not so close to graduation that completion risk dominates;
- coin age within the stage limit, not already held, no pending order, and
  not in a post-exit cooldown.

Candidates are ranked by momentum, buy dominance and inflow size; the
strongest tape gets the scarce position slots first.

## Staged relaxation

Filters relax in four stages keyed on slots since the last filled buy (or
session start), so a strict tape trades selectively while a quiet tape
eventually gets traded instead of leaving capital idle for six hours:

| Stage unlocks after idle | Min momentum | Min buy share | Min trades | Min buyers | Min net inflow | Max coin age |
|---|---|---|---|---|---|---|
| 0 slots | +15% | 75% | 10 | 6 | 2.50 SOL | 12,000 slots |
| 3,000 slots | +10% | 70% | 8 | 5 | 1.50 SOL | 18,000 slots |
| 9,000 slots | +7% | 65% | 6 | 4 | 1.00 SOL | 27,000 slots |
| 20,000 slots | +5% | 60% | 5 | 3 | 0.60 SOL | 40,000 slots |

## Sizing and caps

- At most 8 open positions, or the harness cap if it is lower.
- 5% of starting capital per position, 7.5% when momentum is at least +25%
  with at least 75% buy share.
- Order size also capped at 90% of the harness limit (bps of the coin's
  real reserves), and buys stop at a 5% cash reserve.
- Orders under 0.02 SOL are skipped; fees would eat them.
- One pending order per mint and side; pending state expires after 250
  slots if no fill is reported, and a rejected buy cools the mint down.

## Exits

Checked every batch against the account's own cost basis and the latest
mark (or last traded price), in this order:

1. Coin completed on the curve: sell immediately, urgent slippage.
2. Session end approaching (53,000 slots elapsed): flatten everything.
3. Stop-loss at -15% of cost, urgent slippage, 6,000-slot rebuy cooldown.
4. Take-profit at +50%, relaxing to +35% after 10,000 slots held and +20%
   after 20,000 — a slow winner is banked rather than round-tripped.
5. Trailing stop: once up +30%, sell on an 18% fall from the peak price.
6. Stale: held 15,000 slots with under +5% to show, exit and free the slot.
7. Flow reversal: underwater, held at least 300 slots, and window buy
   share under 35% — sellers have taken over, leave before the stop.

Ordinary sells allow 1,000 bps slippage, urgent sells 1,500 bps; buys allow
1,000 bps. After any exit the mint cools down for 1,500 slots before it can
be bought again.

## Slot-time management

Elapsed time is measured in slots from the first batch. No new buys open
after 50,000 slots elapsed and remaining positions are flattened after
53,000, so the book is not left to the harness close at the end of a
roughly six-hour session. Dead coins are pruned periodically so memory
stays flat, and a malformed batch yields an empty reply instead of a crash.
