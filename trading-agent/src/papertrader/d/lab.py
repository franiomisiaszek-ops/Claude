"""System D's strategy lab: the pre-registered strategies of docs/D_LAB.md.

Each strategy turns the history into trades (or, for the monthly portfolio, monthly
returns) with costs, next to a random twin, and is judged by the same pass bar. Nothing
can be traded at a price it has not seen: a rule that buys "at the close" because of
that day's move decides at 15:49 (11 minutes before the close, when market-on-close
orders must be in) from the minute bars; a rule that needs the close itself trades at the
next open. Prices are split-adjusted within each trade (the daily bars' `split` link).
"""

from __future__ import annotations

import itertools
import logging
import math
import random
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import date, time, timedelta
from typing import Any

import numpy as np
import polars as pl

from papertrader.config import DeskConfig
from papertrader.d.backtest import Day, calendar, check_period, kinds_of
from papertrader.d.costs import half_spread_bps, time_multiplier
from papertrader.d.features import daily_context, minute_of
from papertrader.d.filings import earnings_days, read_filings
from papertrader.d.store import Store
from papertrader.d.swing import Series, series_of
from papertrader.ingest.timeutil import at_new_york

log = logging.getLogger(__name__)

STRATEGIES = (
    "tlt_month_end", "pension_pair", "overnight_selloff", "rsi2", "activist_13d", "reversal_monthly",
    "turn_of_month", "gld_overnight", "btc_night",
)  # fmt: skip
CHECKS = frozenset({"turn_of_month", "gld_overnight", "btc_night"})  # shown, not expected to pass
OPEN, CLOSE = "open", "close"
DECIDE_BEFORE_CLOSE = 11  # minutes: market-on-close orders must be in by 15:50
SELLOFF = -0.01
PENSION_GAP = 0.02
HOLDS_13D = (20, 60, 120)
HOLD_13D = 60
REVERSAL_N, REVERSAL_KEEP = 25, 0.40

TRADE_SCHEMA: dict[str, Any] = {
    "strategy": pl.String,
    "variant": pl.String,  # signal | random | baseline
    "symbol": pl.String,
    "side": pl.Int8,
    "hold": pl.Int64,  # trading days (0: overnight)
    "entry_day": pl.Date,
    "entry_at": pl.String,  # open | close
    "exit_day": pl.Date,
    "exit_at": pl.String,
    "year": pl.Int32,
    "gross": pl.Float64,  # return in the trade's direction
    "cost": pl.Float64,
    "net": pl.Float64,
    "spy": pl.Float64,  # SPY over the same time, in the trade's direction (stock strategies)
}


# --------------------------------------------------------------------------- prices and costs


@dataclass
class Prices:
    """Daily bars on one split-adjusted scale per symbol, with each day's position."""

    bars: dict[str, Series]
    at: dict[str, dict[date, int]]
    adv: dict[str, float]  # a typical day's dollar volume (for the spread tier)

    @classmethod
    def of(cls, daily: pl.DataFrame) -> Prices:
        bars = series_of(daily)
        dollars = daily.group_by("symbol").agg(
            (pl.col("close") * pl.col("volume")).median().alias("adv")
        )
        return cls(bars, {s: {d: i for i, d in enumerate(b.days)} for s, b in bars.items()},
                   dict(dollars.iter_rows()))  # fmt: skip

    def price(self, symbol: str, day: date, at: str) -> float | None:
        b = self.bars.get(symbol)
        i = self.at.get(symbol, {}).get(day)
        if b is None or i is None:
            return None
        value = float(b.open[i] if at == OPEN else b.close[i])
        return value if value > 0 and value == value else None

    def change(self, symbol: str, d1: date, at1: str, d2: date, at2: str) -> float | None:
        a, b = self.price(symbol, d1, at1), self.price(symbol, d2, at2)
        return None if a is None or b is None else b / a - 1


def side_cost(adv: float, at: str, selling: bool, cfg: DeskConfig, minute: int = 360) -> float:
    """One side, as a share of the price: auction fills pay half the half-spread, other
    fills the half-spread plus slippage; sells pay the SEC fee."""
    half = half_spread_bps(adv, cfg.costs)
    bps = half * cfg.lab.auction_share if at in (OPEN, CLOSE) else (
        half * time_multiplier(minute, cfg.costs) * (1 + cfg.costs.slippage_share))  # fmt: skip
    return bps / 10_000 + (cfg.costs.sec_fee_per_million / 1e6 if selling else 0.0)


def round_trip(adv: float, side: int, entry_at: str, exit_at: str, cfg: DeskConfig) -> float:
    return side_cost(adv, entry_at, side == -1, cfg) + side_cost(adv, exit_at, side == 1, cfg)


def _row(strategy: str, variant: str, symbol: str, side: int, hold: int, d1: date, at1: str, d2: date,
         at2: str, gross: float, cost: float, spy: float | None = None) -> dict[str, Any]:  # fmt: skip
    return {"strategy": strategy, "variant": variant, "symbol": symbol, "side": side, "hold": hold,
            "entry_day": d1, "entry_at": at1, "exit_day": d2, "exit_at": at2, "year": d1.year,
            "gross": gross, "cost": cost, "net": gross - cost, "spy": spy}  # fmt: skip


def _rng(cfg: DeskConfig, *key: object) -> random.Random:
    return random.Random("|".join(map(str, (cfg.research.seed, "lab", *key))))  # noqa: S311 (reproducible)


def months(days: Sequence[date]) -> list[list[date]]:
    out: dict[tuple[int, int], list[date]] = {}
    for d in days:
        out.setdefault((d.year, d.month), []).append(d)
    return [out[k] for k in sorted(out)]


def _twin(prices: Prices, strategy: str, symbol: str, side: int, days: Sequence[date], span: int,
          at1: str, at2: str, year: int, adv: float, cfg: DeskConfig, key: object) -> dict[str, Any] | None:  # fmt: skip
    """The same instrument, direction and holding time from a random day of the same year."""
    choices = [i for i, d in enumerate(days) if d.year == year and i + span < len(days)]
    if not choices:
        return None
    i = _rng(cfg, strategy, symbol, key).choice(choices)
    change = prices.change(symbol, days[i], at1, days[i + span], at2)
    if change is None:
        return None
    return _row(strategy, "random", symbol, side, span, days[i], at1, days[i + span], at2, side * change,
                round_trip(adv, side, at1, at2, cfg))  # fmt: skip


# --------------------------------------------------------------------------- index-fund timing


def tlt_month_end(prices: Prices, days: Sequence[date], cfg: DeskConfig) -> list[dict[str, Any]]:
    rows, adv = [], prices.adv.get("TLT", 0.0)
    for month in months(days):
        if len(month) < 5:
            continue
        d1, d2 = month[-5], month[-1]
        change = prices.change("TLT", d1, CLOSE, d2, CLOSE)
        if change is None:
            continue
        rows.append(_row("tlt_month_end", "signal", "TLT", 1, 4, d1, CLOSE, d2, CLOSE, change,
                         round_trip(adv, 1, CLOSE, CLOSE, cfg)))  # fmt: skip
        twin = _twin(
            prices, "tlt_month_end", "TLT", 1, days, 4, CLOSE, CLOSE, d1.year, adv, cfg, d1
        )
        rows += [twin] if twin else []
    return rows


def pension_pair(prices: Prices, days: Sequence[date], cfg: DeskConfig) -> list[dict[str, Any]]:
    """Long the month's laggard, short its leader, for the last four days. The month so far
    is measured to the close before the trading day (its own close is not known in time)."""
    rows = []
    every = list(days)
    cost = round_trip(prices.adv.get("SPY", 0.0), 1, CLOSE, CLOSE, cfg) + round_trip(
        prices.adv.get("TLT", 0.0), 1, CLOSE, CLOSE, cfg)  # fmt: skip
    for month in months(days):
        if len(month) < 6:
            continue
        start = every.index(month[0])
        if start == 0:
            continue
        before, d0, d1, d2 = every[start - 1], month[-6], month[-5], month[-1]
        spy, tlt = (
            prices.change("SPY", before, CLOSE, d0, CLOSE),
            prices.change("TLT", before, CLOSE, d0, CLOSE),
        )
        if spy is None or tlt is None or abs(spy - tlt) < PENSION_GAP:
            continue
        side = 1 if spy > tlt else -1  # +1: own TLT, short SPY
        hold_spy, hold_tlt = (
            prices.change("SPY", d1, CLOSE, d2, CLOSE),
            prices.change("TLT", d1, CLOSE, d2, CLOSE),
        )
        if hold_spy is None or hold_tlt is None:
            continue
        rows.append(_row("pension_pair", "signal", "TLT-SPY", side, 4, d1, CLOSE, d2, CLOSE,
                         side * (hold_tlt - hold_spy), cost))  # fmt: skip
        choices = [i for i, d in enumerate(every) if d.year == d1.year and i + 4 < len(every)]
        i = _rng(cfg, "pension_pair", d1).choice(choices)
        a, b = prices.change("SPY", every[i], CLOSE, every[i + 4], CLOSE), prices.change(
            "TLT", every[i], CLOSE, every[i + 4], CLOSE)  # fmt: skip
        if a is not None and b is not None:
            rows.append(_row("pension_pair", "random", "TLT-SPY", side, 4, every[i], CLOSE, every[i + 4], CLOSE,
                             side * (b - a), cost))  # fmt: skip
    return rows


def late_prices(
    store: Store, cal: Sequence[Day], symbols: Sequence[str]
) -> dict[tuple[str, date], float]:
    """Each symbol's price 11 minutes before the close (15:49, or 12:49 on half days), from
    the minute bars: what a rule deciding on a market-on-close order can see."""
    out: dict[tuple[str, date], float] = {}
    for d in cal:
        part = d.day.isoformat()
        if not store.exists("full", part):
            continue
        cutoff = d.close - timedelta(minutes=DECIDE_BEFORE_CLOSE)
        bars = (
            pl.scan_parquet(store.path("full", part))
            .filter(pl.col("symbol").is_in(list(symbols)) & (pl.col("ts") < cutoff)
                    & (pl.col("ts") >= at_new_york(d.day, time(9, 30))) & ~pl.col("suspect").fill_null(False))
            .group_by("symbol").agg(pl.col("close").sort_by("ts").last())
            .collect()
        )  # fmt: skip
        for symbol, price in bars.iter_rows():
            out[(symbol, d.day)] = float(price)
    return out


def overnight_selloff(prices: Prices, days: Sequence[date], late: dict[tuple[str, date], float],
                      cfg: DeskConfig) -> list[dict[str, Any]]:  # fmt: skip
    rows = []
    for symbol in ("SPY", "QQQ", "IWM"):
        adv = prices.adv.get(symbol, 0.0)
        b = prices.bars.get(symbol)
        if b is None:
            continue
        cost = round_trip(adv, 1, CLOSE, OPEN, cfg)
        for i in range(len(days) - 1):
            d, nxt = days[i], days[i + 1]
            night = prices.change(symbol, d, CLOSE, nxt, OPEN)
            if night is None:
                continue
            rows.append(
                _row(
                    "overnight_selloff", "baseline", symbol, 1, 0, d, CLOSE, nxt, OPEN, night, cost
                )
            )
            opened, seen = prices.price(symbol, d, OPEN), late.get((symbol, d))
            if opened is None or seen is None:
                continue
            raw_open = opened / float(b.scale[prices.at[symbol][d]])
            if seen / raw_open - 1 > SELLOFF:
                continue
            rows.append(
                _row("overnight_selloff", "signal", symbol, 1, 0, d, CLOSE, nxt, OPEN, night, cost)
            )
            twin = _twin(
                prices, "overnight_selloff", symbol, 1, days, 1, CLOSE, OPEN, d.year, adv, cfg, d
            )
            rows += [twin] if twin else []
    return rows


def rsi2(prices: Prices, days: Sequence[date], late: dict[tuple[str, date], float],
         cfg: DeskConfig) -> list[dict[str, Any]]:  # fmt: skip
    """Connors' RSI(2), deciding at 15:49 with that price in place of the close."""
    rows = []
    for symbol in ("SPY", "QQQ"):
        b = prices.bars.get(symbol)
        if b is None:
            continue
        adv = prices.adv.get(symbol, 0.0)
        closes: list[float] = []
        holding: tuple[date, int] | None = None
        for d in days:
            i = prices.at[symbol].get(d)
            seen = late.get((symbol, d))
            if i is None:
                continue
            if seen is not None and len(closes) >= 200:
                now = seen * float(b.scale[i])
                history = [*closes[-199:], now]
                if holding is None:
                    if _rsi2([*closes[-30:], now]) < 10 and now > sum(history) / 200:
                        holding = (d, len(closes))
                elif now > sum([*closes[-4:], now]) / 5:
                    start, at = holding
                    gross = float(b.close[i]) / float(b.close[prices.at[symbol][start]]) - 1
                    rows.append(_row("rsi2", "signal", symbol, 1, len(closes) - at, start, CLOSE, d, CLOSE, gross,
                                     round_trip(adv, 1, CLOSE, CLOSE, cfg)))  # fmt: skip
                    span = max(1, len(closes) - at)
                    twin = _twin(
                        prices,
                        "rsi2",
                        symbol,
                        1,
                        days,
                        span,
                        CLOSE,
                        CLOSE,
                        start.year,
                        adv,
                        cfg,
                        start,
                    )
                    rows += [twin] if twin else []
                    holding = None
            closes.append(float(b.close[i]))
    return rows


def _rsi2(closes: Sequence[float]) -> float:
    """Wilder's RSI over 2 days (smoothing 1/2) at the last value."""
    gain = loss = 0.0
    for a, b in itertools.pairwise(closes):
        change = b - a
        gain = 0.5 * gain + 0.5 * max(change, 0.0)
        loss = 0.5 * loss + 0.5 * max(-change, 0.0)
    return 100.0 if loss == 0 else 100 - 100 / (1 + gain / loss)


def turn_of_month(prices: Prices, days: Sequence[date], cfg: DeskConfig) -> list[dict[str, Any]]:
    rows, adv = [], prices.adv.get("SPY", 0.0)
    split = months(days)
    for this, nxt in itertools.pairwise(split):
        if len(nxt) < 3:
            continue
        d1, d2 = this[-1], nxt[2]
        change = prices.change("SPY", d1, CLOSE, d2, CLOSE)
        if change is not None:
            rows.append(_row("turn_of_month", "signal", "SPY", 1, 3, d1, CLOSE, d2, CLOSE, change,
                             round_trip(adv, 1, CLOSE, CLOSE, cfg)))  # fmt: skip
            twin = _twin(
                prices, "turn_of_month", "SPY", 1, days, 3, CLOSE, CLOSE, d1.year, adv, cfg, d1
            )
            rows += [twin] if twin else []
    return rows


def gld_overnight(prices: Prices, days: Sequence[date], cfg: DeskConfig) -> list[dict[str, Any]]:
    rows, adv = [], prices.adv.get("GLD", 0.0)
    for d, nxt in itertools.pairwise(days):
        night, day = (
            prices.change("GLD", d, CLOSE, nxt, OPEN),
            prices.change("GLD", nxt, OPEN, nxt, CLOSE),
        )
        if night is not None:
            rows.append(_row("gld_overnight", "signal", "GLD", 1, 0, d, CLOSE, nxt, OPEN, night,
                             round_trip(adv, 1, CLOSE, OPEN, cfg)))  # fmt: skip
        if day is not None:
            rows.append(_row("gld_overnight", "baseline", "GLD", 1, 0, nxt, OPEN, nxt, CLOSE, day,
                             round_trip(adv, 1, OPEN, CLOSE, cfg)))  # fmt: skip
    return rows


def btc_night(store: Store, cal: Sequence[Day], cfg: DeskConfig) -> list[dict[str, Any]]:
    """Bitcoin from 16:00 to the next trading day's 09:30 (New York), as a spot-Bitcoin fund
    would hold it, at its cost (lab.fund_side_bps a side); the day session as the baseline."""
    marks: dict[date, tuple[float | None, float | None]] = {}
    for d in cal:
        part = d.day.isoformat()
        if not store.exists("crypto", part):
            continue
        bars = store.read("crypto", part).filter(~pl.col("suspect").fill_null(False)).sort("ts")
        if bars.is_empty():
            continue

        def last_before(moment: Any, frame: pl.DataFrame = bars) -> float | None:
            rows = frame.filter(pl.col("ts") < moment)
            return float(rows["close"][-1]) if rows.height else None

        marks[d.day] = (
            last_before(at_new_york(d.day, time(9, 30))),
            last_before(at_new_york(d.day, time(16, 0))),
        )
    cost = 2 * cfg.lab.fund_side_bps / 10_000
    rows = []
    days = [d.day for d in cal if d.day in marks]
    for night, nxt in itertools.pairwise(days):
        (_, close), (opening, _) = marks[night], marks[nxt]
        if close and opening:
            rows.append(
                _row(
                    "btc_night",
                    "signal",
                    "BTC/USD",
                    1,
                    0,
                    night,
                    CLOSE,
                    nxt,
                    OPEN,
                    opening / close - 1,
                    cost,
                )
            )
        day_open, day_close = marks[nxt]
        if day_open and day_close:
            rows.append(_row("btc_night", "baseline", "BTC/USD", 1, 0, nxt, OPEN, nxt, CLOSE,
                             day_close / day_open - 1, cost))  # fmt: skip
    return rows


# --------------------------------------------------------------------------- stock events


def first_open_after(moments: Iterable[Any], days: Sequence[date]) -> list[date | None]:
    opens = pl.Series([at_new_york(d, time(9, 30)) for d in days], dtype=pl.Datetime("us", "UTC"))
    index = opens.search_sorted(
        pl.Series(list(moments), dtype=pl.Datetime("us", "UTC")), side="right"
    )
    return [days[i] if i < len(days) else None for i in index.to_list()]


def activist_13d(store: Store, prices: Prices, ctx: pl.DataFrame, days: Sequence[date],
                 cfg: DeskConfig) -> list[dict[str, Any]]:  # fmt: skip
    if not store.exists("meta", "sec_map"):
        return []
    filings = read_filings(store, days[0], days[-1]).filter(pl.col("form") == "SC 13D")
    if filings.is_empty():
        return []
    mapping = store.read("meta", "sec_map").select("symbol", "cik")
    joined = filings.join(mapping, on="cik")  # one frame, so the entry days line up with its rows
    entries = pl.Series(first_open_after(joined["accepted"], days), dtype=pl.Date)
    events = joined.with_columns(entries.alias("day")).drop_nulls("day").sort(["symbol", "day"])
    liquid = ctx.filter(
        (pl.col("prev_close") >= cfg.universe.min_price)
        & (pl.col("adv") >= cfg.universe.min_dollar_volume)
    )
    events = events.join(liquid.select("symbol", "day", "adv"), on=["symbol", "day"])
    rows: list[dict[str, Any]] = []
    last_entry: dict[str, int] = {}
    for symbol, day, adv in (
        events.select("symbol", "day", "adv").unique().sort(["symbol", "day"]).iter_rows()
    ):
        b, where = prices.bars.get(symbol), prices.at.get(symbol, {})
        e = where.get(day)
        if b is None or e is None or (symbol in last_entry and e - last_entry[symbol] < HOLD_13D):
            continue
        last_entry[symbol] = e
        for hold in HOLDS_13D:
            x = e + hold - 1
            if x >= len(b.days):
                if b.last_day >= days[-1]:
                    continue  # would run past the end of the window: not scored
                x = len(b.days) - 1  # delisted: out at its last close
            if b.days[x] > days[-1]:
                continue
            gross = float(b.close[x]) / float(b.open[e]) - 1
            spy = prices.change("SPY", b.days[e], OPEN, b.days[x], CLOSE)
            rows.append(_row("activist_13d", "signal", symbol, 1, hold, b.days[e], OPEN, b.days[x], CLOSE, gross,
                             round_trip(float(adv), 1, OPEN, CLOSE, cfg), spy))  # fmt: skip
        own = [d for d in b.days if d.year == day.year and d <= days[-1]]
        if len(own) > HOLD_13D:
            k = _rng(cfg, "activist_13d", symbol, day).randrange(len(own) - HOLD_13D)
            i, j = where[own[k]], where[own[k]] + HOLD_13D - 1
            if j < len(b.days):
                rows.append(_row("activist_13d", "random", symbol, 1, HOLD_13D, b.days[i], OPEN, b.days[j], CLOSE,
                                 float(b.close[j]) / float(b.open[i]) - 1, round_trip(float(adv), 1, OPEN, CLOSE, cfg),
                                 prices.change("SPY", b.days[i], OPEN, b.days[j], CLOSE)))  # fmt: skip
    return rows


def reversal_monthly(store: Store, daily: pl.DataFrame, prices: Prices, days: Sequence[date],
                     first: date, cfg: DeskConfig) -> list[dict[str, Any]]:  # fmt: skip
    """The monthly residual-reversal portfolio (docs/D_LAB.md), one row per month: chosen
    at each month-end close, bought and sold at the next open."""
    spy = daily.filter(pl.col("symbol") == "SPY").sort("day").select(
        "day", (pl.col("close") * pl.col("split").cum_prod()).pct_change().alias("spy_r"))  # fmt: skip
    returns = (
        daily.sort(["symbol", "day"])
        .with_columns((pl.col("close") * pl.col("split").cum_prod().over("symbol")).alias("cc"))
        .with_columns(pl.col("cc").pct_change().over("symbol").alias("r"),
                      (pl.col("cc") / pl.col("cc").shift(21).over("symbol") - 1).alias("r21"))
        .join(spy, on="day", how="left")
    )  # fmt: skip
    spy21 = spy.with_columns(
        ((1 + pl.col("spy_r")).log().rolling_sum(21)).exp().sub(1).alias("spy21")
    ).select("day", "spy21")
    window = 252
    stats = (
        returns.with_columns(
            pl.rolling_cov("r", "spy_r", window_size=window, min_samples=126)
            .over("symbol")
            .alias("cov"),
            pl.col("r").rolling_var(window, min_samples=126).over("symbol").alias("var_r"),
            pl.col("spy_r").rolling_var(window, min_samples=126).over("symbol").alias("var_s"),
        )
        .join(spy21, on="day", how="left")
        .with_columns((pl.col("cov") / pl.col("var_s")).alias("beta"))
    )
    stats = stats.with_columns(
        (pl.col("var_r") - pl.col("cov") ** 2 / pl.col("var_s")).clip(lower_bound=0).sqrt().mul(math.sqrt(21)).alias("vol"),
    ).with_columns(((pl.col("r21") - pl.col("beta") * pl.col("spy21")) / pl.col("vol")).alias("score"))  # fmt: skip
    ctx = daily_context(daily, cfg.research.atr_days, cfg.universe.adv_days).select(
        "symbol", "day", "adv"
    )
    stats = stats.join(ctx, on=["symbol", "day"], how="left")
    ends = [m[-1] for m in months([d for d in days if d >= first])]
    every = list(days)
    earnings = earnings_days(store, every, every[0], every[-1])
    held: list[str] = []
    rows: list[dict[str, Any]] = []
    for t, t_next in itertools.pairwise(ends):
        i, j = every.index(t), every.index(t_next)
        if i + 1 >= len(every) or j + 1 >= len(every):
            break
        buy_day, sell_day = every[i + 1], every[j + 1]
        recent = set(
            earnings.filter(pl.col("day").is_between(every[max(0, i - 20)], t))["symbol"].to_list()
        )
        today = stats.filter(
            (pl.col("day") == t) & (pl.col("close") >= cfg.universe.min_price) & (pl.col("adv") >= cfg.universe.min_dollar_volume)
            & pl.col("score").is_finite() & (pl.col("symbol") != "SPY")
        ).filter(~pl.col("symbol").is_in(list(recent))).sort("score")  # fmt: skip
        if today.height < REVERSAL_N * 4:
            continue
        ranked = today["symbol"].to_list()
        rank = {s: k / len(ranked) for k, s in enumerate(ranked)}
        keep = [s for s in held if rank.get(s, 1.0) <= REVERSAL_KEEP]
        chosen = keep + [s for s in ranked if s not in keep][: REVERSAL_N - len(keep)]
        adv = dict(zip(today["symbol"].to_list(), today["adv"].to_list(), strict=False))
        buys, sells = [s for s in chosen if s not in held], [s for s in held if s not in chosen]
        cost = sum(side_cost(adv.get(s, 0.0), OPEN, False, cfg) for s in buys)
        cost += sum(side_cost(prices.adv.get(s, 0.0), OPEN, True, cfg) for s in sells)
        gross = _basket(prices, chosen, buy_day, sell_day)
        market = prices.change("SPY", buy_day, OPEN, sell_day, OPEN)
        if gross is not None:
            rows.append(_row("reversal_monthly", "signal", f"{len(chosen)} stocks", 1, j - i, buy_day, OPEN, sell_day,
                             OPEN, gross, cost / REVERSAL_N, market))  # fmt: skip
        pick = _rng(cfg, "reversal_monthly", t).sample(ranked, REVERSAL_N)
        twin = _basket(prices, pick, buy_day, sell_day)
        if twin is not None:
            rows.append(_row("reversal_monthly", "random", f"{REVERSAL_N} stocks", 1, j - i, buy_day, OPEN, sell_day,
                             OPEN, twin, cost / REVERSAL_N, market))  # fmt: skip
        held = chosen
    return rows


def _basket(prices: Prices, symbols: Sequence[str], d1: date, d2: date) -> float | None:
    """Equal-weight return from d1's open to d2's open; a stock that stopped trading in
    between counts at its last close."""
    out = []
    for s in symbols:
        b, where = prices.bars.get(s), prices.at.get(s, {})
        if b is None or d1 not in where:
            continue
        i = where[d1]
        end = where.get(d2)
        last = (
            float(b.open[end])
            if end is not None
            else float(b.close[max(k for k, d in enumerate(b.days) if d < d2)])
        )
        out.append(last / float(b.open[i]) - 1)
    return float(np.mean(out)) if out else None


# --------------------------------------------------------------------------- running and judging


@dataclass
class LabResult:
    start: date
    end: date
    trades: pl.DataFrame


def run_lab(store: Store, cfg: DeskConfig, start: date | None = None, end: date | None = None, *,
            only: Sequence[str] | None = None, echo: Callable[[str], None] = lambda _: None) -> LabResult:  # fmt: skip
    r = cfg.research
    start, end = start or r.dev_start, end or date(r.validation_year, 12, 31)
    check_period(start, end, cfg)
    cal = [d for d in calendar(store) if start <= d.day <= end]
    if not cal:
        raise FileNotFoundError(f"no trading calendar in {store.root}: download the history first")
    days = [d.day for d in cal]
    wanted = [s for s in STRATEGIES if not only or s in only]
    stocks = set(kinds_of(store).filter(pl.col("kind") == "stock")["symbol"].to_list())
    lookback = start - timedelta(days=420)
    needs_stocks = {"activist_13d", "reversal_monthly"} & set(wanted)
    rows: list[dict[str, Any]] = []
    funds = ["SPY", "QQQ", "IWM", "TLT", "GLD"]
    daily = store.daily("daily", lookback, end).filter(pl.col("symbol").is_in(funds))
    prices = Prices.of(daily)
    every = [d.day for d in calendar(store) if lookback <= d.day <= end]
    late: dict[tuple[str, date], float] = {}
    if {"overnight_selloff", "rsi2"} & set(wanted):
        echo("  reading the 15:49 prices of SPY, QQQ, IWM ...")
        late = late_prices(
            store, [d for d in calendar(store) if lookback <= d.day <= end], ["SPY", "QQQ", "IWM"]
        )
    simple: dict[str, Callable[[], list[dict[str, Any]]]] = {
        "tlt_month_end": lambda: tlt_month_end(prices, days, cfg),
        "pension_pair": lambda: pension_pair(prices, every, cfg),
        "overnight_selloff": lambda: overnight_selloff(prices, days, late, cfg),
        "rsi2": lambda: rsi2(prices, every, late, cfg),
        "turn_of_month": lambda: turn_of_month(prices, days, cfg),
        "gld_overnight": lambda: gld_overnight(prices, days, cfg),
        "btc_night": lambda: btc_night(store, cal, cfg),
    }
    for name in wanted:
        if name in simple:
            echo(f"  {name} ...")
            rows += [x for x in simple[name]() if x["entry_day"] >= start]
    if needs_stocks:
        for year in sorted({d.year for d in days}):
            first, last = max(start, date(year, 1, 1)), min(end, date(year, 12, 31))
            span = [
                d
                for d in every
                if first - timedelta(days=400) <= d <= min(end, last + timedelta(days=200))
            ]
            names = [d for d in span if d <= end]
            chunk = store.daily("daily", span[0], names[-1]).filter(
                pl.col("symbol").is_in(list(stocks | {"SPY"}))
            )
            busy = chunk.group_by("symbol").agg(
                (pl.col("close") * pl.col("volume")).max().alias("top")
            )
            enough = busy.filter(pl.col("top") >= cfg.universe.min_dollar_volume)[
                "symbol"
            ].to_list()
            chunk = chunk.filter(
                pl.col("symbol").is_in([*enough, "SPY"])
            )  # never liquid: never traded
            chunk_prices = Prices.of(chunk)
            if "activist_13d" in wanted:
                echo(f"  activist_13d {year} ...")
                ctx = daily_context(chunk, cfg.research.atr_days, cfg.universe.adv_days)
                # The whole calendar, so a filing late in December gets its own next open
                # (the year's trades are picked by their entry day below).
                found = activist_13d(store, chunk_prices, ctx, names, cfg)
                rows += [x for x in found if first <= x["entry_day"] <= last]
            if "reversal_monthly" in wanted:
                echo(f"  reversal_monthly {year} ...")
                # Formed from three months earlier, so the year starts with last year's holdings.
                found = reversal_monthly(
                    store, chunk, chunk_prices, names, first - timedelta(days=100), cfg
                )
                rows += [x for x in found if first <= x["entry_day"] <= last]
    trades = (
        pl.DataFrame(rows, schema=TRADE_SCHEMA).filter(pl.col("exit_day") <= end)
        if rows
        else pl.DataFrame(schema=TRADE_SCHEMA)
    )
    return LabResult(start, end, trades)


@dataclass(frozen=True)
class Verdict:
    strategy: str
    n: int
    win: float
    mean_bps: float
    t: float
    years_good: int
    years: int
    check_bps: float
    random_bps: float
    spy_bps: float
    passed: bool
    promising: bool


def _mean(values: pl.Series) -> float:
    m = values.mean() if values.len() else None
    return float(m) if isinstance(m, int | float) else float("nan")


def _stats(values: pl.Series) -> tuple[int, float, float]:
    n = values.len()
    if n < 2:
        return n, float("nan"), float("nan")
    mean, sd = _mean(values), float(values.std() or 0.0)  # type: ignore[arg-type]
    return n, mean, mean / sd * math.sqrt(n) if sd > 0 else float("nan")


def judge(trades: pl.DataFrame, cfg: DeskConfig) -> list[Verdict]:
    r, lab = cfg.research, cfg.lab
    dev = list(range(r.dev_start.year, r.dev_end.year + 1))
    out = []
    for name in STRATEGIES:
        mine = trades.filter(pl.col("strategy") == name)
        if name == "activist_13d":
            mine = mine.filter(pl.col("hold") == HOLD_13D)
        real = mine.filter(pl.col("variant") == "signal")
        d = real.filter(pl.col("year").is_in(dev))
        monthly = name == "reversal_monthly"
        values = (
            (d["net"] - d["spy"]) if monthly else d["net"]
        )  # the portfolio is judged against SPY
        n, mean, t = _stats(values)
        by_year = {
            int(y): _mean((g["net"] - g["spy"]) if monthly else g["net"])
            for (y,), g in real.partition_by("year", as_dict=True).items()
        }
        good = sum(1 for y in dev if by_year.get(y, 0) > 0)
        check = by_year.get(r.validation_year, float("nan"))
        twins = mine.filter((pl.col("variant") == "random") & pl.col("year").is_in(dev))
        rand = _mean(twins["gross"] if monthly else twins["net"])
        ours = _mean(d["gross"] if monthly else d["net"])
        spy = _mean((d["net"] - d["spy"]).drop_nulls())
        beats = rand != rand or ours > rand
        stock_long = name in ("activist_13d", "reversal_monthly")
        passed = (
            name not in CHECKS and n >= (lab.min_months if monthly else lab.min_trades) and mean > 0 and t >= lab.pass_t
            and beats and good >= r.gate_positive_years and check > 0 and (not stock_long or spy > 0)
        )  # fmt: skip
        out.append(Verdict(name, n, _mean((values > 0).cast(pl.Float64)), mean * 1e4, t, good, len(dev),
                           check * 1e4, rand * 1e4, spy * 1e4, passed, not passed and t >= 2 and mean > 0))  # fmt: skip
    return out


def lines(trades: pl.DataFrame, cfg: DeskConfig, start: date, end: date) -> list[str]:
    r = cfg.research
    verdicts = judge(trades, cfg)

    def bps(x: float, width: int = 7) -> str:
        return f"{'-':>{width}}" if x != x else f"{x:>+{width}.1f}"

    out = [
        f"System D lab {start} to {end}: develop {r.dev_start.year}-{r.dev_end.year}, check {r.validation_year}; "
        f"{r.holdout_start.year}+ sealed. Rules: docs/D_LAB.md (fixed before this run).",
        "Mean net return per trade in basis points (1 bp = 0.01%); the monthly portfolio against SPY.",
        "",
        f"{'strategy':<19}{'n':>6}{'win':>5}{'mean':>7}{'t':>6}{'+yrs':>6}{r.validation_year!s:>7}{'rand':>7}"
        f"{'xSPY':>7}{'verdict':>10}",
    ]
    for v in verdicts:
        verdict = (
            "PASS"
            if v.passed
            else "promising"
            if v.promising
            else ("check" if v.strategy in CHECKS else "no")
        )
        t = "-" if v.t != v.t else f"{v.t:.1f}"
        out.append(f"{v.strategy:<19}{v.n:>6}{(v.win if v.win == v.win else 0):>5.0%}{bps(v.mean_bps)}{t:>6}"
                   f"{f'{v.years_good}/{v.years}':>6}{bps(v.check_bps)}{bps(v.random_bps)}{bps(v.spy_bps)}{verdict:>10}")  # fmt: skip
    base = trades.filter(pl.col("variant") == "baseline")
    if base.height:
        out += [
            "",
            f"Baselines (every night / the day session), mean net bp per trade, {r.dev_start.year}-{r.dev_end.year}:",
        ]
        summary = base.filter(pl.col("year") <= r.dev_end.year).group_by(["strategy", "symbol"]).agg(
            (pl.col("net").mean() * 1e4).alias("bps"), pl.len().alias("n")).sort(["strategy", "symbol"])  # fmt: skip
        for strategy, symbol, value, n in summary.iter_rows():
            out.append(f"  {strategy:<19}{symbol:<9}{value:>+7.1f}  ({n:,} trades)")
    years = sorted(trades["year"].unique().to_list()) if trades.height else []
    out += ["", "Mean net bp per trade by year (the portfolio: against SPY, per month):",
            f"{'':<19}" + "".join(f"{y:>7}" for y in years)]  # fmt: skip
    for name in STRATEGIES:
        real = trades.filter((pl.col("strategy") == name) & (pl.col("variant") == "signal"))
        if name == "activist_13d":
            real = real.filter(pl.col("hold") == HOLD_13D)
        cells = []
        for y in years:
            g = real.filter(pl.col("year") == y)
            value = (
                ((g["net"] - g["spy"]) if name == "reversal_monthly" else g["net"]).mean()
                if g.height
                else None
            )
            cells.append(bps(float(value) * 1e4) if isinstance(value, int | float) else f"{'-':>7}")
        out.append(f"{name:<19}" + "".join(cells))
    activist = trades.filter(
        (pl.col("strategy") == "activist_13d") & (pl.col("variant") == "signal")
    )
    if activist.height:
        out += [
            "",
            f"activist_13d by holding time, {r.dev_start.year}-{r.dev_end.year} (mean bp: net / after Avanza's ~100 bp / against SPY):",
        ]
        for hold in HOLDS_13D:
            g = activist.filter((pl.col("hold") == hold) & (pl.col("year") <= r.dev_end.year))
            if g.height:
                net, avanza = _mean(g["net"]) * 1e4, _mean(g["gross"] - 0.01) * 1e4
                vs = _mean((g["net"] - g["spy"]).drop_nulls()) * 1e4
                out.append(
                    f"  {hold:>3} days  n={g.height:<6} {net:>+7.1f} / {avanza:>+7.1f} / {vs:>+7.1f}"
                )
    passed = [v.strategy for v in verdicts if v.passed]
    out += ["", f"Pass bar: t >= {cfg.lab.pass_t:g} on {r.dev_start.year}-{r.dev_end.year}, beats its random twin, {r.gate_positive_years}+ good years, "
            f"{r.validation_year} positive (stock strategies: beats SPY). Passed: {', '.join(passed) or 'none'}."]  # fmt: skip
    return out


__all__ = ["CHECKS", "STRATEGIES", "LabResult", "judge", "lines", "minute_of", "run_lab"]
