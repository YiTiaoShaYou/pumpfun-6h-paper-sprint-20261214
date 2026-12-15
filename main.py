#!/usr/bin/env python3
"""Pump.fun six-hour paper-trading momentum bot (paper only).

Never signs a transaction, loads a key, or places a real order.
Polls public data, falls back to a simulator on network failure,
scores momentum, filters buy share, and keeps a virtual ledger.
Example: python3 main.py --dry-run --duration 5 --capital 1000
"""
from __future__ import annotations
import argparse, json, math, random, statistics, time
import urllib.error, urllib.request
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence

PUBLIC_API = ("https://frontend-api-v3.pump.fun/coins?offset=0&limit=20"
              "&sort=last_trade_timestamp&order=DESC&includeNsfw=false")
POLL_SECONDS, HTTP_TIMEOUT = 5.0, 4.0
STOP_LOSS, TAKE_PROFIT = -0.15, 0.50
MAX_POSITIONS, POSITION_FRACTION = 5, 0.12
MIN_BUY_RATIO, BASE_MOMENTUM = 0.55, 0.65
USER_AGENT = "paper-momentum-bot/1.0 (paper only; no orders)"


@dataclass
class Tick:
    """One market snapshot for a single token."""
    mint: str; symbol: str; price: float; volume_5m: float
    buy_ratio: float; liquidity: float; timestamp: float


@dataclass
class Position:
    """A virtual holding opened by the paper ledger."""
    mint: str; symbol: str; entry_price: float; quantity: float
    cost: float; opened_at: float; peak_price: float = 0.0

    def __post_init__(self) -> None:
        """Seed peak price with entry price."""
        if self.peak_price <= 0:
            self.peak_price = self.entry_price

    def unrealised(self, price: float) -> float:
        """Fractional return at the given price."""
        return price / self.entry_price - 1.0 if self.entry_price > 0 else 0.0


@dataclass
class Trade:
    """A closed paper trade kept for the final report."""
    symbol: str; entry_price: float; exit_price: float
    quantity: float; pnl: float; reason: str; held_seconds: float


@dataclass
class Ledger:
    """Cash, open positions, and closed trades for one session."""
    cash: float; starting_capital: float
    positions: Dict[str, Position] = field(default_factory=dict)
    trades: List[Trade] = field(default_factory=list)

    def equity(self, prices: Dict[str, float]) -> float:
        """Mark open positions to market; return total equity."""
        held = sum(p.quantity * prices.get(m, p.entry_price)
                   for m, p in self.positions.items())
        return self.cash + held

    def buy(self, tick: Tick, budget: float, now: float) -> Optional[Position]:
        """Open a paper position if cash and slots allow."""
        spend = min(budget, self.cash)
        if (tick.mint in self.positions or len(self.positions) >= MAX_POSITIONS
                or spend <= 1.0 or tick.price <= 0):
            return None
        self.cash -= spend
        pos = Position(tick.mint, tick.symbol, tick.price,
                       spend / tick.price, spend, now)
        self.positions[tick.mint] = pos
        print(f"[BUY ] {tick.symbol:<10} price={tick.price:.8f} "
              f"spend=${spend:,.2f} qty={pos.quantity:,.2f}")
        return pos

    def sell(self, mint: str, price: float, reason: str, now: float) -> None:
        """Close a paper position and record realised result."""
        pos = self.positions.pop(mint, None)
        if pos is None or price <= 0:
            return
        pnl = pos.quantity * price - pos.cost
        self.cash += pos.quantity * price
        self.trades.append(Trade(pos.symbol, pos.entry_price, price,
                                 pos.quantity, pnl, reason,
                                 max(0.0, now - pos.opened_at)))
        print(f"[SELL] {pos.symbol:<10} price={price:.8f} pnl=${pnl:+,.2f} "
              f"({pos.unrealised(price) * 100:+.1f}%) reason={reason}")


class Simulator:
    """Local market used offline or when the public API fails.

    Noisy random walk with momentum bursts, so scoring, filters,
    stops, and targets all get exercised without any network.
    """
    def __init__(self, seed: int = 7) -> None:
        """Create a small universe of synthetic tokens."""
        self.rng = random.Random(seed)
        names = ["MOONCAT", "ROCKET", "PEPE2", "SOLFROG",
                 "TURBO", "WAGMI", "BONKJR", "DOGWIF"]
        self.state = {f"SIM{i:03d}": {
            "symbol": n, "price": self.rng.uniform(0.0002, 0.01),
            "drift": self.rng.uniform(-0.004, 0.010),
            "liquidity": self.rng.uniform(8_000, 120_000)}
            for i, n in enumerate(names)}

    def snapshot(self, now: float) -> List[Tick]:
        """Advance every synthetic token by one step."""
        ticks = []
        for mint, item in self.state.items():
            burst = 0.03 if self.rng.random() < 0.06 else 0.0
            shock = self.rng.gauss(item["drift"] + burst, 0.025)
            item["price"] = max(1e-9, item["price"] * math.exp(shock))
            if self.rng.random() < 0.10:
                item["drift"] = self.rng.uniform(-0.006, 0.012)
            buy = min(0.95, max(0.05, 0.5 + shock * 6 + self.rng.gauss(0, 0.08)))
            vol = abs(shock) * item["liquidity"] * self.rng.uniform(0.4, 1.6)
            ticks.append(Tick(mint, item["symbol"], item["price"], vol,
                              buy, item["liquidity"], now))
        return ticks


def fetch_public_ticks(now: float) -> Optional[List[Tick]]:
    """Fetch public listings; return None on any failure (GET only)."""
    req = urllib.request.Request(PUBLIC_API, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return None
    if not isinstance(payload, list):
        return None
    ticks = []
    for row in payload:
        if not isinstance(row, dict):
            continue
        mint, cap = str(row.get("mint") or ""), float(row.get("usd_market_cap") or 0)
        supply = float(row.get("total_supply") or 0)
        price = cap / supply if supply > 0 else 0.0
        if mint and price > 0:
            ticks.append(Tick(mint, str(row.get("symbol") or "UNKNOWN")[:12],
                              price, float(row.get("volume_5m") or 0),
                              float(row.get("buy_ratio") or 0.5),
                              float(row.get("liquidity") or cap * 0.1), now))
    return ticks or None


class MomentumScorer:
    """Score tokens from history, volume, and buy pressure."""
    def __init__(self) -> None:
        """Start with empty per-token price histories."""
        self.history: Dict[str, List[float]] = {}

    def update(self, ticks: Sequence[Tick]) -> None:
        """Append latest prices, keeping a bounded window."""
        for tick in ticks:
            series = self.history.setdefault(tick.mint, [])
            series.append(tick.price)
            del series[:-40]

    def score(self, tick: Tick) -> float:
        """Return 0..1 momentum: return, consistency, volume, buys."""
        series = self.history.get(tick.mint, [])
        if len(series) < 3 or series[0] <= 0:
            return 0.0
        window = series[-10:]
        recent = window[-1] / window[0] - 1.0
        steps = [b / a - 1.0 for a, b in zip(window, window[1:]) if a > 0]
        up = sum(s > 0 for s in steps) / max(1, len(steps))
        vol = statistics.pstdev(steps) if len(steps) > 1 else 0.0
        raw = (0.40 * min(1.0, max(0.0, recent * 4.0 + 0.5)) + 0.20 * up
               + 0.15 * min(1.0, tick.volume_5m / 20_000.0)
               + 0.15 * tick.buy_ratio
               + 0.10 * min(1.0, tick.liquidity / 50_000.0)
               - min(0.15, vol * 1.5))
        return min(1.0, max(0.0, raw))


def thresholds_for_progress(progress: float) -> tuple:
    """(Momentum, buy-ratio) gates; relax in stages, tighten at end."""
    if progress < 0.25:
        return BASE_MOMENTUM, MIN_BUY_RATIO
    if progress < 0.50:
        return BASE_MOMENTUM - 0.07, MIN_BUY_RATIO - 0.03
    if progress < 0.80:
        return BASE_MOMENTUM - 0.14, MIN_BUY_RATIO - 0.06
    return BASE_MOMENTUM - 0.08, MIN_BUY_RATIO - 0.02


def check_exits(ledger: Ledger, ticks: Sequence[Tick], now: float) -> None:
    """Apply stop-loss -15%, take-profit +50%, trailing-peak exits."""
    by_mint = {t.mint: t for t in ticks}
    for mint, pos in list(ledger.positions.items()):
        tick = by_mint.get(mint)
        if tick is None:
            continue
        pos.peak_price = max(pos.peak_price, tick.price)
        change = pos.unrealised(tick.price)
        drawdown = tick.price / pos.peak_price - 1.0 if pos.peak_price else 0.0
        if change <= STOP_LOSS:
            ledger.sell(mint, tick.price, "stop-loss -15%", now)
        elif change >= TAKE_PROFIT:
            ledger.sell(mint, tick.price, "take-profit +50%", now)
        elif change > 0.20 and drawdown <= -0.12:
            ledger.sell(mint, tick.price, "trailing peak exit", now)


def maybe_enter(ledger: Ledger, scorer: MomentumScorer,
                ticks: Sequence[Tick], progress: float, now: float) -> None:
    """Open positions in best qualifying tokens, best first."""
    gate, buy_gate = thresholds_for_progress(progress)
    ranked = sorted(((scorer.score(t), t) for t in ticks),
                    key=lambda p: p[0], reverse=True)
    for score, tick in ranked:
        if len(ledger.positions) >= MAX_POSITIONS:
            break
        if score < gate or tick.buy_ratio < buy_gate or tick.liquidity < 5_000:
            continue
        if ledger.buy(tick, ledger.starting_capital * POSITION_FRACTION, now):
            print(f"       score={score:.2f} buy={tick.buy_ratio:.2f} gate={gate:.2f}")


def print_report(ledger: Ledger, prices: Dict[str, float], elapsed: float) -> None:
    """Print end-of-session paper performance summary (fully realised)."""
    final = ledger.equity(prices); pnl = final - ledger.starting_capital
    pct = pnl / ledger.starting_capital * 100 if ledger.starting_capital else 0.0
    wins = sum(1 for t in ledger.trades if t.pnl > 0)
    print(f"\n=== Paper session report ===\nElapsed: {elapsed:,.1f}s  "
          f"Start: ${ledger.starting_capital:,.2f}")
    print(f"Final equity: ${final:,.2f}  P&L: ${pnl:+,.2f} ({pct:+.2f}%)")
    print(f"Cash: ${ledger.cash:,.2f}  Open: {len(ledger.positions)}  "
          f"Closed: {len(ledger.trades)} (wins {wins})")
    for t in ledger.trades:
        print(f"  {t.symbol:<10} {t.entry_price:.8f} -> {t.exit_price:.8f} "
              f"pnl=${t.pnl:+,.2f} held={t.held_seconds:.0f}s [{t.reason}]")
    print("Paper only: no real orders were placed.")


def run(duration: float, capital: float, dry_run: bool) -> int:
    """Run polling loop until the session window ends."""
    ledger = Ledger(cash=capital, starting_capital=capital)
    scorer, simulator = MomentumScorer(), Simulator()
    started, deadline = time.monotonic(), time.monotonic() + max(1.0, duration)
    last_prices: Dict[str, float] = {}
    print(f"Paper bot: capital=${capital:,.2f} duration={duration:.0f}s "
          f"source={'simulator' if dry_run else 'public API'}; "
          f"stop {STOP_LOSS:.0%}, target {TAKE_PROFIT:+.0%}, max {MAX_POSITIONS}")
    while time.monotonic() < deadline:
        now = time.monotonic()
        ticks = None if dry_run else fetch_public_ticks(now)
        if ticks is None:
            if not dry_run:
                print("[warn] public API unavailable, using simulator")
            ticks = simulator.snapshot(now)
        scorer.update(ticks)
        last_prices = {t.mint: t.price for t in ticks}
        check_exits(ledger, ticks, now)
        progress = min(1.0, (now - started) / max(1.0, duration))
        maybe_enter(ledger, scorer, ticks, progress, now)
        print(f"[tick] t={now - started:6.1f}s progress={progress:.0%} "
              f"equity=${ledger.equity(last_prices):,.2f} "
              f"cash=${ledger.cash:,.2f} open={len(ledger.positions)}")
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(POLL_SECONDS, remaining))
    for mint in list(ledger.positions):
        ledger.sell(mint, last_prices.get(mint, ledger.positions[mint].entry_price),
                    "session end", time.monotonic())
    print_report(ledger, last_prices, time.monotonic() - started)
    return 0


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    """Parse --dry-run / --duration / --capital options."""
    parser = argparse.ArgumentParser(
        description="Pump.fun momentum bot (paper only, never real orders).")
    parser.add_argument("--dry-run", action="store_true",
                        help="simulated data only; no network calls")
    parser.add_argument("--duration", type=float, default=6 * 60 * 60,
                        help="session seconds (default 21600 = 6 hours)")
    parser.add_argument("--capital", type=float, default=1000.0,
                        help="starting paper capital USD (default 1000)")
    return parser.parse_args(argv)  # defaults: 6h session, $1000 paper


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Validate arguments and start the paper session."""
    args = parse_args(argv)
    if args.duration <= 0 or args.capital <= 0:
        raise SystemExit("--duration and --capital must be positive")
    return run(args.duration, args.capital, args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
