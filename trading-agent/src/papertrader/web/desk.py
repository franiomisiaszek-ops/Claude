"""System D's own section of the app (/d): the paper account's value over time against SPY
and T-bills, the machine's plan and every order it placed, the day-trading helper's live
record (calls, not trades), the data plant and D's jobs. Read-only, like every page: the
history comes from D's own tables (papertrader.d.record), never from Alpaca directly."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import case, func, select

from papertrader.d.helper import record
from papertrader.d.models import (
    CallHold,
    DataPart,
    DayCall,
    MachineOrder,
    MachinePayout,
    MachinePlan,
    MachineValue,
)
from papertrader.d.record import machine_start, with_payouts
from papertrader.db.models import JobRun
from papertrader.ingest.timeutil import NEW_YORK, new_york_date
from papertrader.scheduler.jobs import BY_NAME, specs_for
from papertrader.web import live as live_mod

COINS = {"BTC/USD": "Bitcoin", "ETH/USD": "Ether", "BTCUSD": "Bitcoin", "ETHUSD": "Ether"}
VOL_STATE = {-1: "short volatility", 1: "long volatility", 0: "out, in T-bills"}
JOBS = {
    "d_data": "Nightly data",
    "d_plan": "Machine plan",
    "d_trade": "Machine orders",
    "d_record": "Daily record",
    "d_helper": "Day helper",
    "d_helper_score": "Score the calls",
}
PLAN_LOG = 12  # plans in the log
RANGES = {
    "1m": ("1M", 31),
    "3m": ("3M", 92),
    "all": ("All", None),
}  # chart buttons: label, days shown
ORDERS_PAGE = 50  # orders per page of the trade history
FILLED = {"filled"}
BAD = {"rejected", "refused"}


def label(symbol: str, cfg: Any) -> str:
    """What a holding is, in words."""
    m = cfg.machine
    names = {m.cash_fund: "T-bills", m.short_vol_fund: "short volatility",
             m.long_vol_fund: "long volatility", **COINS}  # fmt: skip
    return names.get(symbol, symbol)


def _plan(p: MachinePlan, cfg: Any) -> dict[str, Any]:
    details = p.details or {}
    targets = sorted((p.targets or {}).items(), key=lambda kv: -kv[1])
    vol = details.get("vol")
    alarms = [n for n, a in (details.get("alarms") or {}).items() if a]
    return {
        "trade_day": p.trade_day, "made_at": p.made_at.astimezone(NEW_YORK), "status": p.status,
        "targets": [{"symbol": s, "label": label(s, cfg), "share": float(w)} for s, w in targets],
        "invested": sum(float(w) for s, w in targets if s != cfg.machine.cash_fund),
        "level": float(details.get("level", 1.0)), "alarms": alarms,
        "sleeves": [{"name": n, "weight": float(w)} for n, w in sorted((details.get("sleeves") or {}).items())],
        "vol": None if not vol else {**vol, "what": VOL_STATE.get(int(vol.get("state", 0)), "?")},
        "crypto": [{"coin": c, "held": float(v.get("held", 0.0)), "close_day": v.get("close_day")}
                   for c, v in sorted((details.get("crypto") or {}).items())],
        "data_day": (details.get("data") or {}).get("daily"),
        "orders": list(p.orders or []), "note": p.note,
    }  # fmt: skip


def _account(view: Any, cfg: Any, now: datetime) -> dict[str, Any] | None:
    snap = live_mod.read(view.sessions)
    if snap.at is None or snap.equity is None:
        return None
    rows = []
    for pos in sorted(snap.positions.values(), key=lambda p: -abs(p.qty * p.price)):
        value = pos.qty * pos.price
        rows.append({"symbol": pos.symbol, "label": label(pos.symbol, cfg), "value": value,
                     "share": value / snap.equity if snap.equity else None, "pnl": pos.pnl_usd,
                     "pnl_pct": pos.pnl_pct})  # fmt: skip
    return {"equity": snap.equity, "day": snap.day_change_pct, "cash": snap.cash, "positions": rows,
            "at": snap.at.astimezone(NEW_YORK), "fresh": snap.fresh(now)}  # fmt: skip


def drawdown(values: list[float]) -> float:
    """The deepest fall from a peak, as a negative fraction (0 when it never fell)."""
    peak, worst = 0.0, 0.0
    for v in values:
        peak = max(peak, v)
        if peak > 0:
            worst = min(worst, v / peak - 1)
    return worst


def rebased(rows: list[MachineValue], field: str, base: float) -> list[tuple[str, float]]:
    """A comparison line in dollars, starting at D's value on the first day it has a price."""
    first = next((r for r in rows if getattr(r, field)), None)
    if first is None:
        return []
    start, scale = float(getattr(first, field)), base * (first.equity / rows[0].equity)
    return [(r.day.isoformat(), round(scale * float(getattr(r, field)) / start, 2))
            for r in rows if r.day >= first.day and getattr(r, field)]  # fmt: skip


def progress(db: Any, today: date, span: str) -> dict[str, Any] | None:
    """D's value since the machine's first trade, SPY and T-bills from the same start, and the
    headline numbers (always since the start; the chart shows `span`)."""
    start = machine_start(db)
    if start is None:
        return None
    rows = list(db.scalars(select(MachineValue).order_by(MachineValue.day)).all())
    before = [r for r in rows if r.day < start]
    series = before[-1:] + [r for r in rows if r.day >= start]  # the close before the first trade
    out: dict[str, Any] = {"start": start, "days": (today - start).days, "span": span,
                           "ranges": [(k, label) for k, (label, _) in RANGES.items()], "points": len(series)}  # fmt: skip
    if len(series) < 2:
        return out
    first, last = series[0], series[-1]
    total = last.equity / first.equity - 1
    spy = last.spy / first.spy - 1 if first.spy and last.spy else None
    out |= {"value": last.equity, "as_of": last.day, "total": total, "spy": spy,
            "vs_spy": total - spy if spy is not None else None,
            "tbills": last.tbills / first.tbills - 1 if first.tbills and last.tbills else None,
            "drawdown": drawdown([r.equity for r in series])}  # fmt: skip
    paid = list(db.scalars(select(MachinePayout).where(MachinePayout.day > first.day)
                           .order_by(MachinePayout.day)).all())  # fmt: skip
    if paid:
        values = with_payouts(series, paid)
        whole = values[-1] / values[0] - 1
        out["paid"] = {"total": whole, "vs_spy": whole - spy if spy is not None else None,
                       "vs_tbills": whole - out["tbills"] if out["tbills"] is not None else None,
                       "value": values[-1], "count": len(paid), "amount": sum(p.amount for p in paid)}  # fmt: skip
    days = RANGES.get(span, RANGES["all"])[1]
    shown = series
    if days is not None:
        cut = last.day - timedelta(days=days)
        k = next((i for i, r in enumerate(series) if r.day >= cut), 0)
        shown = series[max(0, k - 1) :]  # start from the close before the window
    base = shown[0].equity
    out |= {"up": shown[-1].equity >= base, "change": shown[-1].equity / base - 1,
            "lines": [("D", [(r.day.isoformat(), round(r.equity, 2)) for r in shown]),
                      ("SPY", rebased(shown, "spy", base)), ("T-bills", rebased(shown, "tbills", base))]}  # fmt: skip
    return out


def history(db: Any, cfg: Any, page: int) -> dict[str, Any]:
    """Every order the machine placed, newest first, ORDERS_PAGE at a time."""
    total = db.scalar(select(func.count()).select_from(MachineOrder)) or 0
    pages = max(1, -(-total // ORDERS_PAGE))
    page = min(max(1, page), pages)
    rows = db.scalars(select(MachineOrder).order_by(MachineOrder.trade_day.desc(), MachineOrder.id.desc())
                      .offset((page - 1) * ORDERS_PAGE).limit(ORDERS_PAGE)).all()  # fmt: skip
    orders = []
    for o in rows:
        status = (o.status or "").lower()
        value = o.filled_qty * o.fill_price if o.fill_price and o.filled_qty else None
        orders.append({
            "day": o.trade_day, "side": o.side, "symbol": o.symbol, "label": label(o.symbol, cfg),
            "qty": o.qty, "filled": o.filled_qty, "price": o.fill_price, "value": value,
            "status": status.replace("_", " "), "note": o.note,
            "kind": "ok" if status in FILLED else "bad" if status in BAD else "warn" if status == "partially_filled" else "",
        })  # fmt: skip
    return {"rows": orders, "page": page, "pages": pages, "total": total,
            "first": (page - 1) * ORDERS_PAGE + 1, "last": (page - 1) * ORDERS_PAGE + len(orders)}  # fmt: skip


def helper_curve(db: Any) -> list[tuple[str, float]]:
    """The helper's live result in R, added up day by day (every scored call, as in its record)."""
    by_day: dict[date, float] = {}
    for call in db.scalars(
        select(DayCall).where(DayCall.status == "scored").order_by(DayCall.day)
    ).all():
        if call.outcome and call.outcome.get("r") is not None:
            by_day[call.day] = by_day.get(call.day, 0.0) + float(call.outcome["r"])
    total, out = 0.0, []
    for day in sorted(by_day):
        total += by_day[day]
        out.append((day.isoformat(), round(total, 2)))
    return out


def desk_overview(view: Any, now: datetime, *, span: str = "all", page: int = 1) -> dict[str, Any]:
    """Everything on D's front page, from D's own tables."""
    cfg = view.config.desk
    today = new_york_date(now)
    with view.sessions() as db:
        value = progress(db, today, span if span in RANGES else "all")
        trades = history(db, cfg, page)
        curve = helper_curve(db)
        plans = db.scalars(
            select(MachinePlan).order_by(MachinePlan.trade_day.desc()).limit(PLAN_LOG)
        ).all()
        calls = db.scalars(select(DayCall).where(DayCall.day == today)).all()
        held = set(
            db.scalars(select(CallHold.call_id).where(CallHold.call_id.in_([c.id for c in calls])))
        )
        last_call = db.scalar(select(func.max(DayCall.day)))
        overall = record(db)
        failed = func.sum(case((DataPart.status == "failed", 1), else_=0))
        data = [
            {"dataset": name, "parts": parts, "failed": int(bad or 0), "last_day": last_day, "at": at}
            for name, parts, bad, last_day, at in db.execute(
                select(DataPart.dataset, func.count(), failed, func.max(DataPart.last_day),
                       func.max(DataPart.fetched_at)).group_by(DataPart.dataset).order_by(DataPart.dataset)
            ).all()
        ]  # fmt: skip
        jobs = []
        for spec in specs_for("D", view.config):
            run = db.scalars(select(JobRun).where(JobRun.job_name == spec.name)
                             .order_by(JobRun.scheduled_for.desc()).limit(1)).first()  # fmt: skip
            jobs.append({
                "name": spec.name, "label": JOBS.get(spec.name, spec.name), "what": BY_NAME[spec.name].title,
                "status": str(run.status) if run else None,
                "when": run.scheduled_for.astimezone(NEW_YORK) if run else None,
                "error": (run.error or "")[:160] if run else None,
            })  # fmt: skip
    newest = max((row["at"] for row in data if row["at"]), default=None)
    rec = {k: (None if isinstance(v, float) and v != v else v) for k, v in overall.items()}
    return {
        "plan": _plan(plans[0], cfg) if plans else None,
        "log": [_plan(p, cfg) for p in plans],
        "account": _account(view, cfg, now),
        "helper": {"on": cfg.helper.enabled, "today": len(calls), "sent": sum(c.alerted for c in calls),
                   "held": len(held), "last_day": last_call, "record": rec, "curve": curve},
        "value": value, "trades": trades,
        "data": data, "data_at": newest.astimezone(NEW_YORK) if newest else None,
        "data_failed": sum(row["failed"] for row in data),
        "jobs": jobs, "jobs_failed": sum(j["status"] == "failed" for j in jobs),
        "machine": cfg.machine, "today": today,
    }  # fmt: skip


__all__ = ["desk_overview", "drawdown", "helper_curve", "history", "label", "progress"]
