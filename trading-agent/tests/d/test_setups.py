"""System D's indicators and setups: causal (no peeking), and exactly the playbook's rules."""

from __future__ import annotations

from datetime import date, timedelta

import polars as pl
import pytest
from polars.testing import assert_frame_equal

from papertrader.d import setups as S
from papertrader.d.features import (
    daily_context,
    frame_for_day,
    indicators,
    news_flags,
    premarket,
    session,
)
from papertrader.d.store import Store

from .synthetic import DAYS, NO_NEWS, STOCKS

DAY = DAYS[25]


def day_frame(store: Store, day: date, last_m: int | None = None) -> pl.DataFrame:
    """All synthetic stocks as if in play, with the bars up to `last_m` only."""
    daily = store.daily("daily", day - timedelta(days=60), day)
    ctx = daily_context(daily, atr_days=5, adv_days=5).filter(pl.col("day") == day)
    full = store.read("full", day.isoformat())
    if last_m is not None:
        open_ts = session(full, day)["ts"].min()
        full = full.filter(pl.col("ts") <= open_ts + timedelta(minutes=last_m))  # type: ignore[operator]
    bars = full.filter(pl.col("symbol").is_in(STOCKS))
    news = (
        store.read("news", day.isoformat())
        if store.exists("news", day.isoformat())
        else pl.DataFrame()
    )
    spy = session(full.filter(pl.col("symbol") == "SPY"), day)
    return frame_for_day(session(bars, day), premarket(bars, day), ctx, news_flags(news, day), spy)


@pytest.mark.parametrize("cut", [0, 4, 14, 29, 61, 150, 300, 384])
def test_cutting_the_day_short_never_changes_an_earlier_value(synthetic: Store, cut: int) -> None:
    whole = day_frame(synthetic, DAY).filter(pl.col("m") <= cut)
    prefix = day_frame(synthetic, DAY, last_m=cut)
    assert prefix["m"].max() == cut
    assert_frame_equal(prefix.select(whole.columns), whole, check_exact=False, rel_tol=1e-9)
    early = S.stock_signals(day_frame(synthetic, DAY)).filter(pl.col("m") <= cut)
    assert_frame_equal(
        S.stock_signals(prefix).sort("symbol", "setup"), early.sort("symbol", "setup")
    )


def all_signals(store: Store) -> tuple[pl.DataFrame, pl.DataFrame]:
    frames, signals = [], []
    for day in DAYS[10:]:
        f = day_frame(store, day).with_columns(pl.lit(day).alias("day"))
        frames.append(f)
        signals.append(S.stock_signals(f).with_columns(pl.lit(day).alias("day")))
    return pl.concat(frames, how="diagonal_relaxed"), pl.concat(signals)


@pytest.fixture(scope="module")
def signals(synthetic: Store) -> tuple[pl.DataFrame, pl.DataFrame]:
    return all_signals(synthetic)


def facts(frames: pl.DataFrame, sig: pl.DataFrame) -> pl.DataFrame:
    return sig.join(frames, on=["day", "symbol", "m"], how="left", suffix="_bar")


def test_one_attempt_per_setup_stock_and_day_with_a_sane_stop(
    signals: tuple[pl.DataFrame, pl.DataFrame],
) -> None:
    _, sig = signals
    assert sig.height > 50
    assert sig.group_by("day", "symbol", "setup").len()["len"].max() == 1
    entry = pl.coalesce("level", "ref")
    assert sig.filter(pl.col("side") * (entry - pl.col("stop")) <= 0).is_empty()
    assert set(sig["setup"].unique()) <= set(S.STOCK_SETUPS)


def test_opening_range_breakouts(signals: tuple[pl.DataFrame, pl.DataFrame]) -> None:
    frames, sig = signals
    for n in (5, 15, 30):
        orb = facts(frames, sig.filter(pl.col("setup") == f"orb{n}"))
        assert orb.height > 0 and (orb["m"] == n - 1).all() and (orb["entry"] == "stop").all()
        long, short = orb.filter(pl.col("side") == 1), orb.filter(pl.col("side") == -1)
        assert (long[f"or{n}_close"] > long["day_open"]).all() and (
            long["level"] == long[f"or{n}_high"]
        ).all()
        assert (short[f"or{n}_close"] < short["day_open"]).all() and (
            short["level"] == short[f"or{n}_low"]
        ).all()
        assert ((orb["level"] - orb["stop"]).abs() - 0.1 * orb["atr"]).abs().max() < 1e-9  # type: ignore[operator]
        assert (orb["end_m"] == S.NOON).all() and (orb["profile"] == "EOD").all()


def test_the_opening_range_breakout_as_published(
    signals: tuple[pl.DataFrame, pl.DataFrame],
) -> None:
    frames, sig = signals
    paper = facts(frames, sig.filter(pl.col("setup") == "orb5_paper"))
    assert paper.height > 0 and (paper["m"] == 4).all() and (paper["entry"] == "next").all()
    assert (paper["side"] == (paper["or5_close"] - paper["day_open"]).sign()).all()
    assert (paper["stop_atr"] == 0.1).all() and (paper["profile"] == "EOD").all()


def test_news_decides_between_gap_and_go_and_the_fade(
    signals: tuple[pl.DataFrame, pl.DataFrame],
) -> None:
    frames, sig = signals
    go = facts(frames, sig.filter(pl.col("setup") == "gap_go"))
    fade = facts(frames, sig.filter(pl.col("setup") == "gap_fade"))
    assert go.height and fade.height
    assert (
        go["news_pre"].all()
        and (go["gap"].abs() >= 0.03).all()
        and (go["side"] == go["gap"].sign()).all()
    )
    assert (
        (~fade["news_pre"]).all()
        and (fade["gap"].abs() >= 0.03).all()
        and (fade["side"] == -fade["gap"].sign()).all()
    )
    assert go["m"].is_between(5, 60).all() and fade["m"].is_between(15, 90).all()
    earnings = facts(frames, sig.filter(pl.col("setup") == "earnings_drift"))
    assert (
        earnings.height and earnings["earnings_pre"].all() and (earnings["gap"].abs() >= 0.04).all()
    )
    no_news_day = sig.filter(pl.col("day") == NO_NEWS)
    assert no_news_day.filter(
        pl.col("setup") == "gap_go"
    ).is_empty()  # no headlines known: no news setups


def test_a_signal_uses_only_its_own_and_earlier_bars(
    signals: tuple[pl.DataFrame, pl.DataFrame],
) -> None:
    frames, sig = signals
    pullback = facts(frames, sig.filter(pl.col("setup") == "first_pullback"))
    longs = pullback.filter(pl.col("side") == 1)
    assert (longs["close"] > longs["prev_bar_high"]).all() and (
        longs["hod"] - longs["day_open"] >= 0.5 * longs["atr"]
    ).all()
    failed = facts(frames, sig.filter(pl.col("setup") == "failed_breakout"))
    shorts = failed.filter(pl.col("side") == -1)
    assert (shorts["close"] < shorts["prev_high"]).all()
    assert (shorts["high_prev10"] >= shorts["prev_high"] + 0.1 * shorts["atr"]).all()


def test_the_market_setups(synthetic: Store) -> None:
    day = DAYS[30]
    full = synthetic.read("full", day.isoformat())
    spy = indicators(session(full.filter(pl.col("symbol") == "SPY"), day))
    prev_close = float(spy["open"][0]) * 0.99
    bounded = S.noise_bounds(spy, [0.001] * 390, prev_close)
    assert bounded.filter(pl.col("m") == 0)["upper"][0] == pytest.approx(
        max(spy["open"][0], prev_close) * 1.001
    )
    noise = S.noise_signals(bounded, "noise_spy")
    assert (
        noise.height <= 1 and (noise["m"] % 30 == 29).all() and (noise["profile"] == "TRAIL").all()
    )
    windows = S.noise_signals(bounded.with_columns(pl.lit(0.0).alias("upper"), pl.lit(1e9).alias("lower")),
                              "noise_btc", windows_only=True)  # fmt: skip
    assert windows["m"].to_list() == [29]  # the first check, in the morning window
    first = float(spy.filter(pl.col("m") == 29)["close"][0])
    late = float(spy.filter(pl.col("m") == 359)["close"][0])
    half = S.last_half_signals(spy, first * 0.995, atr=5.0)
    assert half.filter(pl.col("setup") == "last_half")["side"].to_list() == [1]
    assert half.filter(pl.col("setup") == "last_half")["m"].to_list() == [359]
    assert half.filter(pl.col("setup") == "last_half_big").height == (
        1 if abs(late / (first * 0.995) - 1) >= 0.01 else 0
    )
    down = S.last_half_signals(spy, first * 1.02, atr=5.0)
    assert (
        set(down["side"].to_list()) == {-1} and down.height == 2
    )  # 1%+ below yesterday: the big one too


def test_the_overnight_sleeve_picks_the_strongest_closes(synthetic: Store) -> None:
    f = day_frame(synthetic, DAY)
    picks = S.overnight_signals(f)
    assert picks.height <= 3 and (picks["m"] == 384).all() and (picks["side"] == 1).all()
    at = f.filter(pl.col("m") == 384).join(picks.select("symbol"), on="symbol")
    assert (at["close"] >= 0.99 * at["hod"]).all() and (at["close"] > at["day_open"]).all()
