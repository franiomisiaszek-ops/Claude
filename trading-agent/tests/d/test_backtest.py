"""System D's backtester and scorecards, on the synthetic history (tests/d/synthetic.py)."""

from __future__ import annotations

import math
import shutil
from collections.abc import Iterator
from datetime import date
from pathlib import Path

import polars as pl
import pytest
from polars.testing import assert_frame_equal
from typer.testing import CliRunner

from papertrader.cli import app
from papertrader.config import get_settings
from papertrader.d.backtest import (
    NEWS_SETUPS,
    RANDOM_MINUTES,
    TRADE_SCHEMA,
    HoldoutError,
    Result,
    run_backtest,
    window_of,
)
from papertrader.d.scorecard import cards, lines
from papertrader.d.store import Store

from .synthetic import DAYS, HALF_DAY, UNFILED, desk

START, END = date(2023, 12, 1), date(2024, 1, 31)
PROJECT_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def result(synthetic: Store) -> Result:
    return run_backtest(synthetic, desk(), START, END)


def test_every_setup_is_played_with_its_twin_and_late_copies(result: Result) -> None:
    t = result.trades
    assert t.schema == pl.Schema(TRADE_SCHEMA)
    assert t["day"].min() >= START and t["day"].max() <= END  # type: ignore[operator]
    assert set(t["variant"].unique()) == {
        "signal",
        "worst",
        "random",
        "late1",
        "late3",
        "late5",
        "late10",
    }
    real, strict = t.filter(pl.col("variant") == "signal"), t.filter(pl.col("variant") == "worst")
    assert (
        strict.height == real.height and strict["r"].sum() <= real["r"].sum()
    )  # worst-case fills cost
    played = set(t.filter(pl.col("variant") == "signal")["setup"].unique())
    assert {"orb5", "orb15", "orb30", "orb5_paper", "gap_go", "first_pullback", "noise_spy", "noise_gld", "noise_btc",
            "last_half", "overnight"} <= played  # fmt: skip
    assert (t["risk"] > 0).all() and t["r"].is_finite().all()
    assert ((t["r_gross"] - t["cost_r"] - t["r"]).abs() < 1e-9).all()
    assert (t["cost_r"] > 0).all()
    assert set(t["label"].unique()) <= {-1, 0, 1}
    assert (t.filter(pl.col("reason") == "target")["label"] == 1).all()
    days = result.days
    assert days.height == len([d for d in DAYS if START <= d <= END])
    assert 0 < days["news"].mean() < 1  # S11 has no SEC company: its news is unknown


def test_twins_and_late_entries_follow_the_rules(result: Result) -> None:
    t = result.trades
    twins = t.filter(pl.col("variant") == "random")
    for setup, minutes in RANDOM_MINUTES.items():
        mine = twins.filter(pl.col("setup") == setup)
        assert mine["signal_m"].is_in(list(minutes)).all(), setup
    keys = ["day", "setup", "symbol"]
    real = t.filter(pl.col("variant") == "signal").select(
        *keys, "side", pl.col("entry_m").alias("first")
    )
    late = t.filter(pl.col("variant").str.starts_with("late")).join(real, on=keys)
    assert (late["entry_m"] >= late["first"]).all() and (late["side_right"] == late["side"]).all()
    same = twins.filter(~pl.col("setup").is_in(["last_half", "last_half_big", "overnight"])).join(
        real, on=keys
    )
    assert (
        same["side"] == same["side_right"]
    ).all()  # twins keep the direction (last half flips a coin)


def test_half_days_close_early_and_unknown_news_keeps_the_news_setups_away(result: Result) -> None:
    t = result.trades
    half = t.filter((pl.col("day") == HALF_DAY) & (pl.col("reason") != "next_open"))
    assert half.height and half["exit_m"].max() <= 208  # flat 2 minutes before 13:00
    news = t.filter(pl.col("setup").is_in(list(NEWS_SETUPS)) & (pl.col("variant") == "signal"))
    assert news.height and set(news["setup"].unique()) >= {"gap_go", "gap_fade", "earnings_drift"}
    assert UNFILED not in news["symbol"].to_list()  # its news is unknown, not "none"
    assert UNFILED in t.filter(pl.col("setup") == "orb5")["symbol"].to_list()  # it trades the rest


def test_runs_repeat_exactly_and_years_can_run_side_by_side(
    synthetic: Store, result: Result
) -> None:
    some = ["orb5", "noise_spy", "last_half", "overnight", "gap_fade"]
    again = run_backtest(synthetic, desk(), START, END, workers=2, setups=some)
    expected = result.trades.filter(pl.col("setup").is_in(some))
    assert again.trades.height == expected.height > 0
    assert_frame_equal(again.trades, expected)


def test_the_holdout_is_sealed(synthetic: Store) -> None:
    cfg = desk()
    with pytest.raises(HoldoutError, match="sealed holdout"):
        run_backtest(synthetic, cfg, START, cfg.research.holdout_start)
    with pytest.raises(HoldoutError):
        run_backtest(synthetic, cfg, cfg.research.holdout_start, date(2024, 3, 1))
    with pytest.raises(ValueError, match="after the end"):
        run_backtest(synthetic, cfg, END, START)


def test_windows() -> None:
    windows = [(0, 150), (330, 390)]
    assert window_of(4, windows) == "trade" and window_of(149, windows) == "midday"
    assert window_of(200, windows) == "midday" and window_of(359, windows) == "trade"


def scored(
    setup: str, rs: list[float], year: int, variant: str = "signal", window: str = "trade"
) -> pl.DataFrame:
    n = len(rs)
    return pl.DataFrame({
        "day": [date(year, 6, 1)] * n, "year": [year] * n, "setup": [setup] * n, "symbol": ["X"] * n,
        "variant": [variant] * n, "side": [1] * n, "signal_m": [30] * n, "window": [window] * n,
        "entry_m": [31] * n, "entry": [10.0] * n, "exit_m": [100] * n, "exit": [10.0] * n,
        "reason": ["time"] * n, "label": [1] * n, "risk": [0.1] * n, "r_gross": [x + 0.05 for x in rs],
        "cost_r": [0.05] * n, "r": rs, "avanza_ok": [False] * n,
    }, schema=TRADE_SCHEMA)  # fmt: skip


def test_the_gate() -> None:
    cfg = desk(gate_trades=300, gate_positive_years=1)
    good = [0.6, -0.3] * 200  # +0.15R a trade, profit factor 2
    frames = [
        scored("orb5", good, 2023), scored("orb5", [0.5, -0.2], 2024),
        scored("orb5", [0.0] * 50, 2023, "random"), scored("orb5", [0.1] * 400, 2023, "late3"),
        scored("orb15", good, 2023), scored("orb15", [-0.5], 2024),
        scored("orb30", good[:100], 2023), scored("orb30", [0.5], 2024),
        scored("gap_go", good, 2023), scored("gap_go", [0.5], 2024), scored("gap_go", [0.3] * 9, 2023, "random"),
    ]  # fmt: skip
    by = {c.setup: c for c in cards(pl.concat(frames), cfg)}
    best = by["orb5"]
    assert best.gate and best.copy and best.n == 400
    assert best.avg_r == pytest.approx(0.15) and best.profit_factor == pytest.approx(2.0)
    assert best.cost_r == pytest.approx(0.05) and best.late[3] == pytest.approx(0.1)
    assert best.random_r == pytest.approx(0.0) and best.by_year[2024] == (2, pytest.approx(0.15))
    assert not by["orb15"].gate and "2024" in by["orb15"].why
    assert not by["orb30"].gate and "100 trades" in by["orb30"].why
    assert not by["gap_go"].gate and "random" in by["gap_go"].why
    assert (
        not by["vwap_reclaim"].gate
        and by["vwap_reclaim"].n == 0
        and math.isnan(by["vwap_reclaim"].avg_r)
    )


def test_the_report(result: Result) -> None:
    text = "\n".join(lines(result.trades, result.days, desk(), START, END))
    assert "System D backtest 2023-12-01 to 2024-01-31" in text
    for setup in desk().research.setups:
        assert f"\n{setup} " in text
    assert "Average R per year" in text and "Gate (" in text and "Avanza" in text


@pytest.fixture
def project(tmp_path: Path, synthetic: Store, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    shutil.copy(PROJECT_ROOT / "config" / "d.yaml", tmp_path / "d.yaml")
    store = tmp_path / "store"
    shutil.copytree(synthetic.root, store)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'app.db'}")
    monkeypatch.setenv("PAPERTRADER_CONFIG", str(tmp_path / "d.yaml"))
    monkeypatch.setenv("D_STORE", str(store))
    get_settings.cache_clear()
    yield store
    get_settings.cache_clear()


def test_the_backtest_command(project: Path) -> None:
    runner = CliRunner()
    run = runner.invoke(app, ["d", "backtest", "--start", "2023-12-01", "--end", "2024-01-31", "--workers", "1",
                              "--setup", "orb5", "--setup", "last_half"])  # fmt: skip
    assert run.exit_code == 0, run.output
    assert "System D backtest 2023-12-01 to 2024-01-31" in run.output and "orb5" in run.output
    saved = list((project / "backtests").glob("*-trades.parquet"))
    assert len(saved) == 1 and pl.read_parquet(saved[0])["setup"].unique().sort().to_list() == [
        "last_half",
        "orb5",
    ]
    assert list((project / "backtests").glob("*-report.txt"))
    sealed = runner.invoke(app, ["d", "backtest", "--end", "2025-01-02"])
    assert sealed.exit_code == 1 and "sealed holdout" in sealed.output
    unknown = runner.invoke(app, ["d", "backtest", "--setup", "moonshot"])
    assert unknown.exit_code == 1 and "unknown setups" in unknown.output
