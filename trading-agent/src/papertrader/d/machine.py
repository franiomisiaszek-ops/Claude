"""System D's premium sleeves and the machine (docs/D_LAB.md, lab v2).

Each sleeve is a daily total-return series of its own capital (idle money earns the
T-bill rate), next to its benchmark: simply holding the premium. A sleeve passes the
pre-registered rule against that benchmark; the machine combines the sleeves that pass
with equal risk, a 10% volatility target, a drawdown ladder and a CUSUM kill rule.
Nothing trades at a price it has not seen: the S&P trend decides at 15:49 from the minute
bars, the volatility gate trades at the next open after the closes it reads, the crypto
trend acts on each day's close (Binance's day ends at 00:00 UTC).
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

import numpy as np
import polars as pl

from papertrader.config import DeskConfig
from papertrader.d.backtest import calendar, check_period
from papertrader.d.lab import CLOSE, OPEN, Prices, late_prices, side_cost
from papertrader.d.store import Store

LOOKBACKS = (20, 30, 60, 90, 150, 250, 360)
SVXY_FEE = 0.0095  # a year, SVXY's expense ratio
CRYPTO_SIDE = 0.0025
MACHINE_VOL, SLEEVE_CAP, GROSS_CAP, VOL_CAP = 0.10, 2.0, 1.5, 0.25
MARGIN_SPREAD = 0.025  # borrowing above T-bills, a year
LADDER = ((0.08, 1.0), (0.12, 0.75), (0.16, 0.5), (math.inf, 0.25))
SERIES_SCHEMA: dict[str, Any] = {
    "day": pl.Date,
    "r": pl.Float64,
    "rf": pl.Float64,
    "bench": pl.Float64,
}


class MissingDataError(FileNotFoundError):
    """The extra data (papertrader d data extra) is not downloaded yet."""


def _read(store: Store, name: str) -> pl.DataFrame:
    if not store.exists("meta", name):
        raise MissingDataError(f"no {name} data yet: run `papertrader d data extra` first")
    return store.read("meta", name)


def tbill_rates(store: Store, days: Sequence[date]) -> dict[date, float]:
    """The latest known yearly T-bill rate on each day."""
    rates = _read(store, "tbill").sort("day")
    known, out, i = rates.rows(), {}, 0
    current = known[0][1] if known else 0.0
    for d in sorted(days):
        while i < len(known) and known[i][0] <= d:
            current = known[i][1]
            i += 1
        out[d] = current
    return out


# --------------------------------------------------------------------------- the sleeves


def spy_trend(prices: Prices, every: Sequence[date], late: dict[tuple[str, date], float],
              rates: dict[date, float], leverage: float, cfg: DeskConfig) -> pl.DataFrame:  # fmt: skip
    """SPY's 200-day trend at 15:49: in -> SPY/SSO mix at `leverage` from the close, out -> T-bills."""
    spy, sso = prices.bars["SPY"], prices.bars.get("SSO")
    at_spy, at_sso = prices.at["SPY"], prices.at.get("SSO", {})
    lever = max(0.0, min(1.0, leverage - 1.0))  # the SSO share of the mix (2x = all SSO)
    rows: list[dict[str, Any]] = []
    closes: list[float] = []
    state = False
    for d, nxt in itertools.pairwise(every):
        i = at_spy.get(d)
        if i is None:
            continue
        seen = late.get(("SPY", d))
        new_state = state
        if seen is not None and len(closes) >= 199:
            now = seen * float(spy.scale[i])
            new_state = now > (sum(closes[-199:]) + now) / 200
        closes.append(float(spy.close[i]))
        rf = rates.get(nxt, 0.0) / 252
        r_spy = prices.change("SPY", d, CLOSE, nxt, CLOSE)
        r_sso = (
            prices.change("SSO", d, CLOSE, nxt, CLOSE) if sso is not None and d in at_sso else None
        )
        if r_spy is None:
            continue
        if lever > 0 and r_sso is None:
            r_sso = 2 * r_spy - rf  # before SSO's bars (never in 2016-2024): its target
        held = (1 - lever) * r_spy + lever * (r_sso or 0.0) if new_state else rf
        cost = 0.0
        if new_state != state:
            adv = (1 - lever) * prices.adv.get("SPY", 0.0) + lever * prices.adv.get("SSO", 0.0)
            cost = side_cost(adv, CLOSE, not new_state, cfg)
        state = new_state
        rows.append({"day": nxt, "r": held - cost, "rf": rf, "bench": r_spy})
    return pl.DataFrame(rows, schema=SERIES_SCHEMA)


def vol_signal(vix: float, vix3m: float, spy_returns: Sequence[float]) -> int:
    """-1 short volatility, +1 long, 0 T-bills, from the closes of one day (docs/D_LAB.md)."""
    realized = float(np.std(spy_returns[-10:], ddof=1)) * math.sqrt(252) * 100
    premium, ratio = vix - realized, vix / vix3m
    return -1 if ratio < 1 and premium > 0 else 1 if ratio > 1 and premium < 0 else 0


def vol_gated(prices: Prices, every: Sequence[date], vix: pl.DataFrame, rates: dict[date, float],
              cfg: DeskConfig) -> pl.DataFrame:  # fmt: skip
    """The gated volatility premium: short (-0.5x VIXY, as SVXY) while the curve is calm and
    implied volatility is above realized; long (+0.5x) in the reverse; else T-bills."""
    levels = {d: (v, v3) for d, v, v3 in vix.drop_nulls().iter_rows()}
    spy_returns: list[float] = []
    rows, state = [], 0
    adv = prices.adv.get("VIXY", 0.0)
    for k in range(1, len(every) - 2):
        d = every[k]
        r = prices.change("SPY", every[k - 1], CLOSE, d, CLOSE)
        if r is not None:
            spy_returns.append(r)
        if d not in levels or len(spy_returns) < 10:
            continue
        new_state = vol_signal(*levels[d], spy_returns[-10:])
        a, b = every[k + 1], every[k + 2]
        move = prices.change("VIXY", a, OPEN, b, OPEN)
        if move is None:
            continue
        rf = rates.get(b, 0.0) / 252
        short = (
            -0.5 * move + 1.5 * rf - SVXY_FEE / 252
        )  # SVXY: -0.5x the futures, its cash earns T-bills
        held = short if new_state == -1 else (0.5 * move + 0.5 * rf if new_state == 1 else rf)
        cost = side_cost(adv, OPEN, new_state == 0, cfg) if new_state != state else 0.0
        state = new_state
        rows.append({"day": b, "r": held - cost, "rf": rf, "bench": short})
    return pl.DataFrame(rows, schema=SERIES_SCHEMA)


def donchian_signal(closes: Sequence[float]) -> list[float]:
    """The average of the Donchian models (docs/D_LAB.md) at each close, 0 to 1."""
    n = len(closes)
    total = np.zeros(n)
    counted = np.zeros(n)
    for look in LOOKBACKS:
        inside, stop = False, -math.inf
        for t in range(look - 1, n):
            window = closes[t - look + 1 : t + 1]
            high, low = max(window), min(window)
            middle = (high + low) / 2
            if not inside and closes[t] >= high:
                inside, stop = True, middle
            elif inside:
                stop = max(stop, middle)
                if closes[t] < stop:
                    inside = False
            total[t] += 1.0 if inside else 0.0
            counted[t] += 1
    return [float(total[t] / counted[t]) if counted[t] else 0.0 for t in range(n)]


def crypto_holding(closes: Sequence[float]) -> list[float]:
    """The share of one coin's half of the sleeve held after each close (docs/D_LAB.md):
    the signal x 25% / 90-day volatility, at most 100%, changed when the signal changes or
    the target is 20% away."""
    signal = donchian_signal(closes)
    logs = np.diff(np.log(closes))
    out, held = [0.0] * len(closes), 0.0
    for t in range(90, len(closes)):
        vol = float(np.std(logs[t - 90 : t], ddof=1)) * math.sqrt(365)
        target = min(1.0, signal[t] * 0.25 / vol) if vol > 0 else 0.0
        if signal[t] != signal[t - 1] or abs(target - held) > 0.2 * max(target, 1e-9):
            held = target
        out[t] = held
    return out


def crypto_trend(crypto: pl.DataFrame, rates: dict[date, float]) -> pl.DataFrame:
    """BTC and ETH trend, each at most 100% and sized to 25% volatility, half the sleeve each;
    calendar days (crypto trades every day)."""
    legs = []
    for symbol in ("BTC", "ETH"):
        g = crypto.filter(pl.col("symbol") == symbol).sort("day")
        if g.height < 120:
            continue
        days, closes = g["day"].to_list(), g["close"].to_list()
        holding = crypto_holding(closes)
        rows = []
        for t in range(90, len(days) - 1):
            held = holding[t]
            cost = abs(held - holding[t - 1]) * CRYPTO_SIDE
            rf = rates.get(days[t + 1], rates.get(days[t], 0.0)) / 365
            step = closes[t + 1] / closes[t] - 1
            rows.append({"day": days[t + 1], f"r_{symbol}": held * step + (1 - held) * rf - cost,
                         f"b_{symbol}": step, "rf": rf})  # fmt: skip
        legs.append(pl.DataFrame(rows))
    if len(legs) < 2:
        return pl.DataFrame(schema=SERIES_SCHEMA)
    both = legs[0].join(legs[1].drop("rf"), on="day")
    return both.select(
        "day", ((pl.col("r_BTC") + pl.col("r_ETH")) / 2).alias("r"), "rf",
        ((pl.col("b_BTC") + pl.col("b_ETH")) / 2).alias("bench"),
    ).sort("day")  # fmt: skip


def to_trading_days(series: pl.DataFrame, days: Sequence[date]) -> pl.DataFrame:
    """Compound calendar-day returns (crypto) into the New York trading days."""
    if series.is_empty():
        return series
    marks = pl.Series(list(days), dtype=pl.Date)
    index = marks.search_sorted(series["day"], side="left")
    keep = [days[i] if i < len(days) else None for i in index.to_list()]
    return (
        series.with_columns(pl.Series(keep, dtype=pl.Date).alias("session"))
        .drop_nulls("session")
        .group_by("session")
        .agg(*[((1 + pl.col(c)).product() - 1).alias(c) for c in ("r", "rf", "bench")])
        .rename({"session": "day"})
        .sort("day")
        .select(list(SERIES_SCHEMA))
    )


# --------------------------------------------------------------------------- judging


@dataclass(frozen=True)
class Stats:
    cagr: float
    vol: float
    sharpe: float
    max_dd: float
    years: dict[int, float] = field(default_factory=dict)


def stats(r: pl.Series, rf: pl.Series, days: pl.Series, per_year: int = 252) -> Stats:
    if r.len() < 20:
        return Stats(math.nan, math.nan, math.nan, math.nan)
    values, free = r.to_numpy(), rf.to_numpy()
    growth = np.cumprod(1 + values)
    years = (days[-1] - days[0]).days / 365.25 or 1.0
    excess = values - free
    sd = float(np.std(excess, ddof=1))
    peak = np.maximum.accumulate(np.concatenate([[1.0], growth]))[1:]
    by_year: dict[int, float] = {}
    for y, v in zip([d.year for d in days.to_list()], values, strict=False):
        by_year[y] = (1 + by_year.get(y, 0.0)) * (1 + v) - 1
    return Stats(float(growth[-1] ** (1 / years) - 1), sd * math.sqrt(per_year),
                 float(np.mean(excess)) / sd * math.sqrt(per_year) if sd > 0 else math.nan,
                 float(np.min(growth / peak - 1)), by_year)  # fmt: skip


@dataclass(frozen=True)
class SleeveVerdict:
    name: str
    sleeve: Stats
    benchmark: Stats
    check: float
    passed: bool


def judge_sleeve(
    name: str, series: pl.DataFrame, cfg: DeskConfig, first_year: int
) -> SleeveVerdict:
    r = cfg.research
    dev = series.filter(pl.col("day").dt.year().is_between(first_year, r.dev_end.year))
    mine = stats(dev["r"], dev["rf"], dev["day"])
    bench = stats(dev["bench"], dev["rf"], dev["day"])
    check_rows = series.filter(pl.col("day").dt.year() == r.validation_year)
    check = float((1 + check_rows["r"]).product() - 1) if check_rows.height else math.nan
    dd_ok = mine.max_dd >= -0.35 if name == "vol_gated" else mine.max_dd >= 0.6 * bench.max_dd
    passed = (
        mine.sharpe == mine.sharpe and mine.sharpe >= 0.4 and mine.sharpe >= bench.sharpe and dd_ok and check > 0
    )  # fmt: skip
    return SleeveVerdict(name, mine, bench, check, passed)


# --------------------------------------------------------------------------- the machine


class Machine:
    """The machine's rules (docs/D_LAB.md) as a state that walks day by day: equal risk,
    10% volatility, the drawdown ladder, the CUSUM kill rule. `weights()` uses only the
    days already stepped through, so the live desk asks it for tomorrow's weights."""

    def __init__(self, names: Sequence[str]) -> None:
        self.names = sorted(names)
        self.history: dict[str, list[float]] = {n: [] for n in self.names}  # excess returns
        self.blend: list[float] = []  # the equal-risk mix before the whole is scaled
        self.cusum = dict.fromkeys(self.names, 0.0)
        self.alarms = dict.fromkeys(self.names, 0)
        self.wealth = self.peak = 1.0

    def level(self) -> float:
        drop = 1 - self.wealth / self.peak  # the ladder steps back up as the drop shrinks
        return next(share for limit, share in LADDER if drop < limit)

    def weights(
        self, available: Iterable[str] | None = None
    ) -> tuple[dict[str, float], dict[str, float]]:
        """(weights, base): each sleeve's share of the capital, and before whole-scaling."""
        usable = set(self.names if available is None else available)
        live = [
            n
            for n in self.names
            if n in usable and self.alarms[n] < 2 and len(self.history[n]) >= 60
        ]
        base: dict[str, float] = {}
        for n in live:
            vol = float(np.std(self.history[n][-60:], ddof=1)) * math.sqrt(252)
            unit = (
                min(SLEEVE_CAP, MACHINE_VOL / vol) if vol > 0 else 0.0
            )  # this sleeve at 10% volatility
            base[n] = unit / len(live) * (0.5 if self.alarms[n] == 1 else 1.0)
        whole = 1.0
        if len(self.blend) >= 60:
            vol = float(np.std(self.blend[-60:], ddof=1)) * math.sqrt(252)
            whole = MACHINE_VOL / vol if vol > 0 else 1.0
        level = self.level()
        weights = {n: w * whole * level for n, w in base.items()}
        if "vol_gated" in weights:
            weights["vol_gated"] = min(weights["vol_gated"], VOL_CAP)
        gross = sum(weights.values())
        if gross > GROSS_CAP:
            weights = {n: w * GROSS_CAP / gross for n, w in weights.items()}
        return weights, base

    def step(self, returns: dict[str, float | None], rf: float) -> dict[str, float]:
        """One day: the weights from the days before, that day's return, then learning it."""
        weights, base = self.weights(n for n, v in returns.items() if v is not None)
        gross = sum(weights.values())
        excess = sum(w * ((returns[n] or 0.0) - rf) for n, w in weights.items())
        total = rf + excess - max(0.0, gross - 1.0) * MARGIN_SPREAD / 252
        level = self.level()
        self.wealth *= 1 + total
        self.peak = max(self.peak, self.wealth)
        if base:
            self.blend.append(sum(w * ((returns[n] or 0.0) - rf) for n, w in base.items()))
        for n in self.names:
            value = returns.get(n)
            if value is None:
                continue
            self.history[n].append(value - rf)
            if n in base and len(self.history[n]) > 60:
                sd = float(np.std(self.history[n][-60:], ddof=1)) or 1.0
                self.cusum[n] = max(0.0, self.cusum[n] + 0.2 / math.sqrt(252) - (value - rf) / sd)
                if self.cusum[n] > 1.5 * math.sqrt(
                    252
                ):  # about 1.5 years' standard deviation behind
                    self.alarms[n] += 1
                    self.cusum[n] = 0.0
        return {"r": total, "gross": gross, "level": level}


def combine(sleeves: dict[str, pl.DataFrame], days: Sequence[date], rates: dict[date, float],
            machine: Machine | None = None) -> pl.DataFrame:  # fmt: skip
    """The machine's daily return over `days` (pass `machine` to keep its final state)."""
    names = sorted(sleeves)
    machine = machine or Machine(names)
    frame = pl.DataFrame({"day": list(days)}, schema={"day": pl.Date})
    for n in names:
        frame = frame.join(sleeves[n].select("day", pl.col("r").alias(n)), on="day", how="left")
    rows: list[dict[str, Any]] = []
    for row in frame.iter_rows(named=True):
        rf = rates.get(row["day"], 0.0) / 252
        result = machine.step({n: row[n] for n in names}, rf)
        rows.append({"day": row["day"], "rf": rf, **result})
    return pl.DataFrame(rows)


# --------------------------------------------------------------------------- running


@dataclass
class MachineResult:
    start: date
    end: date
    series: dict[str, pl.DataFrame]
    verdicts: list[SleeveVerdict]
    machine: pl.DataFrame
    benchmarks: dict[str, pl.DataFrame]


def run_machine(store: Store, cfg: DeskConfig, start: date | None = None, end: date | None = None, *,
                sleeves: Iterable[str] | None = None, holdout: bool = False,
                echo: Callable[[str], None] = lambda _: None) -> MachineResult:  # fmt: skip
    """`holdout`: run on through the sealed years to the last day with data (the one,
    recorded opening; papertrader d machine --open-holdout). Rules and the choice of
    sleeves are exactly the same: the choice is still made on the development years."""
    r = cfg.research
    cal = calendar(store)
    if holdout:
        start = start or r.dev_start
        end = cal[-1].day if cal else (end or date(r.validation_year, 12, 31))
    else:
        start, end = start or r.dev_start, end or date(r.validation_year, 12, 31)
        check_period(start, end, cfg)
    lookback = start - timedelta(days=420)
    every = [d.day for d in cal if lookback <= d.day <= end]
    days = [d for d in every if d >= start]
    if not days:
        raise FileNotFoundError(f"no trading calendar in {store.root}: download the history first")
    daily = store.daily("daily", lookback, end).filter(
        pl.col("symbol").is_in(["SPY", "SSO", "VIXY", "IEF"])
    )
    prices = Prices.of(daily)
    rates = tbill_rates(store, every + _calendar_days(lookback, end))
    vix = _read(store, "vix")
    crypto = _read(store, "crypto_daily").filter(pl.col("day") <= end)
    echo("  reading SPY's 15:49 prices ...")
    late = late_prices(store, [d for d in cal if lookback <= d.day <= end], ["SPY"])
    series: dict[str, pl.DataFrame] = {}
    echo("  spy_trend ...")
    for lever, name in ((2.0, "spy_trend_2x"), (1.5, "spy_trend_1.5x"), (1.0, "spy_trend_1x")):
        series[name] = spy_trend(prices, every, late, rates, lever, cfg).filter(
            pl.col("day") >= start
        )
    echo("  vol_gated ...")
    series["vol_gated"] = vol_gated(prices, every, vix, rates, cfg).filter(
        pl.col("day").is_between(start, end)
    )
    echo("  crypto_trend ...")
    series["crypto_trend"] = to_trading_days(crypto_trend(crypto, rates), days)
    verdicts = [
        judge_sleeve("spy_trend_2x", series["spy_trend_2x"], cfg, r.dev_start.year),
        judge_sleeve("vol_gated", series["vol_gated"], cfg, r.dev_start.year),
        judge_sleeve("crypto_trend", series["crypto_trend"], cfg, max(r.dev_start.year, 2018)),
    ]
    chosen = list(sleeves) if sleeves else [v.name for v in verdicts if v.passed]
    machine = (
        combine({n: series[n] for n in chosen if n in series}, days, rates)
        if chosen
        else pl.DataFrame()
    )
    spy = series["spy_trend_1x"].select("day", pl.col("bench").alias("r"), "rf")
    ief = pl.DataFrame({"day": days[1:], "r": [prices.change("IEF", a, CLOSE, b, CLOSE) for a, b in itertools.pairwise(days)]},
                       schema={"day": pl.Date, "r": pl.Float64})  # fmt: skip
    sixty = (
        spy.join(ief.rename({"r": "ief"}), on="day", how="left")
        .with_columns((0.6 * pl.col("r") + 0.4 * pl.col("ief").fill_null(pl.col("rf"))).alias("r"))
        .select("day", "r", "rf")
    )
    return MachineResult(start, end, series, verdicts, machine, {"SPY": spy, "60/40": sixty})


def record_holdout(store: Store, sleeves: Sequence[str], now: Any) -> str | None:
    """Record an opening of the sealed years with a fingerprint of the rules (this module's
    source). Returns the earlier openings, if any, so a second look is never silent."""
    import hashlib
    import inspect
    import json
    import sys

    fingerprint = hashlib.sha256(inspect.getsource(sys.modules[__name__]).encode()).hexdigest()[:16]
    path = store.root / "meta" / "holdout.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    openings = json.loads(path.read_text()) if path.is_file() else []
    earlier = ", ".join(f"{o['at'][:16]} (rules {o['rules']})" for o in openings) or None
    openings.append(
        {
            "at": now.isoformat(),
            "rules": fingerprint,
            "sleeves": list(sleeves) or "the ones that pass",
        }
    )
    path.write_text(json.dumps(openings, indent=1))
    return earlier


def _calendar_days(a: date, b: date) -> list[date]:
    return [a + timedelta(days=k) for k in range((b - a).days + 1)]


def lines(result: MachineResult, cfg: DeskConfig) -> list[str]:
    r = cfg.research

    def pct(x: float) -> str:
        return "      -" if x != x else f"{x:>+7.1%}"

    out = [
        f"System D machine {result.start} to {result.end}: develop {r.dev_start.year}-{r.dev_end.year}, check "
        f"{r.validation_year}; {r.holdout_start.year}+ sealed. Rules: docs/D_LAB.md (lab v2, fixed before this run).",
        "",
        f"{'sleeve':<16}{'CAGR':>7}{'Sharpe':>8}{'worst':>8}  {'holding it:':<12}{'CAGR':>7}{'Sharpe':>8}{'worst':>8}"
        f"{r.validation_year!s:>8}{'verdict':>9}",
    ]
    for v in result.verdicts:
        s, b = v.sleeve, v.benchmark
        out.append(f"{v.name:<16}{pct(s.cagr)}{s.sharpe:>8.2f}{pct(s.max_dd)}  {'':<12}{pct(b.cagr)}{b.sharpe:>8.2f}"
                   f"{pct(b.max_dd)}{pct(v.check)}{('PASS' if v.passed else 'no'):>9}")  # fmt: skip
    for name in ("spy_trend_1.5x", "spy_trend_1x"):
        g = result.series[name].filter(pl.col("day").dt.year() <= r.dev_end.year)
        s = stats(g["r"], g["rf"], g["day"])
        out.append(
            f"  ({name}: CAGR {pct(s.cagr).strip()}, Sharpe {s.sharpe:.2f}, worst {pct(s.max_dd).strip()})"
        )
    m = result.machine
    out += [""]
    if m.is_empty():
        out.append("The machine: no sleeve passed, so there is nothing to combine yet.")
        return out
    rows = {"machine": m.select("day", "r", "rf")} | result.benchmarks
    years = sorted({d.year for d in m["day"].to_list()})
    out += [
        f"{'':<10}{'CAGR':>7}{'vol':>7}{'Sharpe':>8}{'worst':>8}"
        + "".join(f"{y:>7}" for y in years)
    ]
    for name, g in rows.items():
        g = g.drop_nulls("r")
        s = stats(g["r"], g["rf"], g["day"])
        out.append(f"{name:<10}{pct(s.cagr)}{pct(s.vol)}{s.sharpe:>8.2f}{pct(s.max_dd)}"
                   + "".join(pct(s.years.get(y, math.nan)) for y in years))  # fmt: skip
    if result.end >= r.holdout_start:
        out += ["", f"THE HOLDOUT ({r.holdout_start} to {result.end}, sealed until this run; rules and sleeves "
                    "unchanged):", f"{'':<14}{'CAGR':>7}{'vol':>7}{'Sharpe':>8}{'worst':>8}"]  # fmt: skip
        sealed = {"machine": m.select("day", "r", "rf")} | result.benchmarks
        sealed |= {
            v.name: result.series[v.name].select("day", "r", "rf")
            for v in result.verdicts
            if v.passed
        }
        for name, g in sealed.items():
            g = g.drop_nulls("r").filter(pl.col("day") >= r.holdout_start)
            s = stats(g["r"], g["rf"], g["day"])
            out.append(f"{name:<14}{pct(s.cagr)}{pct(s.vol)}{s.sharpe:>8.2f}{pct(s.max_dd)}")
    out += ["", f"Average gross exposure {float(m['gross'].mean()):.2f}x; time at reduced risk (drawdown ladder) "  # type: ignore[arg-type]
            f"{float((m['level'] < 1).mean()):.0%}."]  # type: ignore[arg-type]  # fmt: skip
    return out
