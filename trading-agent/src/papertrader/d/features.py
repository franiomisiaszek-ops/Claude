"""What is known about each stock at each minute: the inputs of D's setups.

Everything here is causal: a value at minute m uses only bars up to and including m (and
daily facts known at the open). The same functions feed the backtest and, from phase D5,
the live loop, which calls them on the bars so far. A test checks that cutting the day
short never changes an earlier value (tests/d/test_setups.py).
"""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from datetime import UTC, date, datetime, time
from typing import Any

import polars as pl

from papertrader.config import DeskResearch
from papertrader.ingest.timeutil import NEW_YORK, at_new_york

SESSION_MINUTES = 390
OPENING_RANGES = (5, 15, 30)
EARNINGS = re.compile(
    r"\b(earnings|eps|results|quarter|q[1-4]|revenue|guidance|outlook|beats?|miss(es)?|tops)\b",
    re.IGNORECASE,
)


def utc(moment: datetime) -> datetime:
    return moment.astimezone(UTC)


# --------------------------------------------------------------------------- daily context


def daily_context(daily: pl.DataFrame, atr_days: int = 14, adv_days: int = 20) -> pl.DataFrame:
    """Per stock and day, what is known at that day's open, on that day's terms.

    `split` links a bar to the one before, so yesterday's prices are put on today's terms
    without using any later split (later splits would leak the future into dollar levels).
    """
    if daily.is_empty():
        return pl.DataFrame()
    s = pl.col("split")
    prev_close = pl.col("close").shift(1) / s
    tr = pl.max_horizontal("high", prev_close) - pl.min_horizontal("low", prev_close)
    by = daily.sort(["symbol", "day"])
    out = by.with_columns(
        prev_close.over("symbol").alias("prev_close"),
        (pl.col("high").shift(1) / s).over("symbol").alias("prev_high"),
        (pl.col("low").shift(1) / s).over("symbol").alias("prev_low"),
        pl.col("day").shift(1).over("symbol").alias("prev_day"),
        (tr / pl.col("close")).over("symbol").alias("tr_pct"),
        ((pl.col("high") - pl.col("low")) / pl.col("close")).alias("range_pct"),
        (pl.col("close") * pl.col("volume")).shift(1).rolling_mean(adv_days, min_samples=1).over("symbol").alias("adv"),
    )  # fmt: skip
    out = out.with_columns(
        pl.col("tr_pct").shift(1).rolling_mean(atr_days, min_samples=max(2, atr_days // 2)).over("symbol").alias("atr_pct"),
        (pl.col("range_pct").shift(1) <= pl.col("range_pct").shift(1).rolling_min(7, min_samples=7))
        .over("symbol").fill_null(False).alias("nr7"),
        ((pl.col("high").shift(1) <= pl.col("high").shift(2) / pl.col("split").shift(1))
         & (pl.col("low").shift(1) >= pl.col("low").shift(2) / pl.col("split").shift(1)))
        .over("symbol").fill_null(False).alias("inside"),
    )  # fmt: skip
    return out.with_columns(
        (pl.col("atr_pct") * pl.col("prev_close")).alias("atr"),
        (pl.col("open") / pl.col("prev_close") - 1).alias("gap"),
    ).select(
        "symbol", "day", "open", "prev_day", "prev_close", "prev_high", "prev_low", "atr", "atr_pct",
        "adv", "gap", "nr7", "inside",
    )  # fmt: skip


def next_opens(daily: pl.DataFrame) -> pl.DataFrame:
    """The next trading day's open on today's terms. An OUTCOME (for the overnight sleeve's
    exit), never an input to a decision."""
    by = daily.sort(["symbol", "day"])
    return by.with_columns(
        (pl.col("open").shift(-1) * pl.col("split").shift(-1)).over("symbol").alias("next_open")
    ).select("symbol", "day", "next_open")


# --------------------------------------------------------------------------- stocks in play


def first_five_dollars(bars: pl.DataFrame, day: date) -> pl.DataFrame:
    """Dollars traded in the first 5 minutes of the session, per stock."""
    opens = utc(at_new_york(day, time(9, 30)))
    five = utc(at_new_york(day, time(9, 35)))
    return (
        bars.filter((pl.col("ts") >= opens) & (pl.col("ts") < five))
        .group_by("symbol")
        .agg((pl.col("close") * pl.col("volume")).sum().alias("dv5"))
    )


def stocks_in_play(
    today: pl.DataFrame,
    history: Sequence[pl.DataFrame],
    context: pl.DataFrame,
    kinds: pl.DataFrame,
    cfg: DeskResearch,
) -> pl.DataFrame:
    """The day's stocks in play at 09:35: top N by relative volume (first-5-minute dollars
    vs the same minutes of the days before), at $5+, ATR $0.50+, relative volume 1+.

    Empty while fewer than 5 earlier days are known (the start of the history).
    """
    past = [h for h in history if not h.is_empty()][-cfg.rvol_days :]
    if len(past) < 5 or today.is_empty():
        return pl.DataFrame(schema={"symbol": pl.String, "rvol": pl.Float64})
    base = pl.concat(past).group_by("symbol").agg(pl.col("dv5").mean().alias("base"))
    stocks = kinds.filter(pl.col("kind") == "stock").select("symbol")
    return (
        today.join(base, on="symbol")
        .join(context.select("symbol", "prev_close", "atr"), on="symbol")
        .join(stocks, on="symbol")
        .with_columns((pl.col("dv5") / pl.col("base")).alias("rvol"))
        .filter(
            (pl.col("base") > 0)
            & (pl.col("prev_close") >= cfg.min_price)
            & (pl.col("atr") >= cfg.min_atr_usd)
            & (pl.col("rvol") >= cfg.min_rvol)
        )
        .sort(["rvol", "symbol"], descending=[True, False])
        .head(cfg.in_play)
        .select("symbol", "rvol")
    )


def news_flags(news: pl.DataFrame, day: date) -> pl.DataFrame:
    """Per stock: was there news before the open, earnings news before the open, and when
    the first headline came (setups only use news from before their signal)."""
    schema: dict[str, Any] = {"symbol": pl.String, "news_pre": pl.Boolean, "earnings_pre": pl.Boolean,
                              "first_news": pl.Datetime("us", "UTC")}  # fmt: skip
    if news.is_empty():
        return pl.DataFrame(schema=schema)
    opens = utc(at_new_york(day, time(9, 30)))
    return news.group_by("symbol").agg(
        (pl.col("created_at") < opens).any().alias("news_pre"),
        ((pl.col("created_at") < opens) & pl.col("headline").str.contains(EARNINGS.pattern, literal=False))
        .any().alias("earnings_pre"),
        pl.col("created_at").min().alias("first_news"),
    ).select(list(schema))  # fmt: skip


# --------------------------------------------------------------------------- one day's minutes


def session(bars: pl.DataFrame, day: date, closes: datetime | None = None) -> pl.DataFrame:
    """Regular-session bars (09:30 to the close, 16:00 or 13:00 on half days) with `m`,
    the minutes since 09:30. Bars flagged as bad ticks are left out."""
    opens = utc(at_new_york(day, time(9, 30)))
    closes = utc(closes) if closes is not None else utc(at_new_york(day, time(16, 0)))
    if "suspect" in bars.columns:
        bars = bars.filter(~pl.col("suspect").fill_null(False))
    return (
        bars.filter((pl.col("ts") >= opens) & (pl.col("ts") < closes))
        .with_columns(((pl.col("ts") - opens).dt.total_minutes()).cast(pl.Int64).alias("m"))
        .sort(["symbol", "ts"])
    )


def premarket(bars: pl.DataFrame, day: date) -> pl.DataFrame:
    """Pre-market high and low (04:00-09:30), known at the open."""
    opens = utc(at_new_york(day, time(9, 30)))
    return (
        bars.filter(pl.col("ts") < opens)
        .group_by("symbol")
        .agg(pl.col("high").max().alias("pre_high"), pl.col("low").min().alias("pre_low"))
    )


def indicators(minutes: pl.DataFrame) -> pl.DataFrame:
    """The intraday indicators of every stock, per bar, from that bar and the ones before."""
    if minutes.is_empty():
        return minutes
    tp = (pl.col("high") + pl.col("low") + pl.col("close")) / 3
    first = pl.col("m") == pl.col("m").min().over("symbol")
    out = minutes.sort(["symbol", "ts"]).with_columns(
        pl.col("open").filter(first).first().over("symbol").alias("day_open"),
        ((tp * pl.col("volume")).cum_sum() / pl.col("volume").cum_sum()).over("symbol").alias("vwap"),
        pl.col("high").cum_max().over("symbol").alias("hod"),
        pl.col("low").cum_min().over("symbol").alias("lod"),
        pl.col("close").ewm_mean(span=20, adjust=False).over("symbol").alias("ema20"),
        (pl.col("volume").cum_sum() / pl.int_range(1, pl.len() + 1)).over("symbol").alias("vol_avg"),
        pl.col("volume").shift(1).rolling_mean(15, min_samples=15).over("symbol").alias("vol_prev15"),
        pl.col("low").shift(1).rolling_min(15, min_samples=15).over("symbol").alias("low_prev15"),
        pl.col("high").shift(1).rolling_max(15, min_samples=15).over("symbol").alias("high_prev15"),
        pl.col("high").shift(1).rolling_max(10, min_samples=1).over("symbol").alias("high_prev10"),
        pl.col("low").shift(1).rolling_min(10, min_samples=1).over("symbol").alias("low_prev10"),
        pl.col("high").rolling_max(10, min_samples=1).over("symbol").alias("high_last10"),
        pl.col("low").rolling_min(10, min_samples=1).over("symbol").alias("low_last10"),
        pl.col("high").shift(1).over("symbol").alias("prev_bar_high"),
        pl.col("low").shift(1).over("symbol").alias("prev_bar_low"),
        pl.col("close").shift(1).over("symbol").alias("prev_bar_close"),
    )  # fmt: skip
    out = out.with_columns(
        pl.col("hod").shift(1).over("symbol").alias("prev_hod"),
        (pl.col("close") < pl.col("vwap")).cast(pl.Int64).shift(1).rolling_sum(15, min_samples=15)
        .over("symbol").alias("below15"),
        (pl.col("close") > pl.col("vwap")).cast(pl.Int64).shift(1).rolling_sum(15, min_samples=15)
        .over("symbol").alias("above15"),
    )  # fmt: skip
    # The opening ranges: known once their minutes are over, and only then.
    for n in OPENING_RANGES:
        inside = pl.col("m") < n
        done = pl.col("m") >= n - 1  # known when the range's last bar closes
        out = out.with_columns(
            pl.when(done).then(pl.col("high").filter(inside).max().over("symbol")).alias(f"or{n}_high"),
            pl.when(done).then(pl.col("low").filter(inside).min().over("symbol")).alias(f"or{n}_low"),
            pl.when(done).then(pl.col("close").filter(inside).last().over("symbol")).alias(f"or{n}_close"),
        )  # fmt: skip
    # Since the latest high of the day: the lowest low and whether it held VWAP.
    segment = (pl.col("high") >= pl.col("hod")).cast(pl.Int64).cum_sum().over("symbol")
    out = out.with_columns(segment.alias("hod_seg"))
    out = out.with_columns(
        pl.col("low").cum_min().over(["symbol", "hod_seg"]).alias("low_since_hod"),
        (pl.col("close") < pl.col("vwap")).cast(pl.Int64).cum_sum().over(["symbol", "hod_seg"]).alias("below_since_hod"),
        (pl.col("low") - pl.max_horizontal("vwap", "ema20")).cum_min().over(["symbol", "hod_seg"]).alias("dip_since_hod"),
    )  # fmt: skip
    segment_low = (pl.col("low") <= pl.col("lod")).cast(pl.Int64).cum_sum().over("symbol")
    out = out.with_columns(segment_low.alias("lod_seg"))
    return out.with_columns(
        pl.col("high").cum_max().over(["symbol", "lod_seg"]).alias("high_since_lod"),
        (pl.col("close") > pl.col("vwap")).cast(pl.Int64).cum_sum().over(["symbol", "lod_seg"]).alias("above_since_lod"),
        (pl.min_horizontal("vwap", "ema20") - pl.col("high")).cum_min().over(["symbol", "lod_seg"]).alias("rip_since_lod"),
    ).drop("hod_seg", "lod_seg")  # fmt: skip


def market(spy: pl.DataFrame) -> pl.DataFrame:
    """SPY's state per minute, for setups that look at the market."""
    if spy.is_empty():
        return pl.DataFrame(schema={"m": pl.Int64, "spy_ret": pl.Float64, "spy_bounce": pl.Boolean})
    s = spy.sort("ts")
    day_open = s["open"][0]
    return s.select(
        "m",
        (pl.col("close") / day_open - 1).alias("spy_ret"),
        (pl.col("close") > pl.col("high").shift(1).rolling_max(5, min_samples=5)).fill_null(False).alias("spy_bounce"),
    )  # fmt: skip


def frame_for_day(
    minutes: pl.DataFrame,
    pre: pl.DataFrame,
    context: pl.DataFrame,
    news: pl.DataFrame,
    spy: pl.DataFrame,
    *,
    known: Collection[str] | None = None,
) -> pl.DataFrame:
    """The in-play stocks' indicators with the day's facts joined: what the setups read.

    `known`: the stocks whose news is known (None: all of them). For the others "no news"
    only means "not known", so the setups that need a quiet stock leave them alone."""
    if minutes.is_empty():
        return minutes
    frame = indicators(minutes)
    facts = context.select(
        "symbol", "prev_close", "prev_high", "prev_low", "atr", "gap", "nr7", "inside"
    )
    frame = (
        frame.join(facts, on="symbol", how="left")
        .join(pre, on="symbol", how="left")
        .join(news, on="symbol", how="left")
        .join(market(spy), on="m", how="left")
    )
    return frame.with_columns(
        pl.col("news_pre").fill_null(False),
        pl.col("earnings_pre").fill_null(False),
        (pl.col("first_news").is_not_null() & (pl.col("first_news") <= pl.col("ts"))).alias(
            "news_seen"
        ),
        (pl.lit(True) if known is None else pl.col("symbol").is_in(list(known))).alias(
            "news_known"
        ),
    ).sort(["symbol", "ts"])


def ny_time(m: int) -> time:
    minutes = 9 * 60 + 30 + m
    return time(minutes // 60, minutes % 60)


def minute_of(moment: time) -> int:
    return moment.hour * 60 + moment.minute - (9 * 60 + 30)


__all__ = [
    "NEW_YORK", "SESSION_MINUTES", "daily_context", "first_five_dollars", "frame_for_day", "indicators",
    "market", "minute_of", "news_flags", "next_opens", "ny_time", "premarket", "session", "stocks_in_play",
]  # fmt: skip
