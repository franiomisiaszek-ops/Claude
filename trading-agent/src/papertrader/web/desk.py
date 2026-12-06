"""System D's own section of the app (/d): the machine's plan and orders, the paper account,
the day-trading helper's live record, the data plant and D's jobs. Read-only, like every page."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import case, func, select

from papertrader.d.helper import record
from papertrader.d.models import CallHold, DataPart, DayCall, MachinePlan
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
    "d_helper": "Day helper",
    "d_helper_score": "Score the calls",
}
PLAN_LOG = 12  # plans in the log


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


def desk_overview(view: Any, now: datetime) -> dict[str, Any]:
    """Everything on D's front page, from D's own tables."""
    cfg = view.config.desk
    today = new_york_date(now)
    with view.sessions() as db:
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
                   "held": len(held), "last_day": last_call, "record": rec},
        "data": data, "data_at": newest.astimezone(NEW_YORK) if newest else None,
        "data_failed": sum(row["failed"] for row in data),
        "jobs": jobs, "jobs_failed": sum(j["status"] == "failed" for j in jobs),
        "machine": cfg.machine, "today": today,
    }  # fmt: skip


__all__ = ["desk_overview", "label"]
