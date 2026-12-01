"""System D's swing test: earnings drift, held for days.

D2's day trades lost after costs, but holding a stock in the direction of its earnings
gap paid a little whatever the entry minute. The research says this drift lasts weeks:
prices underreact to earnings news (Bernard and Thomas 1989), and the stock's own
reaction around the release is a good measure of the surprise (Chan, Jegadeesh and
Lakonishok 1996; Brandt, Kishore, Santa-Clara and Venkatachalam 2008). Held for days,
costs shrink next to the move, and long trades can be copied on Avanza.

The rules (desk.swing, fixed before the first run): an earnings release (SEC 8-K item
2.02) is news for a session (16:00 the day before to 16:00); if the stock closes that day
`move_atr` ATRs or more away from the close before, buy (or sell short) at the next
open. The stop is `stop_atr` ATRs away (checked on each day's low or high; a gap through
it fills at the open) and that distance is R. Otherwise out at the close after
`hold_days` trading days. Only stocks D may trade: $5 or more, $20M a day or more.

Next to each trade: a random twin (the same stock and direction on a random day of the
same year away from its earnings, with its own ATR), the same trade entered a day late,
and SPY over the same days. Trades that would run into the sealed holdout (2025 on) are
left out. Prices are split-adjusted within each trade (the daily bars' `split` link).
"""

from __future__ import annotations

import logging
import multiprocessing
import random
import time as clock
from collections.abc import Callable, Sequence
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl

from papertrader.config import DeskConfig
from papertrader.d.backtest import HoldoutError, calendar, check_period, kinds_of
from papertrader.d.costs import stock_side, worth_copying
from papertrader.d.features import daily_context
from papertrader.d.filings import earnings_days
from papertrader.d.store import Store

log = logging.getLogger(__name__)

TRADE_SCHEMA: dict[str, Any] = {
    "event_day": pl.Date,  # the session the earnings release was news for
    "year": pl.Int32,
    "symbol": pl.String,
    "variant": pl.String,  # signal | random | late
    "side": pl.Int8,
    "hold": pl.Int64,  # trading days held at most
    "move_atr": pl.Float64,  # the day-1 move in ATRs (the surprise)
    "entry_day": pl.Date,
    "entry": pl.Float64,  # on the entry day's terms
    "exit_day": pl.Date,
    "exit": pl.Float64,
    "reason": pl.String,  # stop | time | delisted
    "risk": pl.Float64,  # R per share
    "r_gross": pl.Float64,
    "cost_r": pl.Float64,
    "r": pl.Float64,
    "pct": pl.Float64,  # the trade's return in its direction, after costs
    "spy_pct": pl.Float64,  # SPY over the same days (in the trade's direction)
    "avanza_ok": pl.Boolean,
}


@dataclass(frozen=True)
class Series:
    """One stock's daily bars, split-adjusted to one scale (continuous prices)."""

    days: list[date]
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    scale: np.ndarray  # raw price x scale = continuous price
    last_day: date  # its last bar in the store (to tell a delisting from the window's end)


def series_of(daily: pl.DataFrame) -> dict[str, Series]:
    out: dict[str, Series] = {}
    for (symbol,), g in daily.sort(["symbol", "day"]).partition_by("symbol", as_dict=True).items():
        scale = np.cumprod(g["split"].fill_null(1.0).to_numpy())
        out[str(symbol)] = Series(
            g["day"].to_list(), g["open"].to_numpy() * scale, g["high"].to_numpy() * scale,
            g["low"].to_numpy() * scale, g["close"].to_numpy() * scale, scale, g["day"][-1],
        )  # fmt: skip
    return out


@dataclass(frozen=True)
class Exit:
    index: int
    price: float
    reason: str


def walk(s: Series, entry: int, side: int, stop: float, horizons: Sequence[int],
         window_end: date) -> dict[int, Exit | None]:  # fmt: skip
    """From the open of bar `entry`: where the trade ends for each horizon (None: it would
    run past `window_end`, so it is not scored)."""
    out: dict[int, Exit | None] = {}
    longest = max(horizons)
    n = len(s.days)
    stopped: Exit | None = None
    k = entry
    while k < n and k < entry + longest and s.days[k] <= window_end:
        if k > entry and side * (s.open[k] - stop) <= 0:
            stopped = Exit(k, float(s.open[k]), "stop")  # opened through the stop
        elif side * ((s.low[k] if side == 1 else s.high[k]) - stop) <= 0:
            stopped = Exit(k, stop, "stop")
        held = k - entry + 1
        for h in horizons:
            if h not in out and (stopped is not None or held == h):
                out[h] = stopped or Exit(k, float(s.close[k]), "time")
        if stopped is not None:
            break
        k += 1
    for h in horizons:
        if h not in out:
            ran_out = k >= n and s.last_day < window_end  # the stock stopped trading
            out[h] = (
                Exit(n - 1, float(s.close[n - 1]), "delisted") if ran_out and n > entry else None
            )
    return out


# --------------------------------------------------------------------------- one year


def _signals(
    daily: pl.DataFrame, ctx: pl.DataFrame, events: pl.DataFrame, cfg: DeskConfig
) -> pl.DataFrame:
    """Earnings sessions with a day-1 move of move_atr ATRs or more, in D's trade universe."""
    sw, u = cfg.swing, cfg.universe
    day1 = (
        events.join(ctx.select("symbol", "day", "prev_close", "atr", "adv"), on=["symbol", "day"])
        .join(daily.select("symbol", "day", "close"), on=["symbol", "day"])
        .filter(
            (pl.col("prev_close") >= u.min_price) & (pl.col("adv") >= u.min_dollar_volume) & (pl.col("atr") > 0)
        )
        .with_columns(((pl.col("close") - pl.col("prev_close")) / pl.col("atr")).alias("move_atr"))
    )  # fmt: skip
    return day1.filter(pl.col("move_atr").abs() >= sw.move_atr).sort(["day", "symbol"])


def run_year(root: str, cfg: DeskConfig, year: int, first: date, last: date) -> pl.DataFrame:
    """One year's earnings sessions and their trades. Runs in a worker process."""
    store = Store(root)
    sw, r = cfg.swing, cfg.research
    every = [d.day for d in calendar(store)]
    window_end = min(r.holdout_start - timedelta(days=1), every[-1] if every else last)
    load_from, load_to = first - timedelta(days=60), min(last + timedelta(days=130), window_end)
    stocks = set(kinds_of(store).filter(pl.col("kind") == "stock")["symbol"].to_list())
    daily = store.daily("daily", load_from, load_to).filter(
        pl.col("symbol").is_in(list(stocks | {"SPY"}))
    )
    span = [d for d in every if load_from <= d <= load_to]
    nearby = earnings_days(store, span, load_from, load_to)  # twins keep away from all of these
    events = nearby.filter(pl.col("day").is_between(first, last))
    if daily.is_empty() or events.is_empty():
        return pl.DataFrame(schema=TRADE_SCHEMA)
    ctx = daily_context(daily, r.atr_days, cfg.universe.adv_days)
    signals = _signals(daily, ctx, events, cfg)
    bars = series_of(daily)
    positions = {symbol: {d: i for i, d in enumerate(s.days)} for symbol, s in bars.items()}
    spy = bars.get("SPY")
    spy_at = {d: i for i, d in enumerate(spy.days)} if spy else {}
    atr_of = {(s, d): a for s, d, a in ctx.select("symbol", "day", "atr").drop_nulls().iter_rows()}
    earnings_at: dict[str, list[int]] = {}
    for symbol, day in nearby.iter_rows():
        if day in positions.get(symbol, {}):
            earnings_at.setdefault(symbol, []).append(positions[symbol][day])
    rows: list[dict[str, Any]] = []
    for sig in signals.iter_rows(named=True):
        symbol, day = sig["symbol"], sig["day"]
        s = bars.get(symbol)
        i = positions.get(symbol, {}).get(day)
        if s is None or i is None:
            continue
        side = 1 if sig["move_atr"] > 0 else -1
        base = {"event_day": day, "year": day.year, "symbol": symbol, "move_atr": sig["move_atr"]}
        atr_scaled = float(sig["atr"]) * float(s.scale[i])  # the day's ATR on the continuous scale
        rows += _trades(
            s,
            i + 1,
            side,
            atr_scaled,
            sw.horizons,
            window_end,
            "signal",
            base,
            sig["adv"],
            cfg,
            spy,
            spy_at,
        )
        rows += _trades(s, i + 1 + sw.late_days, side, atr_scaled, (sw.hold_days,), window_end, "late", base,
                        sig["adv"], cfg, spy, spy_at)  # fmt: skip
        twin = _twin_day(
            s, i, earnings_at.get(symbol, []), sw.quiet_days, cfg.research.seed, symbol
        )
        if twin is not None and (atr := atr_of.get((symbol, s.days[twin]))):
            rows += _trades(s, twin + 1, side, float(atr) * float(s.scale[twin]), (sw.hold_days,), window_end,
                            "random", base, sig["adv"], cfg, spy, spy_at)  # fmt: skip
    return pl.DataFrame(rows, schema=TRADE_SCHEMA)


def _twin_day(
    s: Series, event: int, earnings: list[int], quiet: int, seed: int, symbol: str
) -> int | None:
    """A random bar of the same year as the event, `quiet` bars or more from any earnings."""
    year = s.days[event].year
    choices = [
        k for k, d in enumerate(s.days)
        if d.year == year and all(abs(k - e) > quiet for e in earnings) and k + 1 < len(s.days)
    ]  # fmt: skip
    if not choices:
        return None
    return random.Random(f"{seed}|swing|{symbol}|{s.days[event]}").choice(choices)  # noqa: S311 (reproducible)


def _trades(s: Series, entry: int, side: int, atr: float, horizons: Sequence[int], window_end: date,
            variant: str, base: dict[str, Any], adv: float, cfg: DeskConfig, spy: Series | None,
            spy_at: dict[date, int]) -> list[dict[str, Any]]:  # fmt: skip
    if entry >= len(s.days) or s.days[entry] > window_end or atr <= 0:
        return []
    price = float(s.open[entry])
    risk = cfg.swing.stop_atr * atr
    if price <= 0 or risk <= 0:
        return []
    stop = price - side * risk
    out = []
    for hold, end in walk(s, entry, side, stop, horizons, window_end).items():
        if end is None:
            continue
        gross = side * (end.price - price) / risk
        buy_first = side == 1
        cost = stock_side(price, 1, "buy" if buy_first else "sell", adv, 0, cfg.costs).total
        exit_minute = 0 if end.reason == "stop" and end.price == float(s.open[end.index]) else (
            60 if end.reason == "stop" else 389)  # fmt: skip
        cost += stock_side(end.price, 1, "sell" if buy_first else "buy", adv, exit_minute, cfg.costs,
                           stop=end.reason == "stop").total  # fmt: skip
        spy_pct = None
        if spy is not None and s.days[entry] in spy_at and s.days[end.index] in spy_at:
            a, b = spy_at[s.days[entry]], spy_at[s.days[end.index]]
            spy_pct = side * (float(spy.close[b]) / float(spy.open[a]) - 1)
        scale_in = float(s.scale[entry])
        out.append({
            **base, "variant": variant, "side": side, "hold": hold, "entry_day": s.days[entry],
            "entry": price / scale_in, "exit_day": s.days[end.index], "exit": end.price / scale_in,
            "reason": end.reason, "risk": risk / scale_in, "r_gross": gross, "cost_r": cost / risk,
            "r": gross - cost / risk, "pct": (side * (end.price - price) - cost) / price, "spy_pct": spy_pct,
            "avanza_ok": side == 1 and worth_copying(cfg.research.avanza_position_sek, risk / price, cfg.avanza),
        })  # fmt: skip
    return out


# --------------------------------------------------------------------------- runs


@dataclass
class SwingResult:
    start: date
    end: date
    trades: pl.DataFrame
    seconds: float = 0.0


def run_swing(store: Store, cfg: DeskConfig, start: date | None = None, end: date | None = None, *,
              workers: int = 1, echo: Callable[[str], None] = lambda _: None) -> SwingResult:  # fmt: skip
    r = cfg.research
    start = start or r.dev_start
    end = end or date(r.validation_year, 12, 31)
    check_period(start, end, cfg)
    if not store.exists("meta", "sec_filings"):
        raise FileNotFoundError("no SEC filings yet: run `papertrader d data filings` first")
    days = [d.day for d in calendar(store) if start <= d.day <= end]
    if not days:
        raise FileNotFoundError(f"no trading calendar in {store.root}: download the history first")
    years = sorted({d.year for d in days})
    spans = {y: (max(start, date(y, 1, 1)), min(end, date(y, 12, 31))) for y in years}
    started = clock.monotonic()
    frames: list[pl.DataFrame] = []

    def done(year: int, frame: pl.DataFrame) -> None:
        frames.append(frame)
        n = frame.filter(
            (pl.col("variant") == "signal") & (pl.col("hold") == cfg.swing.hold_days)
        ).height
        echo(f"  {year}: {n:,} trades ({clock.monotonic() - started:,.0f} s so far)")

    if workers <= 1 or len(years) == 1:
        for y in years:
            done(y, run_year(str(store.root), cfg, y, *spans[y]))
    else:
        context = multiprocessing.get_context("spawn")
        with ProcessPoolExecutor(max_workers=workers, mp_context=context) as pool:
            futures = {pool.submit(run_year, str(store.root), cfg, y, *spans[y]): y for y in years}
            for future in as_completed(futures):
                done(futures[future], future.result())
    trades = (
        pl.concat(frames).sort(["event_day", "symbol", "variant", "hold"])
        if frames else pl.DataFrame(schema=TRADE_SCHEMA)
    )  # fmt: skip
    return SwingResult(start, end, trades, clock.monotonic() - started)


def save(result: SwingResult, folder: Path, made_at: datetime) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{made_at:%Y%m%d-%H%M}-swing-trades.parquet"
    result.trades.write_parquet(path, compression="zstd")
    return path


# --------------------------------------------------------------------------- the report


def _mean(values: pl.Series) -> float:
    m = values.mean() if values.len() else None
    return float(m) if isinstance(m, int | float) else float("nan")


def _r(x: float | None, width: int = 7) -> str:
    return f"{'-':>{width}}" if x is None or x != x else f"{x:>+{width}.2f}"


def lines(trades: pl.DataFrame, cfg: DeskConfig, start: date, end: date) -> list[str]:
    sw, r = cfg.swing, cfg.research
    dev = list(range(r.dev_start.year, r.dev_end.year + 1))
    out = [
        f"System D swing test {start} to {end}: develop {dev[0]}-{dev[-1]}, check {r.validation_year}; "
        f"{r.holdout_start.year}+ sealed.",
        f"Earnings (SEC 8-K 2.02) and a day-1 move of {sw.move_atr:g}+ ATR: in at the next open, stop "
        f"{sw.stop_atr:g} ATR (= R), out after the days held. Results in R after costs.",
        "",
        f"{'side':<6}{'hold':>5}{'n':>7}{'win':>5}{'avgR':>7}{'cost':>6}{'PF':>6}{'+yrs':>6}"
        f"{r.validation_year!s:>7}{'rand':>7}{'late':>7}{'xSPY':>7}{'gate':>6}",
    ]
    verdicts = []
    for side, label in ((1, "long"), (-1, "short")):
        for hold in sw.horizons:
            mine = trades.filter((pl.col("side") == side) & (pl.col("hold") == hold))
            real = mine.filter(pl.col("variant") == "signal")
            d = real.filter(pl.col("year").is_in(dev))
            n = d.height
            if n == 0:
                out.append(f"{label:<6}{f'{hold}d':>5}{0:>7}")
                continue
            rr = d["r"]
            win = _mean((rr > 0).cast(pl.Float64))
            avg = _mean(rr)
            gains, losses = float(rr.filter(rr > 0).sum()), -float(rr.filter(rr < 0).sum())
            pf = gains / losses if losses > 0 else float("inf")
            by_year = {
                int(y): _mean(g["r"]) for (y,), g in real.partition_by("year", as_dict=True).items()
            }
            good = sum(1 for y in dev if by_year.get(y, 0) > 0)
            check = by_year.get(r.validation_year, float("nan"))
            primary = hold == sw.hold_days

            def mean_of(variant: str, frame: pl.DataFrame = mine) -> float:
                rows = frame.filter((pl.col("variant") == variant) & pl.col("year").is_in(dev))
                return _mean(rows["r"])

            rand = mean_of("random") if primary else float("nan")
            late = mean_of("late") if primary else float("nan")
            excess = d.drop_nulls("spy_pct")
            xspy = _mean(excess["pct"] - excess["spy_pct"]) * 100
            gate = (
                primary and n >= r.gate_trades and avg >= r.gate_expectancy_r and pf >= r.gate_profit_factor
                and good >= r.gate_positive_years and check > 0 and not avg <= rand
            )  # fmt: skip
            if primary:
                verdicts.append((label, gate, late))
            pf_text = ">99" if pf > 99 else f"{pf:.2f}"
            out.append(
                f"{label:<6}{f'{hold}d':>5}{n:>7}{win:>5.0%}{_r(avg)}{_mean(d['cost_r']):>6.2f}{pf_text:>6}"
                f"{f'{good}/{len(dev)}':>6}{_r(check)}{_r(rand)}{_r(late)}{xspy:>+6.1f}%"
                f"{('YES' if gate else 'no' if primary else ''):>6}"
            )  # fmt: skip
    years = sorted(trades["year"].unique().to_list()) if trades.height else []
    out += [
        "",
        f"Average R per year, held {sw.hold_days} days:",
        f"{'':<12}" + "".join(f"{y:>8}" for y in years),
    ]
    for side, label in ((1, "long"), (-1, "short")):
        real = trades.filter(
            (pl.col("variant") == "signal")
            & (pl.col("side") == side)
            & (pl.col("hold") == sw.hold_days)
        )
        cells = []
        for y in years:
            g = real.filter(pl.col("year") == y)
            cells.append(_r(_mean(g["r"]), 8) if g.height else f"{'-':>8}")
        out.append(f"{label:<12}" + "".join(cells))
    longs = trades.filter(
        (pl.col("variant") == "signal") & (pl.col("side") == 1) & (pl.col("hold") == sw.hold_days)
    )
    share = _mean(longs["avanza_ok"].cast(pl.Float64)) if longs.height else 0.0
    passed = [label for label, gate, _ in verdicts if gate]
    out += [
        "",
        f"Gate ({r.gate_trades}+ trades, +{r.gate_expectancy_r}R, PF {r.gate_profit_factor}+, {r.gate_positive_years}+ "
        f"good years, {r.validation_year} positive, beats random): {', '.join(passed) or 'none'}.",
        f"Long trades cheap enough to copy on Avanza (costs at most {cfg.avanza.max_cost_r}R): {share:.0%}.",
        "rand = the same stock and direction on a random day away from earnings; late = entered "
        f"{sw.late_days} day(s) later; xSPY = the trade's return minus SPY's over the same days.",
    ]  # fmt: skip
    return out


__all__ = ["HoldoutError", "SwingResult", "lines", "run_swing", "save", "walk"]
