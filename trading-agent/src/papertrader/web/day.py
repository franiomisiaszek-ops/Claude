"""The "Day trade" page: the day-trading helper's calls (papertrader.d.helper), read-only."""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any

from sqlalchemy import func, select

from papertrader.d.features import ny_time
from papertrader.d.helper import NAMES, describe, record
from papertrader.d.models import DayCall, HelperDay
from papertrader.ingest.timeutil import new_york_date

GRADE_CLASS = {"HIGH": "ok", "MEDIUM": "warn", "LOW": "bad", "UNKNOWN": "bad"}


def _num(x: Any) -> float | None:
    return float(x) if isinstance(x, int | float) and not math.isnan(float(x)) else None


def _call(c: DayCall, cfg: Any) -> dict[str, Any]:
    plan, o, side = describe(c, cfg), c.odds or {}, int(c.signal["side"])
    out = c.outcome or {}
    size = o.get("size") or {}
    return {
        "at": f"{ny_time(int(c.signal['m']) + 1):%H:%M}", "symbol": c.symbol, "setup": NAMES.get(c.setup, c.setup),
        "action": "BUY" if side == 1 else "SHORT", "how": plan["how"], "entry": plan["entry"], "stop": plan["stop"],
        "target": plan["target"], "by": plan["by"], "exit": plan["exit"], "grade": o.get("grade", "UNKNOWN"),
        "grade_class": GRADE_CLASS.get(o.get("grade", "UNKNOWN"), "bad"), "win": _num(o.get("win")),
        "win_lo": _num(o.get("win_lo")), "win_hi": _num(o.get("win_hi")), "n": o.get("n"),
        "avg_r": _num(o.get("avg_r")), "late_r": _num(o.get("late_r")), "avanza_r": _num(o.get("avanza_r")),
        "shares": size.get("shares", 0), "position_sek": _num(size.get("position_sek")), "verdict": o.get("verdict", ""),
        "alerted": c.alerted, "status": c.status, "r": _num(out.get("r")), "r_avanza": _num(out.get("avanza_r")),
        "reason": out.get("reason"),
    }  # fmt: skip


def day_desk(view: Any, now: datetime) -> dict[str, Any]:
    """Today's calls (or the latest day's), the stocks in play, the live record and the odds."""
    cfg = view.config.desk
    with view.sessions() as db:
        latest = db.scalar(select(func.max(HelperDay.day)))
        today = new_york_date(now)
        day = today if latest is None or latest < today else latest
        helper_day = db.scalars(select(HelperDay).where(HelperDay.day == day)).first()
        calls = db.scalars(
            select(DayCall).where(DayCall.day == day).order_by(DayCall.id.desc())
        ).all()
        rows = [_call(c, cfg) for c in calls]
        overall = {k: _num(v) if isinstance(v, float) else v for k, v in record(db).items()}
        setups = sorted(
            {
                c
                for (c,) in db.execute(
                    select(DayCall.setup).where(DayCall.status == "scored")
                ).all()
            }
        )
        by_setup = [
            {
                "setup": NAMES.get(s, s),
                **{k: _num(v) if isinstance(v, float) else v for k, v in record(db, s).items()},
            }
            for s in setups
        ]
    odds = sorted(
        (o for o in (helper_day.odds if helper_day else []) if o.get("side") != 0),
        key=lambda o: (o["setup"], -o["side"]),
    )
    return {
        "day": day, "is_today": day == today, "in_play": helper_day.in_play if helper_day else [],
        "calls": rows, "record": overall, "by_setup": by_setup,
        "odds": [{**o, "name": NAMES.get(o["setup"], o["setup"]), "dir": "long" if o["side"] == 1 else "short"}
                 for o in odds],
        "capital": cfg.avanza.capital_sek, "risk": cfg.helper.risk_per_trade, "late": cfg.research.copy_delay,
        "enabled": cfg.helper.enabled,
    }  # fmt: skip
