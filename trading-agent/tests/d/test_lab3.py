"""Lab v3 (docs/D_LAB.md): the SEC insider files, the cluster and routine rules, tender
offers held to the buyout, the stricter pass bar, and the commands."""

from __future__ import annotations

import io
import shutil
import zipfile
from collections.abc import Iterator
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import polars as pl
import pytest
from typer.testing import CliRunner

from papertrader.cli import app
from papertrader.config import DeskConfig, DeskLab, get_settings
from papertrader.d import extra as extra_module
from papertrader.d.backtest import HoldoutError
from papertrader.d.filings import FILING_SCHEMA
from papertrader.d.insiders import (
    INSIDER_SCHEMA,
    InsiderDataError,
    parse_quarter,
    read_insiders,
    refresh,
)
from papertrader.d.lab import LabResult
from papertrader.d.lab3 import insider_events, judge3, lines3, monthly_t, routine_insiders, run_lab3
from papertrader.d.store import Store

from .lab_data import DAYS, build, desk

START, END = date(2020, 1, 2), date(2023, 12, 31)
PROJECT_ROOT = Path(__file__).resolve().parents[2]
NY = ZoneInfo("America/New_York")
CLUSTERED = [f"K{i:03d}" for i in range(40)]  # insiders cluster three times each; the price follows
BOUGHT_OUT = [
    f"K{i:03d}" for i in range(60, 70)
]  # tender offers that closed: no bars after 30 days
STILL_OPEN = [f"K{i:03d}" for i in range(70, 80)]  # tender offers still trading after 120 days


def cik(symbol: str) -> str:
    return f"{int(symbol[1:]) + 100:010d}"  # as tests/d/lab_data.py numbers them


# --------------------------------------------------------------------------- the SEC's zip


def _tsv(header: list[str], rows: list[list[str]]) -> str:
    return "\n".join("\t".join(r) for r in [header, *rows]) + "\n"


def quarter_zip() -> bytes:
    sub = _tsv(["ACCESSION_NUMBER", "FILING_DATE", "PERIOD_OF_REPORT", "DOCUMENT_TYPE", "ISSUERCIK", "ISSUERNAME",
                "ISSUERTRADINGSYMBOL", "REMARKS"],
               [["a1", "04-JAN-2016", "31-DEC-2015", "4", "123", "Acme Inc", "brk-b", ""],
                ["a2", "05-JAN-2016", "31-DEC-2015", "4/A", "123", "Acme Inc", "BRK-B", ""],
                ["a3", "06-JAN-2016", "05-JAN-2016", "4", "456", "Beta Corp", "BETA", "a remark"]])  # fmt: skip
    trans = _tsv(["ACCESSION_NUMBER", "NONDERIV_TRANS_SK", "TRANS_DATE", "TRANS_CODE", "TRANS_SHARES",
                  "TRANS_PRICEPERSHARE", "TRANS_ACQUIRED_DISP_CD", "SHRS_OWND_FOLWNG_TRANS"],
                 [["a1", "1", "31-DEC-2015", "P", "1000.0", "10.5", "A", "5000"],
                  ["a1", "2", "31-DEC-2015", "M", "500.0", "1.0", "A", "5500"],  # an option exercise
                  ["a2", "3", "31-DEC-2015", "P", "1000.0", "10.5", "A", "5000"],  # an amendment
                  ["a3", "4", "05-JAN-2016", "S", "200.0", "", "D", "100"]])  # fmt: skip
    owners = _tsv(["ACCESSION_NUMBER", "RPTOWNERCIK", "RPTOWNERNAME", "RPTOWNER_RELATIONSHIP", "RPTOWNER_TITLE"],
                  [["a1", "0000000005", "A FAMILY TRUST", "Other", ""],
                   ["a1", "0000000009", "DOE JANE", "Director", ""],
                   ["a2", "0000000009", "DOE JANE", "Director", ""],
                   ["a3", "0000000011", "ROE RICHARD", "Officer", "Chief Financial Officer"]])  # fmt: skip
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("SUBMISSION.tsv", sub)
        z.writestr("NONDERIV_TRANS.tsv", trans)
        z.writestr("REPORTINGOWNER.tsv", owners)
    return out.getvalue()


def test_a_quarter_keeps_open_market_trades_of_original_form_4s() -> None:
    f = parse_quarter(quarter_zip())
    assert f.columns == list(INSIDER_SCHEMA)
    assert f["accession"].to_list() == ["a1", "a3"]  # no option exercise, no amendment
    a1, a3 = f.row(0, named=True), f.row(1, named=True)
    assert a1["filed"] == date(2016, 1, 4) and a1["traded"] == date(2015, 12, 31)
    assert (
        a1["owner_cik"] == "0000000009" and a1["relation"] == "Director"
    )  # the director, not the trust
    assert (
        a1["issuer_cik"] == "0000000123"
        and a1["ticker"] == "BRK-B"
        and a1["shares"] * a1["price"] == 10_500
    )
    assert a3["code"] == "S" and a3["price"] is None and a3["title"] == "Chief Financial Officer"
    with pytest.raises(InsiderDataError, match="not a readable zip"):
        parse_quarter(b"not a zip")


def test_only_finished_quarters_are_fetched_once(tmp_path: Path) -> None:
    store, asked = Store(tmp_path), []

    def fetch(url: str) -> bytes | None:
        asked.append(url)
        return quarter_zip()

    counts = refresh(store, fetch, date(2016, 5, 2), first=(2016, 1), last=(2016, 3))
    assert counts == {"quarters": 1, "new": 1, "trades": 2}  # Q2 has not ended on 2 May
    assert asked == [
        "https://www.sec.gov/files/structureddata/data/insider-transactions-data-sets/2016q1_form345.zip"
    ]
    counts = refresh(store, fetch, date(2016, 12, 1), first=(2016, 1), last=(2016, 3))
    assert counts["new"] == 2 and len(asked) == 3 and read_insiders(store).height == 6
    with pytest.raises(InsiderDataError, match="2017 Q1"):
        refresh(store, lambda _: None, date(2018, 1, 2), first=(2017, 1), last=(2017, 1))


# --------------------------------------------------------------------------- the rules


def trade(issuer: str, owner: str, filed: date, value: float, *, code: str = "P", relation: str = "Director",
          title: str = "", traded: date | None = None, accession: str | None = None) -> dict[str, Any]:  # fmt: skip
    return {"accession": accession or f"{issuer}-{owner}-{filed}-{code}-{value}", "filed": filed, "issuer_cik": issuer,
            "ticker": issuer.upper(), "owner_cik": owner, "relation": relation, "title": title,
            "traded": traded or filed, "code": code, "shares": value / 10, "price": 10.0,
            "acquired": "A" if code == "P" else "D"}  # fmt: skip


def test_clusters_need_two_insiders_100k_and_ten_days() -> None:
    d = [x for x in DAYS if x.year == 2020]
    rows = [
        trade("a", "x", d[10], 60_000), trade("a", "y", d[19], 50_000, relation="Officer", title="President & CEO"),
        trade("b", "x", d[10], 60_000), trade("b", "y", d[20], 50_000),  # 11 trading days apart
        trade("c", "x", d[10], 40_000), trade("c", "y", d[12], 40_000),  # $80,000
        trade("e", "x", d[10], 90_000), trade("e", "x", d[12], 90_000),  # one person
        trade("f", "x", d[10], 90_000, relation="TenPercentOwner"), trade("f", "y", d[12], 90_000),
        trade("g", "x", d[10], 90_000), trade("g", "y", d[12], 90_000, code="S"),  # a sale
    ]  # fmt: skip
    for year in (2017, 2018, 2019):  # "r" trades every June: routine in 2020
        rows.append(trade("h", "r", date(year, 6, 12), 5_000, code="S", traded=date(year, 6, 9)))
    rows += [trade("h", "r", d[100], 90_000), trade("h", "z", d[102], 90_000)]
    frame = pl.DataFrame(rows, schema=INSIDER_SCHEMA)
    assert routine_insiders(frame).rows() == [("h", "r", 2020)]
    events = insider_events(frame, DAYS)
    assert events.rows() == [("a", "A", d[19], True)]
    later = pl.DataFrame([*rows, trade("a", "w", d[25], 60_000)], schema=INSIDER_SCHEMA)
    assert insider_events(later, DAYS)["filed"].to_list() == [
        d[19],
        d[25],
    ]  # still inside the window


# --------------------------------------------------------------------------- a whole run


def _ny(d: date, clock: time) -> datetime:
    return datetime.combine(d, clock, NY).astimezone(UTC)


def lab3_store(root: Path) -> Store:
    """lab_data's history, plus insider clusters that are followed by an 8% rise over 63 days,
    a routine decoy, and tender offers (half bought out after 30 days)."""
    store = build(root)
    rows: list[dict[str, Any]] = []
    entries: dict[str, list[int]] = {s: [] for s in CLUSTERED}
    for k, s in enumerate(CLUSTERED):
        for j in range(3):
            i = 270 + 7 * k + 330 * j
            rows.append(trade(cik(s), "d1", DAYS[i], 80_000))
            rows.append(trade(cik(s), "o2", DAYS[i + 2], 80_000, relation="Officer",
                              title="Chief Executive Officer" if k % 2 == 0 else "VP Sales"))  # fmt: skip
            entries[s].append(i + 3)
    for year in (2017, 2018, 2019):
        rows.append(trade(cik("K040"), "r", date(year, 6, 12), 50_000))
    rows += [trade(cik("K040"), "r", DAYS[500], 90_000), trade(cik("K040"), "n", DAYS[502], 90_000)]
    store.write("meta", "sec_insiders/all", pl.DataFrame(rows, schema=INSIDER_SCHEMA))
    factor: dict[tuple[str, date], float] = {}
    for s, starts in entries.items():
        for i, d in enumerate(DAYS):
            f = 1.0
            for e in starts:
                f *= 1 + 0.08 * min(max(i - e + 1, 0), 63) / 63
            factor[(s, d)] = f
    cut = {s: DAYS[400 + 37 * j + 30] for j, s in enumerate(BOUGHT_OUT)}
    for part in store.parts("daily"):
        g = store.read("daily", part)
        mult = pl.Series(
            [factor.get((s, d), 1.0) for s, d in g.select("symbol", "day").iter_rows()]
        )
        g = g.with_columns([pl.col(c) * mult for c in ("open", "high", "low", "close", "vwap")])
        keep = [d <= cut.get(s, d) for s, d in g.select("symbol", "day").iter_rows()]
        store.write("daily", part, g.filter(pl.Series(keep)))
    filings = store.read("meta", "sec_filings")
    extra = []
    for j, s in enumerate(BOUGHT_OUT + STILL_OPEN):
        day = DAYS[400 + 37 * j]
        extra += [
            (cik(s), _ny(day, time(10, 0)), "SC TO-T", ""),
            (cik(s), _ny(DAYS[405 + 37 * j], time(17, 0)), "SC 14D9", ""),
        ]
    store.write("meta", "sec_filings", pl.concat([filings, pl.DataFrame(
        {"cik": [e[0] for e in extra], "accepted": [e[1] for e in extra], "form": [e[2] for e in extra],
         "items": [e[3] for e in extra]}, schema=FILING_SCHEMA)]).sort(["cik", "accepted"]))  # fmt: skip
    return store


def config() -> DeskConfig:
    return desk().model_copy(update={"lab": DeskLab(v3_min_trades=30)})


@pytest.fixture(scope="module")
def store(tmp_path_factory: pytest.TempPathFactory) -> Store:
    return lab3_store(tmp_path_factory.mktemp("lab3"))


@pytest.fixture(scope="module")
def result(store: Store) -> LabResult:
    return run_lab3(store, config(), START, END)


def test_the_planted_insider_effect_passes_and_tender_offers_do_not(result: LabResult) -> None:
    verdicts = {v.strategy: v for v in judge3(result.trades, config())}
    insiders, tenders = verdicts["insider_clusters"], verdicts["tender_offer"]
    assert (
        insiders.passed
        and insiders.t >= 3.5
        and insiders.excess_bps > 400
        and insiders.net_bps > insiders.random_bps
    )
    assert insiders.months < insiders.n  # t counts months, not trades
    assert not tenders.passed


def test_insiders_are_bought_the_day_after_the_filing(result: LabResult) -> None:
    t = result.trades.filter(pl.col("strategy") == "insider_clusters")
    real = t.filter(pl.col("variant") == "signal")
    assert set(real["hold"].unique()) == {21, 42, 63} and set(real["symbol"].unique()) <= set(
        CLUSTERED
    )
    filed = {DAYS[270 + 7 * k + 330 * j + 2] for k in range(40) for j in range(3)}
    assert all(DAYS[DAYS.index(d) - 1] in filed for d in real["entry_day"].to_list())
    late = t.filter(pl.col("variant") == "late")
    assert late.height and all(
        DAYS[DAYS.index(d) - 2] in filed for d in late["entry_day"].to_list()
    )
    assert (
        t.filter(pl.col("variant") == "random").height > 0 and "K040" not in t["symbol"].to_list()
    )  # routine
    chief = real.filter(pl.col("note") == "chief")["symbol"].unique().to_list()
    assert chief and all(int(s[1:]) % 2 == 0 for s in chief)


def test_tender_offers_are_held_to_the_buyout(result: LabResult) -> None:
    t = result.trades.filter(
        (pl.col("strategy") == "tender_offer") & (pl.col("variant") == "signal")
    )
    assert t.height == len(BOUGHT_OUT + STILL_OPEN)  # the SC 14D9 five days later is the same bid
    out = t.filter(pl.col("note") == "bought out")
    assert sorted(out["symbol"].to_list()) == BOUGHT_OUT and set(out["hold"].to_list()) == {30}
    assert set(t.filter(pl.col("note") != "bought out")["hold"].to_list()) == {120}
    assert (
        (t["entry_at"] == "open").all()
        and (t["exit_at"] == "close").all()
        and t["spy"].is_not_null().all()
    )


def test_the_report_and_the_holdout(store: Store, result: LabResult) -> None:
    text = "\n".join(lines3(result.trades, config(), START, END))
    assert "System D lab v3 2020-01-02 to 2023-12-31" in text and "fixed 6 Dec 2026" in text
    assert (
        "bought a day later" in text
        and "CEO or CFO buying" in text
        and "bought out within 120 days: 56%" in text
    )
    assert "Passed: insider_clusters." in text and "Avanza" in text
    with pytest.raises(HoldoutError):
        run_lab3(store, config(), START, date(2024, 1, 2))
    months, mean, t = monthly_t(
        pl.DataFrame({"entry_day": [date(2020, 1, 2)] * 3, "x": [1.0, 2.0, 3.0]}), pl.col("x")
    )
    assert months == 1 and mean != mean and t != t  # one month: no t


# --------------------------------------------------------------------------- the commands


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


def test_the_commands(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()
    assert runner.invoke(app, ["db", "upgrade"]).exit_code == 0
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    get_settings.cache_clear()
    missing = runner.invoke(app, ["d", "data", "insiders"])
    assert missing.exit_code == 1 and "SEC_USER_AGENT" in missing.output
    monkeypatch.setenv("SEC_USER_AGENT", "papertrader test contact")
    get_settings.cache_clear()
    seen: list[str] = []

    def fake_fetch(timeout: float = 60.0, user_agent: str = "") -> Any:
        seen.append(user_agent)
        return lambda url: quarter_zip()

    monkeypatch.setattr(extra_module, "http_fetch", fake_fetch)
    download = runner.invoke(app, ["d", "data", "insiders"])
    assert download.exit_code == 0, download.output
    assert seen == ["papertrader test contact"] and "48 quarters kept (48 new)" in download.output
    run = runner.invoke(
        app, ["d", "lab3", "--start", "2020-01-02", "--end", "2023-12-31", "--only", "tender_offer"]
    )
    assert run.exit_code == 0, run.output
    assert "System D lab v3" in run.output and "tender_offer" in run.output
    saved = list((project / "backtests").glob("*-lab3-trades.parquet"))
    assert saved and set(pl.read_parquet(saved[0])["strategy"].unique()) == {"tender_offer"}
    assert runner.invoke(app, ["d", "lab3", "--only", "moon"]).exit_code == 1
    sealed = runner.invoke(app, ["d", "lab3", "--end", "2025-01-02"])
    assert sealed.exit_code == 1 and "sealed holdout" in sealed.output
