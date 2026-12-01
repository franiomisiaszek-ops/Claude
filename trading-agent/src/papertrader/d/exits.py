"""How a trade plays out on minute bars: the fill, the exits, and what it costs in R.

Conservative where it matters (docs/D_PLAYBOOK.md, "Exits"):

* A market entry fills at the next bar's open. A stop order fills at its price, or at
  the open when the price jumps through it.
* A stop that the price jumps through fills at the worse opening price.
* Targets are limit orders: filled only when the price trades a tick through them.
* Inside a bar, minute data does not say what came first, the high or the low. Two rules:
  - "path" (the standard one, used for the results): a bar that closes up went open ->
    low -> high -> close, one that closes down went open -> high -> low -> close (a flat
    bar counts against the trade);
  - "worst" (shown next to it): the stop always comes first, and on the bar a stop order
    fills only the stop is checked.
* PRO moves the stop to break-even from the bar after the one that took the half.

R is the risk per share from the actual entry to the stop, never less than the floor
(a stop a few cents away would make any result look huge). Results are in R.
"""

from __future__ import annotations

import bisect
from collections.abc import Sequence
from dataclasses import dataclass, field

import polars as pl

from papertrader.config import DeskCosts
from papertrader.d.costs import crypto_side, stock_side

NEXT_OPEN = 390  # an exit at the next day's open (the overnight sleeve)


@dataclass(frozen=True)
class Bars:
    """One symbol's session bars, as plain lists (fast to walk)."""

    m: list[int]
    open: list[float]
    high: list[float]
    low: list[float]
    close: list[float]
    trail_long: list[float | None] | None = None
    trail_short: list[float | None] | None = None

    @classmethod
    def of(cls, frame: pl.DataFrame) -> Bars:
        f = frame.sort("m")
        trail = "trail_long" in f.columns
        return cls(
            f["m"].to_list(), f["open"].to_list(), f["high"].to_list(), f["low"].to_list(), f["close"].to_list(),
            f["trail_long"].to_list() if trail else None, f["trail_short"].to_list() if trail else None,
        )  # fmt: skip

    def index_from(self, minute: int) -> int:
        return bisect.bisect_left(self.m, minute)


@dataclass(frozen=True)
class Plan:
    """What to do: enter (at the next open from `start_m`, or by a stop order at `level`),
    the stop and target (as prices, or as distances from the actual entry), how to manage."""

    side: int  # 1 long, -1 short
    start_m: int  # the first bar the entry can happen on
    profile: str  # EOD | PRO | TARGET | TIMED | TRAIL | OVERNIGHT
    exit_m: int  # out at this bar's close at the latest
    min_risk: float  # the R floor, dollars per share
    level: float | None = None  # a stop order's price (None: a market order)
    cancel_m: int | None = None  # a stop order not filled before this minute is cancelled
    stop: float | None = None
    stop_distance: float | None = None
    target: float | None = None
    target_distance: float | None = None
    target_r: float | None = None
    next_open: float | None = None  # OVERNIGHT: the price it is sold at
    tick: float = 0.01
    fills: str = "path"  # path | worst: what comes first inside a bar (see the module doc)


@dataclass(frozen=True)
class Fill:
    m: int  # NEXT_OPEN for the next day's open
    price: float
    weight: float  # share of the position
    kind: str  # market | stop | limit


@dataclass
class Trade:
    side: int
    entry: Fill
    exits: list[Fill] = field(default_factory=list)
    risk: float = 0.0
    reason: str = ""

    @property
    def exit_m(self) -> int:
        return self.exits[-1].m

    @property
    def exit_price(self) -> float:
        """The average exit price."""
        return sum(f.price * f.weight for f in self.exits) / sum(f.weight for f in self.exits)

    @property
    def r_gross(self) -> float:
        return (
            sum(f.weight * self.side * (f.price - self.entry.price) for f in self.exits) / self.risk
        )


def _through(side: int, low: float, high: float, price: float, tick: float) -> bool:
    """A limit order to sell (long) or buy back (short) at `price` fills: traded a tick past it."""
    return high >= price + tick if side == 1 else low <= price - tick


def simulate(bars: Bars, plan: Plan) -> Trade | None:
    """Play the plan on the bars. None: no trade (never filled, or skipped by its rules)."""
    side, n = plan.side, len(bars.m)
    i = bars.index_from(plan.start_m)
    cancel = plan.cancel_m if plan.cancel_m is not None else plan.exit_m + 1
    stop_order = plan.level is not None
    if not stop_order:
        if i >= n or bars.m[i] > plan.exit_m or bars.m[i] >= cancel:
            return None
        entry = Fill(bars.m[i], bars.open[i], 1.0, "market")
    else:
        level = float(plan.level)  # type: ignore[arg-type]
        while i < n and bars.m[i] < cancel:
            o, h, lo = bars.open[i], bars.high[i], bars.low[i]
            if side == 1 and h >= level:
                entry = Fill(bars.m[i], max(level, o), 1.0, "stop")
                break
            if side == -1 and lo <= level:
                entry = Fill(bars.m[i], min(level, o), 1.0, "stop")
                break
            i += 1
        else:
            return None
    price = entry.price
    stop = plan.stop if plan.stop is not None else price - side * float(plan.stop_distance or 0)
    actual = side * (price - stop)
    if actual <= 0:
        return None  # already through the stop
    risk = max(actual, plan.min_risk)
    if plan.target is not None:
        target: float | None = plan.target
    elif plan.target_distance is not None:
        target = price + side * plan.target_distance
    elif plan.target_r is not None:
        target = price + side * plan.target_r * risk
    else:
        target = None
    if target is not None and side * (target - price) < risk - 1e-9:
        return None  # less than 1R to win: skipped (the playbook's rule)

    trade = Trade(side, entry, risk=risk)
    remaining, half_taken, to_breakeven, moved = 1.0, False, False, False
    one_r = price + side * risk
    last = plan.exit_m
    j = i
    worst = plan.fills == "worst"
    while j < n and bars.m[j] <= last:
        m, o, h, lo, c = bars.m[j], bars.open[j], bars.high[j], bars.low[j], bars.close[j]
        inside = stop_order and j == i and price != o  # a stop order filled during this bar
        if not inside and side * (o - stop) <= 0:  # opened through the stop
            trade.exits.append(Fill(m, o, remaining, "stop"))
            trade.reason = "breakeven" if moved else "stop"
            return trade
        adverse = lo if side == 1 else h
        if worst:
            order: tuple[str, ...] = ("stop",) if inside else ("stop", "gain")
        else:
            with_trade = c >= o if side == 1 else c <= o  # the bar closed the trade's way (or flat)
            if inside:  # filled on the way to the bar's favourable extreme
                order, adverse = ("gain", "stop"), (c if with_trade else adverse)
            else:
                order = ("stop", "gain") if with_trade else ("gain", "stop")
        for step in order:
            if step == "stop":
                if side * (adverse - stop) <= 0:
                    trade.exits.append(Fill(m, stop, remaining, "stop"))
                    trade.reason = "breakeven" if moved else "stop"
                    return trade
                continue
            if plan.profile == "PRO" and not half_taken and _through(side, lo, h, one_r, plan.tick):
                trade.exits.append(Fill(m, one_r, 0.5, "limit"))
                remaining, half_taken, to_breakeven = 0.5, True, True
            if target is not None and _through(side, lo, h, target, plan.tick):
                trade.exits.append(Fill(m, target, remaining, "limit"))
                trade.reason = "target"
                return trade
        if plan.profile == "TRAIL" and bars.trail_long is not None and bars.trail_short is not None:
            line = bars.trail_long[j] if side == 1 else bars.trail_short[j]
            if line is not None and side * (c - line) < 0:
                if j + 1 < n and bars.m[j + 1] <= last:
                    trade.exits.append(Fill(bars.m[j + 1], bars.open[j + 1], remaining, "market"))
                else:
                    trade.exits.append(Fill(m, c, remaining, "market"))
                trade.reason = "trail"
                return trade
        if to_breakeven:
            stop, to_breakeven, moved = price, False, True
        j += 1
    if plan.profile == "OVERNIGHT":
        if plan.next_open is None:
            return None  # no next open known: cannot be scored
        trade.exits.append(Fill(NEXT_OPEN, plan.next_open, remaining, "market"))
        trade.reason = "next_open"
        return trade
    k = j - 1  # the last bar at or before the time stop
    trade.exits.append(Fill(bars.m[k], bars.close[k], remaining, "market"))
    trade.reason = "time"
    return trade


# --------------------------------------------------------------------------- costs


def _minutes(m: int) -> int:
    return 0 if m >= NEXT_OPEN else m


def stock_cost(trade: Trade, adv: float, cfg: DeskCosts) -> float:
    """Dollars per share of the position: spreads, slippage and the fees on sells."""
    total = 0.0
    fills = [(trade.entry, trade.side == 1)] + [(f, trade.side == -1) for f in trade.exits]
    for fill, buying in fills:
        cost = stock_side(fill.price, fill.weight, "buy" if buying else "sell", adv, _minutes(fill.m), cfg,
                          stop=fill.kind == "stop", limit=fill.kind == "limit")  # fmt: skip
        total += cost.total
    return total


def crypto_cost(trade: Trade, cfg: DeskCosts) -> float:
    fills: Sequence[Fill] = [trade.entry, *trade.exits]
    return sum(crypto_side(f.price * f.weight, cfg, maker=f.kind == "limit").total for f in fills)
