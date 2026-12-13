"""System D's record: what the machine's paper account was worth at each day's close, with
SPY and T-bills beside it, and every order the machine placed. The app's /d page draws
them; it reads only these tables.

A daily job (d_record, desk.machine.record_time, 16:30 New York) fills them from D's own
Alpaca login:

* the account's value after the close, read from the account itself;
* any earlier day still missing (the first run, a day the PC was off) from Alpaca's
  portfolio history;
* SPY and the T-bill fund (desk.machine.cash_fund), daily closes with dividends added
  back, asked for again on every run so that the whole series stays on one basis;
* the T-bill fund's payouts, which Alpaca's paper account never pays: found by comparing the
  fund's closes with and without payouts added back, and credited for the shares the machine
  held the night before each ex-date (d_machine_payouts). The app shows the value with them
  added back next to the raw value, so D is judged on the same basis as SPY and T-bills;
* every order whose client id starts with "d-m" (the machine's, see papertrader.d.live),
  with its fill price and final status. The machine also writes each order here the
  moment it places it, including the ones Alpaca refused; orders refused before that
  existed are read back from the plans' notes.

Why our own table rather than asking Alpaca each time the page opens: the web app holds
no Alpaca keys and makes no outside calls, so the page stays fast and keeps working when
Alpaca is slow or down; the table is in the nightly database backup, while a paper
account's history is gone if the account is ever reset; Alpaca's portfolio history is
recomputed on its side and has had gaps; and it is how A, B and C record their own
closing values. Alpaca stays the source: the job copies what it reports.
"""

from __future__ import annotations

import itertools
import logging
import re
from collections.abc import Sequence
from datetime import date, datetime, time, timedelta
from typing import Any, Protocol

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from papertrader.config import DeskConfig
from papertrader.d.models import MachineOrder, MachinePayout, MachinePlan, MachineValue
from papertrader.ingest.timeutil import NEW_YORK, new_york_date
from papertrader.trading.broker import BrokerError, BrokerOrder

log = logging.getLogger(__name__)

CLIENT_PREFIX = "d-m"  # the machine's client order ids: d-m<plan id>-<symbol>-<side>
BACKFILL_DAYS = 7  # history from this many days before the first trade (the starting value)
REFUSED = re.compile(r"(?:^|; )(buy|sell) (\S+): ")  # one failure in a plan's note
PAYOUT_MIN = 1e-4  # below 0.01% of the price it is rounding in the closes, not a payout
PAYOUT_MAX = 0.05  # above 5% of the price it is a split or a data error, not a T-bill payout


class NotReady(RuntimeError):
    """Nothing to record yet, for a reason worth showing."""


class RecordBroker(Protocol):
    def account(self) -> Any: ...
    def orders_since(self, after: datetime) -> list[BrokerOrder]: ...
    def equity_history(self, start: date) -> list[tuple[date, float]]: ...


class PriceSource(Protocol):
    def stock_bars(self, symbols: Sequence[str], timeframe: str, start: datetime, end: datetime, *,
                   adjustment: str) -> dict[str, list[dict[str, Any]]]: ...  # fmt: skip


def machine_start(db: Session) -> date | None:
    """The first day the machine traded."""
    return db.scalar(select(func.min(MachinePlan.trade_day)).where(MachinePlan.status == "done"))


def plan_id(client_order_id: str) -> int | None:
    match = re.match(rf"{CLIENT_PREFIX}(\d+)-", client_order_id)
    return int(match.group(1)) if match else None


def placed(db: Session, order: BrokerOrder, plan: int | None, now: datetime) -> None:
    """Record (or bring up to date) one order Alpaca took."""
    row = db.scalars(select(MachineOrder).where(MachineOrder.key == order.id)).first()
    if row is None:
        when = order.submitted_at or now
        row = MachineOrder(key=order.id, plan_id=plan, trade_day=new_york_date(when), submitted_at=when,
                           symbol=order.symbol, side=order.side)  # fmt: skip
        db.add(row)
    row.qty, row.order_type, row.limit_price = (
        order.qty or row.qty,
        order.order_type,
        order.limit_price,
    )
    row.filled_qty, row.fill_price = order.filled_qty, order.filled_avg_price
    row.status, row.updated_at = order.status or row.status or "new", now


def refused(db: Session, plan: int, day: date, symbol: str, side: str, why: str, now: datetime, *,
            qty: float | None = None, limit: float | None = None) -> None:  # fmt: skip
    """Record an order Alpaca never took (once)."""
    key = f"refused:{plan}:{symbol.replace('/', '')}:{side}"
    if db.scalars(select(MachineOrder).where(MachineOrder.key == key)).first() is None:
        db.add(MachineOrder(key=key, plan_id=plan, trade_day=day, submitted_at=None, symbol=symbol, side=side,
                            qty=qty, limit_price=limit, status="refused", note=why[:300], updated_at=now))  # fmt: skip


def note_failures(note: str) -> list[tuple[str, str, str]]:
    """(side, symbol, why) for each failure the machine wrote into a plan's note."""
    found = list(REFUSED.finditer(note))
    out = []
    for k, match in enumerate(found):
        end = found[k + 1].start() if k + 1 < len(found) else len(note)
        out.append((match.group(1), match.group(2), note[match.end() : end].strip()))
    return out


def sync_orders(db: Session, broker: RecordBroker, start: date, now: datetime) -> int:
    """Every machine order since the start, with its latest status and fill."""
    after = datetime.combine(start - timedelta(days=1), time(0), NEW_YORK)
    mine = [o for o in broker.orders_since(after) if o.client_order_id.startswith(CLIENT_PREFIX)]
    for order in mine:
        placed(db, order, plan_id(order.client_order_id), now)
    plans = db.scalars(select(MachinePlan).where(MachinePlan.note.is_not(None))).all()
    for plan in plans:
        for side, symbol, why in note_failures(plan.note or ""):
            refused(db, plan.id, plan.trade_day, symbol, side, why, now)
    return len(mine)


def ny_day(stamp: Any) -> date:
    moment = (
        stamp
        if isinstance(stamp, datetime)
        else datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    )
    return new_york_date(moment)


def daily_closes(prices: PriceSource, symbols: Sequence[str], first: date, now: datetime, *,
                 adjustment: str = "all") -> dict[str, dict[date, float]]:  # fmt: skip
    """Daily closes, by default with dividends added back ("all"); "raw" as traded."""
    raw = prices.stock_bars(list(symbols), "1Day", datetime.combine(first, time(0), NEW_YORK), now,
                            adjustment=adjustment)  # fmt: skip
    return {s: {ny_day(bar["t"]): float(bar["c"]) for bar in raw.get(s) or []} for s in symbols}


def payouts(adjusted: dict[date, float], raw: dict[date, float]) -> dict[date, float]:
    """The payout per share on each ex-date. On an ex-date the close as traded drops by the
    payout while the close with payouts added back does not, so the payout is the close the
    day before less today's close scaled by the adjusted closes' ratio."""
    days = sorted(set(adjusted) & set(raw))
    out: dict[date, float] = {}
    for before, day in itertools.pairwise(days):
        if not (adjusted[before] > 0 and adjusted[day] > 0 and raw[before] > 0):
            continue
        paid = raw[before] - raw[day] * adjusted[before] / adjusted[day]
        if PAYOUT_MIN * raw[before] < paid < PAYOUT_MAX * raw[before]:
            out[day] = paid
    return out


def credit_payouts(db: Session, symbol: str, per_share: dict[date, float], now: datetime) -> int:
    """Record each payout the paper account missed: the shares the machine held at the close
    before the ex-date (from its filled orders) times the payout per share."""
    orders = db.scalars(
        select(MachineOrder).where(MachineOrder.symbol == symbol, MachineOrder.filled_qty > 0)
    ).all()
    known = {
        p.day: p for p in db.scalars(select(MachinePayout).where(MachinePayout.symbol == symbol))
    }
    credited = 0
    for day, paid in sorted(per_share.items()):
        shares = sum(
            o.filled_qty if o.side == "buy" else -o.filled_qty for o in orders if o.trade_day < day
        )
        if shares <= 0:
            continue
        row = known.get(day)
        if row is None:
            row = MachinePayout(day=day, symbol=symbol)
            db.add(row)
        row.per_share, row.shares, row.amount, row.recorded_at = paid, shares, paid * shares, now
        credited += 1
    return credited


def with_payouts(rows: Sequence[MachineValue], paid: Sequence[MachinePayout]) -> list[float]:
    """Each day's value as if the paper account had been paid the T-bill fund's payouts and
    had kept them in the fund: each payout counts from its ex-date and grows with the fund's
    close (dividends added back) from then on."""
    fund = {r.day: r.tbills for r in rows if r.tbills}
    out = []
    for r in rows:
        extra = 0.0
        for p in paid:
            if p.day <= r.day:
                base = fund.get(p.day)
                extra += p.amount * (r.tbills / base if r.tbills and base else 1.0)
        out.append(r.equity + extra)
    return out


def record(sessions: sessionmaker[Session], cfg: DeskConfig, broker: RecordBroker, prices: PriceSource | None,
           now: datetime, *, trading: bool = True) -> dict[str, Any]:  # fmt: skip
    """The daily job: today's closing value (on a trading day), any missing days, the
    comparisons, the orders."""
    today = new_york_date(now)
    notes: list[str] = []
    credited = 0
    with sessions() as db:
        start = machine_start(db)
        if start is None:
            raise NotReady("the machine has not traded yet")
        orders = sync_orders(db, broker, start, now)
        values = {v.day: v for v in db.scalars(select(MachineValue)).all()}
        account = broker.account()
        if trading:
            row = values.get(today) or MachineValue(day=today)
            row.equity, row.cash, row.source, row.recorded_at = (
                float(account.equity),
                float(account.cash),
                "account",
                now,
            )
            if today not in values:
                db.add(row)
                values[today] = row
        added = 0
        try:
            for day, equity in broker.equity_history(start - timedelta(days=BACKFILL_DAYS)):
                if day < today and day not in values:
                    values[day] = MachineValue(
                        day=day, equity=equity, cash=None, source="history", recorded_at=now
                    )
                    db.add(values[day])
                    added += 1
        except BrokerError as exc:
            notes.append(f"no portfolio history: {exc}")
        fund = cfg.machine.cash_fund
        if prices is None:
            notes.append("no price source for SPY and T-bills")
        else:
            closes: dict[str, dict[date, float]] | None = None
            try:
                closes = daily_closes(prices, ["SPY", fund], min(values, default=today), now)
                for day, value in values.items():
                    value.spy = closes["SPY"].get(day, value.spy)
                    value.tbills = closes[fund].get(day, value.tbills)
            except Exception as exc:  # the values still count without the comparison
                notes.append(f"SPY and T-bills not updated: {type(exc).__name__}: {exc}"[:200])
            if closes is not None:
                try:
                    plain = daily_closes(
                        prices, [fund], min(values, default=today), now, adjustment="raw"
                    )
                    credited = credit_payouts(db, fund, payouts(closes[fund], plain[fund]), now)
                except Exception as exc:  # the raw value still counts without them
                    notes.append(f"{fund} payouts not updated: {type(exc).__name__}: {exc}"[:200])
        db.commit()
    summary = f"value ${float(account.equity):,.0f}; {orders} machine orders checked" + (
        f"; {added} earlier days filled in" if added else "") + (
        f"; {credited} {cfg.machine.cash_fund} payouts credited" if credited else "") + (
        f" ({'; '.join(notes)})" if notes else "")  # fmt: skip
    return {"value": round(float(account.equity), 2), "orders": orders, "backfilled": added, "notes": notes,
            "payouts": credited, "summary": summary}  # fmt: skip


__all__ = ["CLIENT_PREFIX", "NotReady", "credit_payouts", "daily_closes", "machine_start", "note_failures",
           "payouts", "placed", "record", "refused", "sync_orders", "with_payouts"]  # fmt: skip
