"""SEC insider trades for lab v3 (docs/D_LAB.md): the SEC's Insider Transactions Data Sets.

The SEC publishes every Form 3, 4 and 5 as tables, one zip per quarter (about 10-15 MB,
free). From each quarter this module keeps the open-market trades (codes P and S) of
original Form 4 filings, one reporting person per filing:

    meta/sec_insiders/{YYYY}q{N}.parquet

A finished quarter is fetched once and kept. The data has a filing date but no filing
time. Requests carry SEC_USER_AGENT, as the SEC requires (the same setting system A uses).
"""

from __future__ import annotations

import io
import logging
import zipfile
from collections.abc import Callable
from datetime import date
from typing import Any

import polars as pl

from papertrader.d.extra import Fetch
from papertrader.d.store import Store

log = logging.getLogger(__name__)

URL = "https://www.sec.gov/files/structureddata/data/insider-transactions-data-sets/{year}q{quarter}_form345.zip"
FIRST, LAST = (2013, 1), (2024, 4)  # lab v3's years, plus three years for "routine"
FOLDER = "sec_insiders"
INSIDER_SCHEMA: dict[str, Any] = {
    "accession": pl.String,
    "filed": pl.Date,  # the SEC's filing date (public by 17:30 New York that day)
    "issuer_cik": pl.String,
    "ticker": pl.String,  # as filed on the form
    "owner_cik": pl.String,  # the filing's person: its first officer or director by SEC number
    "relation": pl.String,  # e.g. "Director,Officer"; "TenPercentOwner"
    "title": pl.String,  # e.g. "Chief Financial Officer"
    "traded": pl.Date,
    "code": pl.String,  # P (purchase) or S (sale)
    "shares": pl.Float64,
    "price": pl.Float64,
    "acquired": pl.String,  # A (acquired) or D (disposed)
}


class InsiderDataError(RuntimeError):
    """The SEC's insider files could not be fetched or read."""


def quarters(first: tuple[int, int], last: tuple[int, int]) -> list[tuple[int, int]]:
    out, (y, q) = [], first
    while (y, q) <= last:
        out.append((y, q))
        y, q = (y + 1, 1) if q == 4 else (y, q + 1)
    return out


def _table(bundle: zipfile.ZipFile, name: str, columns: list[str]) -> pl.DataFrame:
    member = next(
        (n for n in bundle.namelist() if n.rsplit("/", 1)[-1].upper() == f"{name}.TSV"), None
    )
    if member is None:
        raise InsiderDataError(f"the SEC's insider file has no {name}.tsv")
    return pl.read_csv(
        bundle.read(member), separator="\t", infer_schema=False, quote_char=None,
        columns=columns, truncate_ragged_lines=True, encoding="utf8-lossy",
    )  # fmt: skip


def _day(column: str) -> pl.Expr:
    return pl.col(column).str.strip_chars().str.to_date("%d-%b-%Y", strict=False)


def parse_quarter(blob: bytes) -> pl.DataFrame:
    """One quarter's zip -> its open-market trades from original Form 4s (INSIDER_SCHEMA)."""
    try:
        bundle = zipfile.ZipFile(io.BytesIO(blob))
    except zipfile.BadZipFile as exc:
        raise InsiderDataError("the SEC's insider file is not a readable zip file") from exc
    with bundle:
        sub = _table(bundle, "SUBMISSION", ["ACCESSION_NUMBER", "FILING_DATE", "DOCUMENT_TYPE",
                                            "ISSUERCIK", "ISSUERTRADINGSYMBOL"])  # fmt: skip
        trades = _table(bundle, "NONDERIV_TRANS", ["ACCESSION_NUMBER", "TRANS_DATE", "TRANS_CODE",
                        "TRANS_SHARES", "TRANS_PRICEPERSHARE", "TRANS_ACQUIRED_DISP_CD"])  # fmt: skip
        owners = _table(bundle, "REPORTINGOWNER", ["ACCESSION_NUMBER", "RPTOWNERCIK",
                                                   "RPTOWNER_RELATIONSHIP", "RPTOWNER_TITLE"])  # fmt: skip
    sub = sub.filter(pl.col("DOCUMENT_TYPE").str.strip_chars() == "4").select(
        pl.col("ACCESSION_NUMBER").alias("accession"),
        _day("FILING_DATE").alias("filed"),
        pl.col("ISSUERCIK").str.strip_chars().str.zfill(10).alias("issuer_cik"),
        pl.col("ISSUERTRADINGSYMBOL").str.strip_chars().str.to_uppercase().alias("ticker"),
    )
    relation = pl.col("RPTOWNER_RELATIONSHIP").fill_null("")
    person = (
        owners.with_columns(
            (relation.str.contains("Officer") | relation.str.contains("Director")).alias("q"),
            pl.col("RPTOWNERCIK").str.strip_chars().str.zfill(10).alias("owner_cik"),
        )
        .sort(["ACCESSION_NUMBER", "q", "owner_cik"], descending=[False, True, False])
        .unique("ACCESSION_NUMBER", keep="first", maintain_order=True)
        .select(pl.col("ACCESSION_NUMBER").alias("accession"), "owner_cik",
                relation.alias("relation"), pl.col("RPTOWNER_TITLE").fill_null("").alias("title"))
    )  # fmt: skip
    deals = trades.filter(pl.col("TRANS_CODE").str.strip_chars().is_in(["P", "S"])).select(
        pl.col("ACCESSION_NUMBER").alias("accession"),
        _day("TRANS_DATE").alias("traded"),
        pl.col("TRANS_CODE").str.strip_chars().alias("code"),
        pl.col("TRANS_SHARES").str.strip_chars().cast(pl.Float64, strict=False).alias("shares"),
        pl.col("TRANS_PRICEPERSHARE").str.strip_chars().cast(pl.Float64, strict=False).alias("price"),
        pl.col("TRANS_ACQUIRED_DISP_CD").str.strip_chars().alias("acquired"),
    )  # fmt: skip
    return (
        deals.join(sub, on="accession")
        .join(person, on="accession")
        .drop_nulls(["filed", "traded", "issuer_cik"])
        .select(list(INSIDER_SCHEMA))
        .cast(INSIDER_SCHEMA)  # type: ignore[arg-type]
        .sort(["filed", "accession"])
    )


def refresh(store: Store, fetch: Fetch, today: date, *, first: tuple[int, int] = FIRST,
            last: tuple[int, int] = LAST, echo: Callable[[str], None] = lambda _: None) -> dict[str, int]:  # fmt: skip
    """Fetch the quarters not kept yet (finished ones only). Returns counts."""
    new = kept = 0
    for year, quarter in quarters(first, last):
        part = f"{FOLDER}/{year}q{quarter}"
        if store.exists("meta", part):
            kept += 1
            continue
        if date(year + (quarter == 4), 1 if quarter == 4 else 3 * quarter + 1, 1) > today:
            continue  # the quarter has not ended
        blob = fetch(URL.format(year=year, quarter=quarter))
        if blob is None:
            raise InsiderDataError(f"the SEC has no insider file for {year} Q{quarter} (yet)")
        frame = parse_quarter(blob)
        store.write("meta", part, frame)
        new += 1
        echo(f"  {year} Q{quarter}: {frame.height:,} open-market trades")
    return {"quarters": new + kept, "new": new, "trades": read_insiders(store).height}


def read_insiders(store: Store) -> pl.DataFrame:
    """Every kept quarter's trades (empty if none)."""
    folder = store.root / "meta" / FOLDER
    files = sorted(folder.glob("*.parquet")) if folder.is_dir() else []
    if not files:
        return pl.DataFrame(schema=INSIDER_SCHEMA)
    return pl.read_parquet(files)


__all__ = ["INSIDER_SCHEMA", "InsiderDataError", "parse_quarter", "read_insiders", "refresh"]
