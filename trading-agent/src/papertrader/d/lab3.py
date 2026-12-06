"""Lab v3 (docs/D_LAB.md): insider clusters and tender offers, by the rules fixed on 6 Dec
2026 before any test.

Both are stock events held for weeks, bought at the first open after the news was public
and sold at a close. They reuse lab v1's prices, costs and random twins (papertrader.d.lab),
and are judged by lab v3's stricter bar: the mean of (net minus SPY) with t counted by
month, so that many stocks bought in the same crash count as one bet.
"""

from __future__ import annotations

import bisect
import math
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import numpy as np
import polars as pl

from papertrader.config import DeskConfig
from papertrader.d.backtest import calendar, check_period, kinds_of
from papertrader.d.features import daily_context
from papertrader.d.filings import read_filings
from papertrader.d.insiders import read_insiders
from papertrader.d.lab import (
    CLOSE,
    OPEN,
    TRADE_SCHEMA,
    LabResult,
    Prices,
    _rng,
    _row,
    first_open_after,
    round_trip,
)
from papertrader.d.store import Store
from papertrader.d.swing import Series

STRATEGIES = ("insider_clusters", "tender_offer")
INSIDER_HOLDS = (21, 42, 63)
INSIDER_HOLD = 63  # judged; also the gap between two trades in one stock
CLUSTER_DAYS = 10  # trading days, the filing day included
CLUSTER_PEOPLE = 2
CLUSTER_DOLLARS = 100_000.0
CHIEF = r"(?i)\b(ceo|cfo|chief executive|chief financial)\b"
TENDER_FORMS = ("SC TO-T", "SC 14D9")
TENDER_MAX = 120  # trading days
TENDER_GAP = 252
SCHEMA: dict[str, Any] = {**TRADE_SCHEMA, "note": pl.String}  # variant: signal | random | late
EVENT_SCHEMA: dict[str, Any] = {
    "issuer_cik": pl.String,
    "ticker": pl.String,
    "filed": pl.Date,
    "chief": pl.Boolean,
}


# --------------------------------------------------------------------------- insider clusters


def routine_insiders(trades: pl.DataFrame) -> pl.DataFrame:
    """(issuer_cik, owner_cik, year) for insiders whose open-market trades at the company fell
    in the same calendar month in each of the three calendar years before `year`."""
    seen = (
        trades.filter(pl.col("code").is_in(["P", "S"]))
        .select("issuer_cik", "owner_cik", pl.col("traded").dt.year().alias("y"), pl.col("traded").dt.month().alias("m"))
        .unique()
    )  # fmt: skip
    keys = ["issuer_cik", "owner_cik", "m", "y"]
    one_before = seen.join(seen.with_columns(pl.col("y") + 1), on=keys, how="semi")
    two_before = one_before.join(seen.with_columns(pl.col("y") + 2), on=keys, how="semi")
    return two_before.select("issuer_cik", "owner_cik", (pl.col("y") + 1).alias("year")).unique()


def insider_events(trades: pl.DataFrame, days: Sequence[date]) -> pl.DataFrame:
    """The clusters of docs/D_LAB.md: a filing date on which the non-routine purchases filed
    in the last CLUSTER_DAYS trading days come from 2+ officers or directors and add up to
    $100,000+. Every such date (the one-per-63-days rule is applied when trading)."""
    if trades.is_empty() or not days:
        return pl.DataFrame(schema=EVENT_SCHEMA)
    relation = pl.col("relation")
    buys = trades.filter(
        (pl.col("code") == "P") & (pl.col("acquired") == "A") & (pl.col("shares") > 0) & (pl.col("price") > 0)
        & (relation.str.contains("Officer") | relation.str.contains("Director"))
    ).with_columns(pl.col("traded").dt.year().alias("year"))  # fmt: skip
    buys = buys.join(routine_insiders(trades), on=["issuer_cik", "owner_cik", "year"], how="anti")
    filings = buys.group_by("accession").agg(
        pl.col("issuer_cik").first(), pl.col("ticker").first(), pl.col("filed").first(),
        pl.col("owner_cik").first(), pl.col("title").first(), (pl.col("shares") * pl.col("price")).sum().alias("value"),
    ).sort(["issuer_cik", "filed", "accession"])  # fmt: skip
    calendar_days = np.array(days, dtype="datetime64[D]")
    index = np.searchsorted(calendar_days, filings["filed"].to_numpy(), side="right") - 1
    filings = filings.with_columns(pl.Series("i", index)).filter(pl.col("i") >= 0)
    out: list[tuple[str, str, date, bool]] = []
    for (issuer,), g in filings.partition_by("issuer_cik", as_dict=True).items():
        rows = list(zip(g["filed"].to_list(), g["i"].to_list(), g["owner_cik"].to_list(), g["value"].to_list(),
                        g["title"].to_list(), g["ticker"].to_list(), strict=True))  # fmt: skip
        lo = 0
        for hi, row in enumerate(rows):  # sorted by filing date: each window is rows[lo:hi + 1]
            if hi + 1 < len(rows) and rows[hi + 1][0] == row[0]:
                continue  # the last filing of the day closes the day's window
            while rows[lo][1] <= row[1] - CLUSTER_DAYS:
                lo += 1
            window = rows[lo : hi + 1]
            if (
                len({r[2] for r in window}) >= CLUSTER_PEOPLE
                and sum(r[3] for r in window) >= CLUSTER_DOLLARS
            ):
                out.append(
                    (str(issuer), row[5] or "", row[0], any(_is_chief(r[4]) for r in window))
                )
    return pl.DataFrame(out, schema=EVENT_SCHEMA, orient="row")


def _is_chief(title: str | None) -> bool:
    return re.search(CHIEF, title or "") is not None


def _liquid(ctx: pl.DataFrame, cfg: DeskConfig) -> pl.DataFrame:
    return ctx.filter(
        (pl.col("prev_close") >= cfg.universe.min_price) & (pl.col("adv") >= cfg.universe.min_dollar_volume)
    ).select("symbol", "day", "adv")  # fmt: skip


def _scored_exit(b: Series, e: int, hold: int, last: date) -> int | None:
    """The bar a trade bought at bar e and held `hold` days is sold at: its last bar if the
    stock stopped trading first; None if the trade would run past the window's end."""
    x = e + hold - 1
    if x >= len(b.days):
        if b.last_day >= last:
            return None
        x = len(b.days) - 1
    return None if b.days[x] > last else x


def _trade(prices: Prices, strategy: str, variant: str, symbol: str, b: Series, e: int, x: int, adv: float,
           cfg: DeskConfig, note: str = "") -> dict[str, Any]:  # fmt: skip
    gross = float(b.close[x]) / float(b.open[e]) - 1
    spy = prices.change("SPY", b.days[e], OPEN, b.days[x], CLOSE)
    row = _row(strategy, variant, symbol, 1, x - e + 1, b.days[e], OPEN, b.days[x], CLOSE, gross,
               round_trip(adv, 1, OPEN, CLOSE, cfg), spy)  # fmt: skip
    return row | {"note": note}


def _twin(prices: Prices, strategy: str, symbol: str, b: Series, day: date, hold: int, adv: float,
          last: date, cfg: DeskConfig) -> dict[str, Any] | None:  # fmt: skip
    """The same stock and holding time from a random start in the same year."""
    own = [k for k, d in enumerate(b.days) if d.year == day.year and k + hold - 1 < len(b.days)
           and b.days[k + hold - 1] <= last]  # fmt: skip
    if not own:
        return None
    k = own[_rng(cfg, strategy, symbol, day).randrange(len(own))]
    return _trade(prices, strategy, "random", symbol, b, k, k + hold - 1, adv, cfg)


def _one_symbol(
    events: pl.DataFrame, sec_map: pl.DataFrame, liquid: pl.DataFrame, key: list[str]
) -> pl.DataFrame:
    """Each event's stock: the company's symbols by SEC number that are tradable that day;
    the filed ticker if it is one of them, else the busiest."""
    joined = events.join(
        sec_map.select("symbol", "cik"), left_on="issuer_cik", right_on="cik"
    ).join(liquid, on=["symbol", "day"])
    if joined.is_empty():
        return joined.with_columns(pl.lit(False).alias("own"))
    # alpaca_ticker as an expression: EDGAR's BRK-B is Alpaca's BRK.B
    filed = (
        pl.col("ticker").fill_null("").str.to_uppercase().str.replace_all("-", ".", literal=True)
    )
    own = filed == pl.col("symbol")
    return (
        joined.with_columns(own.alias("own"))
        .sort(["own", "adv"], descending=True)
        .unique(key, keep="first")
    )


def insider_trades(events: pl.DataFrame, sec_map: pl.DataFrame, prices: Prices, ctx: pl.DataFrame,
                   days: Sequence[date], cfg: DeskConfig) -> list[dict[str, Any]]:  # fmt: skip
    """Signal trades (21/42/63 days), the late entry and the random twin, for the events whose
    first open after the filing date falls in `days`."""
    if events.is_empty() or not days:
        return []
    last = days[-1]
    entry = [_next_day(days, d) for d in events["filed"].to_list()]
    ev = events.with_columns(pl.Series("day", entry, dtype=pl.Date)).drop_nulls("day")
    ev = _one_symbol(ev, sec_map, _liquid(ctx, cfg), ["issuer_cik", "filed"])
    rows: list[dict[str, Any]] = []
    gap: dict[str, int] = {}
    for symbol, day, adv, chief in (
        ev.select("symbol", "day", "adv", "chief").sort(["symbol", "day"]).iter_rows()
    ):
        b, e = prices.bars.get(symbol), prices.at.get(symbol, {}).get(day)
        if b is None or e is None or (symbol in gap and e - gap[symbol] < INSIDER_HOLD):
            continue
        gap[symbol] = e
        note = "chief" if chief else ""
        for hold in INSIDER_HOLDS:
            x = _scored_exit(b, e, hold, last)
            if x is not None:
                rows.append(
                    _trade(
                        prices, "insider_clusters", "signal", symbol, b, e, x, float(adv), cfg, note
                    )
                )
        late = _scored_exit(b, e + 1, INSIDER_HOLD, last) if e + 1 < len(b.days) else None
        if late is not None:
            rows.append(
                _trade(
                    prices,
                    "insider_clusters",
                    "late",
                    symbol,
                    b,
                    e + 1,
                    late,
                    float(adv),
                    cfg,
                    note,
                )
            )
        twin = _twin(
            prices, "insider_clusters", symbol, b, day, INSIDER_HOLD, float(adv), last, cfg
        )
        rows += [twin] if twin else []
    return rows


def _next_day(days: Sequence[date], filed: date) -> date | None:
    i = bisect.bisect_right(days, filed)
    return days[i] if i < len(days) else None


# --------------------------------------------------------------------------- tender offers


def tender_trades(store: Store, prices: Prices, ctx: pl.DataFrame, days: Sequence[date],
                  cfg: DeskConfig) -> list[dict[str, Any]]:  # fmt: skip
    """Bought at the first open after the first SC TO-T or SC 14D9; sold on the stock's last
    trading day (bought out) or after TENDER_MAX days."""
    if not store.exists("meta", "sec_map") or not days:
        return []
    filings = read_filings(store, days[0], days[-1]).filter(pl.col("form").is_in(TENDER_FORMS))
    if filings.is_empty():
        return []
    entries = pl.Series(first_open_after(filings["accepted"], days), dtype=pl.Date)
    ev = filings.select(
        pl.col("cik").alias("issuer_cik"),
        "accepted",
        entries.alias("day"),
        pl.lit("").alias("ticker"),
    )
    ev = _one_symbol(
        ev.drop_nulls("day"),
        store.read("meta", "sec_map"),
        _liquid(ctx, cfg),
        ["issuer_cik", "accepted"],
    )
    last = days[-1]
    rows: list[dict[str, Any]] = []
    gap: dict[str, int] = {}
    for symbol, day, adv in (
        ev.select("symbol", "day", "adv").unique().sort(["symbol", "day"]).iter_rows()
    ):
        b, e = prices.bars.get(symbol), prices.at.get(symbol, {}).get(day)
        if b is None or e is None or (symbol in gap and e - gap[symbol] < TENDER_GAP):
            continue
        gap[symbol] = e
        x = _scored_exit(b, e, TENDER_MAX, last)
        if x is None:
            continue
        out = x < e + TENDER_MAX - 1  # it stopped trading: the deal closed
        rows.append(_trade(prices, "tender_offer", "signal", symbol, b, e, x, float(adv), cfg,
                           "bought out" if out else ""))  # fmt: skip
        twin = _twin(prices, "tender_offer", symbol, b, day, x - e + 1, float(adv), last, cfg)
        rows += [twin] if twin else []
    return rows


# --------------------------------------------------------------------------- running


def run_lab3(store: Store, cfg: DeskConfig, start: date | None = None, end: date | None = None, *,
             only: Sequence[str] | None = None, echo: Callable[[str], None] = lambda _: None) -> LabResult:  # fmt: skip
    r = cfg.research
    start, end = start or r.dev_start, end or date(r.validation_year, 12, 31)
    check_period(start, end, cfg)
    every = [d.day for d in calendar(store)]
    days = [d for d in every if start <= d <= end]
    if not days:
        raise FileNotFoundError(f"no trading calendar in {store.root}: download the history first")
    wanted = [s for s in STRATEGIES if not only or s in only]
    events = pl.DataFrame(schema=EVENT_SCHEMA)
    if "insider_clusters" in wanted:
        trades = read_insiders(store)
        if trades.is_empty():
            raise FileNotFoundError(
                "no SEC insider files yet: run `papertrader d data insiders` first"
            )
        echo(f"  finding insider clusters in {trades.height:,} open-market trades ...")
        events = insider_events(
            trades.filter(pl.col("filed") <= end), [d for d in every if d <= end]
        )
        echo(f"  {events.height:,} cluster days")
    sec_map = store.read("meta", "sec_map") if store.exists("meta", "sec_map") else pl.DataFrame(
        schema={"symbol": pl.String, "cik": pl.String})  # fmt: skip
    stocks = set(kinds_of(store).filter(pl.col("kind") == "stock")["symbol"].to_list())
    rows: list[dict[str, Any]] = []
    for year in sorted({d.year for d in days}):
        first, last = max(start, date(year, 1, 1)), min(end, date(year, 12, 31))
        span = [
            d
            for d in every
            if first - timedelta(days=400) <= d <= min(end, last + timedelta(days=200))
        ]
        chunk = store.daily("daily", span[0], span[-1]).filter(
            pl.col("symbol").is_in(list(stocks | {"SPY"}))
        )
        busy = chunk.group_by("symbol").agg((pl.col("close") * pl.col("volume")).max().alias("top"))
        enough = busy.filter(pl.col("top") >= cfg.universe.min_dollar_volume)["symbol"].to_list()
        chunk = chunk.filter(pl.col("symbol").is_in([*enough, "SPY"]))  # never liquid: never traded
        prices = Prices.of(chunk)
        ctx = daily_context(chunk, cfg.research.atr_days, cfg.universe.adv_days)
        if "insider_clusters" in wanted:
            echo(f"  insider_clusters {year} ...")
            near = events.filter(pl.col("filed").is_between(span[0], last))
            found = insider_trades(near, sec_map, prices, ctx, span, cfg)
            rows += [x for x in found if first <= x["entry_day"] <= last]
        if "tender_offer" in wanted:
            echo(f"  tender_offer {year} ...")
            found = tender_trades(store, prices, ctx, span, cfg)
            rows += [x for x in found if first <= x["entry_day"] <= last]
    trades_out = (
        pl.DataFrame(rows, schema=SCHEMA).filter(pl.col("exit_day") <= end)
        if rows
        else pl.DataFrame(schema=SCHEMA)
    )
    return LabResult(start, end, trades_out)


# --------------------------------------------------------------------------- judging


@dataclass(frozen=True)
class Verdict3:
    strategy: str
    n: int
    months: int
    win: float  # share of trades that beat SPY
    excess_bps: float  # mean (net - SPY)
    t: float  # by month
    years_good: int
    years: int
    check_bps: float  # the check year's mean (net - SPY)
    net_bps: float
    random_bps: float  # the random twins' mean net
    passed: bool
    promising: bool


def judged(trades: pl.DataFrame, name: str) -> pl.DataFrame:
    """The judged trades of a strategy: its signal trades (insiders: the 63-day hold)."""
    mine = trades.filter((pl.col("strategy") == name) & (pl.col("variant") == "signal"))
    return mine.filter(pl.col("hold") == INSIDER_HOLD) if name == "insider_clusters" else mine


def monthly_t(trades: pl.DataFrame, value: pl.Expr) -> tuple[int, float, float]:
    """(months, mean of the monthly means, t over the months)."""
    if trades.is_empty():
        return 0, float("nan"), float("nan")
    by = (
        trades.group_by(pl.col("entry_day").dt.strftime("%Y-%m"))
        .agg(value.mean().alias("v"))["v"]
        .drop_nans()
    )
    m = by.len()
    if m < 2:
        return m, float("nan"), float("nan")
    mean, sd = float(by.mean()), float(by.std())  # type: ignore[arg-type]
    return m, mean, mean / sd * math.sqrt(m) if sd > 0 else float("nan")


def _mean(values: pl.Series) -> float:
    m = values.drop_nulls().mean() if values.len() else None
    return float(m) if isinstance(m, int | float) else float("nan")


def judge3(trades: pl.DataFrame, cfg: DeskConfig) -> list[Verdict3]:
    r, lab = cfg.research, cfg.lab
    dev = list(range(r.dev_start.year, r.dev_end.year + 1))
    out = []
    for name in STRATEGIES:
        real = judged(trades, name).filter(pl.col("spy").is_not_null())
        d = real.filter(pl.col("year").is_in(dev))
        excess = pl.col("net") - pl.col("spy")
        months, _, t = monthly_t(d, excess)
        mean = _mean(d["net"] - d["spy"])
        by_year = {
            int(y): _mean(g["net"] - g["spy"])
            for (y,), g in real.partition_by("year", as_dict=True).items()
        }
        good = sum(1 for y in dev if by_year.get(y, 0) > 0)
        check = by_year.get(r.validation_year, float("nan"))
        twins = trades.filter(
            (pl.col("strategy") == name)
            & (pl.col("variant") == "random")
            & pl.col("year").is_in(dev)
        )
        rand, net = _mean(twins["net"]), _mean(d["net"])
        beats = rand != rand or net > rand
        passed = (d.height >= lab.v3_min_trades and mean > 0 and t >= lab.v3_pass_t and beats
                  and good >= r.gate_positive_years and check > 0)  # fmt: skip
        win = _mean(((d["net"] - d["spy"]) > 0).cast(pl.Float64))
        out.append(Verdict3(name, d.height, months, win, mean * 1e4, t, good, len(dev), check * 1e4, net * 1e4,
                            rand * 1e4, passed, not passed and t >= 2 and mean > 0))  # fmt: skip
    return out


def lines3(trades: pl.DataFrame, cfg: DeskConfig, start: date, end: date) -> list[str]:
    r, lab = cfg.research, cfg.lab
    dev_end = r.dev_end.year

    def bps(x: float, width: int = 8) -> str:
        return f"{'-':>{width}}" if x != x else f"{x:>+{width}.1f}"

    def summary(g: pl.DataFrame) -> str:
        if g.is_empty():
            return "no trades"
        net, vs = _mean(g["net"]) * 1e4, _mean(g["net"] - g["spy"]) * 1e4
        avanza = _mean(g["gross"] - lab.avanza_round_trip - g["spy"]) * 1e4
        cheap = _mean(g["gross"] - lab.cheap_round_trip - g["spy"]) * 1e4
        return f"n={g.height:<6}{bps(net)}{bps(vs)}{bps(avanza)}{bps(cheap)}"

    out = [
        f"System D lab v3 {start} to {end}: develop {r.dev_start.year}-{dev_end}, check {r.validation_year}; "
        f"{r.holdout_start.year}+ spent. Rules: docs/D_LAB.md (fixed 6 Dec 2026, before this run).",
        "Basis points per trade (1 bp = 0.01%), net of D's US costs, minus SPY over the same days.",
        "",
        f"{'strategy':<18}{'n':>6}{'months':>7}{'>SPY':>6}{'xSPY':>8}{'t/mo':>6}{'+yrs':>6}"
        f"{r.validation_year!s:>8}{'net':>8}{'rand':>8}{'verdict':>10}",
    ]
    verdicts = judge3(trades, cfg)
    for v in verdicts:
        verdict = "PASS" if v.passed else "promising" if v.promising else "no"
        t = "-" if v.t != v.t else f"{v.t:.1f}"
        out.append(f"{v.strategy:<18}{v.n:>6}{v.months:>7}{(v.win if v.win == v.win else 0):>6.0%}{bps(v.excess_bps)}"
                   f"{t:>6}{f'{v.years_good}/{v.years}':>6}{bps(v.check_bps)}{bps(v.net_bps)}{bps(v.random_bps)}{verdict:>10}")  # fmt: skip
    years = sorted(trades["year"].unique().to_list()) if trades.height else []
    out += [
        "",
        "Net minus SPY by year (bp per trade):",
        f"{'':<18}" + "".join(f"{y:>8}" for y in years),
    ]
    for name in STRATEGIES:
        g = judged(trades, name)
        cells = [bps(_mean(h["net"] - h["spy"]) * 1e4) if (h := g.filter(pl.col("year") == y)).height else f"{'-':>8}"
                 for y in years]  # fmt: skip
        out.append(f"{name:<18}" + "".join(cells))
    head = (f"{'':<26}{'':<8}{'net':>8}{'xSPY':>8}{'Avanza':>8}{'cheap':>8}   (Avanza: ~{lab.avanza_round_trip:.2%} a round trip, "
            f"cheap ISK broker: ~{lab.cheap_round_trip:.2%}; both minus SPY)")  # fmt: skip
    dev = pl.col("year") <= dev_end
    ins = trades.filter((pl.col("strategy") == "insider_clusters") & dev)
    if ins.height:
        out += ["", f"insider_clusters, {r.dev_start.year}-{dev_end} (shown, not judged):", head]
        for hold in INSIDER_HOLDS:
            g = ins.filter((pl.col("variant") == "signal") & (pl.col("hold") == hold))
            out.append(f"  {f'{hold} days':<24}{summary(g)}")
        real = ins.filter((pl.col("variant") == "signal") & (pl.col("hold") == INSIDER_HOLD))
        out.append(
            f"  {'bought a day later':<24}{summary(ins.filter(pl.col('variant') == 'late'))}"
        )
        out.append(f"  {'CEO or CFO buying':<24}{summary(real.filter(pl.col('note') == 'chief'))}")
        out.append(f"  {'no CEO or CFO':<24}{summary(real.filter(pl.col('note') != 'chief'))}")
    ten = trades.filter(
        (pl.col("strategy") == "tender_offer") & (pl.col("variant") == "signal") & dev
    )
    if ten.height:
        out_ = ten.filter(pl.col("note") == "bought out")
        out += ["", f"tender_offer, {r.dev_start.year}-{dev_end} (shown, not judged):", head,
                f"  {'all':<24}{summary(ten)}", f"  {'bought out':<24}{summary(out_)}",
                f"  {'still trading at 120d':<24}{summary(ten.filter(pl.col('note') != 'bought out'))}",
                f"  bought out within {TENDER_MAX} days: {out_.height / ten.height:.0%}; mean holding "
                f"{_mean(ten['hold'].cast(pl.Float64)):.0f} trading days"]  # fmt: skip
    passed = [v.strategy for v in verdicts if v.passed]
    out += ["", f"Pass bar: {lab.v3_min_trades}+ trades and mean net minus SPY with t >= {lab.v3_pass_t:g} counted by month "
            f"on {r.dev_start.year}-{dev_end}, beats its random twin, {r.gate_positive_years}+ good years, "
            f"{r.validation_year} positive. Passed: {', '.join(passed) or 'none'}. A pass earns a paper forward test only."]  # fmt: skip
    return out


__all__ = [
    "STRATEGIES", "Verdict3", "insider_events", "insider_trades", "judge3", "lines3", "routine_insiders",
    "run_lab3", "tender_trades",
]  # fmt: skip
