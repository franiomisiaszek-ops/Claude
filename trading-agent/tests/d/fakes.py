"""A fake Alpaca for system D's data plant: deterministic prices, no network.

Each stock has a "value" per day; the price as traded is twice that before a 2-for-1
split, and split-adjusted prices are the value on every day. Days can have an opening
gap, a "hot" open (20x volume in the first minutes) or be after a delisting.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from papertrader.config import DeskConfig, DeskData, DeskUniverse
from papertrader.d.history import SourceError

NY = ZoneInfo("America/New_York")
HOLIDAYS = {date(2024, 1, 1), date(2024, 1, 15), date(2023, 12, 25)}


def weekdays(start: date, end: date) -> list[date]:
    out, day = [], start
    while day <= end:
        if day.weekday() < 5 and day not in HOLIDAYS:
            out.append(day)
        day += timedelta(days=1)
    return out


DAYS = weekdays(date(2023, 12, 27), date(2024, 2, 15))
NOW = datetime.combine(date(2024, 2, 15), time(21, 0), NY).astimezone(UTC)  # after the late session


@dataclass
class Spec:
    base: float = 50.0
    volume: float = 1_000_000.0  # shares a day
    split_on: date | None = None  # 2-for-1 on this day
    last_day: date | None = None  # delisted after this day
    gaps: dict[date, float] = field(default_factory=dict)
    hot: set[date] = field(default_factory=set)
    exchange: str = "NASDAQ"
    name: str = "Some Corp"
    status: str = "active"


SPECS: dict[str, Spec] = {
    "AAA": Spec(base=40.0, split_on=date(2024, 1, 22)),
    "BBB": Spec(base=80.0, hot={date(2024, 2, 7)}, gaps={date(2024, 2, 7): 0.05}),
    "CCC": Spec(base=3.0, volume=5_000_000),  # a $3 stock: never scanned
    "DDD": Spec(base=25.0, exchange="NYSE"),
    "GONE": Spec(base=30.0, last_day=date(2024, 1, 10), status="inactive"),
    "SPY": Spec(base=470.0, volume=80_000_000, exchange="ARCA", name="SPDR S&P 500 ETF Trust"),
    "ETFX": Spec(base=60.0, exchange="ARCA", name="Example Sector ETF"),
    "BAD": Spec(base=20.0),
}
EXTRA_ASSETS = [
    {
        "symbol": "OTCX",
        "name": "Pink Sheet Co",
        "exchange": "OTC",
        "status": "active",
        "class": "us_equity",
    },
    {
        "symbol": "WARR",
        "name": "Foo Corp Warrants",
        "exchange": "NASDAQ",
        "status": "active",
        "class": "us_equity",
    },
]


def _z(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def minute_grid(day: date) -> list[datetime]:
    """Sparse pre- and after-market bars, every minute in the session."""
    out = []
    moment = datetime.combine(day, time(4, 0), NY)
    end = datetime.combine(day, time(20, 0), NY)
    while moment < end:
        regular = time(9, 30) <= moment.time() < time(16, 0)
        if regular or moment.minute % 30 == 0:
            out.append(moment)
        moment += timedelta(minutes=1)
    return out


class FakeSource:
    def __init__(
        self,
        specs: dict[str, Spec] | None = None,
        days: list[date] | None = None,
        *,
        fatal: bool = False,
    ) -> None:
        self.specs = SPECS if specs is None else specs
        self.days = DAYS if days is None else days
        self.fatal = fatal
        self.calls: list[dict[str, Any]] = []
        self._requests = 0

    @property
    def requests(self) -> int:
        return self._requests

    # ------------------------------------------------------------------ prices

    def value(self, symbol: str, day: date) -> float:
        index = self.days.index(day)
        return self.specs[symbol].base * (1 + 0.002 * index)

    def factor(self, symbol: str, day: date, adjustment: str) -> float:
        """Raw prices are twice the value before a 2-for-1 split; adjusted ones never."""
        spec = self.specs[symbol]
        return 2.0 if adjustment == "raw" and spec.split_on and day < spec.split_on else 1.0

    def open_value(self, symbol: str, day: date) -> float:
        index = self.days.index(day)
        prev = self.value(symbol, self.days[index - 1]) if index else self.value(symbol, day)
        return prev * (1 + self.specs[symbol].gaps.get(day, 0.0))

    def trades_on(self, symbol: str, day: date) -> bool:
        last = self.specs[symbol].last_day
        return last is None or day <= last

    # ------------------------------------------------------------------ the source

    def assets(self) -> list[dict[str, Any]]:
        self._requests += 2
        rows = [
            {"symbol": s, "name": spec.name, "exchange": spec.exchange, "status": spec.status, "class": "us_equity",
             "tradable": spec.status == "active", "shortable": True, "easy_to_borrow": True}
            for s, spec in self.specs.items()
        ]  # fmt: skip
        return rows + EXTRA_ASSETS

    def etf_flags(self) -> dict[str, bool]:
        return {"SPY": True, "AAA": False, "BBB": False}

    def calendar(self, start: date, end: date) -> list[tuple[date, datetime, datetime]]:
        self._requests += 1
        return [
            (d, datetime.combine(d, time(9, 30), NY), datetime.combine(d, time(16, 0), NY))
            for d in self.days
            if start <= d <= end
        ]

    def stock_bars(
        self,
        symbols: Sequence[str],
        timeframe: str,
        start: datetime,
        end: datetime,
        *,
        adjustment: str,
    ) -> dict[str, list[dict[str, Any]]]:
        self._requests += 1
        self.calls.append({"symbols": list(symbols), "timeframe": timeframe, "start": start, "end": end,
                           "adjustment": adjustment})  # fmt: skip
        if self.fatal:
            raise SourceError("unauthorized", 401)
        if "BAD" in symbols:
            raise SourceError("invalid symbol: BAD", 422)
        out: dict[str, list[dict[str, Any]]] = {}
        first_day, last_day = start.astimezone(NY).date(), end.astimezone(NY).date()
        days = [d for d in self.days if first_day <= d <= last_day]
        for symbol in symbols:
            if symbol not in self.specs:
                continue
            bars = []
            for day in days:
                if not self.trades_on(symbol, day):
                    continue
                factor = self.factor(symbol, day, adjustment)
                close = self.value(symbol, day) * factor
                opening = self.open_value(symbol, day) * factor
                spec = self.specs[symbol]
                if timeframe == "1Day":
                    stamp = datetime.combine(day, time(0), NY)
                    if start <= stamp <= end:
                        bars.append({"t": _z(stamp), "o": opening, "h": max(opening, close) * 1.01,
                                     "l": min(opening, close) * 0.99, "c": close, "v": spec.volume / factor,
                                     "n": 1000, "vw": close})  # fmt: skip
                    continue
                for moment in minute_grid(day):
                    if not start <= moment <= end:
                        continue
                    first = time(9, 30) <= moment.time() < time(9, 35)
                    volume = spec.volume / 390 * (20 if first and day in spec.hot else 1)
                    price = opening if moment.time() < time(9, 30) else close
                    bars.append({"t": _z(moment), "o": price, "h": price * 1.001, "l": price * 0.999,
                                 "c": price, "v": volume, "n": 10, "vw": price})  # fmt: skip
            if bars:
                out[symbol] = bars
        return out

    def news(self, symbols: Sequence[str], start: datetime, end: datetime) -> list[dict[str, Any]]:
        self._requests += 1
        self.calls.append({"symbols": list(symbols), "timeframe": "news", "start": start, "end": end,
                           "adjustment": "none"})  # fmt: skip
        items = []
        for symbol in symbols:
            spec = self.specs.get(symbol)
            if spec is None:
                continue
            for day in spec.hot | set(spec.gaps):  # results before the open on its big days
                moment = datetime.combine(day, time(7, 0), NY)
                if start <= moment <= end:
                    items.append({"headline": f"{symbol} beats quarterly earnings, raises guidance",
                                  "symbols": [symbol, "ZZZ"], "created_at": _z(moment), "source": "benzinga"})  # fmt: skip
        return items

    def crypto_bars(
        self, symbols: Sequence[str], start: datetime, end: datetime
    ) -> dict[str, list[dict[str, Any]]]:
        self._requests += 1
        bars = []
        moment = start
        while moment <= end:
            bars.append({"t": _z(moment), "o": 42000.0, "h": 42010.0, "l": 41990.0, "c": 42000.0, "v": 1.5,
                         "n": 20, "vw": 42000.0})  # fmt: skip
            moment += timedelta(minutes=1)
        return {symbols[0]: bars} if symbols else {}


def desk(**data: Any) -> DeskConfig:
    """A small desk for tests: SPY as the fixed list, top 2 in play, short averages."""
    settings = {
        "start": DAYS[0],
        "fixed": ("SPY",),
        "in_play_top_n": 2,
        "chunk_symbols": 3,
        "rvol_days": 5,
    } | data
    universe = DeskUniverse(
        min_price=5.0, min_dollar_volume=5e6, scan_dollar_volume=1e6, adv_days=5
    )
    return DeskConfig(data=DeskData(**settings), universe=universe)
