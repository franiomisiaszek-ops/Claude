"""System D's day-trading helper: honest odds, live calls minute by minute, the scoring."""

from __future__ import annotations

import math
from collections.abc import Iterator, Sequence
from datetime import date, datetime, time, timedelta
from pathlib import Path

import polars as pl
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from papertrader.config import DeskConfig
from papertrader.d import helper as H
from papertrader.d.backtest import TRADE_SCHEMA, plan_of, trade_minutes, window_of
from papertrader.d.exits import Bars, simulate
from papertrader.d.features import session
from papertrader.d.helper import (
    TAKE_MARK,
    CircleTest,
    NotReady,
    Odds,
    avanza_steps,
    call_text,
    choose,
    circle_test,
    how_sure,
    load_odds,
    record,
    records,
    run_minute,
    score_day,
    signals_now,
    size_for,
    today_context,
    wilson,
)
from papertrader.d.models import CallHold, CallReview, CircleCall, DayCall, DBase, HelperDay
from papertrader.d.review import Opinion
from papertrader.d.rules import Hold
from papertrader.d.store import Store
from papertrader.db import models as m
from papertrader.db.base import Base
from papertrader.db.session import make_session_factory
from papertrader.ingest.timeutil import at_new_york

from .synthetic import DAYS, build, desk

DAY = date(2024, 1, 31)
CLOSE = at_new_york(DAY, time(16, 0))
NEWS: dict[str, object] = {
    "symbol": pl.String,
    "created_at": pl.Datetime("us", "UTC"),
    "headline": pl.String,
}


class Feed:
    """The stored minute days, served as the live feed would: IEX volume (3% of the market)
    unless the full market is asked for, and never a bar after `end`."""

    def __init__(self, store: Store) -> None:
        self.store = store

    def bars(self, symbols: Sequence[str], start: datetime, end: datetime, *,
             full_market: bool = False) -> pl.DataFrame:  # fmt: skip
        day = start.astimezone(CLOSE.tzinfo).date()
        frame = self.store.read("full", day.isoformat()).filter(
            pl.col("symbol").is_in(list(symbols)) & (pl.col("ts") >= start) & (pl.col("ts") <= end)
        )
        return frame if full_market else frame.with_columns(pl.col("volume") * 0.03)

    def news(self, symbols: Sequence[str], start: datetime, end: datetime) -> pl.DataFrame:
        return pl.DataFrame(schema=NEWS)

    def quotes(self, symbols: Sequence[str]) -> dict[str, tuple[float, float]]:
        self.quoted = [*getattr(self, "quoted", []), *symbols]
        return {}  # no quote: the spread rule cannot judge


class Second:
    """Claude's second opinion, faked: take every call, remember what it read."""

    def __init__(self) -> None:
        self.briefs: list[tuple[int, str]] = []

    def review(self, briefs: Sequence[tuple[int, str]]) -> dict[int, Opinion]:
        self.briefs += briefs
        return {key: Opinion("take", "claude-opus-5-5", "high", "none", "Clean breakout.", "SPY rolls over.", 0.01, 3.0)
                for key, _ in briefs}  # fmt: skip


def trades(rows: list[tuple[str, int, int, str, float]]) -> pl.DataFrame:
    """Backtest trades from (setup, side, year, variant, r)."""
    out = [
        {"day": date(year, 3, 1), "year": year, "setup": setup, "symbol": "X", "variant": variant, "side": side,
         "signal_m": 20, "window": "trade", "entry_m": 21, "entry": 10.0, "exit_m": 50, "exit": 10.0,
         "reason": "time", "label": 0, "risk": 0.1, "r_gross": r + 0.05, "cost_r": 0.05, "r": r, "avanza_ok": True}
        for setup, side, year, variant, r in rows
    ]  # fmt: skip
    return pl.DataFrame(out, schema=TRADE_SCHEMA)


def coin(setup: str, side: int, n: int, wins: int, *, years: Sequence[int] = (2023,),
         late: float = 0.1, twin: float = -0.2) -> list[tuple[str, int, int, str, float]]:  # fmt: skip
    rows = [
        (setup, side, years[i % len(years)], "signal", 1.0 if i < wins else -1.0) for i in range(n)
    ]
    rows += [(setup, side, years[i % len(years)], "late3", late) for i in range(n)]
    rows += [(setup, side, years[i % len(years)], "random", twin) for i in range(n)]
    return rows


@pytest.fixture(scope="module")
def store(tmp_path_factory: pytest.TempPathFactory) -> Store:
    built = build(tmp_path_factory.mktemp("helper"))
    folder = built.root / "backtests"
    folder.mkdir()
    trades(coin("orb15", 1, 60, 27) + coin("orb15", -1, 60, 27) + coin("gap_fade", 1, 40, 22)
           + coin("gap_fade", -1, 40, 16)).write_parquet(folder / "20261201-1200-trades.parquet")  # fmt: skip
    return built


@pytest.fixture
def sessions(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    engine = create_engine(f"sqlite:///{tmp_path / 'd.db'}")
    Base.metadata.create_all(engine)
    DBase.metadata.create_all(engine)
    yield make_session_factory(engine)
    engine.dispose()


# --------------------------------------------------------------------------- the odds


def test_the_odds_come_from_the_newest_d2_backtest(tmp_path: Path) -> None:
    cfg = DeskConfig()
    eight = list(range(2016, 2025))
    trades(coin("orb5", 1, 50, 10)).write_parquet(tmp_path / "20261101-0900-trades.parquet")
    trades(coin("gap_go", 1, 100, 60) + coin("gap_go", -1, 30, 12) + coin("vwap_reclaim", 1, 450, 300, years=eight)
           ).write_parquet(tmp_path / "20261201-0900-trades.parquet")  # fmt: skip
    trades(coin("gap_go", 1, 100, 100)).write_parquet(
        tmp_path / "20261202-0900-swing-trades.parquet"
    )  # not D2
    table = load_odds(tmp_path, cfg)
    long = table[("gap_go", 1)]
    assert long.n == 100 and long.win == pytest.approx(0.6) and long.avg_r == pytest.approx(0.2)
    assert long.win_lo < 0.6 < long.win_hi and long.late_r == pytest.approx(0.1)
    assert long.grade() == "MEDIUM" and not long.gate  # positive and t >= 2, but under 300 trades
    assert table[("gap_go", -1)].grade() == "LOW" and table[("gap_go", 0)].n == 130
    assert table[("orb5", 1)].source.startswith("20261101")  # only the older file has it
    proven = table[("vwap_reclaim", 1)]
    assert (
        proven.gate and proven.grade() == "HIGH"
    )  # 450 trades, +0.33R, every year, beats its twin
    lo, hi = wilson(0.5, 400)
    assert lo == pytest.approx(0.459, abs=0.002) and hi == pytest.approx(0.541, abs=0.002)


def test_the_size_and_what_avanza_costs() -> None:
    cfg = DeskConfig()
    size = size_for(100.0, 98.0, cfg)  # 2% risk: 52.5 SEK at risk, 2 shares of a $100 stock
    assert size["shares"] == 2 and size["position_sek"] == pytest.approx(2100)
    assert size["avanza_cost_r"] == pytest.approx((21 + 10.5) / 42)  # courtage minimum + exchange
    odds = Odds("gap_go", 1, 100, 0.6, 0.52, 0.68, 0.2, 0.25, 0.1, -0.2, 0.1, 2.0, False, "f")
    long = how_sure(odds, 1, size)
    assert long["avanza_r"] == pytest.approx(0.2 - 0.75) and long["grade"] == "MEDIUM"
    assert how_sure(odds, -1, size)["avanza_r"] is None
    assert how_sure(None, 1, size)["grade"] == "UNKNOWN"


def test_how_to_copy_a_call_on_avanza() -> None:
    cfg = DeskConfig()
    odds = Odds("gap_go", 1, 100, 0.6, 0.52, 0.68, 0.2, 0.25, 0.1, -0.2, 0.1, 2.0, False, "f")

    def make(side: int = 1, entry: str = "next", profile: str = "PRO", stop: float = 98.0,
             level: float | None = None, end_m: int = 388, shares_at: float = 100.0) -> DayCall:  # fmt: skip
        sig = {"symbol": "X", "setup": "gap_go", "m": 10, "side": side, "entry": entry,
               "level": level, "stop": stop, "stop_atr": None, "target": None, "target_r": 2.0,
               "profile": profile, "end_m": end_m, "ref": 100.0}  # fmt: skip
        size = size_for(shares_at, stop, cfg)
        return DayCall(day=DAY, symbol="X", setup="gap_go", signal=sig, atr=1.0, adv=5e8,
                       odds={**how_sure(odds, side, size), "size": size})  # fmt: skip

    now = avanza_steps(make(), cfg)  # 09:41 New York is 15:41 in Stockholm in January
    assert now == [
        "Buy (Köp) 2 X, limit $100.20, valid today. Not filled by 15:44: delete it, don't chase.",
        "Once bought: stop loss order to SELL (Sälj) 2 when the last price is at or below $98.00, "
        "limit $97.60, valid today.",
        "At $102.00 (+1R): delete the stop loss, sell 1, and put a new stop loss on the other 1 "
        "at $100.00 (your entry).",
        "At $104.00 (the target): delete the stop loss and sell the rest.",
        "By 21:58 at the latest: delete the stop loss and sell what is left.",
    ]
    breakout = avanza_steps(make(entry="stop", level=101.0, stop=100.0, profile="EOD",
                                 end_m=150, shares_at=101.0), cfg)  # fmt: skip
    assert breakout[0].startswith(
        "Stop loss order to BUY (Köp) 4 X when the last price is at or above $101.00, limit $101.10"
    )
    assert breakout[0].endswith("Not bought by 18:00: delete it.")  # the noon cut-off
    assert breakout[-1].startswith("By 21:58")  # a filled stop order runs to 15:58 (plan_of)
    assert "+1R" not in " ".join(breakout)
    assert avanza_steps(make(side=-1, stop=102.0), cfg) == []  # an ISK cannot short
    assert avanza_steps(make(stop=60.0), cfg) == []  # no whole share fits the risk
    text = call_text(make(entry="stop", level=101.0, stop=100.0, profile="EOD", end_m=150,
                          shares_at=101.0), cfg)  # fmt: skip
    assert "only if it trades there by 12:00" in text and "out by 15:58" in text
    assert "On Avanza (your time):\n1. Stop loss order to BUY" in text and "\n4. By 21:58" in text


def test_a_call_claude_says_to_take_on_avanza_stands_out() -> None:
    cfg = DeskConfig()
    # 2 shares of a $100 stock with a $2 stop cost 0.75R on Avanza (see the size test above):
    # +1.00R a trade in the backtest is +0.25R after that, +0.20R is -0.55R.
    known = Odds("gap_go", 1, 100, 0.6, 0.52, 0.68, 1.0, 1.1, 0.9, -0.2, 0.9, 3.0, True, "f")
    thin = Odds("gap_go", 1, 100, 0.6, 0.52, 0.68, 0.2, 0.25, 0.1, -0.2, 0.1, 2.0, False, "f")

    def make(side: int = 1, stop: float = 98.0, odds: Odds | None = known) -> DayCall:
        sig = {"symbol": "X", "setup": "gap_go", "m": 10, "side": side, "entry": "next",
               "level": None, "stop": stop, "stop_atr": None, "target": None, "target_r": 2.0,
               "profile": "PRO", "end_m": 388, "ref": 100.0}  # fmt: skip
        size = size_for(100.0, stop, cfg)
        return DayCall(day=DAY, symbol="X", setup="gap_go", signal=sig, atr=1.0, adv=5e8,
                       odds={**how_sure(odds, side, size), "size": size})  # fmt: skip

    take = Opinion(
        "take", "m", confidence="high", news="supports", why="Holds VWAP.", risk="A fade."
    )
    text = call_text(make(), cfg, take)
    assert "so about +0.25R a trade" in text
    first = text.split("\n")[0]
    assert (
        first
        == f"{TAKE_MARK} TAKE IT ON AVANZA: 2 X (Claude says take, high confidence) {TAKE_MARK}"
    )
    assert (
        text.split("\n")[1].startswith("CALL ") and "AI second opinion" in text
    )  # the rest as before
    skip = Opinion("skip", "m", confidence="high", why="Fading.", risk="A squeeze.")
    for plain in (
        call_text(make(), cfg, skip),  # Claude said skip
        call_text(make(), cfg, Opinion("none", "m", error="timeout")),  # no answer
        call_text(make(), cfg),  # no review at all
        call_text(make(side=-1, stop=102.0), cfg, take),  # a short: not possible in an ISK
        call_text(make(stop=60.0), cfg, take),  # no whole share fits the risk
        call_text(make(odds=None), cfg, take),  # no backtest odds: no Avanza steps
        call_text(make(odds=thin), cfg, take),  # -0.55R a trade after Avanza's costs
    ):
        assert TAKE_MARK not in plain and plain.startswith("CALL ")
    assert TAKE_MARK.count("\U0001f7e2") == 3
    running = CircleTest("running", 12, 60, -0.08, -0.6)
    text = call_text(make(), cfg, take, running)
    assert text.split("\n")[0].startswith(TAKE_MARK) and text.split("\n")[1] == (
        "Not proven yet: 12 of 60 green-circle calls scored, -0.08R a call after Avanza's costs "
        "(t -0.6; it needs 2)."
    )
    passed = CircleTest("passed", 60, 60, 0.21, 2.4, date(2027, 6, 3))
    assert "passed their test on 03 Jun 2027: 60 calls, +0.21R" in call_text(
        make(), cfg, take, passed
    )
    failed = CircleTest("failed", 60, 60, -0.3, -2.0, date(2027, 6, 3))
    after = call_text(make(), cfg, take, failed)  # the circles stop; the call and Claude stay
    assert TAKE_MARK not in after and after.startswith("CALL ") and "AI second opinion" in after
    assert "no longer shown" in failed.line()


def circle_calls(sessions: sessionmaker[Session], results: Sequence[float], per_day: int = 3,
                 **extra: object) -> None:  # fmt: skip
    """Scored circle calls with these results after Avanza's costs, `per_day` a day."""
    with sessions() as db:
        for k, r in enumerate(results):
            day = date(2027, 1, 4) + timedelta(days=k // per_day)
            call = DayCall(day=day, symbol=f"S{k}", setup="gap_go", signal={}, atr=1.0, odds={},
                           alerted=True, status="scored", outcome={"r": r + 0.3, "avanza_r": r, **extra})  # fmt: skip
            db.add(call)
            db.flush()
            db.add(CircleCall(call_id=call.id, day=day, expected_r=0.1))
        db.commit()


def test_the_green_circles_test_runs_to_60_then_decides(sessions: sessionmaker[Session]) -> None:
    assert circle_test_of(sessions).state == "running" and circle_test_of(sessions).n == 0
    with sessions() as db:  # calls without the circles, or that never filled, do not count
        db.add(DayCall(day=DAY, symbol="Z", setup="gap_go", signal={}, atr=1.0, odds={}, alerted=True,
                       status="scored", outcome={"r": 5.0, "avanza_r": 5.0}))  # fmt: skip
        unfilled = DayCall(day=DAY, symbol="Y", setup="gap_go", signal={}, atr=1.0, odds={}, alerted=True,
                           status="no_fill")  # fmt: skip
        db.add(unfilled)
        db.flush()
        db.add(CircleCall(call_id=unfilled.id, day=DAY))
        db.commit()
    circle_calls(sessions, [0.5, -0.3] * 29 + [0.5])  # 59: not yet
    test = circle_test_of(sessions)
    assert (test.state, test.n, test.needed) == ("running", 59, 60) and test.mean == pytest.approx(
        0.1 + 0.4 / 59
    )


@pytest.mark.parametrize(
    ("results", "state", "n", "decided"),
    [
        ([-0.1] * 60, "failed", 60, date(2027, 1, 23)),  # at or below 0R at 60
        ([0.0] * 60, "failed", 60, date(2027, 1, 23)),
        ([0.4, 0.3, 0.5] * 20, "passed", 60, date(2027, 1, 23)),  # clearly above 0R at 60
        (
            [0.5, 0.3, 0.2, -0.4, -0.3, -0.2] * 10,
            "running",
            60,
            None,
        ),  # above 0R but unclear: on to 120
        (
            [0.5, 0.3, 0.2, -0.4, -0.3, -0.2] * 20,
            "failed",
            120,
            date(2027, 2, 12),
        ),  # still unclear at 120
        (
            [0.5, 0.3, 0.2, -0.4, -0.3, -0.2] * 10 + [0.4, 0.3, 0.5] * 20,
            "passed",
            120,
            date(2027, 2, 12),
        ),
        ([-0.1] * 60 + [2.0] * 60, "failed", 60, date(2027, 1, 23)),  # later calls change nothing
    ],
)
def test_the_green_circles_test_decides_by_the_written_rule(
    sessions: sessionmaker[Session], results: list[float], state: str, n: int, decided: date | None
) -> None:
    circle_calls(sessions, results)
    test = circle_test_of(sessions)
    assert (test.state, test.n, test.decided) == (state, n, decided)
    if state == "running":
        assert test.needed == 120 and test.t is not None and 0 < test.t < 2
    if state == "passed":
        assert test.mean is not None and test.mean > 0 and test.t is not None and test.t >= 2


def test_the_days_are_the_bets(sessions: sessionmaker[Session]) -> None:
    # 60 calls on 2 days: every call positive, but two days are too few to be sure of much
    circle_calls(sessions, [0.9] * 30 + [0.1] * 30, per_day=30)
    test = circle_test_of(sessions)
    assert (
        test.mean == pytest.approx(0.5)
        and test.t is not None
        and test.t < 2
        and test.state == "running"
    )


def circle_test_of(sessions: sessionmaker[Session]) -> CircleTest:
    with sessions() as db:
        return circle_test(db)


# --------------------------------------------------------------------------- live


def test_the_stocks_in_play_from_the_live_feed(store: Store) -> None:
    cfg, feed = desk(), Feed(store)
    opens = at_new_york(DAY, time(9, 30))
    scan = store.read("open", DAY.isoformat())["symbol"].unique().to_list()
    chosen = choose(store, cfg, DAY, feed.bars(scan, opens, opens + timedelta(minutes=5)))
    assert 0 < chosen.height <= cfg.research.in_play and chosen["open"].null_count() == 0
    assert not set(chosen["symbol"]) & {"SPY", "QQQ", "GLD"}  # funds are never stocks in play
    with pytest.raises(NotReady, match="fewer than 5"):
        choose(store, cfg, DAYS[2], feed.bars(scan, opens, opens + timedelta(minutes=5)))


def every_setup() -> DeskConfig:
    """The test days' signals are not among the default Telegram setups: send them all."""
    cfg = desk()
    return cfg.model_copy(
        update={"helper": cfg.helper.model_copy(update={"telegram_setups": cfg.helper.setups})}
    )


def test_calls_minute_by_minute(store: Store, sessions: sessionmaker[Session]) -> None:
    cfg, feed = every_setup(), Feed(store)
    with pytest.raises(NotReady, match="before the first call"):
        run_minute(sessions, store, cfg, feed, at_new_york(DAY, time(9, 33)), DAY, CLOSE)
    early = at_new_york(DAY, time(10, 0))
    first = run_minute(sessions, store, cfg, feed, early, DAY, CLOSE)
    assert first["calls"] > 0
    assert run_minute(sessions, store, cfg, feed, early, DAY, CLOSE)["calls"] == 0  # no repeats
    late = at_new_york(DAY, time(15, 45))
    run_minute(sessions, store, cfg, feed, late, DAY, CLOSE)
    after = run_minute(sessions, store, cfg, feed, at_new_york(DAY, time(15, 52)), DAY, CLOSE)
    assert after["calls"] == 0 and after["summary"].startswith(
        "after the last call; "
    )  # still watching
    closed = run_minute(sessions, store, cfg, feed, at_new_york(DAY, time(16, 5)), DAY, CLOSE)
    assert closed["summary"] == "after the last call"  # nothing left to watch
    with sessions() as db:
        calls = db.scalars(select(DayCall)).all()
        day = db.scalars(select(HelperDay)).one()
        every = db.scalars(select(m.Notification)).all()
    notes = [n for n in every if (n.dedup_key or "").startswith("d-call:")]
    exits = [n for n in every if (n.dedup_key or "").startswith("d-exit:")]
    sent = {f"{c.symbol}:{c.setup}" for c in calls if c.alerted}
    assert all(n.dedup_key.split(":", 2)[2].rsplit(":", 1)[0] in sent for n in exits)  # type: ignore[union-attr]
    in_play = [r["symbol"] for r in day.in_play]
    context = today_context(store, cfg, DAY, {r["symbol"]: r["open"] for r in day.in_play})
    whole = signals_now(store, cfg, feed, DAY, late, in_play, context, CLOSE).signals
    windows = trade_minutes(cfg)
    expected = {
        (s["symbol"], s["setup"]): s
        for s in whole.to_dicts()
        if window_of(s["m"], windows) == "trade"
    }
    assert {(c.symbol, c.setup) for c in calls} == set(expected)  # every signal, once
    for c in calls:  # a call made at 10:00 is the same signal the whole day shows (causal)
        assert c.signal["m"] == expected[(c.symbol, c.setup)]["m"]
        assert c.signal["stop"] == pytest.approx(expected[(c.symbol, c.setup)]["stop"])
    fresh = {28, 29, 373, 374}  # the last two finished bars at 10:00 and at 15:45
    assert all(
        c.signal["m"] in fresh for c in calls if c.alerted
    )  # older signals: recorded, not sent
    assert len(notes) == sum(c.alerted for c in calls) <= cfg.helper.max_alerts
    assert all("How sure" in n.text and n.kind == "d_helper" for n in notes)
    orb = next(c for c in calls if c.setup == "orb15")
    assert orb.odds["grade"] == "LOW" and orb.odds["n"] == 60  # 45% wins, losing: LOW
    text = call_text(orb, cfg)
    assert "How sure: LOW" in text and "no proven edge" in text


def test_scoring_after_the_close(store: Store, sessions: sessionmaker[Session]) -> None:
    cfg, feed = desk(), Feed(store)
    run_minute(sessions, store, cfg, feed, at_new_york(DAY, time(15, 45)), DAY, CLOSE)
    result = score_day(sessions, cfg, feed, DAY, CLOSE)
    with sessions() as db:
        calls = db.scalars(select(DayCall)).all()
        assert {c.status for c in calls} <= {"scored", "no_fill"} and result["scored"] > 0
        full = session(store.read("full", DAY.isoformat()), DAY, CLOSE)
        for c in calls:
            if c.status != "scored" or c.outcome is None:
                continue
            bars = Bars.of(full.filter(pl.col("symbol") == c.symbol))
            trade = simulate(bars, plan_of(c.signal, c.atr, 388, cfg.research))
            assert trade is not None and c.outcome["r_gross"] == pytest.approx(trade.r_gross)
        rec = record(db)
        assert rec["n"] == result["scored"] and math.isfinite(rec["avg_r"])
        assert "Record so far" in db.scalars(select(m.Notification).where(
            m.Notification.dedup_key == f"d-helper-day:{DAY}")).one().text  # fmt: skip
    with pytest.raises(NotReady, match="no calls"):
        score_day(sessions, cfg, feed, DAY, CLOSE)  # once


def test_the_telegram_list_must_be_known_setups() -> None:
    from pydantic import ValidationError

    from papertrader.config import DeskHelper

    with pytest.raises(ValidationError, match="telegram_setups"):
        DeskHelper(setups=("gap_go", "orb15"), telegram_setups=("gap_go", "earnings_drift"))
    assert DeskHelper(telegram_setups=()).telegram_setups == ()  # nothing on Telegram


def test_only_the_listed_setups_are_sent(store: Store, sessions: sessionmaker[Session]) -> None:
    cfg, second = desk(), Second()  # the default list: gap-and-go, earnings drift, gap fade
    assert set(cfg.helper.telegram_setups) == {"gap_go", "earnings_drift", "gap_fade"}
    run_minute(sessions, store, cfg, Feed(store), at_new_york(DAY, time(10, 0)), DAY, CLOSE, second)
    with sessions() as db:
        calls = db.scalars(select(DayCall)).all()
        fresh = [c for c in calls if c.signal["m"] in (28, 29)]
        assert fresh and not {c.setup for c in fresh} & set(cfg.helper.telegram_setups)
        assert not any(c.alerted for c in calls)  # recorded and scored in the app only
        assert not second.briefs and not db.scalars(select(CallReview)).all()  # no AI spend
        assert not db.scalars(select(m.Notification)).all()


def test_rules_and_the_second_opinion(store: Store, sessions: sessionmaker[Session],
                                      monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    cfg, feed, second = every_setup(), Feed(store), Second()
    run_minute(sessions, store, cfg, feed, at_new_york(DAY, time(10, 0)), DAY, CLOSE, second)
    with sessions() as db:
        calls = db.scalars(select(DayCall)).all()
        reviews = {r.call_id: r for r in db.scalars(select(CallReview)).all()}
        notes = db.scalars(select(m.Notification)).all()
    fresh = [c for c in calls if c.signal["m"] in (28, 29)]
    assert fresh and set(reviews) == {c.id for c in fresh}  # only fresh calls are reviewed
    assert sorted(feed.quoted) == sorted({c.symbol for c in fresh})  # their spreads were checked
    assert all("CALL:" in text and "STOCK:" in text for _, text in second.briefs)
    assert notes and all(
        "AI second opinion" in n.text and "TAKE, high confidence" in n.text for n in notes
    )
    with sessions() as db:  # every call sent with the circles is counted for their test
        circled = db.scalars(select(CircleCall)).all()
    assert len(circled) == sum(TAKE_MARK in n.text for n in notes)
    assert all("Not proven yet: 0 of 60" in n.text for n in notes if TAKE_MARK in n.text)

    def news_day(day: date, m: int, rules: object) -> Hold:
        return Hold("calendar", "inflation (CPI) day: no calls before 10:00")

    monkeypatch.setattr(H, "calendar_hold", news_day)  # every later call falls on a release day
    second.briefs.clear()
    run_minute(sessions, store, cfg, feed, at_new_york(DAY, time(15, 45)), DAY, CLOSE, second)
    with sessions() as db:
        later = db.scalars(select(DayCall).where(DayCall.id > max(c.id for c in calls))).all()
        holds = {h.call_id: h for h in db.scalars(select(CallHold)).all()}
        assert later and set(holds) == {c.id for c in later} and not any(c.alerted for c in later)
        assert all(h.rule == "calendar" for h in holds.values()) and not second.briefs
        assert len(db.scalars(select(m.Notification)).all()) == len(notes)  # nothing new sent
    score_day(sessions, cfg, feed, DAY, CLOSE)
    with sessions() as db:
        split = records(db)
        scored = {c.id for c in db.scalars(select(DayCall).where(DayCall.status == "scored")).all()}
        assert split["take"]["n"] == len(scored & set(reviews)) and split["skip"]["n"] == 0
        assert split["held"]["n"] == len(scored & set(holds)) == split["by_rule"]["calendar"]["n"]
        message = db.scalars(select(m.Notification).where(m.Notification.dedup_key == f"d-helper-day:{DAY}")).one()  # fmt: skip
        assert "held back" in message.text and "Claude's second opinion so far" in message.text


def test_sent_circle_calls_are_counted_until_the_test_fails(
    store: Store, sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, feed, second = every_setup(), Feed(store), Second()
    monkeypatch.setattr(H, "stands_out", lambda *args: True)  # every sent call qualifies
    run_minute(sessions, store, cfg, feed, at_new_york(DAY, time(10, 0)), DAY, CLOSE, second)
    with sessions() as db:
        notes = db.scalars(select(m.Notification)).all()
        circled = db.scalars(select(CircleCall)).all()
        sent = db.scalars(select(DayCall).where(DayCall.alerted)).all()
    assert notes and len(circled) == len(sent) == len(notes)
    assert {c.call_id for c in circled} == {c.id for c in sent}
    assert all(n.text.startswith(TAKE_MARK) and "Not proven yet: 0 of 60" in n.text for n in notes)
    score_day(sessions, cfg, feed, DAY, CLOSE)
    with sessions() as db:
        test = circle_test(db)
        day_note = db.scalars(select(m.Notification).where(m.Notification.dedup_key == f"d-helper-day:{DAY}")).one()  # fmt: skip
    assert (f"Not proven yet: {test.n} of 60" in day_note.text) == (test.n > 0)


def test_no_circles_once_their_test_failed(
    store: Store, sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    circle_calls(sessions, [-0.2] * 60)  # failed at the first look
    monkeypatch.setattr(H, "stands_out", lambda *args: True)
    before = circle_test_of(sessions)
    assert before.state == "failed"
    run_minute(
        sessions,
        store,
        every_setup(),
        Feed(store),
        at_new_york(DAY, time(10, 0)),
        DAY,
        CLOSE,
        Second(),
    )
    with sessions() as db:
        notes = db.scalars(select(m.Notification)).all()
        assert notes and not any(TAKE_MARK in n.text for n in notes)  # the calls still go out
        assert len(db.scalars(select(CircleCall)).all()) == 60  # and no longer count
