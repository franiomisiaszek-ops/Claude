"""Free extra data for System D's premium sleeves (docs/D_LAB.md, lab v2).

    meta/vix.parquet           Cboe's VIX and VIX3M daily closes (day, vix, vix3m)
    meta/tbill.parquet         FRED's 3-month T-bill rate, DTB3 (day, rate as a fraction)
    meta/crypto_daily.parquet  Binance's public daily BTC/USDT and ETH/USDT bars from
                               August 2017 (symbol BTC / ETH, day in UTC, OHLC, volume)

All three are free and need no key. Requests carry a plain client name, nothing personal.
Binance's monthly files are kept once fetched; the others are fetched whole each time.
"""

from __future__ import annotations

import csv
import io
import logging
import zipfile
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any

import httpx
import polars as pl

from papertrader.d.store import Store

log = logging.getLogger(__name__)

CBOE_URL = "https://cdn.cboe.com/api/global/us_indices/daily_prices/{name}_History.csv"
FRED_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DTB3"
BINANCE_URL = "https://data.binance.vision/data/spot/monthly/klines/{pair}/1d/{pair}-1d-{year:04d}-{month:02d}.zip"
PAIRS = {"BTC": "BTCUSDT", "ETH": "ETHUSDT"}
CRYPTO_START = date(2017, 8, 1)
USER_AGENT = "papertrader-research/1.0"

VIX_SCHEMA: dict[str, Any] = {"day": pl.Date, "vix": pl.Float64, "vix3m": pl.Float64}
TBILL_SCHEMA: dict[str, Any] = {"day": pl.Date, "rate": pl.Float64}
CRYPTO_SCHEMA: dict[str, Any] = {
    "symbol": pl.String, "day": pl.Date, "open": pl.Float64, "high": pl.Float64, "low": pl.Float64,
    "close": pl.Float64, "volume": pl.Float64,
}  # fmt: skip

Fetch = Callable[[str], bytes | None]  # None: not found (404)


class ExtraDataError(RuntimeError):
    """A source could not be fetched or read."""


def http_fetch(timeout: float = 60.0, user_agent: str = USER_AGENT) -> Fetch:
    """`user_agent`: the SEC wants a contact (SEC_USER_AGENT); the others get a plain name."""
    client = httpx.Client(
        timeout=timeout, follow_redirects=True, headers={"User-Agent": user_agent}
    )

    def fetch(url: str) -> bytes | None:
        for attempt in range(3):
            try:
                response = client.get(url)
            except httpx.HTTPError as exc:
                if attempt == 2:
                    raise ExtraDataError(f"could not reach {url.split('?')[0]}: {exc}") from exc
                continue
            if response.status_code == 404:
                return None
            if response.status_code == 200:
                return response.content
            if attempt == 2:
                raise ExtraDataError(f"{url.split('?')[0]} answered {response.status_code}")
        return None

    return fetch


# --------------------------------------------------------------------------- parsing


def _rows(text: str) -> list[list[str]]:
    return [
        row for row in csv.reader(io.StringIO(text)) if row and any(cell.strip() for cell in row)
    ]


def parse_cboe(text: str) -> pl.DataFrame:
    """Cboe's index history: DATE (MM/DD/YYYY), OPEN, HIGH, LOW, CLOSE."""
    rows = _rows(text)
    if not rows:
        raise ExtraDataError("empty Cboe file")
    header = [h.strip().upper() for h in rows[0]]
    if "DATE" not in header or "CLOSE" not in header:
        raise ExtraDataError(f"unexpected Cboe columns: {rows[0]}")
    at, close = header.index("DATE"), header.index("CLOSE")
    days, closes = [], []
    for row in rows[1:]:
        try:
            month, day, year = (int(x) for x in row[at].strip().split("/"))
            days.append(date(year, month, day))
            closes.append(float(row[close]))
        except (ValueError, IndexError):
            continue
    return pl.DataFrame(
        {"day": days, "close": closes}, schema={"day": pl.Date, "close": pl.Float64}
    )


def parse_fred(text: str) -> pl.DataFrame:
    """FRED's graph CSV: a date column (DATE or observation_date) and DTB3 in percent;
    missing days are '.' or empty."""
    rows = _rows(text)
    if not rows or len(rows[0]) < 2:
        raise ExtraDataError("empty FRED file")
    days, rates = [], []
    for row in rows[1:]:
        try:
            value = row[1].strip()
            if value in ("", "."):
                continue
            days.append(date.fromisoformat(row[0].strip()))
            rates.append(float(value) / 100)
        except (ValueError, IndexError):
            continue
    return pl.DataFrame({"day": days, "rate": rates}, schema=TBILL_SCHEMA)


def parse_binance(blob: bytes, symbol: str) -> pl.DataFrame:
    """One monthly zip of Binance daily klines (no header in most files; open times in
    milliseconds, in microseconds from 2025)."""
    try:
        bundle = zipfile.ZipFile(io.BytesIO(blob))
    except zipfile.BadZipFile as exc:
        raise ExtraDataError(f"not a zip file for {symbol}") from exc
    out: list[dict[str, Any]] = []
    with bundle:
        for name in bundle.namelist():
            for row in _rows(bundle.read(name).decode("utf-8", "replace")):
                try:
                    stamp = int(float(row[0]))
                except ValueError:
                    continue  # a header row
                seconds = stamp / 1e6 if stamp > 10**14 else stamp / 1e3
                out.append({"symbol": symbol, "day": datetime.fromtimestamp(seconds, UTC).date(),
                            "open": float(row[1]), "high": float(row[2]), "low": float(row[3]),
                            "close": float(row[4]), "volume": float(row[5])})  # fmt: skip
    return pl.DataFrame(out, schema=CRYPTO_SCHEMA)


# --------------------------------------------------------------------------- refreshing


def _months(start: date, end: date) -> list[tuple[int, int]]:
    out, (y, m) = [], (start.year, start.month)
    while (y, m) <= (end.year, end.month):
        out.append((y, m))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def refresh(
    store: Store, fetch: Fetch, today: date, echo: Callable[[str], None] = lambda _: None
) -> dict[str, int]:
    """Fetch the extra data and write it to the store's meta folder. Returns row counts."""
    counts: dict[str, int] = {}
    closes = {}
    for name in ("VIX", "VIX3M"):
        blob = fetch(CBOE_URL.format(name=name))
        if blob is None:
            raise ExtraDataError(f"Cboe has no {name} history at the usual address")
        closes[name] = parse_cboe(blob.decode("utf-8", "replace"))
    vix = (
        closes["VIX"].rename({"close": "vix"}).join(closes["VIX3M"].rename({"close": "vix3m"}), on="day", how="left")
        .sort("day")
    )  # fmt: skip
    store.write("meta", "vix", vix.select(list(VIX_SCHEMA)))
    counts["vix"] = vix.height
    echo(f"  VIX and VIX3M: {vix.height:,} days")
    blob = fetch(FRED_URL)
    if blob is None:
        raise ExtraDataError("FRED has no DTB3 series at the usual address")
    tbill = parse_fred(blob.decode("utf-8", "replace")).sort("day")
    store.write("meta", "tbill", tbill)
    counts["tbill"] = tbill.height
    echo(f"  T-bill rate: {tbill.height:,} days")
    have = (
        store.read("meta", "crypto_daily")
        if store.exists("meta", "crypto_daily")
        else pl.DataFrame(schema=CRYPTO_SCHEMA)
    )
    done = {(s, d.year, d.month) for s, d in have.select("symbol", "day").unique().iter_rows()}
    last_full = date(today.year, today.month, 1)
    frames = [have]
    for symbol, pair in PAIRS.items():
        fetched = 0
        for year, month in _months(CRYPTO_START, last_full):
            if (year, month) == (last_full.year, last_full.month) or (symbol, year, month) in done:
                continue  # this month's file is not out yet; finished months are kept
            blob = fetch(BINANCE_URL.format(pair=pair, year=year, month=month))
            if blob is None:
                continue
            frames.append(parse_binance(blob, symbol))
            fetched += 1
        echo(f"  {symbol} daily bars: {fetched} new months")
    crypto = pl.concat(frames).unique(["symbol", "day"], keep="last").sort(["symbol", "day"])
    store.write("meta", "crypto_daily", crypto)
    counts["crypto_daily"] = crypto.height
    return counts
