"""System D's live record as plain text (`papertrader d summary`): what the app's /d page shows,
for a terminal or for the weekly research run to read. Read-only, from D's own tables, and it
prints no keys or account numbers beyond the paper account's value."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from papertrader.d.helper import circle_test, records
from papertrader.web.desk import desk_overview

RECENT_ORDERS = 10


def _pct(x: float | None) -> str:
    return "-" if x is None else f"{x:+.2%}"


def _rec(rec: dict[str, Any]) -> str:
    if not rec.get("n"):
        return "none yet"
    expected = rec.get("expected_r")
    told = "" if expected is None or expected != expected else f", backtest said {expected:+.2f}R"
    return (f"{rec['n']} calls, won {rec['win']:.0%}, average {rec['avg_r']:+.2f}R, "
            f"total {rec['total_r']:+.1f}R{told}")  # fmt: skip


def summary_text(view: Any, now: datetime) -> str:
    """Everything a weekly look at D needs, in one plain-text page."""
    o = desk_overview(view, now)
    with view.sessions() as db:
        split = records(db)
        circles = circle_test(db)
    out = [f"System D on {o['today']} (New York)"]

    v = o["value"]
    out.append("\nThe machine (paper account)")
    if v is None:
        out.append("  no trade yet")
    elif "total" not in v:
        out.append(f"  started {v['start']}; not enough closing values yet")
    else:
        out.append(f"  since {v['start']} ({v['days']} days, to {v['as_of']}): {_pct(v['total'])}, "
                   f"SPY {_pct(v['spy'])}, vs SPY {_pct(v['vs_spy'])}, T-bills {_pct(v['tbills'])}, "
                   f"deepest fall {v['drawdown']:.1%}")  # fmt: skip
        out.append(f"  value ${v['value']:,.0f}")
        paid = v.get("paid")
        if paid:
            out.append(f"  with the T-bill fund's {paid['count']} payouts added back (${paid['amount']:,.0f} the paper "
                       f"account never received): {_pct(paid['total'])}, vs SPY {_pct(paid['vs_spy'])}, "
                       f"vs T-bills {_pct(paid['vs_tbills'])}")  # fmt: skip
        else:
            out.append("  T-bill fund payouts added back: none yet")
    acc = o["account"]
    if acc:
        out.append(f"  live: ${acc['equity']:,.0f}, today {_pct(acc['day'])}"
                   f"{'' if acc['fresh'] else ' (not fresh)'}")  # fmt: skip
    plan = o["plan"]
    if plan:
        held = ", ".join(f"{t['label']} {t['share']:.0%}" for t in plan["targets"])
        alarms = f"; alarms: {', '.join(plan['alarms'])}" if plan["alarms"] else ""
        out.append(f"  latest plan {plan['trade_day']} ({plan['status']}): {held}; "
                   f"risk level {plan['level']:.2f}{alarms}")  # fmt: skip
    trades = o["trades"]
    rows = trades["rows"]
    bad = sum(r["kind"] == "bad" for r in rows)
    out.append(
        f"  orders: {trades['total']} in all; of the newest {len(rows)}, {bad} refused or rejected"
    )
    for r in rows[:RECENT_ORDERS]:
        price = f" at {r['price']:,.2f}" if r["price"] else ""
        note = f" ({r['note']})" if r["note"] else ""
        out.append(
            f"    {r['day']} {r['side']} {r['qty']:g} {r['symbol']}{price}: {r['status']}{note}"
        )

    h = o["helper"]
    out.append(
        f"\nThe day-trading helper ({'on' if h['on'] else 'off'}; last call {h['last_day'] or '-'})"
    )
    out.append(f"  every scored call: {_rec(h['record'])}")
    out.append(f"  sent: {_rec(split['called'])}")
    out.append(f"  held back by a rule: {_rec(split['held'])}")
    for rule, rec in split["by_rule"].items():
        out.append(f"    {rule}: {_rec(rec)}")
    out.append(f"  Claude said take: {_rec(split['take'])}")
    out.append(f"  Claude said skip: {_rec(split['skip'])}")
    out.append(f"  green circles: {circles.line()}")

    fetched = o["data_at"].strftime("%a %d %b %H:%M") if o["data_at"] else "-"
    out.append(f"\nData plant (newest fetch {fetched}; {o['data_failed']} parts failed)")
    for d in o["data"]:
        out.append(
            f"  {d['dataset']}: {d['parts']} parts, {d['failed']} failed, up to {d['last_day'] or '-'}"
        )

    out.append(f"\nJobs ({o['jobs_failed']} failed on their last run)")
    for j in o["jobs"]:
        when = j["when"].strftime("%a %d %b %H:%M") if j["when"] else "never"
        error = f": {j['error']}" if j["status"] == "failed" and j["error"] else ""
        out.append(f"  {j['label']}: {j['status'] or 'not run yet'}, {when}{error}")
    return "\n".join(out)


__all__ = ["summary_text"]
