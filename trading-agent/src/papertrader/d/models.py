"""Tables only system D has, in its own schema (own MetaData: the freeze rule holds).

The market history itself is not here: it lives in Parquet files (papertrader.d.store),
which are far smaller and faster for minute data. This table is their manifest: which
pieces are finished, how big they are, and what went wrong.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Date,
    Float,
    ForeignKey,
    Integer,
    MetaData,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from papertrader.db.base import NAMING_CONVENTION
from papertrader.db.types import UTCDateTime, utcnow


class DBase(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class DataPart(DBase):
    """One piece of the history: a dataset and a partition (a day or a year)."""

    __tablename__ = "d_data_parts"
    __table_args__ = (UniqueConstraint("dataset", "part"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    dataset: Mapped[str] = mapped_column(String(32), index=True)
    part: Mapped[str] = mapped_column(String(32))  # "2024-03-15", or "2024" for yearly files
    status: Mapped[str] = mapped_column(String(16))  # done | empty | failed
    rows: Mapped[int] = mapped_column(Integer, default=0)
    bytes: Mapped[int] = mapped_column(Integer, default=0)
    symbols: Mapped[int] = mapped_column(Integer, default=0)
    first_day: Mapped[date | None] = mapped_column(Date)
    last_day: Mapped[date | None] = mapped_column(Date)
    seconds: Mapped[float] = mapped_column(Float, default=0.0)
    note: Mapped[str | None] = mapped_column(Text)
    fetched_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class MachinePlan(DBase):
    """The machine's targets for one trading day (papertrader.d.live): made the evening
    before, traded at the open."""

    __tablename__ = "d_machine_plans"
    __table_args__ = (UniqueConstraint("trade_day"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trade_day: Mapped[date] = mapped_column(Date, index=True)
    made_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    targets: Mapped[dict[str, Any]] = mapped_column(JSON)  # symbol -> share of the account
    details: Mapped[dict[str, Any]] = mapped_column(JSON)  # signals, sleeve weights, data dates
    status: Mapped[str] = mapped_column(String(16), default="planned")  # planned | done | skipped
    orders: Mapped[list[Any]] = mapped_column(JSON, default=list)
    note: Mapped[str | None] = mapped_column(Text)


class HelperDay(DBase):
    """The helper's day (papertrader.d.helper): the stocks in play it picked at the open."""

    __tablename__ = "d_helper_days"
    __table_args__ = (UniqueConstraint("day"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    day: Mapped[date] = mapped_column(Date, index=True)
    made_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    in_play: Mapped[list[Any]] = mapped_column(JSON)  # [{"symbol", "rvol"}], best first
    odds: Mapped[list[Any]] = mapped_column(JSON, default=list)  # the backtest's odds it used
    note: Mapped[str | None] = mapped_column(Text)


class DayCall(DBase):
    """One call of the day-trading helper: a setup that fired live, its odds when it was
    made, and (after the close) how it would have turned out."""

    __tablename__ = "d_calls"
    __table_args__ = (UniqueConstraint("day", "symbol", "setup"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    day: Mapped[date] = mapped_column(Date, index=True)
    made_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    symbol: Mapped[str] = mapped_column(String(16))
    setup: Mapped[str] = mapped_column(String(32))
    signal: Mapped[dict[str, Any]] = mapped_column(
        JSON
    )  # the detector's row, as the backtest sees it
    atr: Mapped[float] = mapped_column(Float)
    adv: Mapped[float] = mapped_column(Float, default=0.0)
    odds: Mapped[dict[str, Any]] = mapped_column(JSON)  # what the backtest says, and the size
    alerted: Mapped[bool] = mapped_column(default=False)  # a call to take (sent if Telegram is on)
    status: Mapped[str] = mapped_column(
        String(16), default="open"
    )  # open | scored | no_fill | no_data
    outcome: Mapped[dict[str, Any] | None] = mapped_column(JSON)


class CallHold(DBase):
    """A helper call one of the trader's rules held back (papertrader.d.rules): recorded and
    scored like the others, sent to no one."""

    __tablename__ = "d_call_holds"
    __table_args__ = (UniqueConstraint("call_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    call_id: Mapped[int] = mapped_column(ForeignKey("d_calls.id"), index=True)
    rule: Mapped[str] = mapped_column(String(16))  # day_stop | calendar | spread | halt
    why: Mapped[str] = mapped_column(String(300))


class CallReview(DBase):
    """Claude's second opinion on a helper call (papertrader.d.review), made before the call
    was sent. Judged only on its live record: take versus skip, after the close."""

    __tablename__ = "d_call_reviews"
    __table_args__ = (UniqueConstraint("call_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    call_id: Mapped[int] = mapped_column(ForeignKey("d_calls.id"), index=True)
    made_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    model: Mapped[str] = mapped_column(String(64))
    verdict: Mapped[str] = mapped_column(String(8))  # take | skip | none (no answer)
    confidence: Mapped[str | None] = mapped_column(String(8))  # low | medium | high
    news: Mapped[str | None] = mapped_column(String(8))  # supports | against | mixed | none
    why: Mapped[str | None] = mapped_column(Text)
    risk: Mapped[str | None] = mapped_column(Text)  # what would make it wrong
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    seconds: Mapped[float] = mapped_column(Float, default=0.0)
    error: Mapped[str | None] = mapped_column(String(300))


class MachineValue(DBase):
    """The machine's paper account at one trading day's close, with SPY and the T-bill fund
    beside it to compare (papertrader.d.record, a daily job after the close)."""

    __tablename__ = "d_machine_values"
    __table_args__ = (UniqueConstraint("day"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    day: Mapped[date] = mapped_column(Date, index=True)
    equity: Mapped[float] = mapped_column(Float)
    cash: Mapped[float | None] = mapped_column(Float)
    spy: Mapped[float | None] = mapped_column(Float)  # SPY's close, dividends added back
    tbills: Mapped[float | None] = mapped_column(Float)  # the T-bill fund's close, likewise
    source: Mapped[str] = mapped_column(
        String(16)
    )  # account (read after the close) | history (backfill)
    recorded_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class MachineOrder(DBase):
    """One order the machine placed, or tried to place, kept up to date from Alpaca's order
    list (papertrader.d.record): fills, prices, and the ones that were refused or expired."""

    __tablename__ = "d_machine_orders"
    __table_args__ = (UniqueConstraint("key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(
        String(80)
    )  # Alpaca's order id, or refused:<plan>:<symbol>:<side>
    plan_id: Mapped[int | None] = mapped_column(Integer)
    trade_day: Mapped[date] = mapped_column(Date, index=True)
    submitted_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    symbol: Mapped[str] = mapped_column(String(16))
    side: Mapped[str] = mapped_column(String(8))
    qty: Mapped[float | None] = mapped_column(Float)
    order_type: Mapped[str] = mapped_column(String(16), default="")
    limit_price: Mapped[float | None] = mapped_column(Float)
    filled_qty: Mapped[float] = mapped_column(Float, default=0.0)
    fill_price: Mapped[float | None] = mapped_column(Float)
    status: Mapped[str] = mapped_column(String(24))  # Alpaca's (filled, expired, ...) or refused
    note: Mapped[str | None] = mapped_column(String(300))
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class MachinePayout(DBase):
    """A payout of the T-bill fund that D's paper account never received (Alpaca's paper
    accounts pay no distributions): the shares the machine held at the close before the
    ex-date times the payout per share (papertrader.d.record). The app and `d summary` show
    the machine's value with these added back next to the raw value, so the machine is judged
    on the same basis as SPY and T-bills, whose closes have their payouts added back."""

    __tablename__ = "d_machine_payouts"
    __table_args__ = (UniqueConstraint("day", "symbol"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    day: Mapped[date] = mapped_column(Date, index=True)  # the ex-date
    symbol: Mapped[str] = mapped_column(String(16))
    per_share: Mapped[float] = mapped_column(Float)
    shares: Mapped[float] = mapped_column(Float)  # held at the close before the ex-date
    amount: Mapped[float] = mapped_column(Float)  # per_share * shares, in dollars
    recorded_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class CircleCall(DBase):
    """A helper call sent with the three green circles, counted for their pre-registered
    test (papertrader.d.helper.circle_test, docs/D_HELPER.md): its result after Avanza's
    costs comes from the call's own score."""

    __tablename__ = "d_circle_calls"
    __table_args__ = (UniqueConstraint("call_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    call_id: Mapped[int] = mapped_column(ForeignKey("d_calls.id"), index=True)
    day: Mapped[date] = mapped_column(Date, index=True)
    expected_r: Mapped[float | None] = mapped_column(Float)  # the backtest's, after Avanza
    sent_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
