"""SEC filings as the news of D's backtest years: matching, timing, unknown news."""

from __future__ import annotations

import json
import shutil
import zipfile
from collections.abc import Iterator
from datetime import date, time
from pathlib import Path
from typing import Any

import polars as pl
import pytest
from typer.testing import CliRunner

from papertrader.cli import app
from papertrader.config import get_settings
from papertrader.d import filings as filings_module
from papertrader.d.features import news_flags
from papertrader.d.filings import FilingsError, SecNews, alpaca_ticker, build, normal_name, refresh
from papertrader.d.store import Store
from papertrader.d.symbols import SYMBOL_SCHEMA
from papertrader.ingest.timeutil import at_new_york

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def block(*filings: tuple[str, str, str]) -> dict[str, list[Any]]:
    """EDGAR's parallel lists: (form, accepted, items)."""
    return {
        "accessionNumber": [f"0000-{i}" for i in range(len(filings))],
        "form": [f[0] for f in filings], "acceptanceDateTime": [f[1] for f in filings],
        "items": [f[2] for f in filings],
    }  # fmt: skip


def company(cik: int, name: str, tickers: list[str], recent: dict[str, Any], *, former: list[str] = (),  # type: ignore[assignment]
            pages: list[dict[str, Any]] = ()) -> dict[str, Any]:  # type: ignore[assignment]  # fmt: skip
    return {"cik": str(cik), "entityType": "operating", "name": name, "tickers": tickers,
            "formerNames": [{"name": n, "from": "2000-01-01", "to": "2020-01-01"} for n in former],
            "filings": {"recent": recent, "files": list(pages)}}  # fmt: skip


def archive(path: Path) -> Path:
    files = {
        # Current ticker; an earnings release before the open and an older page with 2016's filings.
        "CIK0000000001.json": company(1, "ACME CORP /DE/", ["ACME"], block(
            ("8-K", "2024-01-25T12:05:00.000Z", "2.02,9.01"), ("4", "2024-01-26T21:00:00.000Z", ""),
            ("10-Q", "2024-01-25T21:30:00.000Z", "")),
            pages=[{"name": "CIK0000000001-submissions-001.json", "filingFrom": "2015-01-01", "filingTo": "2016-12-31"}]),
        "CIK0000000001-submissions-001.json": block(("8-K", "2016-03-01T13:00:00.000Z", "8.01"),
                                                    ("8-K", "2014-03-01T13:00:00.000Z", "8.01")),
        # Delisted: no ticker any more, found by its former name.
        "CIK0000000002.json": company(2, "NEWCO HOLDINGS INC", [], block(("8-K", "2018-05-01T11:00:00.000Z", "1.01")),
                                      former=["Gone Industries, Inc."]),
        # A share class written with a dash at the SEC.
        "CIK0000000003.json": company(3, "BIG HOLDINGS", ["BRK-B"], block(("10-K", "2019-02-01T21:00:00.000Z", ""))),
        # A person filing only insider forms: skipped quickly.
        "CIK0000000004.json": company(4, "DOE JOHN", [], block(("4", "2019-02-01T21:00:00.000Z", ""))),
        # REUSE: the old company (by name, filed until 2019) and the ticker's new holder (since 2022).
        "CIK0000000007.json": company(7, "OLDCO INC", [], block(("8-K", "2017-04-03T12:00:00.000Z", "8.01"),
                                                                ("10-K", "2019-02-01T21:00:00.000Z", ""))),
        "CIK0000000008.json": company(8, "FRESH TECH INC", ["REUSE"], block(("8-K", "2023-04-03T12:00:00.000Z", "8.01"))),
        # Two companies with the same name: the name says nothing.
        "CIK0000000005.json": company(5, "TWIN INC", [], block(("8-K", "2019-02-01T21:00:00.000Z", "8.01"))),
        "CIK0000000006.json": company(6, "Twin Corp", [], block(("8-K", "2019-03-01T21:00:00.000Z", "8.01"))),
    }  # fmt: skip
    with zipfile.ZipFile(path, "w") as bundle:
        for name, data in files.items():
            bundle.writestr(name, json.dumps(data))
    return path


def symbols() -> pl.DataFrame:
    rows = [("ACME", "Acme Corp. Common Stock", "active"), ("GONE", "Gone Industries Inc", "inactive"),
            ("BRK.B", "Big Holdings Class B", "active"), ("TWIN", "Twin Inc", "inactive"),
            ("REUSE", "Oldco Inc", "active"),
            ("SPY", "SPDR S&P 500 ETF Trust", "active")]  # fmt: skip
    return pl.DataFrame(
        {"symbol": [r[0] for r in rows], "name": [r[1] for r in rows], "exchange": "NYSE",
         "status": [r[2] for r in rows], "kind": ["stock"] * (len(rows) - 1) + ["etf"],
         "tradable": True, "shortable": True, "easy_to_borrow": True}, schema=SYMBOL_SCHEMA)  # fmt: skip


def test_names_and_tickers_are_compared_the_same_way() -> None:
    assert normal_name("Tesla, Inc. Common Stock") == normal_name("TESLA INC") == "tesla"
    assert normal_name("ACME CORP /DE/") == normal_name("Acme Corp. Common Stock") == "acme"
    assert normal_name("Procter & Gamble Co") == "procter and gamble"
    assert alpaca_ticker("brk-b") == "BRK.B"


def test_companies_are_matched_to_stocks_with_their_filings(tmp_path: Path) -> None:
    mapping, filings = build(archive(tmp_path / "submissions.zip"), symbols())
    found = {(r["symbol"], r["cik"], r["how"]) for r in mapping.iter_rows(named=True)}
    assert found == {("ACME", "0000000001", "ticker"), ("GONE", "0000000002", "name"),
                     ("BRK.B", "0000000003", "ticker"), ("REUSE", "0000000008", "ticker"),
                     ("REUSE", "0000000007", "name")}  # fmt: skip
    acme = filings.filter(pl.col("cik") == "0000000001")
    assert acme["form"].to_list() == [
        "8-K",
        "8-K",
        "10-Q",
    ]  # the 2016 page read, the 2014 one and Form 4 not
    assert acme["accepted"].dt.year().to_list() == [2016, 2024, 2024]
    acme_map = mapping.filter(pl.col("symbol") == "ACME").row(0, named=True)
    assert acme_map["first"] == date(2016, 3, 1) and acme_map["last"] == date(2024, 1, 25)
    assert "0000000004" not in filings["cik"].to_list()


def test_filings_are_the_news_of_the_next_session(tmp_path: Path) -> None:
    store = Store(tmp_path / "store")
    store.write("meta", "symbols", symbols())
    store.write("meta", "calendar", pl.DataFrame(
        {"day": [date(2024, 1, 24), date(2024, 1, 25), date(2024, 1, 26)],
         "open": [at_new_york(d, time(9, 30)) for d in (date(2024, 1, 24), date(2024, 1, 25), date(2024, 1, 26))],
         "close": [at_new_york(d, time(16, 0)) for d in (date(2024, 1, 24), date(2024, 1, 25), date(2024, 1, 26))]},
        schema={"day": pl.Date, "open": pl.Datetime("us", "UTC"), "close": pl.Datetime("us", "UTC")}))  # fmt: skip

    def fetch(path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        return archive(path)

    mapping, _ = refresh(store, "papertrader test", fetch=fetch)
    assert mapping.height == 5
    assert not (store.root / "tmp" / "submissions.zip").exists()  # the big file is not kept
    days = [date(2024, 1, 24), date(2024, 1, 25), date(2024, 1, 26)]
    sec = SecNews(store, days, date(2024, 1, 1), date(2024, 1, 31))
    on_25 = sec.news(date(2024, 1, 25), ["ACME"])
    assert on_25["headline"].to_list() == [
        "SEC 8-K: results of operations (items 2.02,9.01)"
    ]  # 07:05 New York
    flags = news_flags(on_25, date(2024, 1, 25)).row(0, named=True)
    assert flags["news_pre"] and flags["earnings_pre"]
    assert sec.news(date(2024, 1, 26), ["ACME"])["headline"].to_list() == [
        "SEC 10-Q"
    ]  # 16:30: the next day's
    assert sec.known(date(2024, 1, 25), ["ACME", "GONE", "XYZ"]) == {
        "ACME"
    }  # GONE stopped filing in 2018
    assert sec.known(date(2018, 6, 1), ["GONE"]) == {"GONE"}
    assert (
        sec.known(date(2017, 4, 3), ["REUSE"])
        == sec.known(date(2023, 4, 3), ["REUSE"])
        == {"REUSE"}
    )
    assert not sec.known(date(2021, 6, 1), ["REUSE"])  # between the two companies: unknown


def test_a_bad_file_is_refused(tmp_path: Path) -> None:
    bad = tmp_path / "submissions.zip"
    bad.write_bytes(b"not a zip")
    with pytest.raises(FilingsError, match="not a readable zip"):
        build(bad, symbols())
    with pytest.raises(FilingsError, match="no symbol list"):
        refresh(Store(tmp_path / "empty"), "papertrader test", fetch=lambda p: p)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    shutil.copy(PROJECT_ROOT / "config" / "d.yaml", tmp_path / "d.yaml")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'app.db'}")
    monkeypatch.setenv("PAPERTRADER_CONFIG", str(tmp_path / "d.yaml"))
    monkeypatch.setenv("D_STORE", str(tmp_path / "store"))
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


def test_the_filings_command(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()
    assert runner.invoke(app, ["db", "upgrade"]).exit_code == 0
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    get_settings.cache_clear()
    missing = runner.invoke(app, ["d", "data", "filings"])
    assert missing.exit_code == 1 and "SEC_USER_AGENT" in missing.output
    monkeypatch.setenv("SEC_USER_AGENT", "papertrader test contact")
    get_settings.cache_clear()
    Store(project / "store").write("meta", "symbols", symbols())
    seen: dict[str, str] = {}

    def fake_download(user_agent: str, target: Path, **_: Any) -> Path:
        seen["agent"] = user_agent
        target.parent.mkdir(parents=True, exist_ok=True)
        return archive(target)

    monkeypatch.setattr(filings_module, "download", fake_download)
    run = runner.invoke(app, ["d", "data", "filings"])
    assert run.exit_code == 0, run.output
    assert seen["agent"] == "papertrader test contact"
    assert "Matched 4 of 5 stocks" in run.output and "(3 by ticker, 2 by name)" in run.output
