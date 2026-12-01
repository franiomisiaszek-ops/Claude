"""A synthetic history for system D's backtest tests: random-walk minute bars, seeded.

Twelve stocks and SPY, QQQ, GLD over about two months (December 2023 to January 2024, so
two years). Each day a few stocks are "hot": they gap, trade 6x the usual volume in the
first minutes and trend; some of the gaps come with a headline before the open (a few
about earnings). One day has no headlines file (as before the news is downloaded), one is
a half day (13:00 close). Bitcoin trades around the clock.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import polars as pl

from papertrader.config import DeskConfig, DeskData, DeskResearch, DeskUniverse
from papertrader.d.store import BAR_SCHEMA, DAILY_SCHEMA, NEWS_SCHEMA, Store

NY = ZoneInfo("America/New_York")
HOLIDAYS = {date(2023, 12, 25), date(2024, 1, 1), date(2024, 1, 15)}
HALF_DAY = date(2023, 12, 22)  # pretend: a 13:00 close
NO_NEWS = date(2024, 1, 9)  # its headlines are "not downloaded yet"
STOCKS = [f"S{i:02d}" for i in range(12)]
ETFS = ["SPY", "QQQ", "GLD"]
BASE = {"SPY": 470.0, "QQQ": 400.0, "GLD": 190.0} | {s: 20.0 + 15 * i for i, s in enumerate(STOCKS)}


def trading_days(start: date = date(2023, 11, 27), end: date = date(2024, 1, 31)) -> list[date]:
    out, day = [], start
    while day <= end:
        if day.weekday() < 5 and day not in HOLIDAYS:
            out.append(day)
        day += timedelta(days=1)
    return out


DAYS = trading_days()


def _ny(day: date, clock: time) -> datetime:
    return datetime.combine(day, clock, NY).astimezone(UTC)


def _bars(symbol: str, start: datetime, closes: np.ndarray, opens: np.ndarray, volume: np.ndarray,
          rng: np.random.Generator) -> dict[str, list]:  # fmt: skip
    wick = np.abs(rng.normal(0, 0.0006, closes.size)) * closes
    high = np.maximum(opens, closes) + wick
    low = np.minimum(opens, closes) - wick[::-1]
    stamps = [start + timedelta(minutes=i) for i in range(closes.size)]
    return {
        "symbol": [symbol] * closes.size, "ts": stamps, "open": opens.tolist(), "high": high.tolist(),
        "low": low.tolist(), "close": closes.tolist(), "volume": volume.tolist(),
        "trades": [10] * closes.size, "vwap": ((high + low + closes) / 3).tolist(),
        "suspect": [False] * closes.size,
    }  # fmt: skip


def _frame(parts: list[dict[str, list]]) -> pl.DataFrame:
    if not parts:
        return pl.DataFrame(schema=BAR_SCHEMA)
    merged: dict[str, list] = {k: [] for k in BAR_SCHEMA}
    for p in parts:
        for k in BAR_SCHEMA:
            merged[k] += p[k]
    return pl.DataFrame(merged, schema=BAR_SCHEMA).sort(["symbol", "ts"])


def build(root: Path, seed: int = 11) -> Store:
    """Write the synthetic history under `root` and return its store."""
    rng = np.random.default_rng(seed)
    store = Store(root)
    calendar = pl.DataFrame(
        {"day": DAYS, "open": [_ny(d, time(9, 30)) for d in DAYS],
         "close": [_ny(d, time(13, 0) if d == HALF_DAY else time(16, 0)) for d in DAYS]},
        schema={"day": pl.Date, "open": pl.Datetime("us", "UTC"), "close": pl.Datetime("us", "UTC")},
    )  # fmt: skip
    store.write("meta", "calendar", calendar)
    symbols = pl.DataFrame({
        "symbol": STOCKS + ETFS, "name": [f"{s} Corp" for s in STOCKS] + ETFS, "exchange": "NASDAQ",
        "status": "active", "kind": ["stock"] * len(STOCKS) + ["etf"] * len(ETFS), "tradable": True,
        "shortable": True, "easy_to_borrow": True,
    })  # fmt: skip
    store.write("meta", "symbols", symbols)
    last = dict(BASE)
    daily: list[dict] = []
    btc = 42_000.0
    for day in DAYS:
        minutes = 210 if day == HALF_DAY else 390
        hot = set(rng.choice(STOCKS, size=4, replace=False).tolist())
        news_rows: list[dict] = []
        opens_parts, full_parts = [], []
        for symbol in STOCKS + ETFS:
            prev = last[symbol]
            gap = 0.0
            drift = rng.normal(0, 0.0001)
            if symbol in hot:
                gap = float(rng.choice([-1, 1]) * rng.uniform(0.03, 0.08))
                drift = np.sign(gap) * rng.uniform(0.00005, 0.0002) * rng.choice([1, 1, -1])
                if rng.random() < 0.6:
                    headline = (
                        f"{symbol} beats quarterly earnings"
                        if rng.random() < 0.5
                        else f"{symbol} wins contract"
                    )
                    news_rows.append({"symbol": symbol, "created_at": _ny(day, time(7, 15)),
                                      "headline": headline, "source": "benzinga"})  # fmt: skip
            vol = 0.0004 if symbol in ETFS else 0.0012
            day_open = prev * (1 + gap)
            steps = rng.normal(drift, vol, minutes)
            closes = day_open * np.exp(np.cumsum(steps))
            opens = np.concatenate([[day_open], closes[:-1]])
            usual = 3_000_000 / 390 if symbol not in ETFS else 60_000_000 / 390
            volume = usual * rng.uniform(0.5, 1.5, minutes)
            if symbol in hot:
                volume[:5] *= 6
                volume *= 2
            session = _bars(symbol, _ny(day, time(9, 30)), closes, opens, volume, rng)
            pre = None
            if gap:  # a few pre-market bars
                pre_closes = prev * (1 + gap * np.linspace(0.5, 1.0, 6))
                pre = _bars(
                    symbol, _ny(day, time(8, 0)), pre_closes, pre_closes, np.full(6, 5_000.0), rng
                )
                for k in ("ts",):
                    pre[k] = [_ny(day, time(8, 0)) + timedelta(minutes=10 * i) for i in range(6)]
            first15 = {k: v[:15] for k, v in session.items()}
            opens_parts += [first15] + ([pre] if pre else [])
            full_parts += [session] + ([pre] if pre else [])
            daily.append({"symbol": symbol, "day": day, "open": day_open, "high": max(session["high"]),
                          "low": min(session["low"]), "close": float(closes[-1]), "volume": float(volume.sum()),
                          "trades": 1000, "vwap": float(closes.mean()), "split": 1.0})  # fmt: skip
            last[symbol] = float(closes[-1])
        part = day.isoformat()
        store.write("open", part, _frame(opens_parts))
        store.write("full", part, _frame(full_parts))
        if day != NO_NEWS:
            store.write("news", part, pl.DataFrame(news_rows, schema=NEWS_SCHEMA))
        steps = rng.normal(0, 0.0008, 1440)
        closes = btc * np.exp(np.cumsum(steps))
        opens = np.concatenate([[btc], closes[:-1]])
        store.write("crypto", part, _frame([_bars("BTC/USD", _ny(day, time(0, 0)), closes, opens,
                                                   np.full(1440, 2.0), rng)]))  # fmt: skip
        btc = float(closes[-1])
    frame = pl.DataFrame(daily, schema=DAILY_SCHEMA)
    for (year,), rows in (
        frame.with_columns(pl.col("day").dt.year().alias("y"))
        .partition_by("y", as_dict=True)
        .items()
    ):
        store.write("daily", str(year), rows.drop("y").sort(["symbol", "day"]))
    return store


def desk(**research: object) -> DeskConfig:
    """Short averages so the two months produce signals; development years = 2023."""
    settings = {
        "dev_start": date(2023, 1, 2), "dev_end": date(2023, 12, 31), "validation_year": 2024,
        "holdout_start": date(2024, 2, 1), "rvol_days": 5, "atr_days": 5, "noise_days": 5,
        "gate_trades": 5, "gate_positive_years": 1,
    } | research  # fmt: skip
    return DeskConfig(
        data=DeskData(start=DAYS[0], fixed=tuple(ETFS)),
        universe=DeskUniverse(adv_days=5),
        research=DeskResearch(**settings),  # type: ignore[arg-type]
    )
