"""How big D's history will be, and how long it takes to download: measured, not guessed.

A few sample days spread over the years are downloaded into a temporary folder exactly
as the real download would (the same code), their files are weighed, and the result is
scaled up to every trading day. Nothing is kept except the estimate itself
(estimate.json in the store). It uses a few hundred requests on D's own Alpaca login.
"""

from __future__ import annotations

import json
import math
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import polars as pl

from papertrader.config import DeskConfig
from papertrader.d.history import Downloader, HistorySource
from papertrader.d.store import Store

PAGE = 10_000  # bars per request page


@dataclass
class Estimate:
    trading_days: int
    symbols: int
    sample_days: list[str]
    gb: dict[str, float]  # per dataset
    requests: dict[str, int]
    requests_per_minute: int
    nightly_minutes: int
    notes: list[str] = field(default_factory=list)

    @property
    def total_gb(self) -> float:
        return sum(self.gb.values())

    @property
    def total_requests(self) -> int:
        return sum(self.requests.values())

    @property
    def hours(self) -> float:
        return self.total_requests / self.requests_per_minute / 60

    @property
    def nights(self) -> int:
        return math.ceil(self.hours * 60 / self.nightly_minutes) if self.nightly_minutes else 0

    def lines(self, max_gb: float) -> list[str]:
        out = [
            f"Trading days: {self.trading_days:,} · symbols: {self.symbols:,} · measured on {len(self.sample_days)} "
            f"days ({', '.join(self.sample_days)})",
            "",
            f"{'dataset':<8}{'size':>10}{'requests':>11}",
        ]
        for name in self.gb:
            out.append(f"{name:<8}{self.gb[name]:>8.1f} GB{self.requests[name]:>11,}")
        out += [
            f"{'total':<8}{self.total_gb:>8.1f} GB{self.total_requests:>11,}",
            "",
            f"Download time at {self.requests_per_minute} requests a minute: about {self.hours:.1f} hours "
            f"(about {self.nights} nights of {self.nightly_minutes} minutes, or one long run).",
            f"Disk limit (desk.data.max_gb): {max_gb:.0f} GB -> "
            + (
                "fits."
                if self.total_gb <= max_gb * 0.9
                else "TOO SMALL: raise it or shorten the history."
            ),
            *self.notes,
        ]
        return out


def sample_days(days: list[date], count: int) -> list[date]:
    """`count` trading days spread evenly over the history, away from its first weeks."""
    usable = days[30:] if len(days) > 60 else days
    if not usable:
        return []
    if count >= len(usable):
        return list(usable)
    step = (len(usable) - 1) / (count - 1) if count > 1 else 0
    return sorted({usable[round(i * step)] for i in range(count)})


def estimate(
    cfg: DeskConfig,
    source: HistorySource,
    *,
    now: Callable[[], datetime],
    echo: Callable[[str], None] | None = None,
    folder: Path | None = None,
) -> Estimate:
    say = echo or (lambda _m: None)
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        store = Store(tmp)
        work = Downloader(store, None, cfg, source, now=now)
        say("Reading the symbol list and the calendar ...")
        symbols = work.tradeable()
        days = work.trading_days()
        samples = sample_days(days, cfg.data.sample_days)
        sizes: dict[str, list[float]] = {"daily": [], "open": [], "full": [], "crypto": []}
        calls: dict[str, list[int]] = {"open": [], "full": [], "crypto": []}
        daily_rows_per_day: list[float] = []
        for day in samples:
            say(f"Measuring {day} ...")
            start = day - timedelta(days=45)
            window = work.fetch_daily(symbols, start, day)
            written = 0
            for year in sorted({start.year, day.year}):  # like the real yearly files
                part = window.filter(pl.col("day").dt.year() == year)
                if part.height:
                    written += store.write("daily", str(year), part)
            sizes["daily"].append(written / max(1, window.height))
            daily_rows_per_day.append(window.height / max(1, window["day"].n_unique()))
            for dataset, fetch in (
                ("open", work.fetch_open),
                ("full", work.fetch_full),
                ("crypto", work.fetch_crypto),
            ):
                before = source.requests
                _rows, size = fetch(day)
                sizes[dataset].append(float(size))
                calls[dataset].append(source.requests - before)

    n_days = len(days)
    rows_per_day = sum(daily_rows_per_day) / len(daily_rows_per_day) if daily_rows_per_day else 0.0
    bytes_per_row = sum(sizes["daily"]) / len(sizes["daily"]) if sizes["daily"] else 0.0
    chunks = math.ceil(len(symbols) / cfg.data.chunk_symbols)
    years = len({d.year for d in days})
    rows_per_chunk_year = rows_per_day / max(1, chunks) * 252
    daily_requests = (
        chunks * max(1, math.ceil(rows_per_chunk_year / PAGE)) * years * 2
    )  # raw + split

    def mean(values: list[float]) -> float:
        return sum(values) / len(values) if values else 0.0

    gb = {"daily": rows_per_day * n_days * bytes_per_row / 1024**3}
    requests = {"daily": daily_requests}
    for dataset in ("open", "full", "crypto"):
        gb[dataset] = mean(sizes[dataset]) * n_days / 1024**3
        requests[dataset] = round(mean([float(c) for c in calls[dataset]]) * n_days)
    notes = []
    if any(s == 0 for s in sizes["crypto"]):
        notes.append(
            "Bitcoin minute bars were missing on some sample days (Alpaca's crypto history is shorter)."
        )
    if not samples:
        notes.append("No finished trading days yet: nothing to measure.")
    return Estimate(n_days, len(symbols), [d.isoformat() for d in samples], gb, requests,
                    cfg.data.requests_per_minute, cfg.data.nightly_minutes, notes)  # fmt: skip


def save(result: Estimate, root: Path, now: datetime) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / "estimate.json"
    payload: dict[str, Any] = asdict(result) | {"made_at": now.isoformat(), "total_gb": result.total_gb,
                                                "hours": result.hours}  # fmt: skip
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def load(root: Path) -> dict[str, Any] | None:
    path = root / "estimate.json"
    if not path.is_file():
        return None
    return dict(json.loads(path.read_text(encoding="utf-8")))
