"""System D's fills and exits on minute bars: conservative, and in R."""

from __future__ import annotations

import pytest

from papertrader.config import DeskCosts
from papertrader.d.exits import (
    NEXT_OPEN,
    Bars,
    Fill,
    Plan,
    Trade,
    crypto_cost,
    simulate,
    stock_cost,
)

COSTS = DeskCosts()


def bars(
    rows: list[tuple[float, float, float, float]], trail: list[float | None] | None = None
) -> Bars:
    """(open, high, low, close) per minute from 0."""
    return Bars(
        list(range(len(rows))), [r[0] for r in rows], [r[1] for r in rows], [r[2] for r in rows],
        [r[3] for r in rows], trail, [None] * len(rows) if trail else None,
    )  # fmt: skip


def plan(**kw: object) -> Plan:
    base: dict[str, object] = {
        "side": 1,
        "start_m": 0,
        "profile": "TARGET",
        "exit_m": 388,
        "min_risk": 0.01,
    }
    return Plan(**(base | kw))  # type: ignore[arg-type]


QUIET = (10.0, 10.05, 9.95, 10.0)


def test_a_market_entry_and_its_stop() -> None:
    b = bars([QUIET, (10.0, 10.05, 9.9, 9.95), (9.95, 9.96, 9.75, 9.8)])
    t = simulate(b, plan(stop=9.8, target=11.0))
    assert t is not None and t.entry == Fill(0, 10.0, 1.0, "market")
    assert t.reason == "stop" and t.exit_m == 2 and t.r_gross == pytest.approx(-1.0)


def test_a_stop_jumped_through_fills_at_the_worse_open() -> None:
    t = simulate(bars([QUIET, (9.5, 9.6, 9.4, 9.5)]), plan(stop=9.8, target=11.0))
    assert t is not None and t.exit_price == 9.5 and t.r_gross == pytest.approx(-2.5)


def test_a_stop_order_fills_at_its_price_or_at_a_gap_open() -> None:
    at_level = simulate(
        bars([QUIET, (10.3, 10.6, 10.3, 10.55)]), plan(level=10.5, cancel_m=150, stop=10.3)
    )
    assert at_level is not None and at_level.entry == Fill(1, 10.5, 1.0, "stop")
    gapped = simulate(
        bars([QUIET, (10.7, 10.8, 10.6, 10.75)]), plan(level=10.5, cancel_m=150, stop=10.3)
    )
    assert gapped is not None and gapped.entry.price == 10.7
    short = simulate(
        bars([QUIET, (9.9, 9.95, 9.4, 9.5)]), plan(side=-1, level=9.6, cancel_m=150, stop=9.8)
    )
    assert short is not None and short.entry.price == 9.6 and short.side == -1


def test_a_stop_order_not_filled_in_time_is_cancelled() -> None:
    b = bars([QUIET] * 5 + [(10.4, 10.6, 10.4, 10.5)])
    assert simulate(b, plan(level=10.5, cancel_m=5, stop=10.3)) is None
    assert simulate(b, plan(level=10.5, cancel_m=6, stop=10.3)) is not None


def test_targets_need_a_tick_through_and_the_stop_wins_a_tie() -> None:
    touch = bars([QUIET, (10.0, 10.4, 9.95, 10.3), (10.3, 10.3, 10.2, 10.25)])
    t = simulate(touch, plan(stop=9.8, target=10.4, exit_m=2))
    assert t is not None and t.reason == "time" and t.exit_price == 10.25
    through = bars([QUIET, (10.0, 10.41, 9.95, 10.3)])
    t = simulate(through, plan(stop=9.8, target=10.4))
    assert (
        t is not None
        and t.reason == "target"
        and t.exits[0].kind == "limit"
        and t.r_gross == pytest.approx(2.0)
    )
    up_bar = bars([QUIET, (10.0, 10.5, 9.7, 10.3)])  # closed up: open -> low -> high
    t = simulate(up_bar, plan(stop=9.8, target=10.4))
    assert t is not None and t.reason == "stop"


def test_inside_a_bar_the_path_follows_its_close_and_worst_puts_the_stop_first() -> None:
    down_bar = bars([QUIET, (10.0, 10.5, 9.7, 9.9)])  # closed down: open -> high -> low
    path = simulate(down_bar, plan(stop=9.8, target=10.4))
    assert path is not None and path.reason == "target"
    worst = simulate(down_bar, plan(stop=9.8, target=10.4, fills="worst"))
    assert worst is not None and worst.reason == "stop"
    short = simulate(bars([QUIET, (10.0, 10.3, 9.5, 10.2)]), plan(side=-1, stop=10.2, target=9.6))
    assert short is not None and short.reason == "target"  # closed up: the low came first


def test_the_bar_a_stop_order_fills_on() -> None:
    b = bars([QUIET, (10.3, 11.5, 10.35, 11.4), (11.4, 11.5, 11.3, 11.4)])
    path = simulate(b, plan(level=10.5, cancel_m=150, stop=10.3, target=11.0))
    assert path is not None and path.reason == "target" and path.exit_m == 1  # filled on the way up
    worst = simulate(b, plan(level=10.5, cancel_m=150, stop=10.3, target=11.0, fills="worst"))
    assert (
        worst is not None and worst.reason == "target" and worst.exit_m == 2
    )  # only the stop is checked
    dipped = bars(
        [QUIET, (10.2, 10.6, 10.0, 10.55)]
    )  # the dip below the stop came before the breakout
    assert simulate(dipped, plan(level=10.5, cancel_m=150, stop=10.3, exit_m=1)).reason == "time"  # type: ignore[union-attr]
    strict = simulate(dipped, plan(level=10.5, cancel_m=150, stop=10.3, fills="worst"))
    assert (
        strict is not None and strict.reason == "stop" and strict.exit_price == 10.3
    )  # at the stop, not the open
    faded = bars(
        [QUIET, (10.2, 10.6, 10.0, 10.1)]
    )  # up through the level, then down through the stop
    t = simulate(faded, plan(level=10.5, cancel_m=150, stop=10.3))
    assert t is not None and t.reason == "stop" and t.exit_m == 1


def test_pro_takes_half_at_1r_then_moves_the_stop_to_break_even() -> None:
    up_then_back = bars([QUIET, (10.0, 10.25, 10.0, 10.2), (10.2, 10.22, 9.99, 10.0)])
    t = simulate(up_then_back, plan(profile="PRO", stop=9.8, target_r=2.0))
    assert t is not None and t.reason == "breakeven"
    assert [(f.price, f.weight) for f in t.exits] == [(pytest.approx(10.2), 0.5), (10.0, 0.5)]
    assert t.r_gross == pytest.approx(0.5)
    all_the_way = bars([QUIET, (10.0, 10.25, 10.0, 10.2), (10.2, 10.45, 10.15, 10.4)])
    t = simulate(all_the_way, plan(profile="PRO", stop=9.8, target_r=2.0))
    assert t is not None and t.reason == "target" and t.r_gross == pytest.approx(1.5)
    stop_first = bars([QUIET, (10.0, 10.25, 9.7, 10.2)])
    t = simulate(stop_first, plan(profile="PRO", stop=9.8, target_r=2.0))
    assert t is not None and t.reason == "stop" and t.r_gross == pytest.approx(-1.0)


def test_trail_exits_at_the_next_open_after_a_close_beyond_the_line() -> None:
    b = bars([QUIET, (10.0, 10.1, 9.95, 10.05), (10.05, 10.06, 9.9, 9.92), (9.93, 9.95, 9.9, 9.94)],
             trail=[9.9, 9.95, 9.95, 9.95])  # fmt: skip
    t = simulate(b, plan(profile="TRAIL", stop=9.8))
    assert t is not None and t.reason == "trail" and t.exits[0] == Fill(3, 9.93, 1.0, "market")


def test_overnight_sells_at_the_next_open() -> None:
    b = bars([QUIET, (10.0, 10.05, 9.95, 10.0)])
    t = simulate(b, plan(profile="OVERNIGHT", exit_m=389, stop=9.0, next_open=10.5))
    assert (
        t is not None
        and t.exits[-1] == Fill(NEXT_OPEN, 10.5, 1.0, "market")
        and t.r_gross == pytest.approx(0.5)
    )
    assert simulate(b, plan(profile="OVERNIGHT", exit_m=389, stop=9.0)) is None


def test_skips_floors_and_time_stops() -> None:
    b = bars([QUIET, QUIET, QUIET, QUIET])
    assert simulate(b, plan(stop=9.8, target=10.1)) is None  # less than 1R to win
    assert simulate(b, plan(stop=10.2, target=11.0)) is None  # already through the stop
    high = bars([(10.0, 10.05, 10.0, 10.02)] * 4)
    floored = simulate(high, plan(stop=9.999, min_risk=0.1, exit_m=2))
    assert floored is not None and floored.risk == pytest.approx(0.1)
    assert floored.reason == "time" and floored.exit_m == 2
    late = simulate(b, plan(start_m=10, stop=9.8))
    assert late is None  # no bar left to enter on
    by_distance = simulate(b, plan(stop_distance=0.25, target_distance=0.5))
    assert by_distance is not None and by_distance.risk == pytest.approx(0.25)


def test_costs_in_dollars_per_share() -> None:
    entry = Fill(60, 50.0, 1.0, "market")
    market = Trade(1, entry, [Fill(200, 50.0, 1.0, "market")], risk=0.5)
    limit = Trade(1, entry, [Fill(200, 50.0, 1.0, "limit")], risk=0.5)
    stop = Trade(1, entry, [Fill(200, 50.0, 1.0, "stop")], risk=0.5)
    adv = 50e6
    assert (
        stock_cost(limit, adv, COSTS)
        < stock_cost(market, adv, COSTS)
        < stock_cost(stop, adv, COSTS)
    )
    opening = Trade(1, Fill(1, 50.0, 1.0, "market"), [Fill(200, 50.0, 1.0, "market")], risk=0.5)
    assert stock_cost(opening, adv, COSTS) > stock_cost(
        market, adv, COSTS
    )  # spreads widest at the open
    short = Trade(-1, entry, [Fill(200, 50.0, 1.0, "market")], risk=0.5)
    assert stock_cost(short, adv, COSTS) == pytest.approx(
        stock_cost(market, adv, COSTS)
    )  # a sell either way
    btc = Trade(
        1, Fill(30, 40_000.0, 1.0, "market"), [Fill(90, 40_000.0, 1.0, "market")], risk=100.0
    )
    maker = Trade(
        1, Fill(30, 40_000.0, 1.0, "market"), [Fill(90, 40_000.0, 1.0, "limit")], risk=100.0
    )
    assert crypto_cost(btc, COSTS) == pytest.approx(2 * 40_000 * (0.0025 + 1.5 / 10_000))
    assert crypto_cost(maker, COSTS) < crypto_cost(btc, COSTS)
