"""A synthetic multi-year history for the strategy lab's tests (seeded, no network).

Daily bars 2019-2024 for SPY, QQQ, IWM, TLT, GLD and 120 stocks; two minute bars a day
for SPY, QQQ and IWM (the open and 15:48, what the 15:49 rules read); Bitcoin minutes on a
few days; SEC filings (activist 13Ds and earnings). One effect is planted on purpose: TLT
gains about 1.2% over the last four trading days of every month, so a working lab must
find `tlt_month_end` and nothing else should pass by accident.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import polars as pl

from papertrader.config import DeskConfig, DeskData, DeskResearch, DeskUniverse
from papertrader.d.filings import FILING_SCHEMA, MAP_SCHEMA
from papertrader.d.store import BAR_SCHEMA, DAILY_SCHEMA, Store
from papertrader.d.symbols import SYMBOL_SCHEMA

NY = ZoneInfo("America/New_York")
FUNDS = ["SPY", "QQQ", "IWM", "TLT", "GLD", "SSO", "VIXY", "IEF"]
STOCKS = [f"K{i:03d}" for i in range(120)]


def days(start: date = date(2019, 1, 2), end: date = date(2024, 6, 28)) -> list[date]:
    out, d = [], start
    while d <= end:
        if (
            d.weekday() < 5
            and not (d.month == 1 and d.day == 1)
            and not (d.month == 12 and d.day == 25)
        ):
            out.append(d)
        d += timedelta(days=1)
    return out


DAYS = days()


def _ny(d: date, clock: time) -> datetime:
    return datetime.combine(d, clock, NY).astimezone(UTC)


def build(root: Path, seed: int = 5) -> Store:
    rng = np.random.default_rng(seed)
    store = Store(root)
    store.write("meta", "calendar", pl.DataFrame(
        {"day": DAYS, "open": [_ny(d, time(9, 30)) for d in DAYS], "close": [_ny(d, time(16, 0)) for d in DAYS]},
        schema={"day": pl.Date, "open": pl.Datetime("us", "UTC"), "close": pl.Datetime("us", "UTC")}))  # fmt: skip
    store.write("meta", "symbols", pl.DataFrame({
        "symbol": FUNDS + STOCKS, "name": FUNDS + [f"{s} Inc" for s in STOCKS], "exchange": "NYSE",
        "status": "active", "kind": ["etf"] * len(FUNDS) + ["stock"] * len(STOCKS),
        "tradable": True, "shortable": True, "easy_to_borrow": True}, schema=SYMBOL_SCHEMA))  # fmt: skip
    last_days = {(d.year, d.month): d for d in DAYS}
    month_end_index = {d: i for i, d in enumerate(DAYS)}
    tail = {DAYS[month_end_index[last] - k] for last in last_days.values() for k in range(4)}
    rows: list[dict] = []
    minute: dict[date, list[dict]] = {d: [] for d in DAYS}
    market = rng.normal(0.0004, 0.01, len(DAYS))
    for symbol in FUNDS + STOCKS:
        starts = {
            "SPY": 300.0,
            "QQQ": 200.0,
            "IWM": 150.0,
            "TLT": 130.0,
            "GLD": 140.0,
            "SSO": 50.0,
            "VIXY": 80.0,
            "IEF": 110.0,
        }
        price = starts.get(symbol, rng.uniform(10, 200))
        beta = 1.0 if symbol in FUNDS else rng.uniform(0.5, 1.5)
        volume = 50e6 if symbol in FUNDS else rng.uniform(0.5e6, 3e6)
        for i, d in enumerate(DAYS):
            night = rng.normal(0, 0.003 if symbol != "TLT" else 0.001)
            day_move = beta * market[i] + rng.normal(0, 0.012 if symbol not in FUNDS else 0.002)
            if symbol == "TLT":
                day_move = rng.normal(
                    0.003 if d in tail else -0.0002, 0.003
                )  # the planted month-end effect
            if symbol == "SSO":
                night, day_move = 0.0, 2 * market[i] - 0.0001
            if symbol == "VIXY":  # volatility futures: a steady decline, jumps when stocks fall
                night, day_move = 0.0, -0.002 - 4 * market[i] + rng.normal(0, 0.01)
            opening = price * (1 + night)
            close = opening * (1 + day_move)
            high, low = max(opening, close) * 1.004, min(opening, close) * 0.996
            rows.append({"symbol": symbol, "day": d, "open": opening, "high": high, "low": low, "close": close,
                         "volume": volume, "trades": 1000, "vwap": (opening + close) / 2, "split": 1.0})  # fmt: skip
            if symbol in ("SPY", "QQQ", "IWM"):
                late = opening + 0.97 * (close - opening)
                for clock, value in ((time(9, 30), opening), (time(15, 48), late)):
                    minute[d].append({"symbol": symbol, "ts": _ny(d, clock), "open": value, "high": value * 1.0005,
                                      "low": value * 0.9995, "close": value, "volume": 1e5, "trades": 10,
                                      "vwap": value, "suspect": False})  # fmt: skip
            price = close
    daily = pl.DataFrame(rows, schema=DAILY_SCHEMA)
    for (year,), g in (
        daily.with_columns(pl.col("day").dt.year().alias("y"))
        .partition_by("y", as_dict=True)
        .items()
    ):
        store.write("daily", str(year), g.drop("y").sort(["symbol", "day"]))
    for d, bars in minute.items():
        store.write("full", d.isoformat(), pl.DataFrame(bars, schema=BAR_SCHEMA))
    for d in [x for x in DAYS if x.year == 2023][-60:]:
        stamps = [_ny(d, time(0)) + timedelta(minutes=k) for k in range(0, 1440, 10)]
        values = 30_000 * np.exp(np.cumsum(rng.normal(0, 0.002, len(stamps))))
        store.write("crypto", d.isoformat(), pl.DataFrame(
            {"symbol": "BTC/USD", "ts": stamps, "open": values, "high": values * 1.001, "low": values * 0.999,
             "close": values, "volume": 1.0, "trades": 5, "vwap": values, "suspect": False}, schema=BAR_SCHEMA))  # fmt: skip
    write_extra(store, market, rng)
    ciks = {s: f"{i + 100:010d}" for i, s in enumerate(STOCKS)}
    filings = []
    for s in STOCKS:
        for d in DAYS[::63]:
            filings.append((ciks[s], _ny(d, time(16, 10)), "8-K", "2.02,9.01"))
    for k, s in enumerate(STOCKS[:60]):
        d = DAYS[300 + 9 * k]
        filings.append((ciks[s], _ny(d, time(11, 0)), "SC 13D", ""))
    store.write("meta", "sec_filings", pl.DataFrame(
        {"cik": [f[0] for f in filings], "accepted": [f[1] for f in filings], "form": [f[2] for f in filings],
         "items": [f[3] for f in filings]}, schema=FILING_SCHEMA).sort(["cik", "accepted"]))  # fmt: skip
    store.write("meta", "sec_map", pl.DataFrame(
        {"symbol": STOCKS, "cik": [ciks[s] for s in STOCKS], "how": "ticker", "first": DAYS[0], "last": DAYS[-1]},
        schema=MAP_SCHEMA))  # fmt: skip
    return store


def desk(**research: object) -> DeskConfig:
    settings = {"dev_start": date(2020, 1, 2), "dev_end": date(2022, 12, 31), "validation_year": 2023,
                "holdout_start": date(2024, 1, 1), "gate_positive_years": 2} | research  # fmt: skip
    return DeskConfig(
        data=DeskData(start=DAYS[0], fixed=tuple(FUNDS)),
        universe=DeskUniverse(min_dollar_volume=5e6, scan_dollar_volume=1e6),
        research=DeskResearch(**settings),  # type: ignore[arg-type]
    )


def write_extra(store: Store, market: np.ndarray, rng: np.random.Generator) -> None:
    """VIX and VIX3M (inverted for a week after a bad day), a 2% T-bill rate, and daily BTC/ETH
    bars that trend up until 2021, fall through 2022 and recover in 2023."""
    vix, vix3m = [], []
    stress = 0
    for i, _ in enumerate(DAYS):
        stress = 5 if market[i] < -0.02 else max(0, stress - 1)
        level = 14 + abs(rng.normal(0, 2)) + 15 * (stress > 0)
        vix.append(level)
        vix3m.append(level * (0.85 if stress else 1.12))
    store.write("meta", "vix", pl.DataFrame({"day": DAYS, "vix": vix, "vix3m": vix3m},
                                            schema={"day": pl.Date, "vix": pl.Float64, "vix3m": pl.Float64}))  # fmt: skip
    store.write("meta", "tbill", pl.DataFrame({"day": DAYS, "rate": [0.02] * len(DAYS)},
                                              schema={"day": pl.Date, "rate": pl.Float64}))  # fmt: skip
    rows = []
    for symbol, start in (("BTC", 9000.0), ("ETH", 300.0)):
        price, d = start, date(2017, 8, 17)
        while d <= DAYS[-1]:
            drift = 0.004 if d.year <= 2021 else (-0.005 if d.year == 2022 else 0.003)
            price *= float(np.exp(rng.normal(drift, 0.035)))
            rows.append({"symbol": symbol, "day": d, "open": price, "high": price * 1.02, "low": price * 0.98,
                         "close": price, "volume": 1e4})  # fmt: skip
            d += timedelta(days=1)
    store.write("meta", "crypto_daily", pl.DataFrame(rows, schema={
        "symbol": pl.String, "day": pl.Date, "open": pl.Float64, "high": pl.Float64, "low": pl.Float64,
        "close": pl.Float64, "volume": pl.Float64}))  # fmt: skip
