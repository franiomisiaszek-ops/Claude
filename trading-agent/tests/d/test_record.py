"""System D's record for the app: the account's closing value with SPY and T-bills, and every
order the machine placed (papertrader.d.record)."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from papertrader.d.models import DBase, MachineOrder, MachinePlan, MachineValue
from papertrader.d.record import NotReady, note_failures, record
from papertrader.db.base import Base
from papertrader.db.session import make_session_factory
from papertrader.ingest.timeutil import NEW_YORK
from papertrader.trading.broker import BrokerError, BrokerOrder
from papertrader.web.desk import drawdown

from .lab_data import desk

START = date(2026, 11, 30)  # the machine's first trade (a Monday)
NOW = datetime(2026, 12, 2, 21, 30, tzinfo=UTC)  # Wednesday 16:30 New York
HISTORY = [(date(2026, 11, 25), 99_000.0), (date(2026, 11, 27), 100_000.0), (START, 100_500.0),
           (date(2026, 12, 1), 100_800.0), (date(2026, 12, 2), 1.0)]  # fmt: skip


@pytest.fixture
def sessions(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    engine = create_engine(f"sqlite:///{tmp_path / 'd.db'}")
    Base.metadata.create_all(engine)
    DBase.metadata.create_all(engine)
    yield make_session_factory(engine)
    engine.dispose()


def order(n: int, client: str, symbol: str, status: str, *, filled: float = 0.0, price: float | None = None) -> BrokerOrder:  # fmt: skip
    return BrokerOrder(id=f"alpaca-{n}", client_order_id=client, symbol=symbol, side="buy", order_type="limit",
                       order_class="simple", time_in_force="day", qty=10.0, status=status, filled_qty=filled,
                       filled_avg_price=price, limit_price=101.0,
                       submitted_at=datetime.combine(START, time(9, 35), NEW_YORK))  # fmt: skip


class Broker:
    def __init__(self) -> None:
        self.orders = [
            order(1, "d-m1-SGOV-buy", "SGOV", "filled", filled=10.0, price=100.43),
            order(2, "d-m1-SVXY-buy", "SVXY", "new"),
            order(
                3, "someone-else", "AAPL", "filled", filled=10.0, price=200.0
            ),  # not the machine's
        ]
        self.history: list[tuple[date, float]] | Exception = HISTORY
        self.asked: list[datetime] = []

    def account(self) -> Any:
        return type("A", (), {"equity": 101_234.5, "cash": 812.0})()

    def orders_since(self, after: datetime) -> list[BrokerOrder]:
        self.asked.append(after)
        return list(self.orders)

    def equity_history(self, start: date) -> list[tuple[date, float]]:
        if isinstance(self.history, Exception):
            raise self.history
        return [(d, v) for d, v in self.history if d >= start]


class Prices:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail

    def stock_bars(self, symbols: Sequence[str], timeframe: str, start: datetime, end: datetime, *,
                   adjustment: str) -> dict[str, list[dict[str, Any]]]:  # fmt: skip
        assert timeframe == "1Day" and adjustment == "all"  # dividends added back
        if self.fail:
            raise RuntimeError("no prices")
        days = [d for d, _ in HISTORY]
        return {"SPY": [{"t": f"{d}T05:00:00Z", "c": 600.0 + k} for k, d in enumerate(days)],
                "SGOV": [{"t": f"{d}T05:00:00Z", "c": 100.0 + k / 100} for k, d in enumerate(days)]}  # fmt: skip


def seed(sessions: sessionmaker[Session], note: str | None = None) -> None:
    with sessions() as db:
        db.add(MachinePlan(trade_day=START, targets={"SGOV": 0.98}, details={}, status="done", orders=[],
                           note=note))  # fmt: skip
        db.commit()


def test_the_first_run_backfills_then_keeps_the_record(sessions: sessionmaker[Session]) -> None:
    seed(
        sessions,
        note="buy SVXY: Alpaca refused: insufficient buying power; tried twice; sell ETH/USD: halted",
    )
    broker = Broker()
    out = record(sessions, desk(), broker, Prices(), NOW)
    assert out["backfilled"] == 4 and out["orders"] == 2 and not out["notes"]
    assert broker.asked == [datetime.combine(START - timedelta(days=1), time(0), NEW_YORK)]
    with sessions() as db:
        values = {v.day: v for v in db.scalars(select(MachineValue)).all()}
        assert sorted(values) == [d for d, _ in HISTORY]
        today = values[date(2026, 12, 2)]
        assert (
            today.equity == 101_234.5 and today.cash == 812.0 and today.source == "account"
        )  # not history's 1.0
        assert (
            values[START].source == "history"
            and values[START].spy == 602.0
            and values[START].tbills == 100.02
        )
        rows = {o.key: o for o in db.scalars(select(MachineOrder)).all()}
        assert set(rows) == {"alpaca-1", "alpaca-2", "refused:1:SVXY:buy", "refused:1:ETHUSD:sell"}
        filled = rows["alpaca-1"]
        assert (filled.plan_id, filled.trade_day, filled.status) == (1, START, "filled")
        assert (filled.filled_qty, filled.fill_price, filled.limit_price) == (10.0, 100.43, 101.0)
        assert (
            rows["refused:1:SVXY:buy"].note
            == "Alpaca refused: insufficient buying power; tried twice"
        )
    broker.orders[1] = order(2, "d-m1-SVXY-buy", "SVXY", "expired")  # the day order ran out
    later = NOW + timedelta(days=1)
    again = record(sessions, desk(), broker, Prices(), later)
    assert again["backfilled"] == 0
    with sessions() as db:
        assert (
            db.scalars(select(MachineOrder).where(MachineOrder.key == "alpaca-2")).one().status
            == "expired"
        )
        assert len(db.scalars(select(MachineOrder)).all()) == 4  # nothing twice
        assert len(db.scalars(select(MachineValue)).all()) == 6  # one new close


def test_a_closed_day_or_missing_sources_do_not_stop_the_record(
    sessions: sessionmaker[Session],
) -> None:
    with pytest.raises(NotReady, match="not traded yet"):
        record(sessions, desk(), Broker(), Prices(), NOW)
    seed(sessions)
    broker = Broker()
    broker.history = BrokerError("Alpaca refused to read the portfolio history: 500")
    out = record(sessions, desk(), broker, Prices(fail=True), NOW, trading=False)
    assert (
        out["backfilled"] == 0 and len(out["notes"]) == 2 and "portfolio history" in out["summary"]
    )
    with sessions() as db:
        assert db.scalars(select(MachineValue)).all() == []  # no close on a day without a session
        assert len(db.scalars(select(MachineOrder)).all()) == 2  # the orders still came in
    out = record(sessions, desk(), broker, None, NOW)
    assert "no price source" in out["summary"]


def test_failures_are_read_back_from_a_plans_note() -> None:
    assert note_failures("buy SVXY: no; really; sell BTC/USD: halted") == [
        ("buy", "SVXY", "no; really"), ("sell", "BTC/USD", "halted")]  # fmt: skip
    assert note_failures("") == []


def test_the_biggest_drop_is_measured_from_the_peak() -> None:
    assert drawdown([100, 110, 99, 120, 108]) == pytest.approx(99 / 110 - 1)
    assert drawdown([100, 101, 102]) == 0.0
