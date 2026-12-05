"""The scheduled US releases that move the whole market, for the helper's calendar rule.

* ``cpi``: the Consumer Price Index (BLS), 08:30 New York.
* ``jobs``: the Employment Situation report (BLS), 08:30 New York.
* ``fed``: the Fed's rate decision (FOMC statement), 14:00 New York, press conference 14:30.

Dates as published on the BLS release schedules and the Fed's FOMC calendar (revised
12 Nov 2026), collected 5 Dec 2026. The Fed calls its calendar tentative and the BLS has
moved dates before (the 2025 shutdown), so check both each December and add the next
year here. Not listed: the August 2027 jobs report (its date was not confirmed) and the
Fed's 26-27 Oct 2027 meeting (strategy only, no decision).
"""

from __future__ import annotations

from datetime import date

EVENTS: dict[str, tuple[str, ...]] = {
    "cpi": (
        "2026-12-10", "2027-01-13", "2027-02-11", "2027-03-10", "2027-04-13", "2027-05-12",
        "2027-06-10", "2027-07-14", "2027-08-11", "2027-09-14", "2027-10-14", "2027-11-10",
        "2027-12-10",
    ),
    "jobs": (
        "2026-12-04", "2027-01-08", "2027-02-05", "2027-03-05", "2027-04-02", "2027-05-07",
        "2027-06-04", "2027-07-02", "2027-08-06", "2027-10-08", "2027-11-05", "2027-12-03",
    ),
    "fed": (
        "2026-12-09", "2027-01-27", "2027-03-17", "2027-04-28", "2027-06-09", "2027-07-28",
        "2027-09-15", "2027-11-17",
    ),
}  # fmt: skip

NAMES = {"cpi": "inflation (CPI) day", "jobs": "jobs-report day", "fed": "Fed decision day"}

_BY_DAY: dict[date, tuple[str, ...]] = {}
for _kind, _days in EVENTS.items():
    for _day in _days:
        _d = date.fromisoformat(_day)
        _BY_DAY[_d] = (*_BY_DAY.get(_d, ()), _kind)


def events_on(day: date) -> tuple[str, ...]:
    """The releases scheduled for `day` (empty on an ordinary day)."""
    return _BY_DAY.get(day, ())


def known_until() -> date:
    """The last day the calendar knows about: after it, the calendar rule has no dates."""
    return max(_BY_DAY)


__all__ = ["EVENTS", "NAMES", "events_on", "known_until"]
