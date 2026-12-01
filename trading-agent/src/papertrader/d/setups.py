"""System D's setups as code: the exact rules of docs/D_PLAYBOOK.md.

A detector reads the indicator frame (papertrader.d.features) and returns signals: a row
per bar where its rule holds, with the side, the stop, the target and how the trade is
managed. Only the first signal per setup, stock and day is kept (one attempt). A signal
at minute m uses bars up to m; the trade starts at m+1 (or rests as a stop order).
The backtest and, from phase D5, the live loop call the same functions.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import time

import polars as pl

from papertrader.d.features import minute_of

FLAT = minute_of(time(15, 58))  # 388: everything closed at this bar's close
NOON = minute_of(time(12, 0))  # 150
AFTERNOON = (minute_of(time(15, 0)), minute_of(time(15, 45)))  # 330-375

SIGNAL_SCHEMA = {
    "symbol": pl.String,
    "setup": pl.String,
    "m": pl.Int64,  # the bar the signal is known at
    "side": pl.Int8,  # 1 long, -1 short
    "entry": pl.String,  # next (the next bar's open) | stop (a resting stop order at `level`)
    "level": pl.Float64,
    "stop": pl.Float64,
    "target": pl.Float64,  # a price target, or
    "target_r": pl.Float64,  # a target in R from the actual entry
    "profile": pl.String,  # EOD | PRO | TARGET | TIMED | TRAIL | OVERNIGHT
    "end_m": pl.Int64,  # time stop (and, for stop orders, when they are cancelled)
    "ref": pl.Float64,  # the price when the signal came
    "stop_atr": pl.Float64,  # if set: the stop is this many ATRs from the actual entry
}

STOCK_SETUPS = (
    "orb5", "orb15", "orb30", "orb5_paper", "gap_go", "gap_fade", "first_pullback", "vwap_reclaim", "vwap_reject",
    "failed_breakout", "hod_momentum", "rs_leader", "snap_back", "nr7_orb", "earnings_drift",
)  # fmt: skip
NOISE_SETUPS = {"noise_spy": "SPY", "noise_qqq": "QQQ", "noise_gld": "GLD", "noise_btc": "BTC/USD"}


def empty() -> pl.DataFrame:
    return pl.DataFrame(schema=SIGNAL_SCHEMA)


def _emit(
    frame: pl.DataFrame,
    when: pl.Expr,
    setup: str,
    side: int,
    *,
    stop: pl.Expr,
    profile: str = "PRO",
    target: pl.Expr | None = None,
    target_r: float | None = None,
    end_m: int = FLAT,
    entry: str = "next",
    level: pl.Expr | None = None,
    stop_atr: float | None = None,
) -> pl.DataFrame:
    rows = frame.filter(when.fill_null(False))
    if rows.is_empty():
        return empty()
    return rows.select(
        "symbol",
        pl.lit(setup).alias("setup"),
        "m",
        pl.lit(side, dtype=pl.Int8).alias("side"),
        pl.lit(entry).alias("entry"),
        (level if level is not None else pl.lit(None, dtype=pl.Float64)).alias("level"),
        stop.cast(pl.Float64).alias("stop"),
        (target if target is not None else pl.lit(None, dtype=pl.Float64))
        .cast(pl.Float64)
        .alias("target"),
        pl.lit(target_r, dtype=pl.Float64).alias("target_r"),
        pl.lit(profile).alias("profile"),
        pl.lit(end_m, dtype=pl.Int64).alias("end_m"),
        pl.col("close").alias("ref"),
        pl.lit(stop_atr, dtype=pl.Float64).alias("stop_atr"),
    )


def first_signals(signals: pl.DataFrame) -> pl.DataFrame:
    """One attempt per setup, stock and day: the earliest signal, with a sane stop."""
    if signals.is_empty():
        return empty()
    entry_price = pl.coalesce("level", "ref")
    sane = ((pl.col("side") == 1) & (pl.col("stop") < entry_price)) | (
        (pl.col("side") == -1) & (pl.col("stop") > entry_price)
    )
    return (
        signals.filter(sane.fill_null(False))
        .sort(["symbol", "setup", "m"])
        .group_by(["symbol", "setup"], maintain_order=True)
        .first()
        .select(list(SIGNAL_SCHEMA))
    )


def between(first: int, last: int) -> pl.Expr:
    return pl.col("m").is_between(first, last)


# --------------------------------------------------------------------------- stocks in play


def stock_signals(f: pl.DataFrame, setups: Collection[str] = STOCK_SETUPS) -> pl.DataFrame:
    """Every stock setup on the in-play stocks' frame (papertrader.d.features.frame_for_day)."""
    if f.is_empty():
        return empty()
    c, atr, vwap = pl.col("close"), pl.col("atr"), pl.col("vwap")
    out: list[pl.DataFrame] = []

    for n in (5, 15, 30):  # 1. opening-range breakout (stop orders, 10% of ATR stop, out at 15:58)
        name = f"orb{n}"
        if name not in setups:
            continue
        at_range_end = pl.col("m") >= n - 1
        hi, lo, last = pl.col(f"or{n}_high"), pl.col(f"or{n}_low"), pl.col(f"or{n}_close")
        up, down = last > pl.col("day_open"), last < pl.col("day_open")
        out += [
            _emit(f, at_range_end & up, name, 1, entry="stop", level=hi, stop=hi - 0.1 * atr, profile="EOD", end_m=NOON),
            _emit(f, at_range_end & down, name, -1, entry="stop", level=lo, stop=lo + 0.1 * atr, profile="EOD", end_m=NOON),
        ]  # fmt: skip

    if "orb5_paper" in setups:  # 1b. as published: the first 5-minute candle's way, at 09:35's open
        first = pl.col("m") == 4
        up, down = (
            pl.col("or5_close") > pl.col("day_open"),
            pl.col("or5_close") < pl.col("day_open"),
        )
        out += [
            _emit(f, first & up, "orb5_paper", 1, stop=c - 0.1 * atr, stop_atr=0.1, profile="EOD"),
            _emit(
                f, first & down, "orb5_paper", -1, stop=c + 0.1 * atr, stop_atr=0.1, profile="EOD"
            ),
        ]

    if "gap_go" in setups:  # 2. a news gap that holds its pre-market high and opening range
        top = pl.max_horizontal(
            pl.col("pre_high").fill_null(pl.col("or5_high")), pl.col("or5_high")
        )
        bottom = pl.min_horizontal(
            pl.col("pre_low").fill_null(pl.col("or5_low")), pl.col("or5_low")
        )
        window = between(5, 60) & pl.col("news_pre")
        out += [
            _emit(f, window & (pl.col("gap") >= 0.03) & (c > top) & (c > vwap) & (c - pl.col("or5_low") <= atr),
                  "gap_go", 1, stop=pl.col("or5_low") - 0.01, target_r=2.0, end_m=NOON),
            _emit(f, window & (pl.col("gap") <= -0.03) & (c < bottom) & (c < vwap) & (pl.col("or5_high") - c <= atr),
                  "gap_go", -1, stop=pl.col("or5_high") + 0.01, target_r=2.0, end_m=NOON),
        ]  # fmt: skip

    if "gap_fade" in setups:  # 3. a gap without news fades toward yesterday's close
        half = pl.col("day_open") - 0.5 * (pl.col("day_open") - pl.col("prev_close"))
        window = between(15, 90) & pl.col("news_known") & ~pl.col("news_pre")
        out += [
            _emit(f, window & (pl.col("gap") >= 0.03) & (c < pl.col("or15_low")) & (c < vwap),
                  "gap_fade", -1, stop=pl.col("or15_high") + 0.01, target=half, end_m=NOON),
            _emit(f, window & (pl.col("gap") <= -0.03) & (c > pl.col("or15_high")) & (c > vwap),
                  "gap_fade", 1, stop=pl.col("or15_low") - 0.01, target=half, end_m=NOON),
        ]  # fmt: skip

    if "first_pullback" in setups:  # 4. the first pullback after an opening drive
        window = between(15, 150)
        long = (
            window & (pl.col("hod") - pl.col("day_open") >= 0.5 * atr) & (pl.col("dip_since_hod") <= 0.1 * atr)
            & (pl.col("below_since_hod") == 0) & (c > pl.col("prev_bar_high")) & (pl.col("high") < pl.col("hod"))
        )  # fmt: skip
        short = (
            window & (pl.col("day_open") - pl.col("lod") >= 0.5 * atr) & (pl.col("rip_since_lod") <= 0.1 * atr)
            & (pl.col("above_since_lod") == 0) & (c < pl.col("prev_bar_low")) & (pl.col("low") > pl.col("lod"))
        )  # fmt: skip
        out += [
            _emit(f, long, "first_pullback", 1, stop=pl.col("low_since_hod") - 0.01, target_r=2.0),
            _emit(
                f, short, "first_pullback", -1, stop=pl.col("high_since_lod") + 0.01, target_r=2.0
            ),
        ]

    volume_up = pl.col("volume") >= 1.5 * pl.col("vol_prev15")
    if "vwap_reclaim" in setups:  # 5. VWAP won back after 15 bars below it
        when = (pl.col("m") >= 30) & (pl.col("below15") == 15) & (c > vwap) & volume_up
        out.append(
            _emit(f, when, "vwap_reclaim", 1, stop=pl.col("low_prev15") - 0.01, target_r=2.0)
        )
    if "vwap_reject" in setups:  # 5b. the mirror: VWAP lost after 15 bars above it
        when = (pl.col("m") >= 30) & (pl.col("above15") == 15) & (c < vwap) & volume_up
        out.append(
            _emit(f, when, "vwap_reject", -1, stop=pl.col("high_prev15") + 0.01, target_r=2.0)
        )

    if "failed_breakout" in setups:  # 6. a break of yesterday's high or low that fails
        window = between(30, 150)
        out += [
            _emit(f, window & (pl.col("high_prev10") >= pl.col("prev_high") + 0.1 * atr) & (c < pl.col("prev_high")),
                  "failed_breakout", -1, stop=pl.col("high_last10") + 0.01, target_r=2.0),
            _emit(f, window & (pl.col("low_prev10") <= pl.col("prev_low") - 0.1 * atr) & (c > pl.col("prev_low")),
                  "failed_breakout", 1, stop=pl.col("low_last10") - 0.01, target_r=2.0),
        ]  # fmt: skip

    if "hod_momentum" in setups:  # 7. a new high of the day on heavy volume (long only)
        bar_range = pl.col("high") - pl.col("low")
        strong = (c - pl.col("low")) >= 0.75 * bar_range
        when = (
            (between(30, 150) | between(*AFTERNOON)) & (pl.col("high") > pl.col("prev_hod")) & strong
            & (pl.col("volume") >= 2 * pl.col("vol_avg")) & (c > vwap) & (bar_range > 0)
        )  # fmt: skip
        out.append(
            _emit(f, when, "hod_momentum", 1, stop=pl.col("low_prev10") - 0.01, target_r=2.0)
        )

    if "rs_leader" in setups:  # 8. strong stock, weak market: long when the market bounces
        when = (
            between(30, 150) & (pl.col("spy_ret") <= -0.004) & (c / pl.col("day_open") - 1 >= 0.01)
            & (c > vwap) & pl.col("spy_bounce").fill_null(False)
        )  # fmt: skip
        out.append(_emit(f, when, "rs_leader", 1, stop=vwap - 0.1 * atr, target_r=2.0))

    if "snap_back" in setups:  # 9. overstretched without news: back toward VWAP
        window = (
            (between(30, 150) | between(*AFTERNOON)) & pl.col("news_known") & ~pl.col("news_seen")
        )
        stretch = (pl.col("prev_bar_close") - vwap) / atr
        out += [
            _emit(f, window & (stretch >= 0.75) & (c < pl.col("open")) & (c < pl.col("prev_bar_low")),
                  "snap_back", -1, stop=pl.col("hod") + 0.01, target=vwap, profile="TARGET"),
            _emit(f, window & (stretch <= -0.75) & (c > pl.col("open")) & (c > pl.col("prev_bar_high")),
                  "snap_back", 1, stop=pl.col("lod") - 0.01, target=vwap, profile="TARGET"),
        ]  # fmt: skip

    if (
        "nr7_orb" in setups
    ):  # 10. after a narrow or inside day: the first break of the 15-minute range
        window = between(15, 150) & (pl.col("nr7") | pl.col("inside"))
        out += [
            _emit(f, window & (c > pl.col("or15_high")), "nr7_orb", 1, stop=pl.col("or15_low") - 0.01, target_r=2.0),
            _emit(f, window & (c < pl.col("or15_low")), "nr7_orb", -1, stop=pl.col("or15_high") + 0.01, target_r=2.0),
        ]  # fmt: skip

    if "earnings_drift" in setups:  # 11. an earnings gap that holds: ride it to the close
        window = between(15, 120) & pl.col("earnings_pre")
        out += [
            _emit(f, window & (pl.col("gap") >= 0.04) & (c > pl.col("or15_high")) & (c > vwap),
                  "earnings_drift", 1, stop=pl.col("or15_low") - 0.01, profile="EOD"),
            _emit(f, window & (pl.col("gap") <= -0.04) & (c < pl.col("or15_low")) & (c < vwap),
                  "earnings_drift", -1, stop=pl.col("or15_high") + 0.01, profile="EOD"),
        ]  # fmt: skip

    frames = [x for x in out if not x.is_empty()]
    return first_signals(pl.concat(frames)) if frames else empty()


# --------------------------------------------------------------------------- the market and gold


def noise_bounds(
    frame: pl.DataFrame, sigma: Sequence[float | None], prev_close: float
) -> pl.DataFrame:
    """Add the noise area (Zarattini, Aziz, Barbon 2024) and the trail lines to one symbol's
    session: sigma[m] is the average move from the open at minute m over the days before."""
    day_open = float(frame.sort("m")["open"][0])
    upper_base, lower_base = max(day_open, prev_close), min(day_open, prev_close)
    sig = pl.Series("sigma", list(sigma), dtype=pl.Float64)
    table = pl.DataFrame({"m": list(range(len(sigma))), "sigma": sig})
    out = frame.join(table, on="m", how="left").with_columns(
        (upper_base * (1 + pl.col("sigma"))).alias("upper"),
        (lower_base * (1 - pl.col("sigma"))).alias("lower"),
    )
    return out.with_columns(
        pl.max_horizontal("upper", "vwap").alias("trail_long"),
        pl.min_horizontal("lower", "vwap").alias("trail_short"),
    )


def noise_signals(frame: pl.DataFrame, setup: str, windows_only: bool = False) -> pl.DataFrame:
    """Every 30 minutes from 10:00: above the noise area buy, below it sell (first one)."""
    if frame.is_empty() or "upper" not in frame.columns:
        return empty()
    checks = (pl.col("m") % 30 == 29) & (pl.col("m") >= 29) & (pl.col("m") <= 359)
    if windows_only:
        checks = checks & (between(29, 149) | between(329, 359))
    c = pl.col("close")
    signals = pl.concat([
        _emit(frame, checks & (c > pl.col("upper")), setup, 1, stop=pl.col("trail_long"), profile="TRAIL"),
        _emit(frame, checks & (c < pl.col("lower")), setup, -1, stop=pl.col("trail_short"), profile="TRAIL"),
    ])  # fmt: skip
    return first_signals(signals)


def last_half_signals(spy: pl.DataFrame, prev_close: float, atr: float) -> pl.DataFrame:
    """At 15:30, SPY in the direction of its first half hour (yesterday's close to 10:00);
    `last_half_big` only when SPY has moved 1% or more by then."""
    if spy.is_empty() or not prev_close or not atr:
        return empty()
    by_m = dict(zip(spy["m"].to_list(), spy["close"].to_list(), strict=False))
    first, late = by_m.get(29), by_m.get(359)
    if first is None or late is None or first == prev_close:
        return empty()
    side = 1 if first > prev_close else -1
    out = []
    row = spy.filter(pl.col("m") == 359)
    stop = pl.col("close") - side * 0.25 * atr
    out.append(_emit(row, pl.lit(True), "last_half", side, stop=stop, profile="TIMED"))
    if abs(late / prev_close - 1) >= 0.01:
        out.append(_emit(row, pl.lit(True), "last_half_big", side, stop=stop, profile="TIMED"))
    return first_signals(pl.concat(out))


def overnight_signals(f: pl.DataFrame, count: int = 3) -> pl.DataFrame:
    """At 15:54's close: the in-play stocks up most from the open, within 1% of their high.
    Sold at the next day's open; R is one ATR."""
    if f.is_empty():
        return empty()
    late = f.filter((pl.col("m") == 384) & (pl.col("close") >= 0.99 * pl.col("hod")))
    if late.is_empty():
        return empty()
    late = late.with_columns((pl.col("close") / pl.col("day_open") - 1).alias("up"))
    best = late.filter(pl.col("up") > 0).sort("up", descending=True).head(count)
    return first_signals(_emit(best, pl.lit(True), "overnight", 1, stop=pl.col("close") - pl.col("atr"),
                               profile="OVERNIGHT"))  # fmt: skip
