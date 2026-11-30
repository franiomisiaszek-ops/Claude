"""Bad ticks: flag them using only earlier bars, so a backtest sees what live trading would.

A bar is flagged `suspect` when its prices are impossible (zero, negative, high below
low) or when its high or low spikes far from the recent closes while its own close
stays near them: the classic single bad print. Real gaps move the close too, so they
are not flagged. Nothing is deleted; research decides what to do with flagged bars.
"""

from __future__ import annotations

import polars as pl

SPIKE = 0.15  # a high or low 15% away from the recent closes ...
CLOSE_NEAR = 0.05  # ... while the bar's own close is within 5% of them
WINDOW = 15  # recent closes: the previous 15 bars of the same stock


def flag_suspect(bars: pl.DataFrame) -> pl.DataFrame:
    """Set `suspect` on minute bars (sorted by symbol and time inside)."""
    if bars.is_empty():
        return bars
    ordered = bars.sort(["symbol", "ts"])
    recent = (
        pl.col("close").shift(1).rolling_median(window_size=WINDOW, min_samples=3).over("symbol")
    )
    impossible = (
        (pl.col("low") <= 0)
        | (pl.col("high") < pl.col("low"))
        | (pl.col("high") < pl.max_horizontal("open", "close"))
        | (pl.col("low") > pl.min_horizontal("open", "close"))
    )
    spike = (
        ((pl.col("high") > recent * (1 + SPIKE)) | (pl.col("low") < recent * (1 - SPIKE)))
        & ((pl.col("close") / recent - 1).abs() < CLOSE_NEAR)
    ).fill_null(False)
    return ordered.with_columns((pl.col("suspect") | impossible | spike).alias("suspect"))
