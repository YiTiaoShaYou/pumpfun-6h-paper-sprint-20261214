#!/usr/bin/env python3.13
"""Momentum paper-trading bot for the agent-fun/replay/v2 line protocol.

The harness sends newline-delimited JSON on stdin: one ``hello`` message
(carrying starting capital in ``capital.lamports`` and the risk caps), then a
stream of ``batch`` messages, each with a ``seq``, a chain ``slot``, trade
events, price marks, fills for earlier orders and the authoritative account
state, and finally ``done``.  For every batch this bot answers on stdout with
exactly one reply echoing the batch ``seq`` and carrying its ``orders``.
Buy orders name a ``quote_lamports`` amount and sell orders a
``token_amount``; both are decimal strings, as the protocol requires for
64-bit values.

Strategy in one paragraph: follow short-window momentum only when buyers
dominate the flow (buy-side share of traded SOL), the coin has real liquidity
behind it and enough distinct buyers that one wallet is not painting the
tape.  Cut losers at -15%, take profit at +50% (the target relaxes the longer
a position has been held), trail winners that roll over, and exit stale
positions that go nowhere.  Entry filters relax in stages the longer the bot
has sat idle, so a quiet tape eventually gets traded instead of leaving the
capital untouched for the whole session, while a hard position cap, a cash
reserve and per-mint cooldowns keep any single coin from dominating the book.
"""

import json
import sys
from collections import deque

LAMPORTS_PER_SOL = 1_000_000_000

# --- entry filters, strictest first; idle time moves down the stages -------
# (idle_slots_to_unlock, min_momentum, min_buy_share, min_trades,
#  min_unique_buyers, min_net_inflow_sol, max_coin_age_slots)
ENTRY_STAGES = (
    (0,      0.15, 0.75, 10, 6, 2.50, 12_000),
    (3_000,  0.10, 0.70, 8, 5, 1.50, 18_000),
    (9_000,  0.07, 0.65, 6, 4, 1.00, 27_000),
    (20_000, 0.05, 0.60, 5, 3, 0.60, 40_000),
)

WINDOW_SLOTS = 400            # flow/momentum lookback, about 2.5 minutes
MIN_REAL_RESERVE = 3 * LAMPORTS_PER_SOL   # real SOL behind the curve
MAX_REAL_RESERVE = 75 * LAMPORTS_PER_SOL  # near graduation: leave it alone
MAX_CHASE_MOMENTUM = 0.80     # already up 80% in-window: too late to chase
PULLBACK_TOLERANCE = 0.94     # price must hold within 6% of window high

STOP_LOSS = -0.15
TAKE_PROFIT = 0.50
# (held_slots, relaxed take-profit) checked from longest hold downwards.
TAKE_PROFIT_STAGES = ((20_000, 0.20), (10_000, 0.35))
TRAIL_ARM = 0.30              # trailing stop arms once up 30%
TRAIL_DRAWDOWN = 0.18         # ...and fires on an 18% fall from the peak
STALE_SLOTS = 15_000          # held this long with <5% to show: exit
STALE_MAX_PNL = 0.05
REVERSAL_BUY_SHARE = 0.35     # flow flipped to sellers while underwater

MAX_POSITIONS_SELF = 8
BASE_SIZE_BPS = 500           # 5% of starting capital per position
STRONG_SIZE_BPS = 750         # 7.5% when the signal is clearly strong
CASH_RESERVE_BPS = 500        # keep 5% of capital unspent
MIN_ORDER_LAMPORTS = 20_000_000       # 0.02 SOL; smaller is fee food
REBUY_COOLDOWN_SLOTS = 1_500
STOPPED_COOLDOWN_SLOTS = 6_000
PENDING_TIMEOUT_SLOTS = 250

# Slot-time management for a roughly six-hour session (~54k slots at 400ms):
# stop opening new risk near the end and flatten what is left ourselves
# rather than leaving it to the harness close.
NO_NEW_BUYS_AFTER = 50_000
FLATTEN_AFTER = 53_000

BUY_SLIPPAGE_BPS = 1_000
SELL_SLIPPAGE_BPS = 1_000
URGENT_SELL_SLIPPAGE_BPS = 1_500


def as_int(value, default=0):
    """Parse a protocol integer that may arrive as a decimal string."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def price_from_reserves(virtual_quote, virtual_token):
    """Spot price in lamports per token unit from bonding-curve reserves."""
    if virtual_quote > 0 and virtual_token > 0:
        return virtual_quote / virtual_token
    return 0.0


class Coin:
    """Rolling per-mint state built from the trade events we have seen."""

    __slots__ = (
        "first_slot", "last_slot", "last_price", "real_reserve",
        "flow", "prices", "completed",
    )

    def __init__(self, slot):
        self.first_slot = slot
        self.last_slot = slot
        self.last_price = 0.0
        self.real_reserve = 0
        # flow entries: (slot, buy_lamports, sell_lamports, trades, buyers)
        self.flow = deque()
        # price entries: (slot, price), one per batch the coin traded in
        self.prices = deque()
        self.completed = False

    def prune(self, slot):
        horizon = slot - WINDOW_SLOTS
        while self.flow and self.flow[0][0] < horizon:
            self.flow.popleft()
        while self.prices and self.prices[0][0] < horizon:
            self.prices.popleft()

    def window_stats(self):
        buy = sell = trades = 0
        buyers = set()
        for _slot, b, s, n, who in self.flow:
            buy += b
            sell += s
            trades += n
            buyers.update(who)
        return buy, sell, trades, buyers

    def momentum(self):
        if len(self.prices) < 2 or self.prices[0][1] <= 0:
            return None, 0.0
        start = self.prices[0][1]
        high = max(p for _s, p in self.prices)
        return self.last_price / start - 1.0, high


class Position:
    """Bot-side memory for one open position (account state stays truth)."""

    __slots__ = ("entry_slot", "peak_price")

    def __init__(self, slot, price):
        self.entry_slot = slot
        self.peak_price = price


class Bot:
    def __init__(self):
        self.capital = 0
        self.max_open = MAX_POSITIONS_SELF
        self.max_order_bps = 10_000
        self.max_orders_per_batch = 16
        self.coins = {}
        self.positions = {}       # mint -> Position
        self.pending_buy = {}     # mint -> slot submitted
        self.pending_sell = {}    # mint -> slot submitted
        self.cooldown_until = {}  # mint -> slot
        self.first_slot = None
        self.last_buy_slot = None
        self.order_counter = 0
        self.batches_seen = 0

    # -- protocol -----------------------------------------------------------

    def on_hello(self, msg):
        capital = msg.get("capital") or {}
        self.capital = as_int(capital.get("lamports"))
        caps = msg.get("caps") or {}
        self.max_open = max(1, min(MAX_POSITIONS_SELF,
                                   as_int(caps.get("max_open_positions"),
                                          MAX_POSITIONS_SELF)))
        self.max_order_bps = as_int(caps.get("max_order_bps_of_real_reserve"),
                                    10_000)
        per_batch = as_int(caps.get("max_orders_per_batch"), 16)
        if per_batch > 0:
            self.max_orders_per_batch = per_batch

    def next_client_id(self, prefix):
        self.order_counter += 1
        return f"{prefix}{self.order_counter}"

    # -- event ingestion ----------------------------------------------------

    def coin_for(self, mint, slot):
        coin = self.coins.get(mint)
        if coin is None:
            coin = Coin(slot)
            self.coins[mint] = coin
        return coin

    def ingest_events(self, events, slot):
        """Fold one batch of events into coin state; return traded mints."""
        # Aggregate the batch per mint first: a busy batch can carry many
        # trades for one coin and we only need one flow/price point each.
        agg = {}
        for ev in events:
            kind = ev.get("event")
            mint = ev.get("mint")
            if not mint:
                continue
            ev_slot = as_int(ev.get("slot"), slot)
            if kind == "CreateEvent":
                coin = self.coin_for(mint, ev_slot)
                coin.last_price = price_from_reserves(
                    as_int(ev.get("virtual_quote_reserves"))
                    or as_int(ev.get("virtual_sol_reserves")),
                    as_int(ev.get("virtual_token_reserves"))) or coin.last_price
            elif kind == "CompleteEvent":
                self.coin_for(mint, ev_slot).completed = True
            elif kind == "TradeEvent":
                a = agg.get(mint)
                if a is None:
                    a = agg[mint] = {
                        "buy": 0, "sell": 0, "trades": 0, "buyers": set(),
                        "price": 0.0, "real": 0, "slot": ev_slot,
                    }
                amount = as_int(ev.get("quote_amount")) \
                    or as_int(ev.get("sol_amount"))
                if ev.get("is_buy"):
                    a["buy"] += amount
                    if len(a["buyers"]) < 64:
                        a["buyers"].add(ev.get("user"))
                else:
                    a["sell"] += amount
                a["trades"] += 1
                price = price_from_reserves(
                    as_int(ev.get("virtual_quote_reserves"))
                    or as_int(ev.get("virtual_sol_reserves")),
                    as_int(ev.get("virtual_token_reserves")))
                if price > 0:
                    a["price"] = price
                real = as_int(ev.get("real_quote_reserves")) \
                    or as_int(ev.get("real_sol_reserves"))
                if real > 0:
                    a["real"] = real
                a["slot"] = max(a["slot"], ev_slot)
        for mint, a in agg.items():
            coin = self.coin_for(mint, a["slot"])
            coin.last_slot = a["slot"]
            if a["price"] > 0:
                coin.last_price = a["price"]
                coin.prices.append((a["slot"], a["price"]))
            if a["real"] > 0:
                coin.real_reserve = a["real"]
            coin.flow.append((a["slot"], a["buy"], a["sell"],
                              a["trades"], frozenset(a["buyers"])))
            coin.prune(slot)
        return agg

    def ingest_marks(self, marks):
        prices = {}
        for mark in marks:
            mint = mark.get("mint")
            price = price_from_reserves(
                as_int(mark.get("virtual_quote_reserves")),
                as_int(mark.get("virtual_token_reserves")))
            if mint and price > 0:
                prices[mint] = price
                coin = self.coins.get(mint)
                if coin is not None:
                    coin.last_price = price
                    real = as_int(mark.get("real_quote_reserves"))
                    if real > 0:
                        coin.real_reserve = real
        return prices

    def ingest_fills(self, fills, slot):
        for fill in fills:
            mint = fill.get("mint")
            if fill.get("side") == "buy":
                self.pending_buy.pop(mint, None)
                if fill.get("status") == "filled":
                    self.last_buy_slot = slot
                else:
                    # Rejected/failed: do not immediately retry the same coin.
                    self.cooldown_until[mint] = max(
                        self.cooldown_until.get(mint, 0), slot + 500)
            elif fill.get("side") == "sell":
                self.pending_sell.pop(mint, None)

    # -- exits --------------------------------------------------------------

    def exit_orders(self, slot, held, mark_prices, elapsed):
        orders = []
        for mint, pos in held.items():
            if mint in self.pending_sell:
                continue
            coin = self.coins.get(mint)
            price = mark_prices.get(mint) or (coin.last_price if coin else 0.0)
            token_amount = pos["token_amount"]
            cost = pos["cost_lamports"]
            if token_amount <= 0:
                continue
            memory = self.positions.get(mint)
            if memory is None:
                memory = self.positions[mint] = Position(slot, price)
            if price > memory.peak_price:
                memory.peak_price = price
            held_slots = slot - memory.entry_slot
            pnl = (token_amount * price / cost - 1.0) if cost > 0 and price > 0 \
                else None

            reason = None
            urgent = False
            if coin is not None and coin.completed:
                reason, urgent = "complete", True
            elif elapsed >= FLATTEN_AFTER:
                reason = "session_end"
            elif pnl is not None and pnl <= STOP_LOSS:
                reason, urgent = "stop_loss", True
            elif pnl is not None and pnl >= self.take_profit_target(held_slots):
                reason = "take_profit"
            elif (pnl is not None and pnl >= TRAIL_ARM
                  and memory.peak_price > 0
                  and price <= memory.peak_price * (1.0 - TRAIL_DRAWDOWN)):
                reason = "trailing_stop"
            elif pnl is not None and held_slots >= STALE_SLOTS \
                    and pnl < STALE_MAX_PNL:
                reason = "stale"
            elif pnl is not None and pnl < 0 and coin is not None \
                    and self.buy_share(coin) < REVERSAL_BUY_SHARE \
                    and held_slots >= 300:
                reason = "flow_reversal"

            if reason is None:
                continue
            orders.append({
                "side": "sell",
                "client_id": self.next_client_id("s"),
                "mint": mint,
                "token_amount": str(token_amount),
                "max_slippage_bps": URGENT_SELL_SLIPPAGE_BPS if urgent
                else SELL_SLIPPAGE_BPS,
            })
            self.pending_sell[mint] = slot
            cooldown = STOPPED_COOLDOWN_SLOTS if reason == "stop_loss" \
                else REBUY_COOLDOWN_SLOTS
            self.cooldown_until[mint] = slot + cooldown
        return orders

    @staticmethod
    def take_profit_target(held_slots):
        for slots, target in TAKE_PROFIT_STAGES:
            if held_slots >= slots:
                return target
        return TAKE_PROFIT

    @staticmethod
    def buy_share(coin):
        buy, sell, _trades, _buyers = coin.window_stats()
        total = buy + sell
        return buy / total if total > 0 else 0.5

    # -- entries ------------------------------------------------------------

    def entry_stage(self, slot):
        anchor = self.last_buy_slot
        if anchor is None:
            anchor = self.first_slot if self.first_slot is not None else slot
        idle = slot - anchor
        stage = ENTRY_STAGES[0]
        for candidate in ENTRY_STAGES:
            if idle >= candidate[0]:
                stage = candidate
        return stage

    def entry_candidates(self, slot, traded, held):
        (_idle, min_momentum, min_share, min_trades,
         min_buyers, min_net_sol, max_age) = self.entry_stage(slot)
        scored = []
        for mint in traded:
            if mint in held or mint in self.pending_buy \
                    or mint in self.pending_sell:
                continue
            if self.cooldown_until.get(mint, 0) > slot:
                continue
            coin = self.coins.get(mint)
            if coin is None or coin.completed or coin.last_price <= 0:
                continue
            if slot - coin.first_slot > max_age:
                continue
            if not (MIN_REAL_RESERVE <= coin.real_reserve <= MAX_REAL_RESERVE):
                continue
            momentum, window_high = coin.momentum()
            if momentum is None or not (min_momentum <= momentum
                                        <= MAX_CHASE_MOMENTUM):
                continue
            if window_high > 0 and coin.last_price < window_high * PULLBACK_TOLERANCE:
                continue
            buy, sell, trades, buyers = coin.window_stats()
            total = buy + sell
            if total <= 0 or trades < min_trades or len(buyers) < min_buyers:
                continue
            share = buy / total
            if share < min_share:
                continue
            net_inflow = buy - sell
            if net_inflow < min_net_sol * LAMPORTS_PER_SOL:
                continue
            # Rank by a blend of momentum, buy dominance and inflow size so
            # the strongest tape gets the scarce position slots first.
            score = momentum * 2.0 + (share - 0.5) \
                + min(net_inflow / (10 * LAMPORTS_PER_SOL), 0.5)
            strong = momentum >= 0.25 and share >= 0.75
            scored.append((score, mint, strong))
        scored.sort(reverse=True)
        return scored

    def entry_orders(self, slot, traded, held, cash, slots_free, elapsed):
        if elapsed >= NO_NEW_BUYS_AFTER or slots_free <= 0 or self.capital <= 0:
            return []
        reserve = self.capital * CASH_RESERVE_BPS // 10_000
        spendable = cash - reserve
        orders = []
        for _score, mint, strong in self.entry_candidates(slot, traded, held):
            if len(orders) >= slots_free or spendable < MIN_ORDER_LAMPORTS:
                break
            coin = self.coins[mint]
            size_bps = STRONG_SIZE_BPS if strong else BASE_SIZE_BPS
            amount = self.capital * size_bps // 10_000
            # Respect the harness cap on order size versus real reserves,
            # with headroom for the curve moving before the fill lands.
            if self.max_order_bps > 0 and coin.real_reserve > 0:
                cap = coin.real_reserve * self.max_order_bps // 10_000
                amount = min(amount, cap * 9 // 10)
            amount = min(amount, spendable)
            if amount < MIN_ORDER_LAMPORTS:
                continue
            orders.append({
                "side": "buy",
                "client_id": self.next_client_id("b"),
                "mint": mint,
                "quote_lamports": str(amount),
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            self.pending_buy[mint] = slot
            spendable -= amount
        return orders

    # -- batch handling -----------------------------------------------------

    def on_batch(self, msg):
        slot = as_int(msg.get("slot"))
        if self.first_slot is None:
            self.first_slot = slot
        elapsed = slot - self.first_slot
        self.batches_seen += 1

        traded = self.ingest_events(msg.get("events") or [], slot)
        mark_prices = self.ingest_marks(msg.get("marks") or [])
        self.ingest_fills(msg.get("fills") or [], slot)

        account = msg.get("account") or {}
        cash = as_int(account.get("cash_lamports"), self.capital)
        held = {}
        for pos in account.get("positions") or []:
            mint = pos.get("mint")
            token_amount = as_int(pos.get("token_amount"))
            if mint and token_amount > 0:
                held[mint] = {
                    "token_amount": token_amount,
                    "cost_lamports": as_int(pos.get("cost_lamports")),
                }
        # Forget bot-side memory for positions the account no longer holds.
        for mint in list(self.positions):
            if mint not in held:
                del self.positions[mint]
        # Expire pending orders the harness never reported back on.
        for pending in (self.pending_buy, self.pending_sell):
            for mint, since in list(pending.items()):
                if slot - since > PENDING_TIMEOUT_SLOTS:
                    del pending[mint]

        orders = self.exit_orders(slot, held, mark_prices, elapsed)
        slots_free = self.max_open - len(held) - len(self.pending_buy)
        orders += self.entry_orders(slot, traded, held, cash,
                                    slots_free, elapsed)

        if self.batches_seen % 200 == 0:
            self.prune_coins(slot, held)
        return orders[: self.max_orders_per_batch]

    def prune_coins(self, slot, held):
        """Drop long-dead coins so memory stays flat over a long session."""
        dead = [mint for mint, coin in self.coins.items()
                if mint not in held and slot - coin.last_slot > 20_000]
        for mint in dead:
            del self.coins[mint]
            self.cooldown_until.pop(mint, None)


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            try:
                orders = bot.on_batch(msg)
            except Exception:
                # A bad batch must never kill the session: reply empty and
                # keep reading; the next batch carries fresh account state.
                orders = []
            reply = {"type": "reply", "seq": as_int(msg.get("seq")),
                     "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
