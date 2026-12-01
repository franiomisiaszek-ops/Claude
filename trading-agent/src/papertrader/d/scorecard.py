"""Scorecards: how each setup did in the backtest, judged by the playbook's rules.

Per setup, on the development years (2016-2023) and the check year (2024): trades, wins,
the average result in R after costs, what costs took, the profit factor, in how many
years it made money, its random twin (does the entry beat chance?), the same trades
entered 3 minutes late (can a person copy it?), the same signals with worst-case fills
inside the bars (how much rides on that guess), the midday shadow, and the share cheap
enough to copy on Avanza. A setup passes the gate to paper trading only if all of these
hold (docs/D_PLAYBOOK.md): 300+ trades, +0.08R or more, profit factor 1.2+, positive in 5
of 8 development years and in 2024, and better than its random twin.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import polars as pl

from papertrader.config import DeskConfig


@dataclass(frozen=True)
class Card:
    setup: str
    n: int  # development trades (in the trade windows)
    win: float
    avg_r: float
    cost_r: float
    profit_factor: float
    t_stat: float
    years_positive: int
    years: int
    check_n: int  # the check year (2024)
    check_r: float
    random_r: float
    late: dict[int, float]  # minutes late -> R per signal
    midday_n: int
    midday_r: float
    worst_r: float  # the same signals with worst-case fills inside the bars
    avanza_share: float
    by_year: dict[int, tuple[int, float]] = field(default_factory=dict)
    gate: bool = False
    copy: bool = False
    why: str = ""


def _stats(r: pl.Series) -> tuple[int, float, float, float, float]:
    n = r.len()
    if n == 0:
        return 0, math.nan, math.nan, math.nan, math.nan
    wins = float((r > 0).mean())  # type: ignore[arg-type]
    mean = float(r.mean())  # type: ignore[arg-type]
    gains, losses = float(r.filter(r > 0).sum()), -float(r.filter(r < 0).sum())
    pf = gains / losses if losses > 0 else math.inf if gains > 0 else math.nan
    sd = float(r.std()) if n > 1 else math.nan  # type: ignore[arg-type]
    t = mean / sd * math.sqrt(n) if sd and sd == sd and sd > 0 else math.nan
    return n, wins, mean, pf, t


def cards(trades: pl.DataFrame, cfg: DeskConfig) -> list[Card]:
    r = cfg.research
    dev_years = list(range(r.dev_start.year, r.dev_end.year + 1))
    out: list[Card] = []
    for setup in r.setups:
        mine = trades.filter(pl.col("setup") == setup)
        windows = ("trade", "shadow")
        real = mine.filter((pl.col("variant") == "signal") & pl.col("window").is_in(windows))
        dev = real.filter(pl.col("year").is_in(dev_years))
        n, win, avg, pf, t = _stats(dev["r"])
        cost = float(dev["cost_r"].mean()) if n else math.nan  # type: ignore[arg-type]
        by_year = {
            int(y): (g.height, float(g["r"].mean()))  # type: ignore[arg-type]
            for (y,), g in real.partition_by("year", as_dict=True).items()
        }
        positive = sum(1 for y in dev_years if y in by_year and by_year[y][1] > 0)
        active = sum(1 for y in dev_years if y in by_year)
        check = real.filter(pl.col("year") == r.validation_year)
        check_n = check.height
        check_r = float(check["r"].mean()) if check_n else math.nan  # type: ignore[arg-type]
        twins = mine.filter(
            (pl.col("variant") == "random")
            & pl.col("window").is_in(windows)
            & pl.col("year").is_in(dev_years)
        )
        random_r = float(twins["r"].mean()) if twins.height else math.nan  # type: ignore[arg-type]
        late = {}
        for delay in r.delays:
            rows = mine.filter(
                (pl.col("variant") == f"late{delay}")
                & pl.col("window").is_in(windows)
                & pl.col("year").is_in(dev_years)
            )
            late[delay] = float(rows["r"].sum()) / n if n else math.nan
        midday = mine.filter(
            (pl.col("variant") == "signal")
            & (pl.col("window") == "midday")
            & pl.col("year").is_in(dev_years)
        )
        midday_r = float(midday["r"].mean()) if midday.height else math.nan  # type: ignore[arg-type]
        strict = mine.filter(
            (pl.col("variant") == "worst")
            & pl.col("window").is_in(windows)
            & pl.col("year").is_in(dev_years)
        )
        worst_r = float(strict["r"].sum()) / n if n else math.nan
        avanza = float(dev["avanza_ok"].mean()) if n else math.nan  # type: ignore[arg-type]
        reasons = []
        if n < r.gate_trades:
            reasons.append(f"{n} trades")
        if not avg >= r.gate_expectancy_r:
            reasons.append("avg R")
        if not pf >= r.gate_profit_factor:
            reasons.append("PF")
        if positive < r.gate_positive_years:
            reasons.append("years")
        if not check_r > 0:
            reasons.append(str(r.validation_year))
        if not (random_r != random_r or avg > random_r):
            reasons.append("random")
        gate = not reasons
        copy_r = late.get(r.copy_delay, math.nan) if r.copy_delay else avg
        copy = gate and copy_r > 0
        out.append(Card(setup, n, win, avg, cost, pf, t, positive, active, check_n, check_r, random_r, late,
                        midday.height, midday_r, worst_r, avanza, by_year, gate, copy, ", ".join(reasons)))  # fmt: skip
    return out


# --------------------------------------------------------------------------- reports


def _r(x: float, width: int = 6) -> str:
    return f"{'-':>{width}}" if x != x else f"{x:>+{width}.2f}"


def _pct(x: float, width: int = 5) -> str:
    return f"{'-':>{width}}" if x != x else f"{x:>{width}.0%}"


def lines(
    trades: pl.DataFrame, days: pl.DataFrame, cfg: DeskConfig, start: Any, end: Any
) -> list[str]:
    """The console report: one row per setup, then the year-by-year results."""
    r = cfg.research
    all_cards = cards(trades, cfg)
    news = float(days["news"].mean()) if days.height else 0.0  # type: ignore[arg-type]
    late = r.copy_delay
    per_day = float(days["in_play"].mean() or 0) if days.height else 0.0  # type: ignore[arg-type]
    out = [
        f"System D backtest {start} to {end}: develop {r.dev_start.year}-{r.dev_end.year}, check "
        f"{r.validation_year}; {r.holdout_start.year}+ sealed.",
        f"{days.height:,} days, {per_day:.0f} stocks in play a day, "
        f"news known (SEC filings) for {news:.0%} of them. Results in R after costs.",
        "",
        f"{'setup':<16}{'n':>6}{'win':>5}{'avgR':>7}{'cost':>6}{'PF':>6}{'+yrs':>6}"
        f"{r.validation_year!s:>7}{'rand':>7}{'late' + str(late):>7}{'worst':>7}{'gate':>6}",
    ]
    for c in all_cards:
        pf = (
            "-"
            if c.profit_factor != c.profit_factor
            else ">99"
            if c.profit_factor > 99
            else f"{c.profit_factor:.2f}"
        )
        out.append(
            f"{c.setup:<16}{c.n:>6}{_pct(c.win)}{_r(c.avg_r, 7)}{_r(c.cost_r, 6).replace('+', ' ')}{pf:>6}"
            f"{f'{c.years_positive}/{c.years}':>6}{_r(c.check_r, 7)}{_r(c.random_r, 7)}"
            f"{_r(c.late.get(late, math.nan), 7)}{_r(c.worst_r, 7)}{('YES' if c.gate else 'no'):>6}"
        )
    years = sorted({y for c in all_cards for y in c.by_year})
    out += [
        "",
        "Average R per year (trades in brackets):",
        f"{'setup':<16}" + "".join(f"{y:>8}" for y in years),
    ]
    for c in all_cards:
        cells = "".join(f"{_r(c.by_year[y][1], 8) if y in c.by_year else '-':>8}" for y in years)
        out.append(f"{c.setup:<16}{cells}")
    real = trades.filter(pl.col("variant") == "signal")
    counts = real.group_by("year").len().sort("year")
    per_year = dict(zip(counts["year"].to_list(), counts["len"].to_list(), strict=False))
    out.append(f"{'(trades)':<16}" + "".join(f"{per_year.get(y, 0):>8}" for y in years))
    passed = [c.setup for c in all_cards if c.gate]
    copyable = [c.setup for c in all_cards if c.copy]
    avanza = [
        c for c in all_cards if c.n and c.avanza_share == c.avanza_share and c.avanza_share > 0
    ]
    out += [
        "",
        f"Gate (300+ trades, +{r.gate_expectancy_r}R, PF {r.gate_profit_factor}+, {r.gate_positive_years}+ good "
        f"years, {r.validation_year} positive, beats random): {', '.join(passed) or 'none yet'}.",
        f"Edge left {late} minutes late (copyable by hand): {', '.join(copyable) or 'none'}.",
        "Cheap enough to copy on Avanza (costs at most "
        f"{cfg.avanza.max_cost_r}R): " + (", ".join(f"{c.setup} {c.avanza_share:.0%}" for c in avanza) or "none")
        + ".",
        "rand = the same trades with random entries; late = R per signal entered late; worst = with "
        "worst-case fills inside the minute bars (the results use the standard guess).",
    ]  # fmt: skip
    return out
