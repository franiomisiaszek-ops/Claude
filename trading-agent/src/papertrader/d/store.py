"""System D's market history: compressed Parquet files, written whole and atomically.

Layout under the store's folder (D_STORE; on the PC, D_DATA_DIR on the E: drive):

    meta/symbols.parquet     every US stock and ETF Alpaca lists, delisted ones included
    meta/calendar.parquet    trading days with their open and close (half days included)
    daily/2024.parquet       daily bars as they traded (point-in-time prices), one file a
                             year, sorted by day; `split` links each bar to the one before
    open/2024/2024-03-15.parquet   the first minutes of the day for every scanned stock,
                                   plus the pre-market of the ones that opened with a gap
    full/2024/2024-03-15.parquet   whole minute days (04:00-20:00) for the stocks in play
                                   and the fixed list (SPY, QQQ, GLD, sectors ...)
    crypto/2024/2024-03-15.parquet Bitcoin, minute bars for the New York day
    news/2024/2024-03-15.parquet   headlines about that day's stocks in play (16:00 the day
                                   before to 16:00), each with its time

Minute bars carry `ts` in UTC; daily bars carry the New York trading `day`. A file is
written to a temporary name and then renamed, so a crash never leaves half a file. The
database table d_data_parts is the manifest of finished files (papertrader.d.models).
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Any

import polars as pl

DAILY_DATASETS = ("daily",)
DAY_DATASETS = ("open", "full", "crypto", "news")
DATASETS = (*DAILY_DATASETS, *DAY_DATASETS)

BAR_SCHEMA: dict[str, Any] = {
    "symbol": pl.String,
    "ts": pl.Datetime("us", "UTC"),
    "open": pl.Float64,
    "high": pl.Float64,
    "low": pl.Float64,
    "close": pl.Float64,
    "volume": pl.Float64,
    "trades": pl.Int64,
    "vwap": pl.Float64,
    "suspect": pl.Boolean,  # a likely bad tick (see papertrader.d.clean)
}
DAILY_SCHEMA: dict[str, Any] = {
    "symbol": pl.String,
    "day": pl.Date,
    "open": pl.Float64,
    "high": pl.Float64,
    "low": pl.Float64,
    "close": pl.Float64,
    "volume": pl.Float64,
    "trades": pl.Int64,
    "vwap": pl.Float64,
    "split": pl.Float64,  # the split since the previous bar (papertrader.d.universe.split_ratios)
}


NEWS_SCHEMA: dict[str, Any] = {
    "symbol": pl.String,
    "created_at": pl.Datetime("us", "UTC"),
    "headline": pl.String,
    "source": pl.String,
}


class StoreFullError(RuntimeError):
    """The store reached its size limit (desk.data.max_gb): ask before it grows."""


class StoreBusyError(RuntimeError):
    """Another download is writing to the store right now."""


class Store:
    def __init__(self, root: Path | str, *, max_gb: float | None = None) -> None:
        self.root = Path(root)
        self.max_bytes = int(max_gb * 1024**3) if max_gb else None

    # ------------------------------------------------------------------ paths

    def path(self, dataset: str, part: str) -> Path:
        """The file of one partition: a year ("2024") or a day ("2024-03-15")."""
        if dataset in DAILY_DATASETS:
            return self.root / dataset / f"{part}.parquet"
        if dataset in DAY_DATASETS:
            return self.root / dataset / part[:4] / f"{part}.parquet"
        if dataset == "meta":
            return self.root / "meta" / f"{part}.parquet"
        raise ValueError(f"unknown dataset {dataset!r}")

    def day_path(self, dataset: str, day: date) -> Path:
        return self.path(dataset, day.isoformat())

    def exists(self, dataset: str, part: str) -> bool:
        return self.path(dataset, part).is_file()

    def parts(self, dataset: str) -> list[str]:
        """The partitions on disk, oldest first."""
        folder = self.root / dataset
        if not folder.is_dir():
            return []
        return sorted(p.stem for p in folder.rglob("*.parquet"))

    # ------------------------------------------------------------------ writing

    def write(self, dataset: str, part: str, frame: pl.DataFrame) -> int:
        """Write one partition whole (atomically). Returns its size in bytes."""
        self.check_room()
        target = self.path(dataset, part)
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(f".{target.stem}.{uuid.uuid4().hex}.tmp")
        try:
            frame.write_parquet(temporary, compression="zstd", compression_level=6, statistics=True)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
        return target.stat().st_size

    def check_room(self) -> None:
        if self.max_bytes is not None and self.size() >= self.max_bytes:
            raise StoreFullError(
                f"System D's history reached its limit of {self.max_bytes / 1024**3:.0f} GB "
                f"({self.root}). Raise desk.data.max_gb in config/d.yaml if the disk has room."
            )

    def size(self) -> int:
        """Bytes on disk, all datasets."""
        if not self.root.is_dir():
            return 0
        return sum(p.stat().st_size for p in self.root.rglob("*.parquet"))

    # ------------------------------------------------------------------ reading

    def read(self, dataset: str, part: str) -> pl.DataFrame:
        return pl.read_parquet(self.path(dataset, part))

    def scan(self, dataset: str, parts: Sequence[str] | None = None) -> pl.LazyFrame:
        """A lazy view over some (default: all) partitions of a dataset."""
        names = (
            self.parts(dataset) if parts is None else [p for p in parts if self.exists(dataset, p)]
        )
        if not names:
            schema = (
                DAILY_SCHEMA
                if dataset in DAILY_DATASETS
                else NEWS_SCHEMA
                if dataset == "news"
                else BAR_SCHEMA
            )
            return pl.LazyFrame(schema=schema)
        return pl.scan_parquet([self.path(dataset, p) for p in names])

    def daily(self, dataset: str, start: date, end: date) -> pl.DataFrame:
        """Daily bars from `start` to `end` (both included), from the yearly files."""
        years = [str(y) for y in range(start.year, end.year + 1)]
        return (
            self.scan(dataset, years)
            .filter(pl.col("day").is_between(start, end))
            .sort(["symbol", "day"])
            .collect()
        )

    def mtime(self, dataset: str, part: str) -> float | None:
        path = self.path(dataset, part)
        return path.stat().st_mtime if path.is_file() else None

    # ------------------------------------------------------------------ one writer at a time

    @contextmanager
    def lock(self) -> Iterator[None]:
        """Only one download writes at a time (the nightly job or a command)."""
        import fcntl

        self.root.mkdir(parents=True, exist_ok=True)
        handle = open(self.root / ".lock", "w")  # noqa: SIM115 (held for the whole block)
        try:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise StoreBusyError("another download of system D's history is running") from exc
            yield
        finally:
            handle.close()


def bars_frame(rows: Sequence[dict[str, Any]]) -> pl.DataFrame:
    """Alpaca's raw minute bars (with a `symbol` added) as a typed frame."""
    if not rows:
        return pl.DataFrame(schema=BAR_SCHEMA)

    def number(value: Any) -> float | None:  # Alpaca writes 26 for 26.0, then 26.45
        return None if value is None else float(value)

    frame = pl.DataFrame(
        {
            "symbol": [r["symbol"] for r in rows],
            "ts": [r["t"] for r in rows],
            "open": [number(r["o"]) for r in rows],
            "high": [number(r["h"]) for r in rows],
            "low": [number(r["l"]) for r in rows],
            "close": [number(r["c"]) for r in rows],
            "volume": [number(r.get("v")) for r in rows],
            "trades": [None if r.get("n") is None else int(r["n"]) for r in rows],
            "vwap": [number(r.get("vw")) for r in rows],
        },
        schema={"symbol": pl.String, "ts": pl.String, "open": pl.Float64, "high": pl.Float64,
                "low": pl.Float64, "close": pl.Float64, "volume": pl.Float64, "trades": pl.Int64,
                "vwap": pl.Float64},
    )  # fmt: skip
    return frame.with_columns(
        pl.col("ts").str.to_datetime(time_zone="UTC", time_unit="us"),
        pl.col("open", "high", "low", "close", "volume", "vwap").cast(pl.Float64),
        pl.col("trades").cast(pl.Int64),
        pl.lit(False).alias("suspect"),
    ).select(list(BAR_SCHEMA))


def daily_frame(rows: Sequence[dict[str, Any]]) -> pl.DataFrame:
    """Alpaca's raw daily bars (with a `symbol` added) as a typed frame, by New York day.

    Without the `split` column: papertrader.d.universe.split_ratios adds it.
    """
    columns = [c for c in DAILY_SCHEMA if c != "split"]
    if not rows:
        return pl.DataFrame(schema={c: DAILY_SCHEMA[c] for c in columns})
    bars = bars_frame(rows)
    return (
        bars.with_columns(
            pl.col("ts").dt.convert_time_zone("America/New_York").dt.date().alias("day")
        )
        .select(columns)
        .unique(["symbol", "day"], keep="last")
        .sort(["symbol", "day"])
    )
