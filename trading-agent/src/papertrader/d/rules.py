"""What an experienced day trader does on top of the setups: the helper's rules.

* **Day stop**: no more calls once `losses_in_a_row` of today's calls lost in a row, or once
  they lost `daily_loss` of the money together (at `risk_per_trade` a call, -4R at the
  defaults). A call counts from its exit, played on the live bars so far with the
  backtest's own exits and costs.
* **Calendar**: on inflation (CPI) and jobs-report days (08:30) no calls in the first
  `news_wait_minutes`; on Fed decision days (14:00) none from `fed_cutoff` on
  (papertrader.d.events has the dates).
* **Spread**: no call when the live spread is wider than `max_spread_r` of the call's risk.
  The free plan's quote is IEX's, and IEX's best bid and offer are never better than the
  whole market's, so its spread is at least the real one: the rule errs on the side of
  skipping. A quote wider than 5% of the price is IEX's thin book, not the market: ignored.
* **Halt**: a busy stock with no trades for `halt_minutes` in a row within `halt_lookback`
  minutes of the signal was probably halted (a limit up/down pause lasts 5 minutes).

A rule never deletes a call: the call is recorded with its reason, sent to no one, and
scored with the others after the close, so the app shows whether the rules helped.
"""

from __future__ import annotations

import itertools
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from papertrader.config import DeskConfig, HelperRules
from papertrader.d.backtest import plan_of
from papertrader.d.events import NAMES, events_on
from papertrader.d.exits import Bars, Plan, Trade, simulate, stock_cost
from papertrader.d.features import ny_time
from papertrader.d.models import DayCall

NEWS_KINDS = ("cpi", "jobs")
WILD_SPREAD = 0.05  # a quote wider than this share of the price is not the market's


@dataclass(frozen=True)
class Hold:
    """Why a call was held back: the rule and a reason in plain words."""

    rule: str  # day_stop | calendar | spread | halt
    why: str


@dataclass(frozen=True)
class DayStop:
    m: int  # the minute of the exit that hit it
    why: str


def calendar_hold(day: date, m: int, rules: HelperRules) -> Hold | None:
    """A signal on bar `m` (the call is made at m + 1) on a release day."""
    kinds = events_on(day)
    entry = m + 1
    news = [k for k in kinds if k in NEWS_KINDS]
    if news and entry < rules.news_wait_minutes:
        return Hold(
            "calendar",
            f"{NAMES[news[0]]}: no calls before {ny_time(rules.news_wait_minutes):%H:%M}",
        )
    if "fed" in kinds and ny_time(entry) >= rules.fed_cutoff:
        return Hold("calendar", f"{NAMES['fed']}: no calls from {rules.fed_cutoff:%H:%M}")
    return None


def finished(trade: Trade, plan: Plan, bars: Bars) -> bool:
    """Has the trade ended on the bars so far? A time exit on the last bar there is only the
    end of the data, unless that bar is the time stop itself."""
    if trade.reason != "time":
        return True
    return bool(bars.m) and bars.m[-1] >= plan.exit_m


def live_r(call: DayCall, bars: Bars, cfg: DeskConfig, flat: int) -> tuple[int, float] | None:
    """(exit minute, R after costs) of a call that has ended on the bars so far, else None."""
    plan = plan_of(call.signal, call.atr, flat, cfg.research)
    trade = simulate(bars, plan)
    if trade is None or not finished(trade, plan, bars):
        return None
    return trade.exit_m, trade.r_gross - stock_cost(trade, call.adv, cfg.costs) / trade.risk


def day_stop(
    taken: Sequence[DayCall], bars: dict[str, Bars], cfg: DeskConfig, flat: int
) -> DayStop | None:
    """Has today's run of calls hit the day stop, and when? `taken`: the calls you were
    told to take (any order); `bars`: today's live minute bars so far, per stock."""
    rules = cfg.helper.rules
    limit = rules.daily_loss / cfg.helper.risk_per_trade
    ended = []
    for call in taken:
        if call.symbol in bars:
            result = live_r(call, bars[call.symbol], cfg, flat)
            if result is not None:
                ended.append((result[0], call.id, result[1]))
    streak, total = 0, 0.0
    for exit_m, _, r in sorted(ended):
        streak = streak + 1 if r < 0 else 0
        total += r
        if streak >= rules.losses_in_a_row:
            return DayStop(exit_m, f"{streak} losing calls in a row")
        if total <= -limit:
            return DayStop(
                exit_m,
                f"today's calls lost {-total:.1f}R ({-total * cfg.helper.risk_per_trade:.1%} of the money)",
            )
    return None


def spread_hold(quote: tuple[float, float] | None, risk: float, rules: HelperRules) -> Hold | None:
    """`quote`: the live (bid, ask); `risk`: the call's risk per share."""
    if quote is None or risk <= 0:
        return None
    bid, ask = quote
    if bid <= 0 or ask <= 0 or ask < bid:
        return None
    spread = ask - bid
    if spread > WILD_SPREAD * (bid + ask) / 2:
        return None
    if spread > rules.max_spread_r * risk:
        return Hold(
            "spread",
            f"spread ${spread:.2f} is {spread / risk:.2f}R of the ${risk:.2f} risk (IEX quote)",
        )
    return None


def halt_hold(minutes: Sequence[int], m: int, rules: HelperRules) -> Hold | None:
    """`minutes`: the session minutes with a trade in this stock (live feed), sorted."""
    seen = [x for x in minutes if x <= m]
    start = m - rules.halt_lookback
    gaps = [(a, b) for a, b in itertools.pairwise(seen)
            if b >= start and b - a - 1 >= rules.halt_minutes]  # fmt: skip
    if not gaps:
        return None
    a, b = gaps[-1]
    if sum(x <= a for x in seen) < 0.8 * (a + 1):  # a quiet stock: gaps are normal
        return None
    return Hold("halt", f"no trades {ny_time(a + 1):%H:%M}-{ny_time(b - 1):%H:%M}: probably halted")


__all__ = [
    "DayStop",
    "Hold",
    "calendar_hold",
    "day_stop",
    "finished",
    "halt_hold",
    "live_r",
    "spread_hold",
]
