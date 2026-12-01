"""SEC filings as system D's news for the backtest years (2016-2024).

Alpaca's headlines reach back only to spring 2026 on D's login (checked 1 Dec 2026 with
`papertrader d data news-check`), so the news setups need another record of what was
public before the open. Companies must file material news with the SEC, each filing
stamped with the second it was accepted: earnings (8-K item 2.02), other events (8-K),
quarterly and annual reports, offerings (424B), takeovers (SC TO-T, SC 14D9, 425),
activist stakes (SC 13D), and foreign companies' reports (6-K, 20-F, 40-F).

The SEC publishes every company's filing history as one file each night
(`submissions.zip`, about 1.5 GB). From it this module keeps:

    meta/sec_map.parquet      stock symbol -> company (CIK): by its current ticker, else by
                              its name (current or former); with the company's first and
                              last filing, so a reused ticker is not credited with
                              another company's past
    meta/sec_filings.parquet  the companies' material filings since October 2015

Requests carry SEC_USER_AGENT, as the SEC requires (the same setting system A uses).
"""

from __future__ import annotations

import json
import logging
import re
import zipfile
from collections import defaultdict
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import httpx
import polars as pl

from papertrader.d.store import NEWS_SCHEMA, Store
from papertrader.ingest.timeutil import at_new_york, parse_utc

log = logging.getLogger(__name__)

BULK_URL = "https://www.sec.gov/Archives/edgar/daily-index/bulkdata/submissions.zip"
SINCE = date(2015, 10, 1)
NEWS_FORMS = frozenset({
    "8-K", "6-K", "10-Q", "10-K", "20-F", "40-F", "424B1", "424B2", "424B3", "424B4", "424B5",
    "SC 13D", "SC TO-T", "SC 14D9", "425",
})  # fmt: skip
EARNINGS_ITEM = "2.02"  # 8-K item "Results of Operations and Financial Condition"
QUICK = (
    b'"8-K"',
    b'"6-K"',
    b'"10-Q"',
    b'"10-K"',
    b'"20-F"',
    b'"40-F"',
)  # skips people and funds fast
KNOWN_BEFORE = timedelta(
    days=30
)  # a company counts as covered from just before its first filing ...
KNOWN_AFTER = timedelta(days=400)  # ... to a little over a year after its last one

MAP_SCHEMA: dict[str, Any] = {
    "symbol": pl.String,
    "cik": pl.String,
    "how": pl.String,  # ticker | name
    "first": pl.Date,  # the company's first and last material filing (since October 2015)
    "last": pl.Date,
}
FILING_SCHEMA: dict[str, Any] = {
    "cik": pl.String,
    "accepted": pl.Datetime("us", "UTC"),
    "form": pl.String,
    "items": pl.String,
}

_SUFFIX = re.compile(
    r"\b(inc|incorporated|corp|corporation|co|company|ltd|limited|plc|llc|lp|holdings?|group|the|sa|nv|ag|"
    r"se|class [a-z]|common stock|ordinary shares?|shares|american depositary shares?|ads|adr|new|de)\b"
)


def normal_name(name: str) -> str:
    """A company name stripped to what identifies it: 'Tesla, Inc. Common Stock' -> 'tesla'."""
    text = re.sub(r"/[a-z]{2}/", " ", (name or "").lower().replace("&", " and "))  # EDGAR's "/DE/"
    text = re.sub(r"[^a-z0-9 ]", " ", text)
    return " ".join(_SUFFIX.sub(" ", text).split())


def alpaca_ticker(sec_ticker: str) -> str:
    """EDGAR writes share classes with a dash (BRK-B), Alpaca with a dot (BRK.B)."""
    return sec_ticker.upper().replace("-", ".")


# --------------------------------------------------------------------------- download


class FilingsError(RuntimeError):
    """The SEC's file could not be fetched or read."""


def download(user_agent: str, target: Path, *, url: str = BULK_URL,
             client: httpx.Client | None = None, echo: Callable[[str], None] = lambda _: None) -> Path:  # fmt: skip
    """Fetch the SEC's nightly file of every company's filings (written whole, then renamed)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix(".part")
    own = client is None
    http = client or httpx.Client(timeout=httpx.Timeout(120.0, connect=30.0), follow_redirects=True)
    try:
        for attempt in range(1, 4):
            try:
                with http.stream("GET", url, headers={"User-Agent": user_agent}) as response:
                    if response.status_code != 200:
                        raise FilingsError(f"the SEC answered {response.status_code} for {url}")
                    size = int(response.headers.get("content-length") or 0)
                    done, shown = 0, 0
                    with open(partial, "wb") as out:
                        for chunk in response.iter_bytes(1 << 20):
                            out.write(chunk)
                            done += len(chunk)
                            if size and done - shown >= size // 10:
                                shown = done
                                echo(f"  {done / 1e9:.2f} of {size / 1e9:.2f} GB")
                partial.replace(target)
                return target
            except (httpx.HTTPError, FilingsError) as exc:
                partial.unlink(missing_ok=True)
                if attempt == 3:
                    raise FilingsError(f"could not download the SEC's filings: {exc}") from exc
                echo(f"  download failed ({exc}); trying again")
        raise FilingsError("unreachable")
    finally:
        if own:
            http.close()


# --------------------------------------------------------------------------- reading


def _rows(block: dict[str, list[Any]]) -> Iterable[tuple[str, str, str]]:
    forms, accepted, items = (
        block.get("form", []),
        block.get("acceptanceDateTime", []),
        block.get("items", []),
    )
    for index, form in enumerate(forms):
        if form in NEWS_FORMS and index < len(accepted) and accepted[index]:
            yield form, accepted[index], items[index] if index < len(items) and items[index] else ""


def build(archive: Path, symbols: pl.DataFrame, *, since: date = SINCE,
          echo: Callable[[str], None] = lambda _: None) -> tuple[pl.DataFrame, pl.DataFrame]:  # fmt: skip
    """Match the SEC's companies to D's stock symbols and keep their material filings.

    `symbols`: D's symbol list (papertrader.d.symbols), delisted ones included.
    Returns (map, filings) as described in the module doc.
    """
    stocks = symbols.filter(pl.col("kind") == "stock")
    tickers = set(stocks["symbol"].to_list())
    by_name: dict[str, set[str]] = defaultdict(set)
    for symbol, name in stocks.select("symbol", "name").iter_rows():
        key = normal_name(name or "")
        if key:
            by_name[key].add(symbol)
    candidates: dict[str, list[tuple[str, str]]] = defaultdict(list)  # symbol -> [(cik, how)]
    kept: dict[str, list[tuple[str, str, str]]] = {}
    floor = since.isoformat()
    try:
        bundle = zipfile.ZipFile(archive)
    except zipfile.BadZipFile as exc:
        raise FilingsError(f"{archive} is not a readable zip file") from exc
    with bundle:
        names = set(bundle.namelist())
        mains = sorted(n for n in names if re.fullmatch(r"CIK\d{10}\.json", n))
        echo(f"  {len(mains):,} SEC filers to look at")
        for count, member in enumerate(mains, 1):
            if count % 100_000 == 0:
                echo(f"  {count:,} of {len(mains):,} filers read, {len(kept):,} matched")
            raw = bundle.read(member)
            if not any(form in raw for form in QUICK):
                continue
            data = json.loads(raw)
            cik = str(data.get("cik") or member[3:13]).zfill(10)
            matches: list[tuple[str, str]] = []
            for ticker in data.get("tickers") or []:
                if ticker and alpaca_ticker(ticker) in tickers:
                    matches.append((alpaca_ticker(ticker), "ticker"))
            company_names = [data.get("name") or ""] + [
                f.get("name") or "" for f in data.get("formerNames") or []
            ]
            for key in {normal_name(n) for n in company_names} - {""}:
                matches += [(symbol, "name") for symbol in by_name.get(key, ())]
            if not matches:
                continue
            filings = data.get("filings") or {}
            rows = [r for r in _rows(filings.get("recent") or {}) if r[1][:10] >= floor]
            for page in filings.get("files") or []:
                page_name = str(page.get("name") or "")
                if str(page.get("filingTo") or "") >= floor and page_name in names:
                    rows += [
                        r for r in _rows(json.loads(bundle.read(page_name))) if r[1][:10] >= floor
                    ]
            if not rows:
                continue
            kept[cik] = rows
            for symbol, how in matches:
                candidates[symbol].append((cik, how))

    filing_rows = [(cik, parse_utc(accepted), form, items) for cik, rows in kept.items()
                   for form, accepted, items in rows]  # fmt: skip
    filings = pl.DataFrame(
        {"cik": [r[0] for r in filing_rows], "accepted": [r[1] for r in filing_rows],
         "form": [r[2] for r in filing_rows], "items": [r[3] for r in filing_rows]},
        schema=FILING_SCHEMA,
    ).unique().sort(["cik", "accepted"])  # fmt: skip
    span = filings.group_by("cik").agg(
        pl.col("accepted").min().dt.date().alias("first"),
        pl.col("accepted").max().dt.date().alias("last"),
    )
    # A symbol can stand for two companies over the years (a ticker reused after a
    # delisting): its current holder by ticker, the earlier one by name. Each counts only
    # while it files (see `known`), so neither is credited with the other's years.
    chosen: list[tuple[str, str, str]] = []
    for symbol, options in candidates.items():
        by_ticker = sorted({cik for cik, how in options if how == "ticker"})
        by_names = sorted({cik for cik, how in options if how == "name"})
        pick = None
        if by_ticker:  # a ticker shared by two filers: the one that still files
            pick = max(by_ticker, key=lambda c: max(r[1] for r in kept[c]))
            chosen.append((symbol, pick, "ticker"))
        if len(by_names) == 1 and by_names[0] != pick:  # a name that points at exactly one company
            chosen.append((symbol, by_names[0], "name"))
    mapping = (
        pl.DataFrame({"symbol": [c[0] for c in chosen], "cik": [c[1] for c in chosen], "how": [c[2] for c in chosen]},
                     schema={"symbol": pl.String, "cik": pl.String, "how": pl.String})
        .join(span, on="cik", how="inner")
        .select(list(MAP_SCHEMA))
        .sort(["symbol", "first"])
    )  # fmt: skip
    filings = filings.filter(pl.col("cik").is_in(mapping["cik"].unique().to_list()))
    return mapping, filings


def refresh(store: Store, user_agent: str, *, echo: Callable[[str], None] = lambda _: None,
            fetch: Callable[[Path], Path] | None = None) -> tuple[pl.DataFrame, pl.DataFrame]:  # fmt: skip
    """Download the SEC's file, match it to D's symbols and save both tables (the big file
    is deleted afterwards)."""
    if not store.exists("meta", "symbols"):
        raise FilingsError(
            "download D's history first (papertrader d data download): no symbol list yet"
        )
    store.check_room()
    archive = store.root / "tmp" / "submissions.zip"
    try:
        echo("Downloading the SEC's filings of every company (about 1.5 GB) ...")
        (fetch or (lambda path: download(user_agent, path, echo=echo)))(archive)
        echo("Matching companies to D's stocks ...")
        mapping, filings = build(archive, store.read("meta", "symbols"), echo=echo)
    finally:
        archive.unlink(missing_ok=True)
    store.write("meta", "sec_map", mapping)
    store.write("meta", "sec_filings", filings)
    return mapping, filings


# --------------------------------------------------------------------------- as news


def _headline(form: pl.Expr, items: pl.Expr) -> pl.Expr:
    """Words the setups' news rules read: earnings filings say 'results', others only their form."""
    earnings = (form == "8-K") & items.str.contains(EARNINGS_ITEM, literal=True)
    with_items = (
        pl.when(items != "").then(pl.lit(" (items ") + items + pl.lit(")")).otherwise(pl.lit(""))
    )
    return (
        pl.when(earnings)
        .then(pl.lit("SEC 8-K: results of operations") + with_items)
        .otherwise(pl.lit("SEC ") + form + with_items)
    )


def sessions(moments: pl.Series, days: list[date]) -> pl.Series:
    """The trading day each moment is news for: the first day whose 16:00 comes after it
    (16:00 the day before to 16:00). None after the last day."""
    closes = pl.Series([at_new_york(d, time(16, 0)) for d in days], dtype=pl.Datetime("us", "UTC"))
    index = closes.search_sorted(moments, side="right")
    return pl.Series([days[i] if i < len(days) else None for i in index.to_list()], dtype=pl.Date)


def read_filings(store: Store, first: date, last: date) -> pl.DataFrame:
    """The saved filings accepted from a week before `first` to the end of `last`."""
    if not store.exists("meta", "sec_filings"):
        return pl.DataFrame(schema=FILING_SCHEMA)
    start = datetime.combine(first - timedelta(days=7), time(0), UTC)
    end = datetime.combine(last + timedelta(days=1), time(0), UTC)
    return (
        pl.scan_parquet(store.path("meta", "sec_filings"))
        .filter(pl.col("accepted").is_between(start, end, closed="left"))
        .collect()
    )


def earnings_days(store: Store, days: list[date], first: date, last: date) -> pl.DataFrame:
    """(symbol, day): the trading day each earnings release (8-K item 2.02) was news for."""
    schema = {"symbol": pl.String, "day": pl.Date}
    if not store.exists("meta", "sec_map") or not days:
        return pl.DataFrame(schema=schema)
    filings = read_filings(store, first, last).filter(
        (pl.col("form") == "8-K") & pl.col("items").str.contains(EARNINGS_ITEM, literal=True)
    )
    if filings.is_empty():
        return pl.DataFrame(schema=schema)
    mapping = store.read("meta", "sec_map").select("symbol", "cik")
    return (
        filings.with_columns(sessions(filings["accepted"], days).alias("day"))
        .drop_nulls("day")
        .join(mapping, on="cik")
        .select("symbol", "day")
        .unique()
        .sort(["symbol", "day"])
    )


class SecNews:
    """The filings of D's stocks as the news of each trading day (16:00 the day before to
    16:00), and which stocks the SEC covers on a day (the others' news is unknown)."""

    def __init__(self, store: Store, days: list[date], first: date, last: date) -> None:
        self.mapping = (
            store.read("meta", "sec_map")
            if store.exists("meta", "sec_map")
            else pl.DataFrame(schema=MAP_SCHEMA)
        )
        self.by_day: dict[date, pl.DataFrame] = {}
        if self.mapping.is_empty() or not store.exists("meta", "sec_filings") or not days:
            return
        filings = read_filings(store, first, last)
        if filings.is_empty():
            return
        session = sessions(filings["accepted"], days)
        news = (
            filings.with_columns(session.alias("day"))
            .drop_nulls("day")
            .join(self.mapping.select("symbol", "cik"), on="cik")
            .select(
                "day", "symbol", pl.col("accepted").alias("created_at"),
                _headline(pl.col("form"), pl.col("items")).alias("headline"), pl.lit("sec").alias("source"),
            )
        )  # fmt: skip
        self.by_day = {
            d: g.drop("day") for (d,), g in news.partition_by("day", as_dict=True).items()
        }

    @property
    def available(self) -> bool:
        return not self.mapping.is_empty()

    def news(self, day: date, symbols: Iterable[str]) -> pl.DataFrame:
        frame = self.by_day.get(day)
        if frame is None:
            return pl.DataFrame(schema=NEWS_SCHEMA)
        return frame.filter(pl.col("symbol").is_in(list(symbols))).select(list(NEWS_SCHEMA))

    def known(self, day: date, symbols: Iterable[str]) -> set[str]:
        """The stocks whose company was filing with the SEC around `day`."""
        rows = self.mapping.filter(
            pl.col("symbol").is_in(list(symbols))
            & (pl.col("first") - KNOWN_BEFORE <= day)
            & (pl.col("last") + KNOWN_AFTER >= day)
        )
        return set(rows["symbol"].to_list())
