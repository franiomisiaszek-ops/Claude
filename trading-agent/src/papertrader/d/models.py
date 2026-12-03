"""Tables only system D has, in its own schema (own MetaData: the freeze rule holds).

The market history itself is not here: it lives in Parquet files (papertrader.d.store),
which are far smaller and faster for minute data. This table is their manifest: which
pieces are finished, how big they are, and what went wrong.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import JSON, Date, Float, Integer, MetaData, String, Text, UniqueConstraint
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
    alerted: Mapped[bool] = mapped_column(default=False)
    status: Mapped[str] = mapped_column(
        String(16), default="open"
    )  # open | scored | no_fill | no_data
    outcome: Mapped[dict[str, Any] | None] = mapped_column(JSON)
