"""What D's history covers: files, days, size, and how much survivorship bias is left.

Survivorship bias: a history made only of today's stocks hides every company that went
bust or was taken over, and makes strategies look better than they were. Alpaca keeps
delisted tickers, so they should show up; this report measures how many do.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

import polars as pl
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from papertrader.d.models import DataPart
from papertrader.d.store import DATASETS, Store


@dataclass
class Coverage:
    store: str
    size_gb: float
    max_gb: float
    datasets: dict[str, dict[str, Any]]
    first_day: date | None
    last_day: date | None
    symbols_by_year: dict[int, int] = field(default_factory=dict)
    delisted: int = 0
    symbols: int = 0
    failed: list[str] = field(default_factory=list)

    @property
    def delisted_share(self) -> float:
        return self.delisted / self.symbols if self.symbols else 0.0

    def lines(self) -> list[str]:
        out = [
            f"Store: {self.store} · {self.size_gb:.2f} GB of {self.max_gb:.0f} GB",
            f"History: {self.first_day or '-'} to {self.last_day or '-'}",
            "",
            f"{'dataset':<8}{'done':>8}{'empty':>7}{'failed':>8}{'rows':>15}{'size':>11}",
        ]
        for name, info in self.datasets.items():
            out.append(f"{name:<8}{info['done']:>8,}{info['empty']:>7,}{info['failed']:>8,}"
                       f"{info['rows']:>15,}{info['bytes'] / 1e9:>8.2f} GB")  # fmt: skip
        if self.symbols:
            years = ", ".join(f"{y}: {n:,}" for y, n in sorted(self.symbols_by_year.items()))
            out += [
                "",
                f"Stocks and ETFs with daily bars, by year: {years}",
                f"Delisted or renamed since (no bars in the last 30 days): {self.delisted:,} of "
                f"{self.symbols:,} ({self.delisted_share:.0%}).",
                (
                    "Survivorship: delisted tickers are in the history, good."
                    if self.delisted_share >= 0.10
                    else "Survivorship: few delisted tickers; backtests may look better than reality."
                ),
            ]
        if self.failed:
            out += ["", "Failed (retried on the next run):", *(f"  {f}" for f in self.failed[:10])]
        return out


def coverage(store: Store, sessions: sessionmaker[Session] | None, max_gb: float) -> Coverage:
    counts: dict[str, dict[str, Any]] = {
        name: {"done": 0, "empty": 0, "failed": 0, "open": 0, "rows": 0, "bytes": 0}
        for name in DATASETS
    }
    failed: list[str] = []
    first: date | None = None
    last: date | None = None
    if sessions is not None:
        with sessions() as session:
            rows = session.scalars(select(DataPart)).all()
        for row in rows:
            info = counts.setdefault(row.dataset, defaultdict(int))
            key = row.status if row.status in ("done", "empty", "failed") else "done"
            info[key] += 1
            info["rows"] += row.rows
            info["bytes"] += row.bytes
            if row.status == "failed":
                failed.append(f"{row.dataset} {row.part}: {(row.note or '')[:120]}")
            if row.status in ("done", "open") and row.dataset in ("open", "full"):
                if row.first_day and (first is None or row.first_day < first):
                    first = row.first_day
                if row.last_day and (last is None or row.last_day > last):
                    last = row.last_day
    result = Coverage(
        str(store.root), store.size() / 1024**3, max_gb, counts, first, last, failed=failed
    )
    _survivorship(store, result)
    return result


def _survivorship(store: Store, result: Coverage) -> None:
    if not store.parts("daily"):
        return
    spans = (
        store.scan("daily")
        .group_by("symbol")
        .agg(pl.col("day").min().alias("first"), pl.col("day").max().alias("last"))
        .collect()
    )
    if spans.is_empty():
        return
    newest: date = spans["last"].max()  # type: ignore[assignment]
    result.symbols = spans.height
    result.delisted = spans.filter(pl.col("last") < newest - timedelta(days=30)).height
    by_year = (
        store.scan("daily")
        .group_by(pl.col("day").dt.year().alias("year"))
        .agg(pl.col("symbol").n_unique().alias("n"))
        .collect()
    )
    result.symbols_by_year = {int(r["year"]): int(r["n"]) for r in by_year.iter_rows(named=True)}
