"""System D's premium sleeves and the machine (docs/D_LAB.md, lab v2)."""

from __future__ import annotations

import io
import math
import shutil
import zipfile
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import numpy as np
import polars as pl
import pytest
from typer.testing import CliRunner

from papertrader.cli import app
from papertrader.config import get_settings
from papertrader.d import extra as extra_module
from papertrader.d.extra import (
    BINANCE_URL,
    CBOE_URL,
    FRED_URL,
    parse_binance,
    parse_cboe,
    parse_fred,
    refresh,
)
from papertrader.d.lab import Prices
from papertrader.d.machine import (
    GROSS_CAP,
    VOL_CAP,
    MachineResult,
    combine,
    donchian_signal,
    lines,
    run_machine,
    spy_trend,
    vol_gated,
)
from papertrader.d.store import DAILY_SCHEMA, Store

from .lab_data import build, desk

START, END = date(2020, 1, 2), date(2023, 12, 31)
PROJECT_ROOT = Path(__file__).resolve().parents[2]


# --------------------------------------------------------------------------- the free data


def kline_zip(rows: list[tuple[int, float]], header: bool = False) -> bytes:
    text = ("open_time,open,high,low,close,volume\n" if header else "") + "".join(
        f"{t},{c},{c},{c},{c},10,0,0,0,0,0,0\n" for t, c in rows
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        z.writestr("k.csv", text)
    return buffer.getvalue()


def test_the_three_formats() -> None:
    vix = parse_cboe(
        "DATE,OPEN,HIGH,LOW,CLOSE\n01/02/1990,17.24,17.24,17.24,17.24\n12/31/2024,16.0,18.0,15.5,17.35\n"
    )
    assert vix.rows() == [(date(1990, 1, 2), 17.24), (date(2024, 12, 31), 17.35)]
    tbill = parse_fred(
        "observation_date,DTB3\n2024-01-02,5.24\n2024-01-03,.\n2024-01-04,\n2024-01-05,5.20\n"
    )
    assert tbill.rows() == [
        (date(2024, 1, 2), pytest.approx(0.0524)),
        (date(2024, 1, 5), pytest.approx(0.052)),
    ]
    assert parse_fred("DATE,DTB3\n2016-01-04,0.22\n").rows() == [
        (date(2016, 1, 4), pytest.approx(0.0022))
    ]
    ms = int(datetime(2017, 8, 17, tzinfo=UTC).timestamp() * 1000)
    us = int(datetime(2025, 3, 1, tzinfo=UTC).timestamp() * 1_000_000)  # microseconds from 2025
    bars = pl.concat(
        [
            parse_binance(kline_zip([(ms, 4300.0)], header=True), "BTC"),
            parse_binance(kline_zip([(us, 86000.0)]), "BTC"),
        ]
    )
    assert bars.select("day", "close").rows() == [
        (date(2017, 8, 17), 4300.0),
        (date(2025, 3, 1), 86000.0),
    ]


def test_refresh_writes_and_keeps_finished_months(tmp_path: Path) -> None:
    store = Store(tmp_path)
    calls: list[str] = []
    start = int(datetime(2017, 8, 1, tzinfo=UTC).timestamp() * 1000)

    def fetch(url: str) -> bytes | None:
        calls.append(url)
        if "cboe" in url:
            return b"DATE,OPEN,HIGH,LOW,CLOSE\n01/03/2017,1,1,1,14.0\n"
        if "fred" in url:
            return b"observation_date,DTB3\n2017-01-03,0.5\n"
        if "2017-08" in url:
            return kline_zip([(start + k * 86_400_000, 100.0 + k) for k in range(31)])
        return None

    counts = refresh(store, fetch, date(2017, 10, 15))
    assert (
        counts["vix"] == 1 and counts["tbill"] == 1 and counts["crypto_daily"] == 62
    )  # BTC and ETH, August
    assert store.read("meta", "vix")["vix3m"].to_list() == [14.0]
    assert CBOE_URL.format(name="VIX3M") in calls and FRED_URL in calls
    assert (
        BINANCE_URL.format(pair="BTCUSDT", year=2017, month=10) not in calls
    )  # October is not finished
    calls.clear()
    refresh(store, fetch, date(2017, 10, 15))
    assert (
        BINANCE_URL.format(pair="BTCUSDT", year=2017, month=8) not in calls
    )  # kept, not fetched again


# --------------------------------------------------------------------------- the sleeves


def test_donchian_signal() -> None:
    rising = [100 * 1.01**k for k in range(400)]
    assert donchian_signal(rising)[-1] == 1.0
    falling = rising + [rising[-1] * 0.98**k for k in range(1, 200)]
    assert donchian_signal(falling)[-1] == 0.0
    assert 0 < donchian_signal(rising[:50])[-1] <= 1.0  # only the short lookbacks exist yet


def daily(symbol: str, closes: list[float], days: list[date]) -> pl.DataFrame:
    return pl.DataFrame({"symbol": symbol, "day": days, "open": closes, "high": closes, "low": closes,
                         "close": closes, "volume": 1e8, "trades": 1, "vwap": closes, "split": 1.0},
                        schema=DAILY_SCHEMA)  # fmt: skip


def test_the_trend_sleeve_follows_the_200_day_average() -> None:
    days = [date(2020, 1, 1) + timedelta(days=k) for k in range(300)]
    spy = [100 * 1.001**k for k in range(250)] + [100 * 1.001**249 * 0.97**k for k in range(1, 51)]
    sso = [50 * 1.002**k for k in range(250)] + [50 * 1.002**249 * 0.94**k for k in range(1, 51)]
    prices = Prices.of(pl.concat([daily("SPY", spy, days), daily("SSO", sso, days)]))
    late = {("SPY", d): c for d, c in zip(days, spy, strict=False)}
    out = spy_trend(prices, days, late, dict.fromkeys(days, 0.05), 2.0, desk())
    by_day = dict(out.select("day", "r").iter_rows())
    assert by_day[days[230]] == pytest.approx(0.002)  # above the average: SSO's return
    assert by_day[days[299]] == pytest.approx(0.05 / 252)  # well below: T-bills


def test_the_volatility_gate() -> None:
    days = [date(2021, 1, 4) + timedelta(days=k) for k in range(40)]
    spy = [400 * (1 + 0.001 * ((-1) ** k)) for k in range(40)]  # calm: realized volatility near 1.6
    vixy = [20 * 0.99**k for k in range(40)]
    prices = Prices.of(pl.concat([daily("SPY", spy, days), daily("VIXY", vixy, days)]))
    calm = pl.DataFrame({"day": days, "vix": [15.0] * 40, "vix3m": [17.0] * 40})
    out = vol_gated(prices, days, calm, dict.fromkeys(days, 0.0), desk())
    later = out.filter(pl.col("day") >= days[20])
    assert later["r"].min() == pytest.approx(0.005 - 0.0095 / 252, rel=1e-3)  # -0.5x of a 1% fall
    inverted = calm.with_columns(
        pl.col("vix3m") * 0.8
    )  # the curve inverted, premium still positive
    flat = vol_gated(prices, days, inverted, dict.fromkeys(days, 0.0), desk()).filter(
        pl.col("day") >= days[20]
    )
    assert (flat["r"].abs() < 1e-9).all()  # neither rule holds: T-bills (at 0%)


# --------------------------------------------------------------------------- the machine


def sleeve(values: np.ndarray, days: list[date]) -> pl.DataFrame:
    return pl.DataFrame({"day": days, "r": values, "rf": 0.0, "bench": values})


def test_the_machine_targets_ten_percent_and_respects_its_caps() -> None:
    rng = np.random.default_rng(1)
    days = [date(2018, 1, 1) + timedelta(days=k) for k in range(1000)]
    loud = rng.normal(0.0008, 0.02, 1000)  # about 32% volatility
    quiet = rng.normal(0.0003, 0.003, 1000)  # about 5%
    gated = rng.normal(0.001, 0.03, 1000)
    out = combine({"a": sleeve(loud, days), "b": sleeve(quiet, days), "vol_gated": sleeve(gated, days)}, days,
                  dict.fromkeys(days, 0.0))  # fmt: skip
    settled = out.tail(700)
    assert 0.07 < float(settled["r"].std()) * math.sqrt(252) < 0.13  # type: ignore[arg-type]
    assert out["gross"].max() <= GROSS_CAP + 1e-9


def test_the_drawdown_ladder_and_the_kill_rule() -> None:
    rng = np.random.default_rng(2)
    days = [date(2018, 1, 1) + timedelta(days=k) for k in range(900)]
    good = rng.normal(0.0006, 0.01, 900)
    bad = np.concatenate(
        [rng.normal(0.0006, 0.01, 300), rng.normal(-0.004, 0.01, 600)]
    )  # breaks after a year
    out = combine(
        {"good": sleeve(good, days), "bad": sleeve(bad, days)}, days, dict.fromkeys(days, 0.0)
    )
    assert (out["level"] < 1).any()  # the losses cut the risk
    late = combine({"bad": sleeve(bad, days)}, days, dict.fromkeys(days, 0.0)).tail(100)
    assert (late["gross"] == 0).all()  # two CUSUM alarms: switched off


@pytest.fixture(scope="module")
def result(tmp_path_factory: pytest.TempPathFactory) -> MachineResult:
    return run_machine(build(tmp_path_factory.mktemp("machine")), desk(), START, END)


def test_the_whole_run(result: MachineResult) -> None:
    names = [v.name for v in result.verdicts]
    assert names == ["spy_trend_2x", "vol_gated", "crypto_trend"]
    crypto = next(v for v in result.verdicts if v.name == "crypto_trend")
    assert (
        crypto.passed and crypto.sleeve.max_dd > 0.6 * crypto.benchmark.max_dd
    )  # the 2022 fall avoided
    assert not result.machine.is_empty() and result.machine["day"].min() >= START  # type: ignore[operator]
    text = "\n".join(lines(result, desk()))
    assert (
        "System D machine" in text and "crypto_trend" in text and "PASS" in text and "60/40" in text
    )
    assert "vol_gated" in text and VOL_CAP == 0.25


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    shutil.copy(PROJECT_ROOT / "config" / "d.yaml", tmp_path / "d.yaml")
    store = build(tmp_path / "store")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'app.db'}")
    monkeypatch.setenv("PAPERTRADER_CONFIG", str(tmp_path / "d.yaml"))
    monkeypatch.setenv("D_STORE", str(store.root))
    get_settings.cache_clear()
    yield store.root
    get_settings.cache_clear()


def test_the_commands(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()
    assert runner.invoke(app, ["db", "upgrade"]).exit_code == 0
    run = runner.invoke(app, ["d", "machine", "--start", "2020-01-02", "--end", "2023-12-31",
                              "--sleeve", "crypto_trend", "--sleeve", "spy_trend_2x"])  # fmt: skip
    assert run.exit_code == 0, run.output
    assert "System D machine" in run.output and "machine " in run.output
    assert list((project / "backtests").glob("*-machine-report.txt"))

    def offline(url: str) -> bytes | None:
        raise extra_module.ExtraDataError("no network in tests")

    monkeypatch.setattr(extra_module, "http_fetch", lambda: offline)
    failed = runner.invoke(app, ["d", "data", "extra"])
    assert failed.exit_code == 1 and "no network" in failed.output


def test_opening_the_holdout_once(tmp_path: Path) -> None:
    from papertrader.d.machine import record_holdout

    store = build(tmp_path / "store")
    sealed = run_machine(store, desk(), START, None, holdout=True)  # through the last day with data
    assert sealed.end == date(2024, 6, 28) and sealed.machine["day"].max() > date(2024, 1, 1)  # type: ignore[operator]
    text = "\n".join(lines(sealed, desk()))
    assert "THE HOLDOUT (2024-01-01 to 2024-06-28" in text
    normal = run_machine(store, desk(), START, END)
    assert [v.passed for v in sealed.verdicts] == [
        v.passed for v in normal.verdicts
    ]  # chosen on the same years
    assert "THE HOLDOUT" not in "\n".join(lines(normal, desk()))
    assert record_holdout(store, [], datetime(2026, 12, 3, tzinfo=UTC)) is None
    again = record_holdout(store, [], datetime(2026, 12, 4, tzinfo=UTC))
    assert again is not None and "2026-12-03" in again  # a second look is never silent
