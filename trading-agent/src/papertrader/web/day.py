"""The "Day trade" page: the day-trading helper's calls (papertrader.d.helper), read-only."""

from __future__ import annotations

import math
from datetime import datetime, time
from typing import Any

from sqlalchemy import func, select

from papertrader.d.events import NAMES as EVENT_NAMES
from papertrader.d.events import events_on, known_until
from papertrader.d.features import ny_time
from papertrader.d.helper import NAMES, avanza_steps, circle_test, describe, record, records
from papertrader.d.models import CallHold, CallReview, DayCall, HelperDay
from papertrader.d.review import PURPOSE
from papertrader.db.models import ApiUsage
from papertrader.ingest.timeutil import NEW_YORK, at_new_york, new_york_date

GRADE_CLASS = {"HIGH": "ok", "MEDIUM": "warn", "LOW": "bad", "UNKNOWN": "bad"}
RULES = {
    "day_stop": "day stop",
    "calendar": "news calendar",
    "spread": "wide spread",
    "halt": "halt",
}


def _num(x: Any) -> float | None:
    return float(x) if isinstance(x, int | float) and not math.isnan(float(x)) else None


def _call(c: DayCall, cfg: Any, hold: CallHold | None = None,
          review: CallReview | None = None) -> dict[str, Any]:  # fmt: skip
    plan, o, side = describe(c, cfg), c.odds or {}, int(c.signal["side"])
    out = c.outcome or {}
    size = o.get("size") or {}
    return {
        "at": f"{ny_time(int(c.signal['m']) + 1):%H:%M}", "symbol": c.symbol, "setup": NAMES.get(c.setup, c.setup),
        "action": "BUY" if side == 1 else "SHORT", "how": plan["how"], "entry": plan["entry"], "stop": plan["stop"],
        "target": plan["target"], "by": plan["by"], "out": plan["out"], "exit": plan["exit"], "grade": o.get("grade", "UNKNOWN"),
        "grade_class": GRADE_CLASS.get(o.get("grade", "UNKNOWN"), "bad"), "win": _num(o.get("win")),
        "win_lo": _num(o.get("win_lo")), "win_hi": _num(o.get("win_hi")), "n": o.get("n"),
        "avg_r": _num(o.get("avg_r")), "late_r": _num(o.get("late_r")), "avanza_r": _num(o.get("avanza_r")),
        "shares": size.get("shares", 0), "position_sek": _num(size.get("position_sek")), "verdict": o.get("verdict", ""),
        "alerted": c.alerted, "app_only": c.setup not in cfg.helper.telegram_setups, "status": c.status, "r": _num(out.get("r")), "r_avanza": _num(out.get("avanza_r")),
        "reason": out.get("reason"),
        "held": RULES.get(hold.rule, hold.rule) if hold else None, "held_why": hold.why if hold else None,
        "steps": [] if hold else avanza_steps(c, cfg),
        "ai": None if review is None else {"verdict": review.verdict, "confidence": review.confidence,
                                           "news": review.news, "why": review.why, "risk": review.risk,
                                           "error": review.error},
    }  # fmt: skip


def _clean(rec: dict[str, Any]) -> dict[str, Any]:
    return {k: _num(v) if isinstance(v, float) else v for k, v in rec.items()}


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
        ids = [c.id for c in calls]
        holds = {
            h.call_id: h for h in db.scalars(select(CallHold).where(CallHold.call_id.in_(ids)))
        }
        reviews = {
            r.call_id: r for r in db.scalars(select(CallReview).where(CallReview.call_id.in_(ids)))
        }
        rows = [_call(c, cfg, holds.get(c.id), reviews.get(c.id)) for c in calls]
        overall = _clean(record(db))
        split = records(db)
        circles = circle_test(db)
        month = at_new_york(now.astimezone(NEW_YORK).date().replace(day=1), time(0))
        spent = db.scalar(select(func.coalesce(func.sum(ApiUsage.cost_usd), 0.0)).where(
            ApiUsage.purpose == PURPOSE, ApiUsage.ts >= month))  # fmt: skip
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
        "rules": cfg.helper.rules, "events": [EVENT_NAMES[k] for k in events_on(day)], "events_until": known_until(),
        "split": {k: _clean(v) for k, v in split.items() if k != "by_rule"},
        "by_rule": [{"rule": RULES.get(k, k), **_clean(v)} for k, v in split["by_rule"].items()],
        "ai": cfg.helper.ai, "ai_spent": float(spent or 0.0), "circles": circles,
    }  # fmt: skip
