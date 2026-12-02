"""System D's strategy lab: the rules of docs/D_LAB.md, the pass bar, and that a real
effect is found while noise is not."""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path

import polars as pl
import pytest
from typer.testing import CliRunner

from papertrader.cli import app
from papertrader.config import DeskLab, get_settings
from papertrader.d.backtest import HoldoutError
from papertrader.d.lab import LabResult, _rsi2, judge, lines, months, run_lab, side_cost
from papertrader.d.store import Store

from .lab_data import DAYS, build, desk

START, END = date(2020, 1, 2), date(2023, 12, 31)
PROJECT_ROOT = Path(__file__).resolve().parents[2]


def config():  # type: ignore[no-untyped-def]
    return desk().model_copy(update={"lab": DeskLab(min_trades=30, min_months=30)})


@pytest.fixture(scope="module")
def store(tmp_path_factory: pytest.TempPathFactory) -> Store:
    return build(tmp_path_factory.mktemp("lab"))


@pytest.fixture(scope="module")
def result(store: Store) -> LabResult:
    return run_lab(store, config(), START, END)


def test_a_real_effect_passes_and_noise_does_not(result: LabResult) -> None:
    verdicts = {v.strategy: v for v in judge(result.trades, config())}
    tlt = verdicts["tlt_month_end"]
    assert tlt.passed and tlt.t >= 3 and tlt.mean_bps > 50  # the planted month-end effect
    assert [v.strategy for v in verdicts.values() if v.passed] == ["tlt_month_end"]


def test_month_end_and_turn_of_month_days(result: LabResult) -> None:
    t = result.trades.filter(pl.col("variant") == "signal")
    split = {(m[0].year, m[0].month): m for m in months(DAYS)}
    for d1, d2 in (
        t.filter(pl.col("strategy") == "tlt_month_end").select("entry_day", "exit_day").iter_rows()
    ):
        month = split[(d1.year, d1.month)]
        assert d1 == month[-5] and d2 == month[-1]
    for d1, d2 in (
        t.filter(pl.col("strategy") == "turn_of_month").select("entry_day", "exit_day").iter_rows()
    ):
        assert d1 == split[(d1.year, d1.month)][-1] and d2 == split[(d2.year, d2.month)][2]


def test_rules_that_decide_at_the_close_use_the_1549_price(store: Store, result: LabResult) -> None:
    t = result.trades.filter(
        (pl.col("strategy") == "overnight_selloff") & (pl.col("variant") == "signal")
    )
    assert t.height > 0 and set(t["symbol"].unique()) <= {"SPY", "QQQ", "IWM"}
    daily = pl.concat([store.read("daily", str(y)) for y in range(2020, 2024)])
    for symbol, day, nxt in t.select("symbol", "entry_day", "exit_day").head(30).iter_rows():
        opened = daily.filter((pl.col("symbol") == symbol) & (pl.col("day") == day))["open"][0]
        late = (
            store.read("full", day.isoformat())
            .filter(pl.col("symbol") == symbol)
            .sort("ts")["close"][-1]
        )
        assert late / opened - 1 <= -0.01
        assert nxt == DAYS[DAYS.index(day) + 1]
    assert _rsi2([1.0, 2.0, 3.0]) == 100.0 and _rsi2([3.0, 2.0, 1.0]) < 1
    rsi = result.trades.filter((pl.col("strategy") == "rsi2") & (pl.col("variant") == "signal"))
    assert rsi.height > 0 and (rsi["exit_day"] > rsi["entry_day"]).all()


def test_activist_filings_are_bought_at_the_next_open(result: LabResult) -> None:
    t = result.trades.filter(
        (pl.col("strategy") == "activist_13d") & (pl.col("variant") == "signal")
    )
    assert set(t["hold"].unique()) == {20, 60, 120}
    filed = {DAYS[300 + 9 * k] for k in range(60)}  # filed at 11:00: bought the next morning
    assert all(DAYS[DAYS.index(d) - 1] in filed for d in t["entry_day"].to_list())
    assert t["spy"].drop_nulls().len() == t.height and (t["entry_at"] == "open").all()


def test_the_monthly_portfolio_is_judged_against_spy(result: LabResult) -> None:
    t = result.trades.filter(pl.col("strategy") == "reversal_monthly")
    real = t.filter(pl.col("variant") == "signal")
    assert real.height >= 20 and set(t["variant"].unique()) == {"signal", "random"}
    assert (real["entry_at"] == "open").all() and real["spy"].is_not_null().all()
    assert (real["exit_day"] > real["entry_day"]).all()


def test_costs_and_the_holdout(store: Store) -> None:
    cfg = config()
    assert side_cost(30e9, "close", False, cfg) == pytest.approx(
        0.5 / 10_000
    )  # SPY at the auction: half of 1 bp
    assert side_cost(30e9, "close", True, cfg) > side_cost(
        30e9, "close", False, cfg
    )  # sells pay the SEC fee
    assert side_cost(30e6, "1530", False, cfg) > side_cost(
        30e6, "close", False, cfg
    )  # not at an auction
    with pytest.raises(HoldoutError):
        run_lab(store, cfg, START, date(2024, 1, 2))


def test_the_report(result: LabResult) -> None:
    text = "\n".join(lines(result.trades, config(), START, END))
    assert "System D lab 2020-01-02 to 2023-12-31" in text and "fixed before this run" in text
    assert "tlt_month_end" in text and "PASS" in text and "Baselines" in text
    assert "activist_13d by holding time" in text and "Passed: tlt_month_end." in text


@pytest.fixture
def project(tmp_path: Path, store: Store, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    shutil.copy(PROJECT_ROOT / "config" / "d.yaml", tmp_path / "d.yaml")
    copy = tmp_path / "store"
    shutil.copytree(store.root, copy)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'app.db'}")
    monkeypatch.setenv("PAPERTRADER_CONFIG", str(tmp_path / "d.yaml"))
    monkeypatch.setenv("D_STORE", str(copy))
    get_settings.cache_clear()
    yield copy
    get_settings.cache_clear()


def test_the_lab_command(project: Path) -> None:
    runner = CliRunner()
    run = runner.invoke(app, ["d", "lab", "--start", "2020-01-02", "--end", "2023-12-31",
                              "--only", "tlt_month_end", "--only", "gld_overnight"])  # fmt: skip
    assert run.exit_code == 0, run.output
    assert "System D lab" in run.output and "tlt_month_end" in run.output
    saved = list((project / "backtests").glob("*-lab-trades.parquet"))
    assert saved and set(pl.read_parquet(saved[0])["strategy"].unique()) == {
        "tlt_month_end",
        "gld_overnight",
    }
    assert runner.invoke(app, ["d", "lab", "--only", "moon"]).exit_code == 1
    sealed = runner.invoke(
        app, ["d", "lab", "--end", (date(2025, 1, 1) + timedelta(days=1)).isoformat()]
    )
    assert sealed.exit_code == 1 and "sealed holdout" in sealed.output
