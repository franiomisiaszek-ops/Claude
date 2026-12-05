"""The helper's trader rules (papertrader.d.rules) and Claude's second opinion
(papertrader.d.review), without the network."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import polars as pl
import pytest

from papertrader.config import DeskConfig, HelperAI, HelperRules
from papertrader.d import helper as H
from papertrader.d import rules as R
from papertrader.d.backtest import plan_of
from papertrader.d.events import EVENTS, events_on, known_until
from papertrader.d.exits import Bars, simulate
from papertrader.d.features import ny_time
from papertrader.d.helper import size_for
from papertrader.d.models import DayCall
from papertrader.d.review import ClaudeReviewer, SecondOpinion, brief, opinion_line
from papertrader.ingest.timeutil import at_new_york
from papertrader.llm.client import LLMError, LLMResult
from papertrader.llm.pricing import Usage

DAY = date(2026, 12, 14)  # an ordinary Monday


def signal(m: int = 5, side: int = 1, stop: float = 99.0) -> dict[str, Any]:
    return {"symbol": "X", "setup": "orb15", "m": m, "side": side, "entry": "next", "level": None,
            "stop": stop, "stop_atr": None, "target": None, "target_r": 2.0, "profile": "TARGET",
            "end_m": 388, "ref": 100.0}  # fmt: skip


def bars(closes: list[float]) -> Bars:
    opens = [closes[0], *closes[:-1]]
    highs = [max(o, c) + 0.01 for o, c in zip(opens, closes, strict=True)]
    lows = [min(o, c) - 0.01 for o, c in zip(opens, closes, strict=True)]
    return Bars(list(range(len(closes))), opens, highs, lows, closes)


FALLING = [100.0] * 7 + [99.5, 99.0, 98.5, 98.0] + [98.0] * 10  # stopped out at bar 8
RISING = [100.0] * 7 + [100.5, 101.0, 101.5, 102.0, 102.5] + [102.5] * 9  # target at bar 11
DRIFT = [100.0] * 7 + [100.2, 100.4, 100.3, 100.5] + [100.6] * 10  # still open


def call(i: int, symbol: str) -> DayCall:
    return DayCall(
        id=i, day=DAY, symbol=symbol, setup="orb15", signal=signal(), atr=1.0, adv=5e8, odds={}
    )


# --------------------------------------------------------------------------- the calendar


def test_the_release_calendar() -> None:
    rules = HelperRules()
    assert events_on(date(2026, 12, 10)) == ("cpi",) and events_on(DAY) == ()
    assert known_until() >= date(2027, 12, 1)
    assert all(date.fromisoformat(d).weekday() < 5 for days in EVENTS.values() for d in days)
    cpi = date(2026, 12, 10)
    held = R.calendar_hold(cpi, 28, rules)  # the call would come at 09:59
    assert held is not None and held.rule == "calendar" and "before 10:00" in held.why
    assert R.calendar_hold(cpi, 29, rules) is None  # 10:00
    fed = date(2026, 12, 9)
    assert R.calendar_hold(fed, 238, rules) is None  # 13:29
    held = R.calendar_hold(fed, 239, rules)  # 13:30
    assert held is not None and "Fed decision day" in held.why
    assert R.calendar_hold(DAY, 0, rules) is None


def test_the_spread_and_halt_checks() -> None:
    rules = HelperRules()
    wide = R.spread_hold((10.00, 10.10), 0.30, rules)
    assert wide is not None and wide.rule == "spread" and "0.33R" in wide.why
    assert R.spread_hold((10.00, 10.05), 0.30, rules) is None  # 0.17R
    assert R.spread_hold((0.0, 10.10), 0.30, rules) is None  # no bid: cannot judge
    assert R.spread_hold((9.00, 10.00), 0.30, rules) is None  # 10% wide: IEX's thin book
    assert R.spread_hold(None, 0.30, rules) is None
    busy = [*range(60), *range(66, 80)]  # no trades from bar 60 to 65
    halt = R.halt_hold(busy, 75, rules)
    assert halt is not None and halt.rule == "halt" and "10:30-10:35" in halt.why
    assert R.halt_hold(busy, 95, rules) is None  # resumed long before the signal
    assert R.halt_hold(list(range(0, 80, 10)), 70, rules) is None  # a quiet stock


def test_the_day_stop() -> None:
    cfg = DeskConfig()
    live = {
        "A": bars(FALLING),
        "B": bars(FALLING),
        "C": bars(FALLING),
        "W": bars(RISING),
        "O": bars(DRIFT),
    }
    assert R.live_r(call(1, "O"), live["O"], cfg, 388) is None  # still running
    exit_m, r = R.live_r(call(1, "A"), live["A"], cfg, 388) or (0, 0.0)
    assert exit_m == 8 and r < -1.0  # a full stop plus costs
    stop = R.day_stop([call(1, "A"), call(2, "B"), call(3, "C"), call(4, "O")], live, cfg, 388)
    assert stop is not None and stop.m == 8 and "3 losing calls in a row" in stop.why
    assert (
        R.day_stop([call(1, "A"), call(2, "W"), call(3, "B"), call(4, "O")], live, cfg, 388) is None
    )
    strict = cfg.model_copy(
        update={
            "helper": cfg.helper.model_copy(
                update={"rules": HelperRules(losses_in_a_row=10, daily_loss=0.01)}
            )
        }
    )  # 1% at 0.5% a call: -2R
    stop = R.day_stop([call(1, "A"), call(2, "B")], live, strict, 388)
    assert stop is not None and "lost" in stop.why


# --------------------------------------------------------------------------- time to sell


def upto(b: Bars, m: int) -> Bars:
    """The live bars as the helper sees them after bar `m` closes."""
    k = b.m.index(m) + 1
    return Bars(b.m[:k], b.open[:k], b.high[:k], b.low[:k], b.close[:k])


def sent(symbol: str, profile: str = "TARGET", side: int = 1, end_m: int = 388) -> DayCall:
    c = call(1, symbol)
    c.signal = {**signal(side=side, stop=99.0 if side == 1 else 101.0), "symbol": symbol,
                "profile": profile, "end_m": end_m}  # fmt: skip
    c.odds = {"size": size_for(100.0, 99.0, DeskConfig())}  # 5 shares at 1% risk
    return c


def test_time_to_sell_messages() -> None:
    cfg = DeskConfig()

    def told(c: DayCall, closes: list[float], m_now: int) -> dict[str, str]:
        live = {c.symbol: upto(bars(closes), m_now)}
        return {k.rsplit(":", 1)[1]: t for k, t in H.exit_messages([c], live, cfg, 388, m_now)}

    # the target: once, while fresh
    plan = plan_of(sent("W").signal, 1.0, 388, cfg.research)
    hit = (simulate(bars(RISING), plan) or pytest.fail("no trade")).exit_m
    target = told(sent("W"), RISING, hit)
    assert list(target) == ["target"] and target["target"].startswith(
        f"SELL W ({_se(hit)}): it reached the target"
    )
    assert "delete the stop loss, then sell 5 (limit $101.90)" in target["target"]
    assert told(sent("W"), RISING, hit - 1) == {}  # not there yet
    assert told(sent("W"), RISING, hit + 5) == {}  # seen too late: not sent
    # PRO: half at +1R, the rest at the target
    pro = sent("P", "PRO")
    trade = simulate(bars(RISING), plan_of(pro.signal, 1.0, 388, cfg.research)) or pytest.fail(
        "no trade"
    )
    half_m = trade.exits[0].m
    first = told(pro, RISING, half_m)
    assert "SELL HALF P" in first["half"] and "sell 2 (limit $100.90)" in first["half"]
    assert "new stop loss on the other 3 at your buy price (about $100.00)" in first["half"]
    assert "sell 3 (limit" in told(pro, RISING, trade.exit_m)["target"]
    # the stop: a check that Avanza's stop loss sold
    assert "hit the stop, $99.00" in told(sent("L"), FALLING, 8)["stop"]
    # the time stop: a reminder in its last minutes, not before
    timed = sent("T", "TIMED", end_m=20)
    assert told(timed, DRIFT, 14) == {}
    late = told(timed, DRIFT, 17)["time"]
    assert late.startswith("TIME TO SELL T: out by 15:50 at the latest") and "last $100.60" in late
    # no Avanza steps, no messages: a short, or a share too dear for the risk
    assert told(sent("S", side=-1), FALLING, 8) == {}
    dear = sent("D")
    dear.odds = {"size": {"shares": 0}}
    assert told(dear, RISING, hit) == {}


def _se(m: int) -> str:
    return f"{at_new_york(DAY, ny_time(m)).astimezone(ZoneInfo('Europe/Stockholm')):%H:%M}"


# --------------------------------------------------------------------------- the opinion


def frame() -> pl.DataFrame:
    ts = [datetime(2026, 12, 14, 14, 30 + i, tzinfo=UTC) for i in range(12)]
    close = [100.0 + i * 0.1 for i in range(11)] + [999.99]  # the last bar is after the signal
    return pl.DataFrame({
        "symbol": ["X"] * 12, "m": list(range(12)), "ts": ts, "open": close, "high": close, "low": close,
        "close": close, "volume": [1000.0] * 12, "day_open": [100.0] * 12, "vwap": [100.4] * 12,
        "hod": close, "lod": [100.0] * 12, "ema20": close, "prev_close": [95.0] * 12,
        "prev_high": [96.0] * 12, "prev_low": [94.0] * 12, "atr": [3.0] * 12, "gap": [0.0526] * 12,
        "pre_high": [99.0] * 12, "pre_low": [96.5] * 12, "spy_ret": [0.004] * 12,
    })  # fmt: skip


def test_the_brief_shows_only_what_was_known() -> None:
    cfg = DeskConfig()
    c = DayCall(day=DAY, symbol="X", setup="gap_go", signal=signal(m=10), atr=3.0, adv=5e8,
                odds={"n": 1355, "win": 0.48, "avg_r": 0.02, "grade": "LOW", "verdict": "no proven edge"})  # fmt: skip
    plan = {"entry": 101.0, "stop": 99.0, "target": 105.0, "risk": 2.0, "by": "15:58", "out": "15:58", "how": "now",
            "exit": "out at the target"}  # fmt: skip
    news = pl.DataFrame({
        "symbol": ["X", "X", "Y"],
        "created_at": [datetime(2026, 12, 14, 13, 5, tzinfo=UTC), datetime(2026, 12, 14, 15, 0, tzinfo=UTC),
                       datetime(2026, 12, 14, 13, 0, tzinfo=UTC)],
        "headline": ["X wins a big contract", "X prices a stock offering", "Y news"],
    })  # fmt: skip
    text = brief(c, plan, frame(), news, 4.2, cfg, DAY)
    assert (
        "CALL: X BUY (long), pattern 'gap_go', at 09:41" in text and "target $105.00 (2.0R)" in text
    )
    assert (
        "won 48% of 1,355" in text
        and "gap +5.3%" in text
        and "4.2x" in text
        and "SPY +0.40%" in text
    )
    assert "08:05 X wins a big contract" in text  # before the signal
    assert "offering" not in text and "Y news" not in text  # later, or another stock
    assert "999.99" not in text  # never a bar after the signal


class Fake:
    def __init__(self, mode: str) -> None:
        self.mode = mode

    async def structured(self, **kwargs: Any) -> LLMResult[SecondOpinion]:
        if self.mode == "error":
            raise LLMError("Claude declined the request (cyber)")
        if self.mode == "slow":
            await asyncio.sleep(10)
        out = SecondOpinion(verdict="skip", confidence="medium", news="against",
                            why="It is fading under VWAP.", risk="A squeeze above the high.")  # fmt: skip
        return LLMResult(out, kwargs["model"], Usage(1000, 200), 0.008, "req")


def test_claudes_second_opinion() -> None:
    ai = HelperAI()
    ok = ClaudeReviewer(lambda: Fake("ok"), ai).review([(1, "brief one"), (2, "brief two")])  # type: ignore[arg-type,return-value]
    assert set(ok) == {1, 2} and ok[1].verdict == "skip" and ok[1].cost_usd == pytest.approx(0.008)
    line = opinion_line(ok[1])
    assert line is not None and "SKIP, medium confidence" in line and "News against" in line
    bad = ClaudeReviewer(lambda: Fake("error"), ai).review([(3, "brief")])  # type: ignore[arg-type,return-value]
    assert bad[3].verdict == "none" and "declined" in (bad[3].error or "")
    late = ClaudeReviewer(lambda: Fake("slow"), ai.model_copy(update={"timeout_seconds": 0}),  # type: ignore[arg-type,return-value]
                          grace=0.1).review([(4, "brief")])  # fmt: skip
    assert late[4].verdict == "none" and late[4].error == "no answer in time"
    assert ClaudeReviewer(lambda: Fake("ok"), ai).review([]) == {}  # type: ignore[arg-type,return-value]
    assert opinion_line(None) is None
