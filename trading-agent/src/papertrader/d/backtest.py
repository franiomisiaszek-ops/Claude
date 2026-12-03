"""System D's backtester: the playbook's setups, day by day, on the minute history.

Each trading day it does what the live desk will do (phase D5), with the same code:
picks the stocks in play at 09:35, computes the indicators bar by bar, runs the setups
(papertrader.d.setups) and plays every signal on the bars (papertrader.d.exits), paying
spreads, slippage and fees. Next to each signal it plays:

* a random twin: the same stock, day, direction, risk and exits, entered at a random
  minute of the setup's window (seeded, so runs repeat exactly);
* late entries: the same trade entered 1, 3, 5 and 10 minutes after the signal, as when
  a person copies an alert by hand (edge decay).

Dates from desk.research.holdout_start on are sealed: the backtester refuses them.
Years run in parallel (each with a warm-up of earlier days for its averages).
"""

from __future__ import annotations

import itertools
import logging
import multiprocessing
import random
import time as clock
from collections import deque
from collections.abc import Callable, Collection, Sequence
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl

from papertrader.config import DeskConfig, DeskResearch
from papertrader.d import setups as S
from papertrader.d.costs import worth_copying
from papertrader.d.exits import Bars, Plan, Trade, crypto_cost, simulate, stock_cost
from papertrader.d.features import (
    daily_context,
    first_five_dollars,
    frame_for_day,
    indicators,
    minute_of,
    news_flags,
    next_opens,
    premarket,
    session,
    stocks_in_play,
)
from papertrader.d.filings import SecNews
from papertrader.d.store import Store
from papertrader.ingest.timeutil import at_new_york

log = logging.getLogger(__name__)

NEWS_SETUPS = frozenset({"gap_go", "gap_fade", "snap_back", "earnings_drift"})
NOISE_SYMBOLS = {"noise_spy": "SPY", "noise_qqq": "QQQ", "noise_gld": "GLD"}
BTC = "BTC/USD"
WARM_UP = 20  # trading days before a period, for the averages (relative volume, noise area, ATR)
LAST_BAR = 389


def _span(*ranges: tuple[int, int]) -> tuple[int, ...]:
    return tuple(m for first, last in ranges for m in range(first, last + 1))


NOISE_CHECKS = tuple(range(29, 360, 30))
# Random twins: the minutes a setup's signal can come at (docs/D_PLAYBOOK.md).
RANDOM_MINUTES: dict[str, tuple[int, ...]] = {
    "orb5": _span((4, 148)), "orb15": _span((14, 148)), "orb30": _span((29, 148)), "orb5_paper": _span((4, 148)),
    "gap_go": _span((5, 60)), "gap_fade": _span((15, 90)), "first_pullback": _span((15, 150)),
    "vwap_reclaim": _span((30, 375)), "vwap_reject": _span((30, 375)), "failed_breakout": _span((30, 150)),
    "hod_momentum": _span((30, 150), (330, 375)), "rs_leader": _span((30, 150)),
    "snap_back": _span((30, 150), (330, 375)), "nr7_orb": _span((15, 150)), "earnings_drift": _span((15, 120)),
    "noise_spy": NOISE_CHECKS, "noise_qqq": NOISE_CHECKS, "noise_gld": NOISE_CHECKS,
    "noise_btc": (29, 59, 89, 119, 149, 329, 359),
}  # fmt: skip

TRADE_SCHEMA: dict[str, Any] = {
    "day": pl.Date,
    "year": pl.Int32,
    "setup": pl.String,
    "symbol": pl.String,
    "variant": pl.String,  # signal | worst (worst-case fills) | random | late1 | late3 | late5 | late10
    "side": pl.Int8,
    "signal_m": pl.Int64,
    "window": pl.String,  # trade (09:30-12:00, 15:00-16:00) | midday (only scored)
    "entry_m": pl.Int64,
    "entry": pl.Float64,
    "exit_m": pl.Int64,  # 390: the next day's open
    "exit": pl.Float64,
    "reason": pl.String,  # stop | breakeven | target | trail | time | next_open
    "label": pl.Int8,  # triple barrier: 1 target first, -1 stop first, else the sign at the time stop
    "risk": pl.Float64,  # R, dollars per share
    "r_gross": pl.Float64,
    "cost_r": pl.Float64,
    "r": pl.Float64,  # after costs
    "avanza_ok": pl.Boolean,  # cheap enough to copy by hand on Avanza (a long, in a stock)
}
DAY_SCHEMA: dict[str, Any] = {
    "day": pl.Date,
    "in_play": pl.Int64,
    "news": pl.Float64,  # share of the stocks in play whose news is known (SEC filings)
    "signals": pl.Int64,
}


class HoldoutError(ValueError):
    """The dates asked for reach into the sealed holdout."""


def check_period(start: date, end: date, cfg: DeskConfig) -> None:
    sealed = cfg.research.holdout_start
    if end >= sealed or start >= sealed:
        raise HoldoutError(
            f"{sealed} onward is the sealed holdout (docs/D_PLAYBOOK.md): it is opened once, "
            f"at the very end. Backtest up to {sealed - timedelta(days=1)} at most."
        )
    if start > end:
        raise ValueError(f"the start {start} is after the end {end}")


def trade_minutes(cfg: DeskConfig) -> list[tuple[int, int]]:
    return [(minute_of(a), minute_of(b)) for a, b in cfg.research.windows]


def window_of(signal_m: int, windows: Sequence[tuple[int, int]]) -> str:
    entry = signal_m + 1
    return "trade" if any(a <= entry < b for a, b in windows) else "midday"


def _positive(x: float | None) -> bool:
    return x is not None and x == x and x > 0  # not missing, not NaN


# --------------------------------------------------------------------------- the noise area


def moves_of(bars: pl.DataFrame) -> np.ndarray | None:
    """|price / open - 1| at each minute of a session (carried forward over gaps)."""
    if bars.is_empty():
        return None
    f = bars.sort("m").filter(pl.col("m").is_between(0, LAST_BAR))
    if f.is_empty():
        return None
    closes = np.full(LAST_BAR + 1, np.nan)
    closes[f["m"].to_numpy()] = f["close"].to_numpy()
    filled = np.where(np.isnan(closes), 0, np.arange(closes.size))
    np.maximum.accumulate(filled, out=filled)
    closes = closes[filled]
    return np.abs(closes / float(f["open"][0]) - 1)


def sigma_of(history: Sequence[np.ndarray], days: int) -> list[float | None] | None:
    if len(history) < days:
        return None
    mean = np.nanmean(np.stack(list(history)[-days:]), axis=0)
    return [None if np.isnan(x) else float(x) for x in mean]


# --------------------------------------------------------------------------- one day


@dataclass
class Memory:
    """What the desk remembers from earlier days."""

    dv5: deque[pl.DataFrame]
    moves: dict[str, deque[np.ndarray]] = field(default_factory=dict)
    btc_days: deque[tuple[float, float, float]] = field(default_factory=lambda: deque(maxlen=60))


@dataclass(frozen=True)
class Day:
    day: date
    close: datetime  # the session's close (13:00 on half days)


class Desk:
    """Walks the days in order and returns the trades of each (see the module doc)."""

    def __init__(self, store: Store, cfg: DeskConfig, kinds: pl.DataFrame, daily: pl.DataFrame,
                 setups: Collection[str] | None = None, sec: SecNews | None = None) -> None:  # fmt: skip
        self.store, self.cfg, self.r = store, cfg, cfg.research
        self.kinds = kinds
        # News before 2026 comes from SEC filings (Alpaca's headlines start in 2026).
        self.sec = sec
        self.setups = set(setups or self.r.setups)
        context = (
            daily_context(daily, self.r.atr_days, cfg.universe.adv_days)
            if not daily.is_empty()
            else pl.DataFrame()
        )
        self.context = context.partition_by("day", as_dict=True) if not context.is_empty() else {}
        nxt = next_opens(daily) if not daily.is_empty() else pl.DataFrame()
        self.next_open = {
            (s, d): o for s, d, o in nxt.drop_nulls("next_open").iter_rows()
        } if not nxt.is_empty() else {}  # fmt: skip
        self.memory = Memory(dv5=deque(maxlen=self.r.rvol_days))
        self.windows = trade_minutes(cfg)

    def _context(self, day: date) -> pl.DataFrame:
        frame = self.context.get((day,))
        return frame if frame is not None else pl.DataFrame(
            schema={"symbol": pl.String, "prev_close": pl.Float64, "prev_high": pl.Float64, "prev_low": pl.Float64,
                    "atr": pl.Float64, "gap": pl.Float64, "nr7": pl.Boolean, "inside": pl.Boolean, "adv": pl.Float64})  # fmt: skip

    def _read(self, dataset: str, day: date) -> pl.DataFrame | None:
        part = day.isoformat()
        return self.store.read(dataset, part) if self.store.exists(dataset, part) else None

    # ------------------------------------------------------------------ the day

    def step(self, d: Day, *, emit: bool) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        day = d.day
        if day >= self.r.holdout_start:
            raise HoldoutError(f"{day} is in the sealed holdout")
        opens = self._read("open", day)
        dv5 = first_five_dollars(opens, day) if opens is not None else pl.DataFrame(
            schema={"symbol": pl.String, "dv5": pl.Float64})  # fmt: skip
        full = self._read("full", day)
        crypto = self._read("crypto", day)
        rows: list[dict[str, Any]] = []
        info = None
        if emit:
            rows, info = self._trades(d, dv5, full, crypto)
        self._remember(d, dv5, full, crypto)
        return rows, info

    def _remember(self, d: Day, dv5: pl.DataFrame, full: pl.DataFrame | None,
                  crypto: pl.DataFrame | None) -> None:  # fmt: skip
        if not dv5.is_empty():
            self.memory.dv5.append(dv5)
        if full is not None:
            for symbol in NOISE_SYMBOLS.values():
                moves = moves_of(session(full.filter(pl.col("symbol") == symbol), d.day, d.close))
                if moves is not None:
                    self.memory.moves.setdefault(symbol, deque(maxlen=self.r.noise_days)).append(
                        moves
                    )
        if crypto is not None and not crypto.is_empty():
            good = crypto.filter(~pl.col("suspect").fill_null(False)).sort("ts")
            if not good.is_empty():
                self.memory.btc_days.append((float(good["high"].max()), float(good["low"].min()),  # type: ignore[arg-type]
                                             float(good["close"][-1])))  # fmt: skip
                moves = moves_of(session(good, d.day, d.close))
                if moves is not None:
                    self.memory.moves.setdefault(BTC, deque(maxlen=self.r.noise_days)).append(moves)

    def _btc_atr(self) -> tuple[float | None, float | None]:
        """Bitcoin's ATR (dollars) and yesterday's close, from the days before."""
        days = list(self.memory.btc_days)
        if len(days) < self.r.atr_days + 1:
            return None, None
        ranges = [
            (max(h, prev) - min(lo, prev)) / c
            for (_, _, prev), (h, lo, c) in itertools.pairwise(days)
        ][-self.r.atr_days :]
        last_close = days[-1][2]
        return float(np.mean(ranges)) * last_close, last_close

    def _trades(self, d: Day, dv5: pl.DataFrame, full: pl.DataFrame | None,
                crypto: pl.DataFrame | None) -> tuple[list[dict[str, Any]], dict[str, Any]]:  # fmt: skip
        day = d.day
        to_close = int((d.close - at_new_york(day, time(9, 30))).total_seconds() // 60)
        flat = min(S.FLAT, to_close - 2)  # 13:00 closes on half days
        ctx = self._context(day)
        rows: list[dict[str, Any]] = []
        known_share = 0.0
        in_play: list[str] = []
        signals = 0
        if full is not None and not ctx.is_empty():
            fixed = set(self.cfg.data.fixed)
            have = set(full["symbol"].unique().to_list()) - fixed
            today = dv5.filter(pl.col("symbol").is_in(list(have)))
            chosen = stocks_in_play(today, list(self.memory.dv5), ctx, self.kinds, self.r)
            in_play = chosen["symbol"].to_list()
            names = ctx["symbol"].to_list()
            atr = {s: x for s, x in zip(names, ctx["atr"].to_list(), strict=False) if _positive(x)}
            adv = {s: x for s, x in zip(names, ctx["adv"].to_list(), strict=False) if _positive(x)}
            prev = {
                s: x
                for s, x in zip(names, ctx["prev_close"].to_list(), strict=False)
                if _positive(x)
            }
            spy = session(full.filter(pl.col("symbol") == "SPY"), day, d.close)
            frames: list[tuple[pl.DataFrame, pl.DataFrame]] = []  # (bars, signals)
            if in_play:
                bars = full.filter(pl.col("symbol").is_in(in_play))
                minutes = session(bars, day, d.close)
                wanted = {s for s in S.STOCK_SETUPS if s in self.setups}
                if self.sec is not None and self.sec.available:
                    known = self.sec.known(day, in_play)
                    news = news_flags(self.sec.news(day, known), day)
                    known_share = len(known) / len(in_play)
                else:  # no news source: the news setups sit out
                    known, news = set(), news_flags(pl.DataFrame(), day)
                    wanted -= NEWS_SETUPS
                frame = frame_for_day(minutes, premarket(bars, day), ctx, news, spy, known=known)
                sig = S.stock_signals(frame, wanted)
                if "overnight" in self.setups:
                    sig = pl.concat([sig, S.overnight_signals(frame)])
                frames.append((frame, sig))
            for setup, symbol in NOISE_SYMBOLS.items():
                sigma = sigma_of(self.memory.moves.get(symbol, ()), self.r.noise_days)
                if setup not in self.setups or sigma is None or symbol not in prev:
                    continue
                ind = indicators(session(full.filter(pl.col("symbol") == symbol), day, d.close))
                if ind.is_empty():
                    continue
                noisy = S.noise_bounds(ind, sigma, prev[symbol])
                frames.append((noisy, S.noise_signals(noisy, setup)))
            if {"last_half", "last_half_big"} & self.setups and "SPY" in prev and atr.get("SPY"):
                spy_ind = indicators(spy)
                sig = S.last_half_signals(spy_ind, prev["SPY"], atr["SPY"])
                sig = sig.filter(pl.col("setup").is_in(list(self.setups)))
                frames.append((spy_ind, sig))
            for frame, sig in frames:
                signals += sig.height
                rows += self._play(day, frame, sig, atr, adv, flat, in_play)
        if "noise_btc" in self.setups and crypto is not None and not crypto.is_empty():
            sigma = sigma_of(self.memory.moves.get(BTC, ()), self.r.noise_days)
            btc_atr, btc_prev = self._btc_atr()
            if sigma is not None and btc_atr and btc_prev:
                ind = indicators(session(crypto.filter(pl.col("symbol") == BTC), day, d.close))
                if not ind.is_empty():
                    noisy = S.noise_bounds(ind, sigma, btc_prev)
                    sig = S.noise_signals(noisy, "noise_btc", windows_only=True)
                    signals += sig.height
                    rows += self._play(day, noisy, sig, {BTC: btc_atr}, {}, flat, [])
        info = {
            "day": day,
            "in_play": len(in_play),
            "news": known_share,
            "signals": signals,
        }
        return rows, info

    # ------------------------------------------------------------------ playing the signals

    def _play(self, day: date, frame: pl.DataFrame, signals: pl.DataFrame, atr: dict[str, float],
              adv: dict[str, float], flat: int, in_play: Sequence[str]) -> list[dict[str, Any]]:  # fmt: skip
        if signals.is_empty():
            return []
        bars = {s: Bars.of(g) for (s,), g in frame.partition_by("symbol", as_dict=True).items()}
        out: list[dict[str, Any]] = []
        for row in signals.iter_rows(named=True):
            sig = {**row, "_day": day}
            symbol, setup = sig["symbol"], sig["setup"]
            if symbol not in bars or not atr.get(symbol):
                continue
            rng = random.Random(f"{self.r.seed}|{day}|{symbol}|{setup}")  # noqa: S311 (reproducible, not secret)
            base = self._plan(sig, atr[symbol], flat)
            real = simulate(bars[symbol], base)
            window = "shadow" if setup == "overnight" else window_of(sig["m"], self.windows)
            if setup == "noise_btc":
                window = "trade"
            if real is not None:
                out.append(self._row(day, sig, "signal", real, window, adv.get(symbol)))
            # The same signal with worst-case fills inside each bar (how much rides on them).
            strict = simulate(bars[symbol], self._plan(sig, atr[symbol], flat, fills="worst"))
            if strict is not None:
                out.append(self._row(day, sig, "worst", strict, window, adv.get(symbol)))
            # The random twin: same stock, day, direction, risk and exits; a random minute.
            twin = self._twin(sig, base, rng, frame, atr, flat, in_play)
            if twin is not None:
                twin_symbol, twin_plan, twin_sig = twin
                played = simulate(bars[twin_symbol], twin_plan) if twin_symbol in bars else None
                if played is not None:
                    out.append(
                        self._row(day, twin_sig, "random", played, window, adv.get(twin_symbol))
                    )
            # Late entries: the same stop and target prices, entered d minutes later.
            target = None
            if real is not None and sig["target_r"] is not None:
                target = real.entry.price + real.side * sig["target_r"] * real.risk
            for delay in self.r.delays:
                late_plan = self._plan(sig, atr[symbol], flat, delay=delay, target=target)
                late = simulate(bars[symbol], late_plan)
                if late is not None:
                    out.append(self._row(day, sig, f"late{delay}", late, window, adv.get(symbol)))
        return out

    def _plan(self, sig: dict[str, Any], atr: float, flat: int, *, delay: int = 0,
              target: float | None = None, fills: str = "path") -> Plan:  # fmt: skip
        next_open = (
            self.next_open.get((sig["symbol"], sig["_day"]))
            if sig["profile"] == "OVERNIGHT"
            else None
        )
        return plan_of(sig, atr, flat, self.r, delay=delay, target=target, fills=fills,
                       next_open=next_open)  # fmt: skip

    def _twin(self, sig: dict[str, Any], base: Plan, rng: random.Random, frame: pl.DataFrame,
              atr: dict[str, float], flat: int, in_play: Sequence[str]) -> tuple[str, Plan, dict[str, Any]] | None:  # fmt: skip
        setup, side = sig["setup"], int(sig["side"])
        reference = sig["level"] if sig["level"] is not None else sig["ref"]
        distance = side * (reference - sig["stop"])
        target_distance = side * (sig["target"] - reference) if sig["target"] is not None else None
        if setup == "overnight":  # a random stock in play, held overnight the same way
            late = frame.filter((pl.col("m") == 384) & pl.col("symbol").is_in(list(in_play)))
            if late.is_empty():
                return None
            row = late.row(rng.randrange(late.height), named=True)
            symbol = row["symbol"]
            if not atr.get(symbol):
                return None
            plan = Plan(side=1, start_m=385, profile="OVERNIGHT", exit_m=LAST_BAR,
                        min_risk=self.r.min_risk_atr * atr[symbol], stop=row["close"] - atr[symbol],
                        next_open=self.next_open.get((symbol, sig["_day"])))  # fmt: skip
            return symbol, plan, {**sig, "symbol": symbol, "m": 384}
        if setup in ("last_half", "last_half_big"):  # a coin flip for the direction
            side = rng.choice((1, -1))
            plan = Plan(side=side, start_m=base.start_m, profile=base.profile, exit_m=base.exit_m,
                        min_risk=base.min_risk, stop_distance=distance)  # fmt: skip
            return sig["symbol"], plan, {**sig, "side": side}
        minutes = [m for m in RANDOM_MINUTES.get(setup, ()) if m + 1 <= flat]
        if not minutes:
            return None
        m = rng.choice(minutes)
        plan = Plan(side=side, start_m=m + 1, profile=base.profile, exit_m=base.exit_m,
                    min_risk=base.min_risk, stop_distance=distance, target_distance=target_distance,
                    target_r=sig["target_r"] if target_distance is None else None)  # fmt: skip
        return sig["symbol"], plan, {**sig, "m": m}

    def _row(self, day: date, sig: dict[str, Any], variant: str, trade: Trade, window: str,
             adv: float | None) -> dict[str, Any]:  # fmt: skip
        crypto = sig["symbol"] == BTC
        cost = (
            crypto_cost(trade, self.cfg.costs)
            if crypto
            else stock_cost(trade, adv or 0.0, self.cfg.costs)
        )
        cost_r = cost / trade.risk
        r_gross = trade.r_gross
        label = (
            1
            if trade.reason == "target"
            else -1
            if trade.reason == "stop"
            else int(np.sign(r_gross))
        )
        stock = not crypto and sig["symbol"] not in self.cfg.data.fixed
        avanza = (
            stock
            and trade.side == 1
            and worth_copying(
                self.r.avanza_position_sek, trade.risk / trade.entry.price, self.cfg.avanza
            )
        )
        return {
            "day": day, "year": day.year, "setup": sig["setup"], "symbol": sig["symbol"], "variant": variant,
            "side": trade.side, "signal_m": int(sig["m"]), "window": window, "entry_m": trade.entry.m,
            "entry": trade.entry.price, "exit_m": trade.exit_m, "exit": trade.exit_price, "reason": trade.reason,
            "label": label, "risk": trade.risk, "r_gross": r_gross, "cost_r": cost_r, "r": r_gross - cost_r,
            "avanza_ok": avanza,
        }  # fmt: skip


def plan_of(sig: dict[str, Any], atr: float, flat: int, r: DeskResearch, *, delay: int = 0,
            target: float | None = None, fills: str = "path", next_open: float | None = None) -> Plan:  # fmt: skip
    """How a signal is traded (entry, stop, target, time stop), as the backtest does it; the
    day-trading helper scores its live calls with the same function."""
    stop_entry = sig["entry"] == "stop"
    profile = sig["profile"]
    floor = (r.trail_risk_atr if profile == "TRAIL" else r.min_risk_atr) * atr
    exit_m = LAST_BAR if profile == "OVERNIGHT" else flat if stop_entry else min(sig["end_m"], flat)
    return Plan(
        side=int(sig["side"]), start_m=int(sig["m"]) + 1 + delay, profile=profile, exit_m=exit_m,
        min_risk=floor, level=sig["level"] if stop_entry else None,
        cancel_m=min(int(sig["end_m"]), flat) if stop_entry else None,
        stop=None if sig["stop_atr"] is not None else sig["stop"],
        stop_distance=sig["stop_atr"] * atr if sig["stop_atr"] is not None else None,
        target=target if target is not None else sig["target"],
        target_r=None if target is not None else sig["target_r"], next_open=next_open, fills=fills,
    )  # fmt: skip


# --------------------------------------------------------------------------- runs


@dataclass
class Result:
    start: date
    end: date
    trades: pl.DataFrame
    days: pl.DataFrame
    seconds: float = 0.0


def calendar(store: Store) -> list[Day]:
    if not store.exists("meta", "calendar"):
        return []
    frame = store.read("meta", "calendar").sort("day")
    return [
        Day(d, c) for d, c in zip(frame["day"].to_list(), frame["close"].to_list(), strict=False)
    ]


def kinds_of(store: Store) -> pl.DataFrame:
    if not store.exists("meta", "symbols"):
        return pl.DataFrame(schema={"symbol": pl.String, "kind": pl.String})
    return store.read("meta", "symbols").select("symbol", "kind")


def run_chunk(root: str, cfg: DeskConfig, warm: Sequence[Day], days: Sequence[Day],
              setups: Collection[str] | None = None) -> tuple[pl.DataFrame, pl.DataFrame]:  # fmt: skip
    """One stretch of days (a year), after a warm-up. Runs in a worker process."""
    store = Store(root)
    if not days:
        return pl.DataFrame(schema=TRADE_SCHEMA), pl.DataFrame(schema=DAY_SCHEMA)
    first = (warm[0].day if warm else days[0].day) - timedelta(days=60)
    last = min(days[-1].day + timedelta(days=10), cfg.research.holdout_start - timedelta(days=1))
    # Only the stocks that ever had a whole day downloaded (and the fixed list) can trade:
    # their daily bars are all the context needs (a fraction of the whole market).
    names: set[str] = set(cfg.data.fixed)
    for d in days:
        if store.exists("full", d.day.isoformat()):
            names |= set(
                pl.read_parquet(store.path("full", d.day.isoformat()), columns=["symbol"])[
                    "symbol"
                ].to_list()
            )
    daily = store.daily("daily", first, last).filter(pl.col("symbol").is_in(list(names)))
    every = calendar(store)
    span = [d.day for d in every if first <= d.day <= last + timedelta(days=10)]
    desk = Desk(store, cfg, kinds_of(store), daily, setups, SecNews(store, span, first, last))
    rows: list[dict[str, Any]] = []
    infos: list[dict[str, Any]] = []
    for d in warm:
        desk.step(d, emit=False)
    for d in days:
        out, info = desk.step(d, emit=True)
        rows += out
        if info is not None:
            infos.append(info)
    return pl.DataFrame(rows, schema=TRADE_SCHEMA), pl.DataFrame(infos, schema=DAY_SCHEMA)


def run_backtest(
    store: Store,
    cfg: DeskConfig,
    start: date | None = None,
    end: date | None = None,
    *,
    workers: int = 1,
    setups: Collection[str] | None = None,
    echo: Callable[[str], None] = lambda _: None,
) -> Result:
    r = cfg.research
    start = start or r.dev_start
    end = end or date(r.validation_year, 12, 31)
    check_period(start, end, cfg)
    days = calendar(store)
    if not days:
        raise FileNotFoundError(f"no trading calendar in {store.root}: download the history first")
    chosen = [d for d in days if start <= d.day <= end]
    years = sorted({d.day.year for d in chosen})
    jobs = []
    for year in years:
        stretch = [d for d in chosen if d.day.year == year]
        before = [d for d in days if d.day < stretch[0].day][-WARM_UP:]
        jobs.append((year, before, stretch))
    started = clock.monotonic()
    trades: list[pl.DataFrame] = []
    infos: list[pl.DataFrame] = []

    def done(year: int, t: pl.DataFrame, i: pl.DataFrame) -> None:
        trades.append(t)
        infos.append(i)
        n = t.filter(pl.col("variant") == "signal").height
        echo(
            f"  {year}: {i.height} days, {n:,} trades ({clock.monotonic() - started:,.0f} s so far)"
        )

    if workers <= 1 or len(jobs) == 1:
        for year, before, stretch in jobs:
            done(year, *run_chunk(str(store.root), cfg, before, stretch, setups))
    else:
        # "spawn": a forked copy of a process that already runs Polars' threads can hang.
        with ProcessPoolExecutor(
            max_workers=workers, mp_context=multiprocessing.get_context("spawn")
        ) as pool:
            futures = {
                pool.submit(run_chunk, str(store.root), cfg, before, stretch, setups): year
                for year, before, stretch in jobs
            }
            for future in as_completed(futures):
                done(futures[future], *future.result())
    all_trades = (
        pl.concat(trades).sort(["day", "setup", "symbol", "variant"])
        if trades
        else pl.DataFrame(schema=TRADE_SCHEMA)
    )
    all_days = pl.concat(infos).sort("day") if infos else pl.DataFrame(schema=DAY_SCHEMA)
    return Result(start, end, all_trades, all_days, clock.monotonic() - started)


def save(result: Result, folder: Path, made_at: datetime) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{made_at:%Y%m%d-%H%M}-trades.parquet"
    result.trades.write_parquet(path, compression="zstd")
    result.days.write_parquet(folder / f"{made_at:%Y%m%d-%H%M}-days.parquet", compression="zstd")
    return path
