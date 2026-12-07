"""System D, phase D1: the data plant (store, symbols, universe, downloader, estimate)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import polars as pl
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from papertrader.config import DeskUniverse
from papertrader.d import history as history_module
from papertrader.d.clean import flag_suspect
from papertrader.d.estimate import estimate, load, sample_days, save
from papertrader.d.history import Downloader, SourceError, run_download
from papertrader.d.models import DataPart, DBase
from papertrader.d.report import coverage
from papertrader.d.store import BAR_SCHEMA, Store, StoreBusyError, StoreFullError, bars_frame
from papertrader.d.symbols import classify, clean_symbol, parse_directory, symbol_frame
from papertrader.d.universe import daily_features, split_ratios, universe_on
from papertrader.db.session import make_session_factory

from .fakes import DAYS, NOW, NY, FakeSource, desk


@pytest.fixture
def sessions(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    engine = create_engine(f"sqlite:///{tmp_path / 'd.db'}")
    DBase.metadata.create_all(engine)
    yield make_session_factory(engine)
    engine.dispose()


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(tmp_path / "store", max_gb=1)


def downloader(store: Store, sessions: sessionmaker[Session] | None, source: FakeSource | None = None,
               **data: Any) -> Downloader:  # fmt: skip
    return Downloader(store, sessions, desk(**data), source or FakeSource(), now=lambda: NOW)


# --------------------------------------------------------------------------- the store


def test_files_are_written_whole_and_counted(store: Store) -> None:
    frame = bars_frame([{"symbol": "AAA", "t": "2024-02-07T14:30:00Z", "o": 1, "h": 2, "l": 0.5, "c": 1.5,
                         "v": 100, "n": 3, "vw": 1.2}])  # fmt: skip
    size = store.write("open", "2024-02-07", frame)
    assert store.path("open", "2024-02-07") == store.root / "open" / "2024" / "2024-02-07.parquet"
    assert size > 0 and store.size() == size and store.parts("open") == ["2024-02-07"]
    assert not list(store.root.rglob("*.tmp"))  # no half-written leftovers
    back = store.read("open", "2024-02-07")
    assert back.schema == pl.Schema(BAR_SCHEMA)
    assert back["ts"][0] == datetime(2024, 2, 7, 9, 30, tzinfo=NY)  # stored in UTC, the same moment


def test_whole_dollar_prices_mixed_with_cents() -> None:
    # Alpaca's JSON writes 26 for 26.0: the first bar must not decide the column's type.
    rows = [{"symbol": "AAA", "t": "2016-02-17T05:00:00Z", "o": 26, "h": 27, "l": 25, "c": 26, "v": 1000,
             "n": 5, "vw": 26},
            {"symbol": "AAA", "t": "2016-02-18T05:00:00Z", "o": 26.1, "h": 26.9, "l": 25.5, "c": 26.45,
             "v": 1200.5, "n": 7, "vw": 26.2}]  # fmt: skip
    frame = bars_frame(rows)
    assert frame["close"].to_list() == [26.0, 26.45] and frame["volume"].dtype == pl.Float64


def test_the_store_stops_at_its_size_limit(tmp_path: Path) -> None:
    small = Store(tmp_path, max_gb=1e-9)
    small.write("meta", "x", pl.DataFrame({"a": [1]}))  # the first file fits (the store was empty)
    with pytest.raises(StoreFullError, match=r"desk\.data\.max_gb"):
        small.write("meta", "y", pl.DataFrame({"a": [1]}))


def test_only_one_download_writes_at_a_time(store: Store) -> None:
    with store.lock(), pytest.raises(StoreBusyError), store.lock():
        pass
    with store.lock():  # free again afterwards
        pass


# --------------------------------------------------------------------------- symbols


def test_symbols_are_sorted_into_stocks_etfs_and_the_rest() -> None:
    assert classify("AAPL", "Apple Inc. Common Stock", "NASDAQ") == "stock"
    assert classify("SPY", "SPDR S&P 500 ETF Trust", "ARCA") == "etf"
    assert classify("XYZW", "Xyz Acquisition Corp Warrants", "NASDAQ") == "other"
    assert classify("ABC.PRA", "ABC 5.25% Series A Preferred", "NYSE") == "other"
    assert (
        classify("IVZ", "Invesco Ltd", "NYSE", etf=False) == "stock"
    )  # the directory wins over the name
    directory = ("Symbol|Security Name|Market Category|Test Issue|Financial Status|Round Lot Size|ETF|NextShares\n"
                 "QQQ|Invesco QQQ Trust|G|N|N|100|Y|N\nZZZT|Test Stock|G|Y|N|100|N|N\n"
                 "AAPL|Apple Inc.|Q|N|N|100|N|N\nFile Creation Time: 1130202612:00|||||||")  # fmt: skip
    assert parse_directory(directory) == {"QQQ": True, "AAPL": False}
    frame = symbol_frame(
        [{"symbol": "SPY", "name": "SPDR S&P 500 ETF Trust", "exchange": "NYSEARCA", "status": "active"},
         {"symbol": "PNK", "name": "Pink Co", "exchange": "OTC", "status": "active"},
         {"symbol": "OLD", "name": "Old Corp", "exchange": "NYSE", "status": "inactive"}],
        {"SPY": True},
    )  # fmt: skip
    assert frame["symbol"].to_list() == ["OLD", "SPY"]  # OTC left out, delisted kept
    assert clean_symbol("KERX_DELISTED") == "KERX" and clean_symbol("BRK.B") == "BRK.B"
    assert clean_symbol("L0164E108") is None and clean_symbol("J010799") is None
    assert clean_symbol("N014776_DELISTED") is None
    assert frame.filter(pl.col("symbol") == "SPY")["exchange"][0] == "ARCA"


# --------------------------------------------------------------------------- bad ticks


def test_bad_ticks_are_flagged_from_earlier_bars_only() -> None:
    start = datetime(2024, 2, 7, 15, 0, tzinfo=UTC)
    rows = [{"symbol": "AAA", "t": (start + timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%SZ"), "o": 10.0,
             "h": 10.05, "l": 9.95, "c": 10.0, "v": 100, "n": 5, "vw": 10.0} for i in range(20)]  # fmt: skip
    rows[10] |= {"h": 14.0}  # one wild print, the close stays put
    rows[15] |= {"o": 12.0, "h": 12.1, "l": 11.9, "c": 12.0}  # a real jump: the close moves too
    rows[17] |= {"h": 9.0}  # impossible: the high below the open
    flagged = flag_suspect(bars_frame(rows))["suspect"].to_list()
    assert [i for i, bad in enumerate(flagged) if bad] == [10, 17]
    changed = [dict(r) for r in rows]
    changed[19] |= {"h": 99.0}
    assert (
        flag_suspect(bars_frame(changed))["suspect"].to_list()[:19] == flagged[:19]
    )  # no look-ahead


# --------------------------------------------------------------------------- the universe


def daily(rows: list[tuple[str, date, float, float, float]]) -> pl.DataFrame:
    """(symbol, day, open, close, volume) -> daily bars with split 1."""
    return pl.DataFrame(
        {"symbol": [r[0] for r in rows], "day": [r[1] for r in rows], "open": [float(r[2]) for r in rows],
         "close": [float(r[3]) for r in rows], "volume": [float(r[4]) for r in rows]},
    ).with_columns(pl.lit(1.0).alias("split"))  # fmt: skip


def test_features_use_only_the_days_before() -> None:
    days = DAYS[:8]
    frame = daily([("AAA", d, 10.0 + i, 10.0 + i, 1000.0) for i, d in enumerate(days)])
    feats = daily_features(frame, adv_days=3)
    row = feats.filter(pl.col("day") == days[5]).row(0, named=True)
    assert row["prev_close"] == 14.0 and row["prev_day"] == days[4] and row["days"] == 3
    assert row["adv"] == pytest.approx((12 + 13 + 14) * 1000 / 3)  # days 2-4, not day 5
    changed = frame.with_columns(
        pl.when(pl.col("day") >= days[5]).then(999.0).otherwise(pl.col("close")).alias("close")
    )
    assert daily_features(changed, 3).filter(pl.col("day") == days[5])["adv"][0] == row["adv"]


def test_a_split_is_never_a_gap() -> None:
    # As traded: 100 before a 2-for-1 split, 50.5 after. Adjusted: 50 and 50.5.
    days = DAYS[:3]
    raw = daily(
        [
            ("AAA", days[0], 100, 100, 1e6),
            ("AAA", days[1], 100, 100, 1e6),
            ("AAA", days[2], 50.5, 50.5, 2e6),
        ]
    )
    adjusted = daily(
        [
            ("AAA", days[0], 50, 50, 2e6),
            ("AAA", days[1], 50, 50, 2e6),
            ("AAA", days[2], 50.5, 50.5, 2e6),
        ]
    )
    with_split = split_ratios(raw.drop("split"), adjusted.drop("split"))
    assert with_split["split"].to_list() == [1.0, 1.0, 2.0]
    gap = daily_features(with_split, 2).filter(pl.col("day") == days[2])["gap"][0]
    assert gap == pytest.approx(0.01)  # +1%, not -49.5%


def test_the_universe_is_point_in_time() -> None:
    days = DAYS[:6]
    rows = []
    for i, d in enumerate(days):
        rows += [
            ("BIG", d, 50, 50, 1e6),
            ("PENNY", d, 3, 3, 1e8),
            ("THIN", d, 20, 20, 1e4),
            ("ETFX", d, 60, 60, 1e6),
        ]
        if i != 4:  # HALT did not trade on day 4
            rows.append(("HALT", d, 40, 40, 1e6))
    feats = daily_features(daily(rows), adv_days=3)
    symbols = pl.DataFrame({"symbol": ["BIG", "PENNY", "THIN", "ETFX", "HALT"], "kind": ["stock"] * 3 + ["etf", "stock"],
                            "exchange": ["NYSE"] * 5})  # fmt: skip
    cfg = DeskUniverse(min_price=5, min_dollar_volume=20e6, scan_dollar_volume=5e6, adv_days=3)
    universe = universe_on(days[5], days[4], feats, symbols, cfg, fixed=("ETFX",))
    assert universe["symbol"].to_list() == ["BIG", "ETFX"]  # PENNY < $5, THIN too thin, HALT halted
    assert universe.filter(pl.col("symbol") == "BIG")["trade"][0] is True


# --------------------------------------------------------------------------- the downloader


def test_the_history_downloads_once_and_resumes(
    store: Store, sessions: sessionmaker[Session]
) -> None:
    source = FakeSource()
    work = downloader(store, sessions, source)
    progress = work.run()
    assert progress.stopped == "" and not progress.failed
    assert store.parts("daily") == ["2023", "2024"]
    with sessions() as session:
        parts = {(p.dataset, p.part): p for p in session.scalars(select(DataPart))}
    assert parts[("daily", "2023")].status == "done" and parts[("daily", "2024")].status == "open"
    assert all(
        parts[(ds, d.isoformat())].status in ("done", "empty")
        for d in DAYS
        for ds in ("open", "full", "crypto")
    )
    bars = store.read("daily", "2024")
    assert set(bars["symbol"].unique()) == {
        "AAA",
        "BBB",
        "CCC",
        "DDD",
        "ETFX",
        "GONE",
        "SPY",
    }  # no OTC, warrants
    assert work.bad_symbols == {"BAD"}  # refused alone; its neighbours were still fetched
    assert work.refused() == {"BAD"}  # remembered: never asked again
    refusals = [c for c in source.calls if "BAD" in c["symbols"]]
    assert len(refusals) == 1  # named in the error: one refused request in all, no halving
    asked = {s for c in source.calls for s in c["symbols"]}
    assert not {"L0164E108", "N014776", "GONE_DELISTED"} & asked  # junk codes never requested
    split = bars.filter((pl.col("symbol") == "AAA") & (pl.col("day") == date(2024, 1, 22)))[
        "split"
    ][0]
    assert split == 2.0
    gone = bars.filter(pl.col("symbol") == "GONE")["day"].max()
    assert gone == date(2024, 1, 10)  # the delisted stock is in the history until it went
    bars = [c for c in source.calls if c["timeframe"] != "news"]
    assert all(c["adjustment"] in ("raw", "split") for c in bars) and all(
        len(c["symbols"]) <= 3 for c in bars
    )

    again = FakeSource()
    progress = downloader(store, sessions, again).run()
    assert not any("BAD" in c["symbols"] for c in again.calls)
    assert progress.rows == 0 and all(c["timeframe"] == "1Day" for c in again.calls) is True


def test_the_first_minutes_scan_and_the_stocks_in_play(
    store: Store, sessions: sessionmaker[Session]
) -> None:
    downloader(store, sessions).run()
    hot = date(2024, 2, 7)
    first = store.read("open", hot.isoformat())
    counts = dict(first.group_by("symbol").len().iter_rows())
    assert set(counts) == {
        "AAA",
        "BBB",
        "DDD",
        "SPY",
    }  # $3 stock, ETF and delisted ones not scanned
    assert counts["BBB"] > counts["AAA"] == 15  # BBB gapped 5%: its pre-market came too
    full = store.read("full", hot.isoformat())
    assert set(full["symbol"].unique()) == {"BBB", "AAA", "SPY"}  # top 2 in play + the fixed list
    with sessions() as session:
        note = session.scalars(
            select(DataPart.note).where(
                DataPart.dataset == "full", DataPart.part == hot.isoformat()
            )
        ).one()
    assert note is not None and '"in_play": ["BBB"' in note  # BBB's hot open ranks first
    news = store.read("news", hot.isoformat())
    assert news["symbol"].unique().to_list() == ["BBB"]  # only the stocks in play, not "ZZZ"
    assert (
        "earnings" in news["headline"][0] and news["created_at"][0].hour == 12
    )  # 07:00 New York, in UTC
    crypto = store.read("crypto", hot.isoformat())
    assert crypto.height == 1440 and crypto["symbol"][0] == "BTC/USD"


def test_a_day_without_headlines_is_known_to_have_none(
    store: Store, sessions: sessionmaker[Session]
) -> None:
    downloader(store, sessions).run()
    quiet = date(2024, 2, 6)  # no stock in play had news that day
    assert (
        store.exists("news", quiet.isoformat()) and store.read("news", quiet.isoformat()).is_empty()
    )
    # Days recorded as empty before these files existed get theirs without asking again.
    store.path("news", quiet.isoformat()).unlink()
    source = FakeSource()
    downloader(store, sessions, source).run()
    assert store.exists("news", quiet.isoformat())
    assert not [c for c in source.calls if c["timeframe"] == "news"]
    # After a fix at the source, the empty days can be asked for again.
    again = FakeSource()
    loader = downloader(store, sessions, again)
    forgotten = loader.forget_empty("news")
    assert forgotten > 0 and not store.exists("news", quiet.isoformat())
    loader.run()
    assert (
        0 < len([c for c in again.calls if c["timeframe"] == "news"]) <= forgotten
    )  # days without stocks ask nothing
    assert store.exists("news", quiet.isoformat())


def test_a_time_limit_does_the_latest_days_first(store: Store, sessions: sessionmaker[Session],
                                                monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    monkeypatch.setattr(history_module, "RECENT_OPEN", 5)
    monkeypatch.setattr(history_module, "RECENT_FULL", 2)
    ticks = iter(range(0, 100_000, 10))
    work = Downloader(
        store, sessions, desk(), FakeSource(), now=lambda: NOW, clock=lambda: float(next(ticks))
    )
    progress = work.run(minutes=4)  # about a dozen steps of 10 "seconds"
    assert progress.stopped == "time" and progress.remaining > 0
    assert store.exists("open", DAYS[-5].isoformat()) and not store.exists(
        "open", DAYS[3].isoformat()
    )
    rest = downloader(store, sessions).run()
    assert rest.stopped == "" and store.exists("open", DAYS[3].isoformat())


def test_failures_are_retried_and_fatal_ones_stop(
    store: Store, sessions: sessionmaker[Session]
) -> None:
    with pytest.raises(SourceError, match="unauthorized"):
        downloader(store, sessions, FakeSource(fatal=True)).run()
    work = downloader(store, sessions)
    work.symbols()
    work.trading_days()
    with pytest.raises(history_module.MissingInputError):  # no daily bars yet: retried later
        work.fetch_open(DAYS[10])


def test_run_download_needs_d_keys_and_a_free_store(
    tmp_path: Path, sessions: sessionmaker[Session]
) -> None:
    from papertrader.config import Settings

    settings = Settings(d_store=tmp_path / "store")
    with pytest.raises(SourceError, match="ALPACA_D_API_KEY"):
        run_download(settings, desk(), sessions, now=lambda: NOW, minutes=1)
    tiny = desk().model_copy(update={"data": desk().data.model_copy(update={"max_gb": 1e-9})})
    with pytest.raises(StoreFullError):
        run_download(settings, tiny, sessions, now=lambda: NOW, minutes=None, source=FakeSource())


# --------------------------------------------------------------------------- estimate and report


def test_the_estimate_measures_sample_days(tmp_path: Path) -> None:
    picked = sample_days(DAYS, 3)
    assert len(picked) == 3 and picked[0] == DAYS[0] and picked[-1] == DAYS[-1]
    source = FakeSource()
    result = estimate(desk(sample_days=3), source, now=lambda: NOW, folder=tmp_path)
    assert result.trading_days == len(DAYS) and len(result.sample_days) == 3
    assert result.gb["open"] > 0 and result.gb["full"] > 0 and result.gb["daily"] > 0
    assert result.total_requests > 0 and result.hours > 0
    assert not list(tmp_path.iterdir())  # the measuring folder is gone
    text = "\n".join(result.lines(30))
    assert "fits." in text and "requests a minute" in text
    path = save(result, tmp_path / "store", NOW)
    assert path.is_file() and load(tmp_path / "store")["total_gb"] == pytest.approx(result.total_gb)  # type: ignore[index]


def test_the_coverage_report(store: Store, sessions: sessionmaker[Session]) -> None:
    empty = "\n".join(coverage(store, sessions, 30).lines())
    assert "0.00 GB of 30 GB" in empty
    downloader(store, sessions).run()
    report = coverage(store, sessions, 30)
    assert report.datasets["open"]["done"] > 0 and report.first_day is not None
    assert report.symbols == 7 and report.delisted == 1  # GONE
    text = "\n".join(report.lines())
    assert "Delisted or renamed since" in text and "2024:" in text


def test_every_minute_bar_is_inside_its_day(store: Store, sessions: sessionmaker[Session]) -> None:
    downloader(store, sessions).run()
    day = DAYS[-1]
    full = store.read("full", day.isoformat())
    local = full["ts"].dt.convert_time_zone("America/New_York")
    assert local.dt.date().unique().to_list() == [day]
    assert local.dt.time().min() >= time(4, 0) and local.dt.time().max() < time(20, 0)


def test_the_nightly_download_never_asks_for_the_last_15_minutes() -> None:
    """Alpaca's free plan refuses full-market (SIP) bars younger than 15 minutes."""
    source = history_module.AlpacaHistory("key", "secret")
    asked: list[datetime] = []

    def alpaca(request: Any) -> dict[str, Any]:
        end = request.end if request.end.tzinfo else request.end.replace(tzinfo=UTC)
        asked.append(end)
        if end > datetime.now(UTC) - timedelta(minutes=15):
            raise AssertionError("subscription does not permit querying recent SIP data")
        return {}

    source._bars.get_stock_bars = alpaca
    now = datetime.now(UTC)
    source.stock_bars(["SPY"], "1Day", now - timedelta(days=5), now + timedelta(hours=3),
                      adjustment="all")  # fmt: skip
    assert source.stock_bars(["SPY"], "1Min", now - timedelta(minutes=5), now,
                             adjustment="raw") == {}  # fmt: skip
    assert len(asked) == 1  # the second one is not sent at all
