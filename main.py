"""Pump.fun 6H paper sprint bot (pumpfun-replay/v2, JSON lines).

Paper trading only: no wallet, no network, no real orders.
Revised entry (2026-12-15): momentum entries on young liquid curves with a
buy/sell flow filter, small fixed-fraction tickets, hard stop-loss, partial
take-profit with a trailing stop, time stop, and a drawdown guard that stops
new buys well before a 50% drawdown. Late in the replay the entry filters
relax in stages so the bot still completes the required round trips.
"""
import json
import sys
from collections import deque

SOL = 1_000_000_000
TICKET_FRAC = 0.015          # 1.5% of equity per ticket
MIN_TICKET = int(0.05 * SOL)
MAX_TICKET = int(0.25 * SOL)
MAX_POSITIONS = 12
CASH_RESERVE = int(0.20 * SOL)
STOP_LOSS = -0.15
TAKE_PROFIT = 0.50
TP_FRACTION = 0.6
TRAIL = -0.18
TIME_STOP_SLOTS = 4000
MAX_HOLD_SLOTS = 9000
DD_STOP_BUYS = 0.82          # stop buying below 82% of peak equity
MIN_REAL_SOL = 1.5
MAX_REAL_SOL = 400.0
MIN_TRADES = 8
MOM_MIN, MOM_MAX = 0.08, 1.50
MAX_RISE_FROM_FIRST = 3.0
COOLDOWN_SLOTS = 3000
MAX_ENTRIES_PER_MINT = 2
MIN_BUY_SHARE = 0.45         # buys must be at least 45% of trades
# The flow filter rejects curves where early buyers are already exiting
# into the momentum, which was the main source of instant stop-outs.


class Curve:
    """One bonding curve: reserves, trade counts and a price history."""

    __slots__ = ("mint", "created_slot", "v_tok", "v_quote", "r_tok",
                 "r_quote", "complete", "trades", "buys", "sells",
                 "prices", "first_price")

    def __init__(self, mint, slot):
        self.mint, self.created_slot = mint, slot
        self.v_tok = self.v_quote = self.r_tok = self.r_quote = 0
        self.complete = False
        self.trades = self.buys = self.sells = 0
        self.prices = deque(maxlen=240)
        self.first_price = None

    @property
    def price(self):
        return self.v_quote / self.v_tok if self.v_tok > 0 else 0.0

    @property
    def buy_share(self):
        return self.buys / self.trades if self.trades else 0.0

    def update(self, slot, d):
        self.v_tok = int(d.get("virtual_token_reserves", self.v_tok) or 0)
        self.v_quote = int(d.get("virtual_quote_reserves", self.v_quote) or 0)
        self.r_tok = int(d.get("real_token_reserves", self.r_tok) or 0)
        self.r_quote = int(d.get("real_quote_reserves", self.r_quote) or 0)
        p = self.price
        if p > 0:
            if self.first_price is None:
                self.first_price = p
            if not self.prices or self.prices[-1][0] != slot:
                self.prices.append((slot, p))
            else:
                self.prices[-1] = (slot, p)

    def momentum(self, slot, lookback):
        if len(self.prices) < 4:
            return None
        now = self.prices[-1][1]
        base = None
        for s, p in self.prices:
            if s <= slot - lookback:
                base = p
            else:
                break
        if base is None:
            base = self.prices[0][1]
            if slot - self.prices[0][0] < lookback // 3:
                return None
        return now / base - 1.0 if base > 0 else None


class Bot:
    def __init__(self):
        self.caps = {}
        self.capital = 10 * SOL
        self.cash = self.capital
        self.positions = {}
        self.curves = {}
        self.slot = 0
        self.start_slot = None
        self.seq = 0
        self.cid = 0
        self.entry = {}
        self.pending = {}
        self.cooldown_until = {}
        self.entries = {}
        self.bought = {}
        self.sold = {}
        self.peak_equity = self.capital

    def set_account(self, acc):
        if not isinstance(acc, dict):
            return
        for k in ("cash_lamports", "cash", "balance_lamports", "lamports"):
            if acc.get(k) is not None:
                self.cash = int(acc[k])
                break
        pos = acc.get("positions")
        if isinstance(pos, dict):
            self.positions = {}
            for mint, v in pos.items():
                amt = v.get("amount", v.get("token_amount", 0)) \
                    if isinstance(v, dict) else v
                if int(amt or 0) > 0:
                    self.positions[mint] = int(amt)
        elif isinstance(pos, list):
            self.positions = {}
            for p in pos:
                if isinstance(p, dict) and p.get("mint"):
                    amt = int(p.get("amount", p.get("token_amount", 0)) or 0)
                    if amt > 0:
                        self.positions[p["mint"]] = amt

    def apply_fills(self, fills):
        for f in fills or []:
            if not isinstance(f, dict):
                continue
            mint, side = f.get("mint"), f.get("side")
            self.pending.pop(mint, None)
            quote = int(f.get("quote_lamports", f.get("quote", 0)) or 0)
            if side == "buy" and quote:
                self.bought[mint] = self.bought.get(mint, 0) + quote
            elif side == "sell" and quote:
                self.sold[mint] = self.sold.get(mint, 0) + quote

    def round_trips(self):
        return sum(1 for m, b in self.bought.items()
                   if b >= SOL // 100 and self.sold.get(m, 0) >= SOL // 100)

    def equity(self):
        total = self.cash
        for mint, amt in self.positions.items():
            c = self.curves.get(mint)
            if c and c.price > 0:
                total += int(amt * c.price)
        return total

    def curve(self, mint, slot):
        c = self.curves.get(mint)
        if c is None:
            c = self.curves[mint] = Curve(mint, slot)
        return c

    def apply_batch(self, b):
        self.seq = b.get("seq", self.seq)
        self.slot = int(b.get("slot", self.slot) or self.slot)
        if self.start_slot is None:
            self.start_slot = self.slot
        self.apply_fills(b.get("fills"))
        if b.get("account"):
            self.set_account(b["account"])
        marks = b.get("marks") or []
        if isinstance(marks, dict):
            marks = [dict(v, mint=k) for k, v in marks.items()
                     if isinstance(v, dict)]
        for m in marks:
            if isinstance(m, dict) and m.get("mint"):
                self.curve(m["mint"], self.slot).update(
                    int(m.get("slot", self.slot)), m)
        for e in b.get("events") or []:
            if not isinstance(e, dict) or not e.get("mint"):
                continue
            slot = int(e.get("slot", self.slot) or self.slot)
            c = self.curve(e["mint"], slot)
            kind = e.get("event", "")
            if kind == "CreateEvent":
                c.created_slot = slot
                c.update(slot, e)
            elif kind == "TradeEvent":
                c.trades += 1
                if e.get("is_buy"):
                    c.buys += 1
                elif e.get("is_buy") is False:
                    c.sells += 1
                c.update(slot, e)
            else:
                c.complete = True
        self.pending = {m: s for m, s in self.pending.items()
                        if self.seq - s < 8}

    def order(self, side, mint, amount):
        self.cid += 1
        self.pending[mint] = self.seq
        key = "quote_lamports" if side == "buy" else "token_amount"
        # agent-fun/replay/v2: u64 amounts are decimal strings on the wire;
        # sending ints breaks the harness line protocol.
        return {"side": side, "client_id": "o%d" % self.cid, "mint": mint,
                key: str(int(amount)), "max_slippage_bps": 1200}

    def exits(self, orders, cap):
        for mint, amt in list(self.positions.items()):
            if len(orders) >= cap or mint in self.pending or amt <= 0:
                continue
            c = self.curves.get(mint)
            if not c or c.price <= 0:
                continue
            st = self.entry.get(mint)
            if st is None:
                st = self.entry[mint] = {"price": c.price, "slot": self.slot,
                                         "peak": c.price, "tp": False}
            st["peak"] = max(st["peak"], c.price)
            pnl = c.price / st["price"] - 1.0 if st["price"] > 0 else 0.0
            held = self.slot - st["slot"]
            sell_frac = 0.0
            if c.complete or pnl <= STOP_LOSS or held >= MAX_HOLD_SLOTS:
                sell_frac = 1.0
            elif not st["tp"] and pnl >= TAKE_PROFIT:
                sell_frac, st["tp"] = TP_FRACTION, True
            elif st["tp"] and c.price / st["peak"] - 1.0 <= TRAIL:
                sell_frac = 1.0
            elif held >= TIME_STOP_SLOTS and pnl < 0.10:
                sell_frac = 1.0
            if sell_frac:
                amount = amt if sell_frac >= 1.0 else max(1, int(amt * sell_frac))
                orders.append(self.order("sell", mint, amount))
                if sell_frac >= 1.0:
                    self.cooldown_until[mint] = self.slot + COOLDOWN_SLOTS
                    self.entry.pop(mint, None)

    def entry_ok(self, c, relaxed, desperate):
        """Staged entry filter: strict early, relaxed late for round trips."""
        real_sol = c.r_quote / SOL
        mom = c.momentum(self.slot, 60)
        if desperate:
            return c.trades >= 3 and real_sol >= 0.3 and (mom or 0) > -0.05
        if relaxed:
            return (c.trades >= 5 and 0.5 <= real_sol <= MAX_REAL_SOL
                    and mom is not None and 0.02 < mom < 2.0)
        mom_fast = c.momentum(self.slot, 15)
        return (c.trades >= MIN_TRADES
                and MIN_REAL_SOL <= real_sol <= MAX_REAL_SOL
                and c.buy_share >= MIN_BUY_SHARE
                and mom is not None and MOM_MIN < mom < MOM_MAX
                and (mom_fast is None or mom_fast > -0.02)
                and bool(c.first_price)
                and c.price / c.first_price < MAX_RISE_FROM_FIRST
                and self.slot - c.created_slot >= 20)

    def entries_orders(self, orders, cap):
        equity = self.equity()
        self.peak_equity = max(self.peak_equity, equity)
        if equity < DD_STOP_BUYS * self.peak_equity:
            return
        max_pos = min(MAX_POSITIONS,
                      int(self.caps.get("max_open_positions") or MAX_POSITIONS))
        room = max_pos - len(self.positions)
        if room <= 0:
            return
        elapsed = self.slot - (self.start_slot or self.slot)
        trips = self.round_trips()
        relaxed = elapsed > 25000 and trips < 25
        desperate = elapsed > 40000 and trips < 20
        ticket = int(min(MAX_TICKET, max(MIN_TICKET, equity * TICKET_FRAC)))
        if desperate:
            ticket = int(0.03 * SOL)
        bps_cap = self.caps.get("max_order_bps_of_real_reserve")
        scored = []
        for mint, c in self.curves.items():
            if (mint in self.positions or mint in self.pending or c.complete
                    or self.slot < self.cooldown_until.get(mint, 0)
                    or self.entries.get(mint, 0) >= MAX_ENTRIES_PER_MINT
                    or c.price <= 0):
                continue
            if self.entry_ok(c, relaxed, desperate):
                mom = c.momentum(self.slot, 60) or 0.0
                score = (mom + 0.001 * min(c.trades, 200)
                         + 0.01 * min(c.r_quote / SOL, 50)
                         + 0.05 * c.buy_share)
                scored.append((score, mint, c))
        scored.sort(key=lambda x: -x[0])
        for _, mint, c in scored:
            if len(orders) >= cap or room <= 0:
                break
            spend = ticket
            if bps_cap:
                spend = min(spend, int(c.r_quote * int(bps_cap) / 10000))
            spend = min(spend, self.cash - CASH_RESERVE)
            if spend < SOL // 100:
                continue
            orders.append(self.order("buy", mint, spend))
            self.cash -= spend
            self.entries[mint] = self.entries.get(mint, 0) + 1
            self.entry[mint] = {"price": c.price, "slot": self.slot,
                                "peak": c.price, "tp": False}
            room -= 1

    def on_batch(self, b):
        self.apply_batch(b)
        cap = int(self.caps.get("max_orders_per_batch") or 8)
        orders = []
        self.exits(orders, cap)
        self.entries_orders(orders, cap)
        return {"type": "reply", "seq": self.seq, "orders": orders[:cap]}


def main():
    bot = Bot()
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
            bot.caps = msg.get("caps") or {}
            capital = msg.get("capital") or {}
            bot.capital = int(capital.get("lamports")
                              or msg.get("capital_lamports") or bot.capital)
            bot.cash = bot.capital
            bot.peak_equity = bot.capital
            if msg.get("account"):
                bot.set_account(msg["account"])
        elif kind == "batch":
            try:
                reply = bot.on_batch(msg)
            except Exception:
                reply = {"type": "reply", "seq": msg.get("seq", 0), "orders": []}
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
