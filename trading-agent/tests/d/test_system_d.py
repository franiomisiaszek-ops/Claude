"""System D as a fourth system: its settings, keys, tables, job, hub alerts and commands.

A, B and C must not notice it: they keep their jobs, and the hub's commands and the web
app keep showing only them until D's owner layer (phase D6).
"""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import Engine, inspect
from typer.testing import CliRunner

from papertrader.cli import app
from papertrader.config import Settings, get_settings, load_config
from papertrader.d import history as history_module
from papertrader.db.provision import own_tables, provision, verify
from papertrader.db.session import make_session_factory, make_system_engine
from papertrader.hub import SystemView, flush_all, open_views
from papertrader.notify.outbox import queue
from papertrader.runtime import Runtime
from papertrader.safety import LiveTradingForbiddenError, assert_distinct_paper_keys
from papertrader.scheduler.jobs import Jobs, specs_for
from papertrader.systems import SHOWN, SYSTEMS, check_system, schema_name

from ..conftest import PROJECT_ROOT
from ..notify.helpers import CHAT, FakeTelegram
from .fakes import NOW, FakeSource, desk

D_CONFIG = load_config(PROJECT_ROOT / "config" / "d.yaml")
runner = CliRunner()


@pytest.fixture
def d_engine(engine: Engine, database_url: str) -> Iterator[Engine]:
    """System D next to an already migrated system A."""
    d = make_system_engine(database_url, "D")
    provision(d, "D")
    yield d
    d.dispose()


def test_d_is_a_system_with_its_own_keys_and_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    assert SYSTEMS == ("A", "B", "C", "D") and SHOWN == ("A", "B", "C")
    assert check_system("d") == "D" and schema_name("D") == "sys_d"
    monkeypatch.setenv("ALPACA_D_API_KEY", "PKD1234567890")
    monkeypatch.setenv("ALPACA_D_SECRET_KEY", "secret")
    monkeypatch.setenv("D_STORE", "/somewhere/d")
    settings = Settings()
    assert (
        settings.alpaca_keys("D")[0] is not None
        and settings.alpaca_keys("D")[0].get_secret_value() == "PKD1234567890"
    )
    assert settings.d_store == Path("/somewhere/d")
    assert settings.secret_status()["ALPACA_D_API_KEY"] is True
    with pytest.raises(LiveTradingForbiddenError, match="systems A and D use the same Alpaca key"):
        assert_distinct_paper_keys({"A": "PKSAME123", "B": None, "C": None, "D": "PKSAME123"})


def test_d_yaml_holds_the_lean_desk() -> None:
    assert D_CONFIG.budget.monthly_usd == 60 and D_CONFIG.telegram.enabled is False
    data = D_CONFIG.desk.data
    assert data.max_gb == 30 and data.symbol_asof == "-" and data.in_play_top_n == 50
    assert "GLD" in data.fixed and "SPY" in data.fixed and data.crypto == ("BTC/USD",)
    assert D_CONFIG.desk.avanza.capital_sek == 10500 and D_CONFIG.desk.avanza.max_cost_r == 0.25
    assert D_CONFIG.trading.live_feed == "iex"  # the free plan: scan wide, stream narrow


def test_d_runs_only_its_data_job_and_the_others_keep_theirs() -> None:
    assert [s.name for s in specs_for("D", D_CONFIG)] == [
        "d_data",
        "d_plan",
        "d_trade",
        "d_record",
        "d_helper",
        "d_helper_score",
    ]
    for name in ("A", "B", "C"):
        assert "d_data" not in {s.name for s in specs_for(name)}
    assert "ingest" in {s.name for s in specs_for("A")}


def test_d_has_its_own_tables(d_engine: Engine, database_url: str) -> None:
    verify(d_engine, "D")
    names = {t.name for t in own_tables("D")}
    assert {"d_data_parts", "order_warnings", "job_runs", "notifications"} <= names
    if database_url.startswith("postgresql"):
        assert "d_data_parts" in inspect(d_engine).get_table_names(schema="sys_d")
        assert "d_data_parts" not in inspect(d_engine).get_table_names(schema="public")


def test_the_hub_sends_ds_alerts_but_does_not_show_d_yet(engine: Engine, d_engine: Engine,
                                                         database_url: str) -> None:  # fmt: skip
    settings = Settings(database_url=database_url)
    folder = PROJECT_ROOT / "config"
    shown = open_views(settings, folder)
    assert "D" not in shown
    backstage = open_views(settings, folder, systems=("D",))
    assert list(backstage) == ["D"] and backstage["D"].config.budget.monthly_usd == 60
    with make_session_factory(d_engine)() as session:
        queue(session, "alert", "ALERT · d_data: the store is full")
        session.commit()
    fake = FakeTelegram()
    views: dict[str, SystemView] = {**shown, **backstage}
    reports = flush_all(views, fake.client(), CHAT, D_CONFIG.telegram)  # type: ignore[arg-type]
    assert reports["D"].sent == 1  # type: ignore[index]
    assert "<b>[D] ALERT · d_data: the store is full</b>" in fake.texts()
    for view in views.values():
        view.engine.dispose()


def d_runtime(d_engine: Engine, tmp_path: Path, **keys: str) -> Runtime:
    settings = Settings(d_store=tmp_path / "store", **keys)  # type: ignore[arg-type]
    config = D_CONFIG.model_copy(update={"desk": desk()})
    return Runtime(settings, config, d_engine, make_session_factory(d_engine), "D")


def test_the_nightly_data_job(
    d_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting = Jobs(d_runtime(d_engine, tmp_path), broker=lambda: None, now=lambda: NOW)
    outcome = waiting.run("d_data", manual=True)
    assert outcome.status == "skipped" and "ALPACA_D_API_KEY" in outcome.detail

    monkeypatch.setattr(history_module, "make_source", lambda _settings, _cfg: FakeSource())
    runtime = d_runtime(d_engine, tmp_path, alpaca_d_api_key="PKD1", alpaca_d_secret_key="s")
    ready = Jobs(runtime, broker=lambda: None, now=lambda: NOW + timedelta(minutes=1))
    outcome = ready.run("d_data", manual=True)
    assert outcome.status == "succeeded", outcome.detail
    assert "history complete" in outcome.detail and outcome.details["files"] > 50
    assert (tmp_path / "store" / "daily" / "2024.parquet").is_file()


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    shutil.copy(PROJECT_ROOT / "config" / "d.yaml", tmp_path / "d.yaml")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'data' / 'app.db'}")
    monkeypatch.setenv("PAPERTRADER_CONFIG", str(tmp_path / "d.yaml"))
    monkeypatch.setenv("D_STORE", str(tmp_path / "store"))
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


def test_the_d_commands(project: Path) -> None:
    assert (
        runner.invoke(app, ["db", "upgrade"]).exit_code == 0
    )  # system A sets up the shared tables
    costs = runner.invoke(app, ["d", "costs"])
    assert costs.exit_code == 0, costs.output
    assert (
        "$100 million" in costs.output
        and "0.26R" in costs.output
        and "too expensive to copy" in costs.output
    )
    wider = runner.invoke(app, ["d", "costs", "--stop", "0.05"])
    assert "worth copying" in wider.output
    status = runner.invoke(app, ["d", "data", "status"])
    assert status.exit_code == 0, status.output
    assert "0.00 GB of 30 GB" in status.output and "keys are not in .env yet" in status.output
    download = runner.invoke(app, ["d", "data", "download", "--minutes", "1"])
    assert download.exit_code == 1 and "ALPACA_D_API_KEY" in download.output


def test_the_news_check_and_asking_again_for_empty_days(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert runner.invoke(app, ["db", "upgrade"]).exit_code == 0
    monkeypatch.setattr(history_module, "make_source", lambda _settings, _cfg: FakeSource())
    check = runner.invoke(app, ["d", "data", "news-check"])
    assert check.exit_code == 0, check.output
    assert (
        "all stocks" in check.output
        and "2016-06-01" in check.output
        and "2026-11-02" in check.output
    )
    again = runner.invoke(app, ["d", "data", "download", "--minutes", "1", "--retry-empty", "news"])
    assert again.exit_code == 0, again.output
