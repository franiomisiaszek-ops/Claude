"""System D's machine on its paper account: the evening plan and the morning orders."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from papertrader.config import DeskMachine
from papertrader.d.live import (
    COINS,
    NotReady,
    make_plan,
    orders_for,
    plan_targets,
    plan_text,
    trade,
)
from papertrader.d.machine import Machine, combine
from papertrader.d.models import DBase, MachineOrder, MachinePlan
from papertrader.d.store import Store
from papertrader.db import models as m
from papertrader.db.base import Base
from papertrader.db.session import make_session_factory
from papertrader.trading import control
from papertrader.trading.broker import BrokerError, BrokerOrder

from .lab_data import build, desk

TODAY, TRADE_DAY = date(2024, 6, 28), date(2024, 7, 1)
OPEN = datetime(2024, 7, 1, 13, 35, tzinfo=UTC)  # 09:35 New York


@pytest.fixture(scope="module")
def store(tmp_path_factory: pytest.TempPathFactory) -> Store:
    return build(tmp_path_factory.mktemp("live"))


@pytest.fixture
def sessions(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    engine = create_engine(f"sqlite:///{tmp_path / 'd.db'}")
    Base.metadata.create_all(engine)
    DBase.metadata.create_all(engine)
    yield make_session_factory(engine)
    engine.dispose()


def test_the_plan_uses_the_backtests_own_rules(store: Store) -> None:
    cfg = desk()
    t = plan_targets(store, cfg, TODAY, TRADE_DAY)
    assert 0.97 <= sum(t.weights.values()) <= 1.0 + 1e-9  # invested + T-bills, 2% kept as cash
    assert t.weights["SGOV"] > 0 and set(t.weights) <= {"SGOV", "SVXY", "VIXY", *COINS.values()}
    vol, crypto = t.details["vol"], t.details["crypto"]
    sleeve = t.details["sleeves"]
    if vol["state"] == -1:
        assert t.weights["SVXY"] == pytest.approx(sleeve["vol_gated"], abs=1e-4)
    for coin, pair in COINS.items():
        expected = 0.5 * sleeve["crypto_trend"] * crypto[coin]["held"]
        assert t.weights.get(pair, 0.0) == pytest.approx(expected, abs=1e-4)
    assert sleeve["vol_gated"] <= 0.25 + 1e-9  # the cap holds live too


def test_recent_closes_extend_the_crypto_history(store: Store) -> None:
    saturday = date(2024, 6, 29)  # Binance's files end on Friday; Alpaca's closes add the weekend
    recent = pl.DataFrame({"symbol": ["BTC", "ETH"], "day": [saturday, saturday], "open": [1.0, 1.0],
                           "high": [1.0, 1.0], "low": [1.0, 1.0], "close": [1.0, 1.0], "volume": [0.0, 0.0]})  # fmt: skip
    crashed = plan_targets(
        store, desk(), saturday, TRADE_DAY, recent_crypto=recent
    )  # coins collapse to $1
    assert crashed.details["crypto"]["BTC"]["close_day"] == "2024-06-29"
    assert crashed.weights.get("BTC/USD", 0.0) == 0.0 and crashed.weights.get("ETH/USD", 0.0) == 0.0


def test_the_plan_is_stored_and_announced(store: Store, sessions: sessionmaker[Session]) -> None:
    result = make_plan(sessions, store, desk(), TODAY, TRADE_DAY, avanza_sek=10_500)
    assert "plan for 2024-07-01" in result["summary"]
    with sessions() as session:
        plan = session.scalars(select(MachinePlan)).one()
        assert plan.trade_day == TRADE_DAY and plan.status == "planned" and plan.targets
        note = session.scalars(select(m.Notification)).one()
    assert "THE MACHINE" in note.text and "Holdings:" in note.text and "Risk level" in note.text
    assert (
        "Paper only" in note.text and "SEK" not in note.text
    )  # no Avanza amounts after the holdout
    copy = desk().model_copy(update={"machine": DeskMachine(avanza_copy=True)})
    targets = plan_targets(store, copy, TODAY, TRADE_DAY)
    assert "Paper only" not in plan_text(targets, copy, 10_500)
    make_plan(sessions, store, desk(), TODAY, TRADE_DAY)  # run twice: one plan, one message
    with sessions() as session:
        assert len(session.scalars(select(MachinePlan)).all()) == 1
        assert len(session.scalars(select(m.Notification)).all()) == 1


def test_orders_only_for_what_drifted() -> None:
    cfg = desk().model_copy(update={"machine": DeskMachine(drift_band=0.2, min_order_usd=50)})
    targets = {"SVXY": 0.10, "SGOV": 0.80, "BTC/USD": 0.05}
    prices = {"SVXY": 50.0, "SGOV": 100.0, "BTC/USD": 50_000.0, "VIXY": 20.0}
    held = {"SVXY": 190.0, "SGOV": 500.0, "VIXY": 100.0}  # SVXY 9.5k vs 10k: within the band
    orders = orders_for(targets, held, prices, 100_000.0, cfg)
    by = {o.symbol: o for o in orders}
    assert "SVXY" not in by
    assert by["VIXY"].side == "sell" and by["VIXY"].qty == 100  # no longer wanted: all of it
    assert by["SGOV"].side == "buy" and by["SGOV"].qty == 300  # whole shares
    assert by["BTC/USD"].crypto and by["BTC/USD"].qty == pytest.approx(0.1)  # coins in fractions
    assert orders[0].side == "sell"  # sells first
    assert not orders_for(
        {"SGOV": 0.5}, {"SGOV": 499.8}, {"SGOV": 100.0}, 100_000.0, cfg
    )  # $20: too small


@dataclass
class Pos:
    symbol: str
    qty: float


class Broker:
    def __init__(self, *, is_open: bool = True, fail: str | None = None) -> None:
        self.is_open, self.fail = is_open, fail
        self.held: dict[str, float] = {"SGOV": 100.0}
        self.sent: list[dict[str, Any]] = []

    def account(self) -> Any:
        return type("A", (), {"equity": 25_000.0})()

    def clock(self) -> Any:
        return type("C", (), {"is_open": self.is_open})()

    def positions(self) -> list[Pos]:
        return [Pos(s, q) for s, q in self.held.items()]

    def latest_prices(self, symbols: Sequence[str]) -> dict[str, float]:
        return {s: {"SGOV": 100.0, "SVXY": 50.0, "VIXY": 20.0}.get(s, 10.0) for s in symbols}

    def latest_crypto_prices(self, symbols: Sequence[str]) -> dict[str, float]:
        return {s: 60_000.0 if s.startswith("BTC") else 3_000.0 for s in symbols}

    def _order(self, **fields: Any) -> BrokerOrder:
        if self.fail and fields["symbol"] == self.fail:
            raise BrokerError("not allowed")
        self.sent.append(fields)
        return BrokerOrder(id=f"o{len(self.sent)}", client_order_id=fields["client_order_id"], symbol=fields["symbol"],
                           side=fields["side"], order_type="limit", order_class="simple", time_in_force="day",
                           qty=fields["qty"], status="accepted")  # fmt: skip

    def submit_limit(self, **fields: Any) -> BrokerOrder:
        return self._order(**fields)

    def submit_crypto(self, **fields: Any) -> BrokerOrder:
        return self._order(**fields)


def seed_plan(sessions: sessionmaker[Session], targets: dict[str, float]) -> None:
    with sessions() as session:
        session.add(MachinePlan(trade_day=TRADE_DAY, targets=targets, details={}, orders=[]))
        session.commit()


def test_the_morning_orders(sessions: sessionmaker[Session]) -> None:
    seed_plan(sessions, {"SVXY": 0.10, "BTC/USD": 0.04, "SGOV": 0.84})
    broker = Broker()
    result = trade(sessions, desk(), broker, OPEN)
    assert result["orders"] == 3 and {o["symbol"] for o in broker.sent} == {
        "SVXY",
        "BTC/USD",
        "SGOV",
    }
    svxy = next(o for o in broker.sent if o["symbol"] == "SVXY")
    assert svxy["qty"] == 50 and svxy["limit_price"] == pytest.approx(
        50.25
    )  # 2,500 / 50, a 0.5% limit
    with sessions() as session:
        plan = session.scalars(select(MachinePlan)).one()
        assert plan.status == "done" and len(plan.orders) == 3
        assert "orders placed" in session.scalars(select(m.Notification)).one().text
        recorded = {
            o.symbol: o for o in session.scalars(select(MachineOrder)).all()
        }  # the app's history, at once
        assert (
            set(recorded) == {"SVXY", "BTC/USD", "SGOV"} and recorded["SVXY"].status == "accepted"
        )
        assert recorded["SVXY"].plan_id == plan.id and recorded["SVXY"].trade_day == TRADE_DAY
    with pytest.raises(NotReady, match="no plan"):
        trade(sessions, desk(), broker, OPEN)  # once a day


def test_no_orders_when_paused_closed_or_refused(sessions: sessionmaker[Session]) -> None:
    seed_plan(sessions, {"SVXY": 0.10, "SGOV": 0.88})
    with pytest.raises(NotReady, match="closed"):
        trade(sessions, desk(), Broker(is_open=False), OPEN)
    control.pause(sessions, "testing", OPEN)
    with pytest.raises(NotReady, match="paused"):
        trade(sessions, desk(), Broker(), OPEN)
    control.resume(sessions, OPEN)
    refused = Broker(fail="SVXY")
    result = trade(sessions, desk(), refused, OPEN)
    assert result["failed"] == 1 and "not allowed" in result["summary"]
    with sessions() as session:
        row = session.scalars(select(MachineOrder).where(MachineOrder.status == "refused")).one()
        assert (row.symbol, row.side, row.qty, row.limit_price) == (
            "SVXY",
            "buy",
            50,
            pytest.approx(50.25),
        )
        assert "not allowed" in (row.note or "")


def test_the_machine_state_matches_the_backtest() -> None:
    rng = np.random.default_rng(3)
    days = [date.fromordinal(date(2020, 1, 1).toordinal() + k) for k in range(300)]
    series = {
        "a": pl.DataFrame({"day": days, "r": rng.normal(0.001, 0.01, 300), "rf": 0.0, "bench": 0.0})
    }
    machine = Machine(["a"])
    frame = combine(series, days, dict.fromkeys(days, 0.0), machine)
    weights, _ = machine.weights()
    assert frame.height == 300 and 0 < weights["a"] <= 1.5  # tomorrow's weight from the same state
