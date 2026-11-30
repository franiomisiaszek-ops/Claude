"""The symbol list: every US stock and ETF Alpaca lists, delisted ones included.

Alpaca's asset list has no "ETF" flag, so the kind comes from Nasdaq Trader's free
symbol directory where it knows the symbol (listed today), and from the name otherwise
(delisted symbols). Warrants, rights, units, preferred shares, notes and test issues
are "other" and never traded. OTC symbols are left out altogether.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Mapping
from typing import Any

import polars as pl

log = logging.getLogger(__name__)

NASDAQ_DIRECTORY = (
    "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt",
    "https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt",
)
LISTED_EXCHANGES = frozenset({"NYSE", "NASDAQ", "ARCA", "NYSEARCA", "AMEX", "BATS", "TXSE"})

_OTHER = re.compile(
    r"\b(warrants?|rights?|units?|preferred|pfd|depositary shares?|notes? due|debentures?|"
    r"subordinated|senior notes?|trust preferred|when issued|test issue)\b|\d+(\.\d+)?\s?%",
    re.IGNORECASE,
)
_ETF = re.compile(
    r"\b(etf|etn|exchange[- ]traded|index fund|ishares|spdr|proshares|direxion|invesco|vanguard|"
    r"wisdomtree|vaneck|global x|first trust|schwab|ark |graniteshares|leverage shares|"
    r"tradr|defiance|roundhill|yieldmax|ultrapro|ultrashort|2x|3x|-1x|bull|bear)\b",
    re.IGNORECASE,
)
SYMBOL_SCHEMA: dict[str, Any] = {
    "symbol": pl.String,
    "name": pl.String,
    "exchange": pl.String,
    "status": pl.String,
    "kind": pl.String,  # stock | etf | other
    "tradable": pl.Boolean,
    "shortable": pl.Boolean,
    "easy_to_borrow": pl.Boolean,
}


def classify(symbol: str, name: str, exchange: str, etf: bool | None = None) -> str:
    """'stock', 'etf' or 'other' (never traded)."""
    if _OTHER.search(name or "") or symbol.endswith((".WS", ".U", ".RT")) or "/" in symbol:
        return "other"
    if etf is not None:
        return "etf" if etf else "stock"
    if _ETF.search(name or "") or (
        exchange in ("ARCA", "NYSEARCA") and "fund" in (name or "").lower()
    ):
        return "etf"
    return "stock"


def parse_directory(text: str) -> dict[str, bool]:
    """Nasdaq Trader's pipe-separated directory: symbol -> is it an ETF. Test issues are dropped."""
    lines = [
        line for line in text.splitlines() if line and not line.startswith("File Creation Time")
    ]
    if not lines:
        return {}
    header = [h.strip() for h in lines[0].split("|")]
    symbol_column = "Symbol" if "Symbol" in header else "ACT Symbol"
    out: dict[str, bool] = {}
    for line in lines[1:]:
        values = dict(zip(header, (v.strip() for v in line.split("|")), strict=False))
        symbol = values.get(symbol_column, "")
        if not symbol or values.get("Test Issue") == "Y":
            continue
        out[symbol.replace("$", ".")] = values.get("ETF") == "Y"
    return out


# A real ticker: 1-5 letters, maybe a share class ("BRK.B"). Alpaca's list also holds
# internal codes (CUSIP-like "L0164E108", "J010799") that no price request accepts.
VALID_TICKER = re.compile(r"^[A-Z]{1,5}(\.[A-Z]{1,2})?$")


def clean_symbol(raw: str) -> str | None:
    """The ticker to ask prices for, or None for a code that is not a ticker.

    Alpaca renames delisted stocks "KERX_DELISTED"; their prices are under "KERX".
    """
    symbol = raw.strip().upper().split("_", 1)[0]
    return symbol if VALID_TICKER.match(symbol) else None


def symbol_frame(
    assets: Iterable[Mapping[str, Any]], etf_flags: Mapping[str, bool]
) -> pl.DataFrame:
    """Alpaca assets (raw dicts) -> the symbol list, OTC and unknown exchanges left out."""
    rows = []
    for asset in assets:
        exchange = str(asset.get("exchange") or "")
        symbol = clean_symbol(str(asset.get("symbol") or ""))
        if exchange not in LISTED_EXCHANGES or not symbol:
            continue
        if str(asset.get("class") or asset.get("asset_class") or "us_equity") != "us_equity":
            continue
        name = str(asset.get("name") or "")
        rows.append({
            "symbol": symbol,
            "name": name,
            "exchange": "ARCA" if exchange == "NYSEARCA" else exchange,
            "status": str(asset.get("status") or ""),
            "kind": classify(symbol, name, exchange, etf_flags.get(symbol)),
            "tradable": bool(asset.get("tradable")),
            "shortable": bool(asset.get("shortable")),
            "easy_to_borrow": bool(asset.get("easy_to_borrow")),
        })  # fmt: skip
    if not rows:
        return pl.DataFrame(schema=SYMBOL_SCHEMA)
    # A ticker both listed today and delisted earlier: keep the listed one (same prices).
    return (
        pl.DataFrame(rows, schema=SYMBOL_SCHEMA)
        .sort(pl.col("status") != "active")
        .unique("symbol", keep="first")
        .sort("symbol")
    )
