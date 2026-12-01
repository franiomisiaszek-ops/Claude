"""System D's swing test: earnings drift held for days, on daily bars."""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import polars as pl
import pytest
from typer.testing import CliRunner

from papertrader.cli import app
from papertrader.config import DeskSwing, get_settings
from papertrader.d.backtest import HoldoutError
from papertrader.d.filings import earnings_days
from papertrader.d.store import DAILY_SCHEMA, Store
from papertrader.d.swing import Exit, Series, SwingResult, lines, run_swing, series_of, walk

from .synthetic import DAYS, desk

START, END = date(2023, 12, 1), date(2024, 1, 31)
PROJECT_ROOT = Path(__file__).resolve().parents[2]


def series(rows: list[tuple[float, float, float, float]], last_day: date | None = None) -> Series:
    days = [date(2024, 3, 1) + timedelta(days=i) for i in range(len(rows))]
    a = np.array(rows, dtype=float)
    return Series(
        days, a[:, 0], a[:, 1], a[:, 2], a[:, 3], np.ones(len(rows)), last_day or days[-1]
    )


FLAT = (10.0, 10.2, 9.8, 10.0)


def test_the_stop_the_gap_and_the_time_exit() -> None:
    s = series([FLAT, FLAT, (10.0, 10.1, 8.9, 9.2), FLAT])
    out = walk(s, 0, 1, 9.0, (1, 2, 3), s.days[-1])
    assert out[1] == Exit(0, 10.0, "time") and out[2] == Exit(1, 10.0, "time")
    assert out[3] == Exit(2, 9.0, "stop")
    gap = series([FLAT, (8.5, 8.6, 8.4, 8.5), FLAT])
    assert walk(gap, 0, 1, 9.0, (3,), gap.days[-1])[3] == Exit(1, 8.5, "stop")  # opened through it
    short = series([FLAT, (10.0, 11.2, 9.9, 11.0)])
    assert walk(short, 0, -1, 11.0, (2,), short.days[-1])[2] == Exit(1, 11.0, "stop")


def test_trades_running_past_the_window_are_not_scored_but_delistings_are() -> None:
    s = series([FLAT, FLAT, FLAT])
    assert walk(s, 0, 1, 9.0, (2, 5), s.days[-1]) == {2: Exit(1, 10.0, "time"), 5: None}
    gone = series([FLAT, FLAT, (9.5, 9.6, 9.4, 9.5)], last_day=date(2024, 3, 3))
    out = walk(gone, 0, 1, 9.0, (5,), date(2024, 6, 1))
    assert out[5] == Exit(2, 9.5, "delisted")


def test_a_split_during_the_trade_is_not_a_crash() -> None:
    daily = pl.DataFrame({
        "symbol": "AAA", "day": [date(2024, 3, 1), date(2024, 3, 4), date(2024, 3, 5)],
        "open": [100.0, 102.0, 52.0], "high": [101.0, 103.0, 53.0], "low": [99.0, 101.0, 51.0],
        "close": [100.0, 102.0, 52.5], "volume": 1e6, "trades": 10, "vwap": 100.0, "split": [1.0, 1.0, 2.0],
    }, schema=DAILY_SCHEMA)  # fmt: skip
    s = series_of(daily)["AAA"]
    assert s.close.tolist() == [100.0, 102.0, 105.0]  # 2-for-1: 52.50 is 105 on the old scale
    assert walk(s, 1, 1, 90.0, (2,), s.days[-1])[2] == Exit(2, 105.0, "time")


@pytest.fixture(scope="module")
def result(synthetic: Store) -> SwingResult:
    cfg = desk().model_copy(update={"swing": DeskSwing(horizons=(2, 5), hold_days=5)})
    return run_swing(synthetic, cfg, START, END)


def test_earnings_sessions_with_a_big_move_are_traded_from_the_next_open(
    synthetic: Store, result: SwingResult
) -> None:
    t = result.trades
    real = t.filter(pl.col("variant") == "signal")
    assert real.height > 0 and set(t["variant"].unique()) == {"signal", "random", "late"}
    assert (real["move_atr"].abs() >= 1.0).all() and (real["side"] == real["move_atr"].sign()).all()
    events = earnings_days(synthetic, DAYS, DAYS[0], DAYS[-1])
    assert (
        real.join(events, left_on=["symbol", "event_day"], right_on=["symbol", "day"]).height
        == real.height
    )
    after = {d: DAYS[i + 1] for i, d in enumerate(DAYS[:-1])}
    assert all(after[e] == x for e, x in real.select("event_day", "entry_day").iter_rows())
    assert "SPY" not in real["symbol"].to_list() and t["exit_day"].max() < date(2024, 2, 1)  # type: ignore[operator]
    late = t.filter(pl.col("variant") == "late").join(
        real.filter(pl.col("hold") == 5).select("symbol", "event_day", pl.col("entry_day").alias("first")),
        on=["symbol", "event_day"])  # fmt: skip
    assert all(after[a] == b for a, b in late.select("first", "entry_day").iter_rows())
    stops = t.filter(pl.col("reason") == "stop")
    assert (
        stops.height and (stops["r_gross"] <= -1.0 + 1e-9).all()
    )  # a stop loses 1R or more (gaps)
    assert ((t["r_gross"] - t["cost_r"] - t["r"]).abs() < 1e-9).all() and (t["cost_r"] > 0).all()


def test_random_twins_stay_away_from_earnings(synthetic: Store, result: SwingResult) -> None:
    twins = result.trades.filter(pl.col("variant") == "random")
    events = earnings_days(synthetic, DAYS, DAYS[0], DAYS[-1])
    index = {d: i for i, d in enumerate(DAYS)}
    for symbol, entry in twins.select("symbol", "entry_day").iter_rows():
        own = [index[d] for d in events.filter(pl.col("symbol") == symbol)["day"].to_list()]
        signal_day = index[entry] - 1
        assert all(abs(signal_day - e) > 5 for e in own)


def test_the_holdout_and_missing_filings(synthetic: Store, tmp_path: Path) -> None:
    cfg = desk()
    with pytest.raises(HoldoutError):
        run_swing(synthetic, cfg, START, cfg.research.holdout_start)
    with pytest.raises(FileNotFoundError, match="d data filings"):
        run_swing(Store(tmp_path), cfg, START, END)


def test_the_report(result: SwingResult) -> None:
    cfg = desk().model_copy(update={"swing": DeskSwing(horizons=(2, 5), hold_days=5)})
    text = "\n".join(lines(result.trades, cfg, START, END))
    assert "System D swing test 2023-12-01 to 2024-01-31" in text
    assert (
        "\nlong     5d" in text
        and "\nshort    2d" in text
        and "Average R per year, held 5 days" in text
    )
    assert "Gate (" in text and "Avanza" in text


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


def test_the_swing_command(project: Path) -> None:
    runner = CliRunner()
    run = runner.invoke(
        app, ["d", "swing", "--start", "2023-12-01", "--end", "2024-01-31", "--workers", "1"]
    )
    assert run.exit_code == 0, run.output
    assert "System D swing test" in run.output and "long " in run.output
    assert list((project / "backtests").glob("*-swing-trades.parquet"))
    assert list((project / "backtests").glob("*-swing-report.txt"))
    sealed = runner.invoke(app, ["d", "swing", "--end", "2025-01-02"])
    assert sealed.exit_code == 1 and "sealed holdout" in sealed.output
