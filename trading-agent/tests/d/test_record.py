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

from papertrader.d.models import DBase, MachineOrder, MachinePayout, MachinePlan, MachineValue
from papertrader.d.record import NotReady, note_failures, payouts, record, with_payouts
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
    """SGOV pays `paid` a share on the last day of HISTORY (the ex-date): its closes as traded
    are higher before that by the payout, the closes with payouts added back are not."""

    def __init__(self, fail: bool = False, paid: float = 0.0) -> None:
        self.fail, self.paid = fail, paid

    def stock_bars(self, symbols: Sequence[str], timeframe: str, start: datetime, end: datetime, *,
                   adjustment: str) -> dict[str, list[dict[str, Any]]]:  # fmt: skip
        assert timeframe == "1Day" and adjustment in (
            "all",
            "raw",
        )  # dividends added back, or as traded
        if self.fail:
            raise RuntimeError("no prices")
        days = [d for d, _ in HISTORY]
        adjusted = [100.0 + k / 100 for k in range(len(days))]
        scale = (adjusted[-2] + self.paid) / adjusted[-2] if adjustment == "raw" else 1.0
        sgov = [c * (scale if k < len(days) - 1 else 1.0) for k, c in enumerate(adjusted)]
        return {"SPY": [{"t": f"{d}T05:00:00Z", "c": 600.0 + k} for k, d in enumerate(days)],
                "SGOV": [{"t": f"{d}T05:00:00Z", "c": c} for d, c in zip(days, sgov, strict=True)]}  # fmt: skip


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


def test_a_payout_is_found_from_the_closes_with_and_without_it() -> None:
    days = [date(2026, 12, d) for d in (14, 15, 16, 17, 18)]
    raw = dict(
        zip(days, [100.30, 100.33, 100.01, 100.04, 50.02], strict=True)
    )  # 16th: ex-date; 18th: a split
    factor = 1 - 0.35 / 100.33  # the usual way a payout is taken out of the earlier closes
    adjusted = {d: raw[d] * (factor if d < days[2] else 1.0) for d in days[:4]} | {days[4]: 100.04}
    assert payouts(adjusted, raw) == {
        days[2]: pytest.approx(0.35)
    }  # not the split, not the quiet days
    assert payouts(adjusted, adjusted) == {}


def test_the_t_bill_funds_payouts_are_credited_for_the_shares_held(
    sessions: sessionmaker[Session],
) -> None:
    seed(sessions)
    out = record(sessions, desk(), Broker(), Prices(paid=0.35), NOW)
    assert out["payouts"] == 1 and "1 SGOV payouts credited" in out["summary"] and not out["notes"]
    with sessions() as db:
        (paid,) = db.scalars(select(MachinePayout)).all()
        # the 10 SGOV bought on the 30th were held at the close before the ex-date (2 Dec)
        assert (paid.day, paid.symbol, paid.shares) == (date(2026, 12, 2), "SGOV", 10.0)
        assert paid.per_share == pytest.approx(0.35) and paid.amount == pytest.approx(3.5)
        rows = list(db.scalars(select(MachineValue).order_by(MachineValue.day)).all())
        added = [v - r.equity for v, r in zip(with_payouts(rows, [paid]), rows, strict=True)]
        assert added[:-1] == [0.0] * 4 and added[-1] == pytest.approx(3.5)  # from the ex-date on
    record(sessions, desk(), Broker(), Prices(paid=0.35), NOW + timedelta(days=1))
    with sessions() as db:
        assert len(db.scalars(select(MachinePayout)).all()) == 1  # nothing twice


def test_the_monthly_check_written_before_the_build() -> None:
    """Idea 1's pre-registered test (docs/IDEAS.md): over a month, the credit equals, within
    0.02% of the account, the fund's return with payouts less its return without, times the
    average value of the fund held. A month with one payout and a small sale before it."""
    days = [
        date(2027, 1, 4) + timedelta(days=k)
        for k in range(28)
        if (date(2027, 1, 4) + timedelta(days=k)).weekday() < 5
    ]
    ex, paid, account = days[10], 0.36, 100_000.0
    raw = {d: 100.30 + 0.013 * k - (paid if d >= ex else 0.0) for k, d in enumerate(days)}
    adjusted = {d: raw[d] * (1 - paid / raw[days[9]] if d < ex else 1.0) for d in days}
    shares = {d: 600.0 if k < 6 else 560.0 for k, d in enumerate(days)}  # sold 40 on the 7th day
    per_share = payouts(adjusted, raw)
    assert list(per_share) == [ex]
    credit = per_share[ex] * shares[days[9]]
    with_paid = adjusted[days[-1]] / adjusted[days[0]] - 1
    plain = raw[days[-1]] / raw[days[0]] - 1
    held = sum(shares[d] * raw[d] for d in days) / len(days)
    assert abs(credit - (with_paid - plain) * held) < 0.0002 * account
    rows = [MachineValue(day=d, equity=account, tbills=adjusted[d]) for d in days]
    bonus = with_payouts(
        rows, [MachinePayout(day=ex, symbol="SGOV", per_share=paid, shares=560.0, amount=credit)]
    )
    assert bonus[9] == account and bonus[-1] == pytest.approx(
        account + credit * adjusted[days[-1]] / adjusted[ex]
    )
