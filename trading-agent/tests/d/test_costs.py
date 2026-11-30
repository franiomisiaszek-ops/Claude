"""System D's cost models: backtest costs, the realism haircut, and copying on Avanza."""

from __future__ import annotations

import pytest

from papertrader.config import DeskAvanza, DeskCosts
from papertrader.d.costs import (
    avanza_round_trip,
    crypto_side,
    half_spread_bps,
    stock_round_trip,
    stock_side,
    time_multiplier,
    worth_copying,
)

COSTS = DeskCosts()
AVANZA = DeskAvanza()


def test_spreads_follow_liquidity_and_the_clock() -> None:
    assert half_spread_bps(2e9, COSTS) == 1.0
    assert half_spread_bps(150e6, COSTS) == 2.0
    assert half_spread_bps(30e6, COSTS) == 4.0
    assert half_spread_bps(6e6, COSTS) == 8.0
    assert half_spread_bps(1e5, COSTS) == 15.0
    assert time_multiplier(1, COSTS) == 3.0  # the first 5 minutes
    assert time_multiplier(10, COSTS) == 2.0
    assert time_multiplier(20, COSTS) == 1.5
    assert time_multiplier(120, COSTS) == 1.0
    assert time_multiplier(387, COSTS) == 1.5  # the last 5 minutes
    assert time_multiplier(207, COSTS, session_minutes=210) == 1.5  # a half day closes at 13:00


def test_a_round_trip_pays_spread_slippage_and_sell_fees() -> None:
    # $10,000 in a $100M-a-day stock at 10:30: half-spread 2 bps + slippage 1 bp, each way.
    buy, sell = stock_round_trip(50.0, 50.0, 200, 100e6, 60, 240, COSTS)
    assert buy.spread_bps == 2.0 and buy.slippage_bps == 1.0 and buy.fees == 0.0
    sec = 10_000 * 20.60 / 1_000_000
    finra = 200 * 0.000166
    assert sell.fees == pytest.approx(sec + finra)
    assert buy.total + sell.total == pytest.approx(10_000 * 6 / 10_000 + sec + finra)
    assert buy.haircut == pytest.approx(1.0)  # paper fills miss only the slippage: $1 a side
    opening = stock_side(50.0, 200, "buy", 100e6, 1, COSTS)
    assert opening.total_bps == pytest.approx(9.0)  # 3x at the open: 6 + 3 bps
    stopped = stock_side(50.0, 200, "sell", 100e6, 60, COSTS, stop=True)
    assert stopped.slippage_bps == 2.0  # stop exits slip a full half-spread
    big = stock_side(50.0, 1_000_000, "sell", 1e9, 60, COSTS)
    assert big.fees == pytest.approx(50e6 * 20.60 / 1e6 + 8.30)  # the FINRA fee has a cap


def test_bitcoin_pays_alpacas_fee() -> None:
    taker = crypto_side(10_000, COSTS)
    assert taker.fees == pytest.approx(25.0) and taker.total == pytest.approx(25.0 + 1.5)
    assert crypto_side(10_000, COSTS, maker=True).fees == pytest.approx(15.0)


def test_copying_on_avanza_costs_about_one_percent_round_trip() -> None:
    # 5,200 SEK with the stop 3.9% below: courtage 13 + 13, currency exchange 13 + 13.
    cost = avanza_round_trip(5200, 0.039, AVANZA)
    assert cost.courtage_sek == pytest.approx(26.0) and cost.fx_sek == pytest.approx(26.0)
    assert cost.total_sek == pytest.approx(52.0) and cost.risk_sek == pytest.approx(202.8)
    assert cost.cost_r == pytest.approx(0.256, abs=1e-3)
    assert not worth_copying(5200, 0.039, AVANZA)  # just over a quarter of the risk
    assert worth_copying(5200, 0.05, AVANZA)  # a wider stop: 0.2R
    small = avanza_round_trip(2000, 0.04, AVANZA)
    assert small.courtage_sek == pytest.approx(2 * 10.5)  # the 1-dollar minimum, both ways
    assert not worth_copying(2000, 0.02, AVANZA)
