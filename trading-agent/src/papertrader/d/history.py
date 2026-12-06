"""System D's data plant: downloads its market history into the Parquet store.

What it keeps (desk.data in config/d.yaml):

* daily bars of every listed US stock and ETF since 2016, delisted ones included;
* the first minutes of every day for every stock worth scanning, plus the pre-market of
  the ones that opened with a gap: enough to pick "stocks in play" at 09:35 the way a
  trader would;
* whole minute days (04:00-20:00) for that day's stocks in play (top N by relative
  volume in the first 5 minutes) and for the fixed list (SPY, QQQ, GLD, sectors ...);
* Bitcoin minute bars.

It is resumable: every finished file is recorded in d_data_parts and never fetched again.
Each run first completes the latest trading days, then backfills from the oldest, so a
nightly job with a time limit gets there over a few nights. The data come from Alpaca's
free plan (historical data from all exchanges, at least 15 minutes old), on system D's
own login so A, B and C keep their full request allowance.
"""

from __future__ import annotations

import json
import logging
import re
import time as time_module
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Protocol

import polars as pl
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from papertrader.config import DeskConfig
from papertrader.d.clean import flag_suspect
from papertrader.d.models import DataPart
from papertrader.d.store import (
    BAR_SCHEMA,
    DAILY_SCHEMA,
    NEWS_SCHEMA,
    Store,
    StoreFullError,
    bars_frame,
    daily_frame,
)
from papertrader.d.symbols import NASDAQ_DIRECTORY, VALID_TICKER, parse_directory, symbol_frame
from papertrader.d.universe import daily_features, split_ratios, universe_on
from papertrader.ingest.timeutil import NEW_YORK, at_new_york, new_york_date

log = logging.getLogger(__name__)

RawBar = dict[str, Any]

PRE_START = time(4, 0)
OPEN = time(9, 30)
LATE_END = time(20, 0)
# A day is final once the late session is over and the free plan's delay has passed.
FINISHED_AFTER = time(20, 20)
SYMBOLS_MAX_AGE_SECONDS = 7 * 86400
FIRST_MINUTES = 5  # relative volume: dollar volume of the first 5 minutes
TYPICAL_FIRST_5 = 0.04  # share of a day's dollar volume in its first 5 minutes (no history yet)
WINDOW_DAYS = 45  # calendar days of daily bars behind each day's universe
RECENT_OPEN = 40  # each run completes the first minutes of the latest 40 days first ...
RECENT_FULL = 20  # ... and the whole days of the latest 20 (they need 14 days of history)
BAD_REQUEST = frozenset({400, 404, 422})
INVALID_SYMBOL = re.compile(r"invalid symbol:?\s*([A-Za-z0-9._/-]+)")
FATAL = frozenset({401, 403})
MAX_FAILED_IN_A_ROW = 3
NEWS_TEXT: dict[str, Any] = {
    "symbol": pl.String,
    "created_at": pl.String,
    "headline": pl.String,
    "source": pl.String,
}


class MissingInputError(RuntimeError):
    """A file needs another one that is not there yet: it is retried on a later run."""


class SourceError(RuntimeError):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class HistorySource(Protocol):
    """What the data plant needs from Alpaca. Tests supply a fake with the same shape."""

    @property
    def requests(self) -> int: ...
    def assets(self) -> list[dict[str, Any]]: ...
    def etf_flags(self) -> dict[str, bool]: ...
    def calendar(self, start: date, end: date) -> list[tuple[date, datetime, datetime]]: ...
    def stock_bars(
        self,
        symbols: Sequence[str],
        timeframe: str,
        start: datetime,
        end: datetime,
        *,
        adjustment: str,
    ) -> dict[str, list[RawBar]]: ...
    def crypto_bars(
        self, symbols: Sequence[str], start: datetime, end: datetime
    ) -> dict[str, list[RawBar]]: ...
    def news(
        self, symbols: Sequence[str], start: datetime, end: datetime
    ) -> list[dict[str, Any]]: ...


class AlpacaHistory:
    """Alpaca's historical data on system D's own (paper) login, rate limited."""

    def __init__(
        self,
        api_key: str,
        secret_key: str,
        *,
        requests_per_minute: int = 150,
        asof: str = "-",
        feed: str = "sip",
    ) -> None:
        from alpaca.data.enums import DataFeed
        from alpaca.data.historical.crypto import CryptoHistoricalDataClient
        from alpaca.trading.client import TradingClient

        from papertrader.ingest.alpaca_data import (
            _Throttle,
            _ThrottledBarsClient,
            _ThrottledNewsClient,
        )

        class _ThrottledCryptoClient(CryptoHistoricalDataClient):
            throttle: _Throttle

            def _one_request(self, method: str, url: str, opts: dict, retry: int) -> dict:  # type: ignore[type-arg]
                self.throttle.wait()
                return super()._one_request(method, url, opts, retry)

        self.throttle = _Throttle(requests_per_minute / 60)
        self._bars = _ThrottledBarsClient(api_key, secret_key, raw_data=True)
        self._bars.throttle = self.throttle
        self._crypto = _ThrottledCryptoClient(api_key, secret_key, raw_data=True)
        self._crypto.throttle = self.throttle
        self._news = _ThrottledNewsClient(api_key, secret_key, raw_data=True)
        self._news.throttle = self.throttle
        # Only reads the asset list and the calendar. Paper endpoint, like everything here.
        self._trading = TradingClient(api_key, secret_key, paper=True, raw_data=True)
        self._asof = asof or None
        self._feed = DataFeed(feed)

    @property
    def requests(self) -> int:
        return self.throttle.calls

    def _call(self, what: str, fn: Callable[..., Any], *args: Any) -> Any:
        from alpaca.common.exceptions import APIError

        try:
            return fn(*args)
        except APIError as exc:
            raise SourceError(f"Alpaca refused to {what}: {exc}", exc.status_code) from exc

    def assets(self) -> list[dict[str, Any]]:
        from alpaca.trading.enums import AssetClass, AssetStatus
        from alpaca.trading.requests import GetAssetsRequest

        rows: list[dict[str, Any]] = []
        for status in (AssetStatus.ACTIVE, AssetStatus.INACTIVE):
            self.throttle.wait()
            request = GetAssetsRequest(status=status, asset_class=AssetClass.US_EQUITY)
            rows += list(self._call("list the assets", self._trading.get_all_assets, request))
        return rows

    def etf_flags(self) -> dict[str, bool]:
        """Which listed symbols are ETFs (Nasdaq Trader's free directory). Optional."""
        import httpx

        flags: dict[str, bool] = {}
        try:
            with httpx.Client(timeout=30.0, headers={"User-Agent": "papertrader"}) as client:
                for url in NASDAQ_DIRECTORY:
                    response = client.get(url)
                    response.raise_for_status()
                    flags.update(parse_directory(response.text))
        except httpx.HTTPError as exc:
            log.warning("ETF list unavailable; names decide", extra={"error": str(exc)})
            return {}
        return flags

    def calendar(self, start: date, end: date) -> list[tuple[date, datetime, datetime]]:
        from alpaca.trading.requests import GetCalendarRequest

        self.throttle.wait()
        rows = self._call(
            "read the calendar",
            self._trading.get_calendar,
            GetCalendarRequest(start=start, end=end),
        )
        out = []
        for row in rows:
            day = date.fromisoformat(str(row["date"]))
            opens = datetime.combine(day, time.fromisoformat(str(row["open"])), NEW_YORK)
            closes = datetime.combine(day, time.fromisoformat(str(row["close"])), NEW_YORK)
            out.append((day, opens, closes))
        return out

    def stock_bars(
        self,
        symbols: Sequence[str],
        timeframe: str,
        start: datetime,
        end: datetime,
        *,
        adjustment: str,
    ) -> dict[str, list[RawBar]]:
        from alpaca.data.enums import Adjustment
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame

        from papertrader.ingest.alpaca_data import _UNITS, free_end, split_timeframe

        end = free_end(end, self._feed)
        if end <= start:
            return {}  # nothing old enough yet
        amount, unit = split_timeframe(timeframe)
        request = StockBarsRequest(
            symbol_or_symbols=list(symbols), timeframe=TimeFrame(amount, _UNITS[unit]), start=start,
            end=end, adjustment=Adjustment(adjustment), feed=self._feed, asof=self._asof,
        )  # fmt: skip
        raw = self._call("send prices", self._bars.get_stock_bars, request)
        return dict(raw) if isinstance(raw, dict) else {}

    def crypto_bars(
        self, symbols: Sequence[str], start: datetime, end: datetime
    ) -> dict[str, list[RawBar]]:
        from alpaca.data.requests import CryptoBarsRequest
        from alpaca.data.timeframe import TimeFrame

        request = CryptoBarsRequest(
            symbol_or_symbols=list(symbols), timeframe=TimeFrame.Minute, start=start, end=end
        )
        raw = self._call("send crypto prices", self._crypto.get_crypto_bars, request)
        return dict(raw) if isinstance(raw, dict) else {}

    def latest_quotes(self, symbols: Sequence[str]) -> dict[str, dict[str, Any]]:
        """The latest bid and ask per symbol on this feed (raw: "bp", "ap", "t", ...)."""
        from alpaca.data.requests import StockLatestQuoteRequest

        request = StockLatestQuoteRequest(symbol_or_symbols=list(symbols), feed=self._feed)
        raw = self._call("send quotes", self._bars.get_stock_latest_quote, request)
        return dict(raw) if isinstance(raw, dict) else {}

    def news(self, symbols: Sequence[str], start: datetime, end: datetime) -> list[dict[str, Any]]:
        from alpaca.data.requests import NewsRequest

        request = NewsRequest(symbols=",".join(symbols) or None, start=start, end=end, sort="asc",
                              include_content=False, exclude_contentless=False)  # fmt: skip
        raw = self._call("send news", self._news.get_news, request)
        return list(raw.get("news", [])) if isinstance(raw, dict) else []


# --------------------------------------------------------------------------- the downloader


@dataclass
class Progress:
    parts: int = 0
    rows: int = 0
    bytes: int = 0
    failed: list[str] = field(default_factory=list)
    stopped: str = ""  # "" = all caught up | "time" | "failures" | "no days"
    remaining: int = 0  # files still to fetch when it stopped

    def summary(self) -> str:
        text = f"{self.parts} files, {self.rows:,} rows, {self.bytes / 1e6:,.1f} MB"
        if self.failed:
            text += f"; {len(self.failed)} failed (retried next time)"
        if self.stopped == "time":
            text += f"; time limit reached, {self.remaining:,} files to go"
        elif self.stopped == "failures":
            text += "; stopped after repeated failures"
        elif not self.stopped:
            text += "; history complete up to the latest finished day"
        return text


def _chunks(items: Sequence[str], size: int) -> Iterable[list[str]]:
    for i in range(0, len(items), size):
        yield list(items[i : i + size])


def _flatten(raw: dict[str, list[RawBar]]) -> list[RawBar]:
    return [{**bar, "symbol": symbol} for symbol, bars in raw.items() for bar in bars]


class Downloader:
    def __init__(
        self,
        store: Store,
        sessions: sessionmaker[Session] | None,
        cfg: DeskConfig,
        source: HistorySource,
        *,
        now: Callable[[], datetime],
        clock: Callable[[], float] = time_module.monotonic,
        echo: Callable[[str], None] | None = None,
    ) -> None:
        self.store = store
        self.sessions = sessions  # None: nothing recorded (the disk estimate)
        self.cfg = cfg
        self.data = cfg.data
        self.source = source
        self.now = now
        self.clock = clock
        self.echo = echo or (lambda _message: None)
        self.bad_symbols: set[str] = set()
        self._refused: set[str] | None = None
        self._symbols: pl.DataFrame | None = None
        self._calendar: list[date] = []
        self._dv5: dict[date, pl.DataFrame] = {}
        self._failed_in_a_row = 0

    # ------------------------------------------------------------------ the manifest

    def status(self, dataset: str, part: str) -> str | None:
        if self.sessions is None:
            return None
        with self.sessions() as session:
            row = session.scalars(
                select(DataPart).where(DataPart.dataset == dataset, DataPart.part == part)
            ).first()
        if row is None or (row.status in ("done", "open") and not self.store.exists(dataset, part)):
            return None
        return row.status

    def forget_empty(self, dataset: str) -> int:
        """Ask again for the days of `dataset` that came back empty. Returns how many."""
        if self.sessions is None:
            return 0
        with self.sessions() as session:
            rows = session.scalars(
                select(DataPart).where(DataPart.dataset == dataset, DataPart.status == "empty")
            ).all()
            for row in rows:
                self.store.path(dataset, row.part).unlink(missing_ok=True)
                session.delete(row)
            session.commit()
        if rows:
            self.echo(f"{dataset}: {len(rows):,} empty days will be asked for again")
        return len(rows)

    def _record(
        self, dataset: str, part: str, status: str, *, rows: int = 0, size: int = 0, symbols: int = 0,
        first: date | None = None, last: date | None = None, seconds: float = 0.0, note: str | None = None,
    ) -> None:  # fmt: skip
        if self.sessions is None:
            return
        with self.sessions() as session:
            row = session.scalars(
                select(DataPart).where(DataPart.dataset == dataset, DataPart.part == part)
            ).first()
            if row is None:
                row = DataPart(dataset=dataset, part=part)
                session.add(row)
            row.status, row.rows, row.bytes, row.symbols = status, rows, size, symbols
            row.first_day, row.last_day, row.seconds = first, last, round(seconds, 2)
            row.note, row.fetched_at = (note or None) and note[:2000], self.now()
            session.commit()

    # ------------------------------------------------------------------ requests

    def _bars(self, symbols: Sequence[str], timeframe: str, start: datetime, end: datetime,
              adjustment: str = "raw") -> dict[str, list[RawBar]]:  # fmt: skip
        """Bars for some symbols. A symbol Alpaca refuses is set aside, not the whole request:
        its error names it, so it is dropped and the rest asked again (halving otherwise)."""
        wanted = [s for s in symbols if s not in self.bad_symbols]
        while wanted:
            try:
                return self.source.stock_bars(wanted, timeframe, start, end, adjustment=adjustment)
            except SourceError as exc:
                if exc.status not in BAD_REQUEST:
                    raise
                named = INVALID_SYMBOL.search(str(exc))
                culprit = named.group(1) if named and named.group(1) in wanted else None
                if culprit is None and len(wanted) == 1:
                    culprit = wanted[0]
                if culprit is None:
                    half = len(wanted) // 2
                    out = self._bars(wanted[:half], timeframe, start, end, adjustment)
                    out.update(self._bars(wanted[half:], timeframe, start, end, adjustment))
                    return out
                self.bad_symbols.add(culprit)
                log.debug(
                    "symbol refused, skipped", extra={"symbol": culprit, "error": str(exc)[:200]}
                )
                wanted = [s for s in wanted if s != culprit]
        return {}

    def _minutes(self, symbols: Sequence[str], start: datetime, end: datetime) -> pl.DataFrame:
        rows: list[RawBar] = []
        for chunk in _chunks(sorted(set(symbols)), self.data.chunk_symbols):
            rows += _flatten(self._bars(chunk, "1Min", start, end))
        return flag_suspect(bars_frame(rows))

    def fetch_daily(self, symbols: Sequence[str], start: date, end: date) -> pl.DataFrame:
        """Daily bars as traded, with the split since the bar before (both from one download)."""
        raw_rows: list[RawBar] = []
        adjusted_rows: list[RawBar] = []
        begin, finish = at_new_york(start, time(0)), at_new_york(end, time(23, 59))
        for chunk in _chunks(sorted(set(symbols)), self.data.chunk_symbols):
            raw_rows += _flatten(self._bars(chunk, "1Day", begin, finish, "raw"))
            adjusted_rows += _flatten(self._bars(chunk, "1Day", begin, finish, "split"))
        frame = split_ratios(daily_frame(raw_rows), daily_frame(adjusted_rows))
        return frame.select(list(DAILY_SCHEMA))

    # ------------------------------------------------------------------ symbols and calendar

    def symbols(self, *, refresh: bool = False) -> pl.DataFrame:
        if self._symbols is not None and not refresh:
            return self._symbols
        modified = self.store.mtime("meta", "symbols")
        fresh = modified is not None and time_module.time() - modified < SYMBOLS_MAX_AGE_SECONDS
        if fresh and not refresh:
            cached = self.store.read("meta", "symbols")
            self._symbols = cached.filter(pl.col("symbol").str.contains(VALID_TICKER.pattern))
        else:
            frame = symbol_frame(self.source.assets(), self.source.etf_flags())
            if frame.is_empty():
                raise SourceError("Alpaca listed no symbols")
            self.store.write("meta", "symbols", frame)
            self._symbols = frame
        return self._symbols

    def tradeable(self) -> list[str]:
        """Every stock and ETF worth keeping daily bars for, plus the fixed list, without
        the ones Alpaca refused before."""
        frame = self.symbols().filter(pl.col("kind") != "other")
        wanted = set(frame["symbol"].to_list()) | set(self.data.fixed)
        return sorted(wanted - self.refused())

    def refused(self) -> set[str]:
        """Symbols Alpaca refused in an earlier run: never asked again."""
        if self._refused is None:
            self._refused = (
                set(self.store.read("meta", "refused")["symbol"].to_list())
                if self.store.exists("meta", "refused")
                else set()
            )
        return self._refused

    def save_refused(self) -> None:
        new = self.bad_symbols - self.refused()
        if new:
            self._refused = self.refused() | new
            self.store.write("meta", "refused", pl.DataFrame({"symbol": sorted(self._refused)}))

    def trading_days(self) -> list[date]:
        """Finished trading days from desk.data.start (up to desk.data.end, if set)."""
        if not self._calendar:
            today = new_york_date(self.now())
            rows = self.source.calendar(self.data.start, today)
            self.store.write("meta", "calendar", pl.DataFrame(
                {"day": [r[0] for r in rows], "open": [r[1] for r in rows], "close": [r[2] for r in rows]},
                schema={"day": pl.Date, "open": pl.Datetime("us", "UTC"), "close": pl.Datetime("us", "UTC")},
            ))  # fmt: skip
            now = self.now()
            last = self.data.end or today
            self._calendar = sorted(
                r[0]
                for r in rows
                if self.data.start <= r[0] <= last and now >= at_new_york(r[0], FINISHED_AFTER)
            )
        return self._calendar

    def previous(self, day: date) -> date | None:
        days = self.trading_days()
        earlier = [d for d in days if d < day]
        return earlier[-1] if earlier else None

    # ------------------------------------------------------------------ daily bars, by year

    def daily_year(self, year: int) -> tuple[int, int]:
        part = str(year)
        days = [d for d in self.trading_days() if d.year == year]
        if not days:
            return 0, 0
        started = self.clock()
        last_of_year = date(year, 12, 31)
        complete = self.data.end is not None and self.data.end < last_of_year
        complete = complete or new_york_date(self.now()) > last_of_year
        existing = self.store.read("daily", part) if self.store.exists("daily", part) else None
        have: date | None = None
        if existing is not None and not existing.is_empty():
            have = existing["day"].max()  # type: ignore[assignment]
        need = [d for d in days if have is None or d > have]
        if not need:
            if complete and existing is not None:
                self._record("daily", part, "done", rows=existing.height, size=self.store.path("daily", part).stat().st_size,
                             symbols=existing["symbol"].n_unique(), first=days[0], last=days[-1])  # fmt: skip
            return 0, 0
        # One day of overlap, so the first new bar's split is measured on the same basis.
        overlap = self.previous(need[0])
        fresh = self.fetch_daily(self.tradeable(), overlap or need[0], need[-1])
        fresh = fresh.filter(pl.col("day") >= need[0])
        merged = pl.concat([existing, fresh]) if existing is not None else fresh
        merged = merged.unique(["symbol", "day"], keep="last").sort(["day", "symbol"])
        size = self.store.write("daily", part, merged)
        status = "done" if complete and need[-1] == days[-1] else "open"
        self._record("daily", part, status, rows=merged.height, size=size, symbols=merged["symbol"].n_unique(),
                     first=days[0], last=need[-1], seconds=self.clock() - started)  # fmt: skip
        return fresh.height, size

    # ------------------------------------------------------------------ one day

    def universe(self, day: date) -> pl.DataFrame:
        """The stocks to scan on `day`. Raises (and the file is retried later) while the daily
        bars of `day` are missing; empty during the first days, which have too little history."""
        previous = self.previous(day)
        if previous is None:
            return pl.DataFrame()
        window = self.store.daily("daily", day - timedelta(days=WINDOW_DAYS), day)
        if window.filter(pl.col("day") == day).is_empty():
            raise MissingInputError(f"no daily bars for {day} yet")
        features = daily_features(window, self.cfg.universe.adv_days)
        return universe_on(
            day, previous, features, self.symbols(), self.cfg.universe, self.data.fixed
        )

    def fetch_open(self, day: date) -> tuple[int, int]:
        """The first minutes for every scanned stock; the pre-market for the gappers."""
        started = self.clock()
        universe = self.universe(day)
        if universe.is_empty():
            note = "the first days of the history: too little before them to choose stocks"
            self._record("open", day.isoformat(), "empty", note=note)
            return 0, 0
        scan = universe["symbol"].to_list()
        opens = at_new_york(day, OPEN)
        first = self._minutes(
            scan, opens, opens + timedelta(minutes=self.data.open_minutes, seconds=-1)
        )
        gappers = universe.filter(pl.col("gap").abs() >= self.data.premarket_gap)[
            "symbol"
        ].to_list()
        pre = self._minutes(gappers, at_new_york(day, PRE_START), opens - timedelta(seconds=1))
        frame = pl.concat([pre, first]).sort(["symbol", "ts"])
        return self._write_day(
            "open", day, frame, started, f"{len(scan)} scanned, {len(gappers)} gappers"
        )

    def first_dollars(self, day: date) -> pl.DataFrame:
        """Dollar volume in the first 5 minutes of `day`, per stock (from its open file)."""
        if day not in self._dv5:
            if not self.store.exists("open", day.isoformat()):
                return pl.DataFrame(schema={"symbol": pl.String, "dv5": pl.Float64})
            opens = at_new_york(day, OPEN).astimezone(UTC)
            bars = self.store.read("open", day.isoformat())
            self._dv5[day] = (
                bars.filter(pl.col("ts").is_between(opens, opens + timedelta(minutes=FIRST_MINUTES), closed="left"))
                .group_by("symbol")
                .agg((pl.col("close") * pl.col("volume")).sum().alias("dv5"))
            )  # fmt: skip
        return self._dv5[day]

    def in_play(self, day: date, universe: pl.DataFrame | None = None) -> list[str]:
        """Today's top stocks by relative volume in the first 5 minutes (dollars, so splits
        do not matter), against the same minutes of the days before."""
        today = self.first_dollars(day)
        if today.is_empty():
            return []
        earlier = [d for d in self.trading_days() if d < day][-self.data.rvol_days :]
        history = [self.first_dollars(d) for d in earlier]
        history = [h for h in history if not h.is_empty()]
        if len(history) >= 5:
            base = pl.concat(history).group_by("symbol").agg(pl.col("dv5").mean().alias("base"))
        else:  # the first days of the history: a typical share of the day's dollar volume
            universe = universe if universe is not None else self.universe(day)
            base = universe.select("symbol", (pl.col("adv") * TYPICAL_FIRST_5).alias("base"))
        scan = universe if universe is not None else self.universe(day)
        stocks = set(
            scan.filter(~pl.col("symbol").is_in(list(self.data.fixed)))["symbol"].to_list()
        )
        ranked = (
            today.join(base, on="symbol", how="inner")
            .filter(pl.col("symbol").is_in(list(stocks)) & (pl.col("base") > 0))
            .with_columns((pl.col("dv5") / pl.col("base")).alias("rvol"))
            .sort(["rvol", "symbol"], descending=[True, False])
        )
        return ranked["symbol"].head(self.data.in_play_top_n).to_list()

    def fetch_full(self, day: date) -> tuple[int, int]:
        started = self.clock()
        if self.sessions is not None and self.status("open", day.isoformat()) not in (
            "done",
            "empty",
        ):
            raise MissingInputError(f"the first minutes of {day} are not downloaded yet")
        stocks = self.in_play(day)
        symbols = sorted(set(stocks) | set(self.data.fixed))
        frame = self._minutes(
            symbols, at_new_york(day, PRE_START), at_new_york(day, LATE_END) - timedelta(seconds=1)
        )
        return self._write_day("full", day, frame, started, json.dumps({"in_play": stocks}))

    def fetch_crypto(self, day: date) -> tuple[int, int]:
        started = self.clock()
        start = at_new_york(day, time(0))
        raw = self.source.crypto_bars(
            list(self.data.crypto), start, start + timedelta(days=1, seconds=-1)
        )
        frame = flag_suspect(bars_frame(_flatten(raw)))
        return self._write_day("crypto", day, frame, started, None)

    def in_play_of(self, day: date) -> list[str]:
        """The stocks in play a whole day was downloaded for (from its record)."""
        if self.sessions is not None:
            with self.sessions() as session:
                note = session.scalars(select(DataPart.note).where(
                    DataPart.dataset == "full", DataPart.part == day.isoformat())).first()  # fmt: skip
            if note:
                try:
                    return list(json.loads(note).get("in_play", []))
                except ValueError:
                    pass
        return self.in_play(day)

    def fetch_news(self, day: date) -> tuple[int, int]:
        """Headlines about that day's stocks in play, from 16:00 the trading day before to
        16:00 (each with its time, so a decision only ever sees the ones before it)."""
        started = self.clock()
        if self.sessions is not None and self.status("full", day.isoformat()) not in (
            "done",
            "empty",
        ):
            raise MissingInputError(f"the stocks in play of {day} are not known yet")
        stocks = self.in_play_of(day)
        previous = self.previous(day) or day - timedelta(days=1)
        start, end = at_new_york(previous, time(16, 0)), at_new_york(day, time(16, 0))
        rows: list[dict[str, Any]] = []
        for chunk in _chunks(sorted(stocks), 50):
            for item in self.source.news(chunk, start, end):
                for symbol in item.get("symbols") or []:
                    if symbol in chunk:
                        rows.append({"symbol": symbol, "created_at": str(item.get("created_at", "")),
                                     "headline": str(item.get("headline") or ""),
                                     "source": str(item.get("source") or "")})  # fmt: skip
        part = day.isoformat()
        if not rows:  # an empty file says "no headlines", where no file says "not downloaded yet"
            self.store.write("news", part, pl.DataFrame(schema=NEWS_SCHEMA))
            self._record("news", part, "empty", seconds=self.clock() - started,
                         note=f"{len(stocks)} stocks, no headlines")  # fmt: skip
            return 0, 0
        frame = (
            pl.DataFrame(rows, schema=NEWS_TEXT)
            .with_columns(
                pl.col("created_at").str.to_datetime(time_zone="UTC", time_unit="us", strict=False)
            )
            .drop_nulls("created_at")
            .unique(["symbol", "created_at", "headline"])
            .sort(["symbol", "created_at"])
        )
        size = self.store.write("news", part, frame)
        self._record("news", part, "done", rows=frame.height, size=size, symbols=frame["symbol"].n_unique(),
                     first=day, last=day, seconds=self.clock() - started)  # fmt: skip
        return frame.height, size

    def _write_day(self, dataset: str, day: date, frame: pl.DataFrame, started: float,
                   note: str | None) -> tuple[int, int]:  # fmt: skip
        part = day.isoformat()
        if frame.is_empty():
            self._record(dataset, part, "empty", seconds=self.clock() - started, note=note)
            return 0, 0
        size = self.store.write(dataset, part, frame.select(list(BAR_SCHEMA)))
        self._record(dataset, part, "done", rows=frame.height, size=size, symbols=frame["symbol"].n_unique(),
                     first=day, last=day, seconds=self.clock() - started, note=note)  # fmt: skip
        return frame.height, size

    # ------------------------------------------------------------------ a run

    def run(self, *, minutes: float | None = None,
            datasets: Collection[str] = ("daily", "open", "full", "crypto", "news")) -> Progress:  # fmt: skip
        """Fetch what is missing: the latest days first, then the backlog from the oldest."""
        try:
            return self._run(minutes, datasets)
        finally:
            self.save_refused()  # even after a stop: refused symbols are never asked again

    def _run(self, minutes: float | None, datasets: Collection[str]) -> Progress:
        progress = Progress()
        deadline = self.clock() + minutes * 60 if minutes else None
        self.symbols()
        days = self.trading_days()
        if not days:
            progress.stopped = "no days"
            return progress

        plan: list[tuple[str, str]] = []
        if "daily" in datasets:
            plan += [("daily", str(year)) for year in sorted({d.year for d in days})]
        day_sets = [d for d in ("open", "full", "crypto", "news") if d in datasets]
        recent = days[-RECENT_OPEN:]
        if "open" in day_sets:
            plan += [("open", d.isoformat()) for d in recent]
        plan += [
            (ds, d.isoformat()) for d in days[-RECENT_FULL:] for ds in day_sets if ds != "open"
        ]
        plan += [(ds, d.isoformat()) for d in days for ds in day_sets]
        seen: set[tuple[str, str]] = set()
        todo = []
        for item in plan:
            if item in seen:
                continue
            seen.add(item)
            known = self.status(*item) if item[0] != "daily" else None
            if item[0] == "news" and known == "empty" and not self.store.exists(*item):
                self.store.write(
                    "news", item[1], pl.DataFrame(schema=NEWS_SCHEMA)
                )  # from before the empty files
            if known in ("done", "empty"):
                continue
            if item[0] == "daily" and self.status(*item) == "done":
                continue
            todo.append(item)

        for index, (dataset, part) in enumerate(todo):
            if deadline is not None and self.clock() >= deadline:
                progress.stopped, progress.remaining = "time", len(todo) - index
                return progress
            self._step(progress, dataset, part)
            if self._failed_in_a_row >= MAX_FAILED_IN_A_ROW:
                progress.stopped, progress.remaining = "failures", len(todo) - index - 1
                return progress
        return progress

    def _step(self, progress: Progress, dataset: str, part: str) -> None:
        started = self.clock()
        try:
            if dataset == "daily":
                rows, size = self.daily_year(int(part))
            else:
                day = date.fromisoformat(part)
                rows, size = {
                    "open": self.fetch_open,
                    "full": self.fetch_full,
                    "crypto": self.fetch_crypto,
                    "news": self.fetch_news,
                }[dataset](day)
        except StoreFullError:
            raise
        except SourceError as exc:
            if exc.status in FATAL:
                raise
            self._failed(progress, dataset, part, str(exc), started)
            return
        except Exception as exc:  # one bad file must not stop the rest
            log.exception("history file failed", extra={"dataset": dataset, "part": part})
            self._failed(progress, dataset, part, f"{type(exc).__name__}: {exc}", started)
            return
        self._failed_in_a_row = 0
        progress.parts += 1
        progress.rows += rows
        progress.bytes += size
        self.echo(f"{dataset:<6} {part}: {rows:>9,} rows {size / 1e6:8.1f} MB")

    def _failed(
        self, progress: Progress, dataset: str, part: str, error: str, started: float
    ) -> None:
        self._failed_in_a_row += 1
        progress.failed.append(f"{dataset} {part}: {error[:200]}")
        self._record(dataset, part, "failed", seconds=self.clock() - started, note=error)
        self.echo(f"{dataset:<6} {part}: FAILED {error[:160]}")


def make_source(settings: Any, cfg: DeskConfig) -> AlpacaHistory | None:
    """System D's own Alpaca login, or None while its keys are not in .env yet."""
    key, secret = settings.alpaca_keys("D")
    if not (key and secret):
        return None
    return AlpacaHistory(key.get_secret_value(), secret.get_secret_value(),
                         requests_per_minute=cfg.data.requests_per_minute, asof=cfg.data.symbol_asof)  # fmt: skip


def run_download(
    settings: Any,
    cfg: DeskConfig,
    sessions: sessionmaker[Session],
    *,
    now: Callable[[], datetime],
    minutes: float | None,
    echo: Callable[[str], None] | None = None,
    source: HistorySource | None = None,
    retry_empty: Collection[str] = (),
) -> Progress:
    """One download run under the store's lock (the nightly job and the command use this).
    `retry_empty`: datasets whose empty days are asked for again (e.g. after a source fix)."""
    source = source or make_source(settings, cfg)
    if source is None:
        raise SourceError(
            "system D's Alpaca keys (ALPACA_D_API_KEY, ALPACA_D_SECRET_KEY) are not set in .env"
        )
    store = Store(settings.d_store, max_gb=cfg.data.max_gb)
    with store.lock():
        downloader = Downloader(store, sessions, cfg, source, now=now, echo=echo)
        for dataset in retry_empty:
            downloader.forget_empty(dataset)
        return downloader.run(minutes=minutes)
