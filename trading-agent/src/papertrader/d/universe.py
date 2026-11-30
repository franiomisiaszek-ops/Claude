"""Which stocks D looks at on a day, using only what was known by then (point-in-time).

Prices are the ones that traded (not split-adjusted): a stock that later did a 1-for-10
reverse split really was a $1 stock back then, and must not pass a $5 filter. Across
days, the `split` column of the daily bars (papertrader.d.history) turns raw prices
into comparable ones, so a split is never mistaken for a gap or a crash.
"""

from __future__ import annotations

from datetime import date

import polars as pl

from papertrader.config import DeskUniverse

FEATURE_SCHEMA = {
    "symbol": pl.String,
    "day": pl.Date,
    "open": pl.Float64,  # today's open: known at 09:30
    "prev_day": pl.Date,
    "prev_close": pl.Float64,  # as it traded
    "adv": pl.Float64,  # average dollar volume of the previous adv_days days
    "days": pl.Int64,  # how many of those days the stock traded
    "gap": pl.Float64,  # today's open vs the previous close, splits accounted for
}
UNIVERSE_SCHEMA = {
    **FEATURE_SCHEMA,
    "kind": pl.String,
    "scan": pl.Boolean,  # looked at for stocks in play
    "trade": pl.Boolean,  # liquid enough to trade normally
}


def daily_features(daily: pl.DataFrame, adv_days: int) -> pl.DataFrame:
    """For every stock and day: what was known about it at that day's open.

    Everything comes from the days before, except the day's own open (known at 09:30).
    """
    if daily.is_empty():
        return pl.DataFrame(schema=FEATURE_SCHEMA)
    by_stock = daily.sort(["symbol", "day"])
    prev = pl.col("close").shift(1).over("symbol")
    dollars = (pl.col("close") * pl.col("volume")).shift(1)
    return by_stock.with_columns(
        pl.col("day").shift(1).over("symbol").alias("prev_day"),
        prev.alias("prev_close"),
        dollars.rolling_mean(window_size=adv_days, min_samples=1).over("symbol").alias("adv"),
        pl.col("close")
        .is_not_null()
        .cast(pl.Int64)
        .shift(1)
        .rolling_sum(window_size=adv_days, min_samples=1)
        .over("symbol")
        .fill_null(0)
        .alias("days"),
        (pl.col("open") * pl.col("split") / prev - 1).alias("gap"),
    ).select(list(FEATURE_SCHEMA))


def universe_on(
    day: date,
    previous_day: date,
    features: pl.DataFrame,
    symbols: pl.DataFrame,
    cfg: DeskUniverse,
    fixed: tuple[str, ...] = (),
) -> pl.DataFrame:
    """The stocks to look at on `day`.

    `previous_day`: the trading day before `day`. A stock that did not trade then (halted,
    suspended, not listed yet) is left out. The fixed symbols (SPY, GLD, ...) are always in
    when they traded the day before.
    """
    today = features.filter(pl.col("day") == day)
    if today.is_empty():
        return pl.DataFrame(schema=UNIVERSE_SCHEMA)
    kinds = symbols.select("symbol", "kind", "exchange")
    merged = today.join(kinds, on="symbol", how="left").with_columns(
        pl.col("kind").fill_null("stock"), pl.col("exchange").fill_null("")
    )
    traded_before = pl.col("prev_day") == previous_day
    listed = (
        traded_before
        & (pl.col("days") >= max(1, cfg.adv_days // 2))
        & pl.col("exchange").is_in(list(cfg.exchanges))
        & pl.col("kind").is_in(list(cfg.kinds))
        & (pl.col("prev_close") >= cfg.min_price)
    )
    is_fixed = pl.col("symbol").is_in(list(fixed)) & traded_before
    return (
        merged.with_columns(
            (is_fixed | (listed & (pl.col("adv") >= cfg.scan_dollar_volume))).alias("scan"),
            (is_fixed | (listed & (pl.col("adv") >= cfg.min_dollar_volume))).alias("trade"),
        )
        .filter(pl.col("scan"))
        .select(list(UNIVERSE_SCHEMA))
        .sort("symbol")
    )


def split_ratios(raw: pl.DataFrame, adjusted: pl.DataFrame) -> pl.DataFrame:
    """Add `split` to raw daily bars: the split between the previous bar and this one.

    Both inputs must come from the same download (the same adjustment basis). A 1-for-10
    reverse split gives 0.1, a 4-for-1 split gives 4; 1.0 otherwise. Multiply a raw open
    by it to compare with the previous raw close.
    """
    if raw.is_empty():
        return raw.with_columns(pl.lit(1.0).alias("split"))
    basis = adjusted.select("symbol", "day", pl.col("close").alias("adj_close"))
    joined = raw.join(basis, on=["symbol", "day"], how="left").sort(["symbol", "day"])
    factor = pl.col("close") / pl.col("adj_close")
    ratio = (factor.shift(1).over("symbol") / factor).fill_null(1.0).fill_nan(1.0)
    return joined.with_columns(
        pl.when((ratio - 1).abs() < 1e-3).then(1.0).otherwise(ratio.round(6)).alias("split")
    ).drop("adj_close")
