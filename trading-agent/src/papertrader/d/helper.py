"""System D's day-trading helper: live calls from D's tested setups, with honest odds.

What it does (docs/D_HELPER.md):

* At its first run after 09:36 New York it picks the day's stocks in play the way D's
  backtest does: dollar volume of the first 5 minutes against the same minutes of the
  14 days before, $5+, ATR $0.50+, the top 20.
* Every minute until 15:45 it reads the minute bars so far, runs D's setup detectors
  (papertrader.d.setups: the backtest's own code) and turns each new signal into a call:
  what to do, the stop, the target, the time stop, a size for your Avanza money, and
  **how sure it is**: the win rate and the average result D2's backtest measured for
  that setup and direction on 2016-2024, after US trading costs and after Avanza's costs
  for this call's size.
* After the close it scores every call on the full market's bars with the backtest's
  own exit rules (papertrader.d.backtest.plan_of), so the app shows the helper's live
  record next to what the backtest promised.

It never places an order: you decide. Honest limits: D2 found no setup that beats chance
after costs (docs/D_RESEARCH.md), and the odds say so with every call. The live feed is
Alpaca's free IEX feed (a few percent of all trading): its prices are close to the full
market's, its volumes are not, so today's first-minute dollars are scaled to the full
market's by the day's median ratio before the stocks in play are ranked.
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Protocol

import polars as pl
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from papertrader.config import DeskConfig
from papertrader.d import setups as S
from papertrader.d.backtest import calendar, kinds_of, plan_of, trade_minutes, window_of
from papertrader.d.costs import avanza_round_trip
from papertrader.d.exits import Bars, simulate, stock_cost
from papertrader.d.features import (
    daily_context,
    first_five_dollars,
    frame_for_day,
    minute_of,
    news_flags,
    ny_time,
    premarket,
    session,
    stocks_in_play,
)
from papertrader.d.models import DayCall, HelperDay
from papertrader.d.scorecard import cards
from papertrader.d.store import DAILY_SCHEMA, Store
from papertrader.ingest.timeutil import at_new_york
from papertrader.notify.outbox import queue

log = logging.getLogger(__name__)

BACKTEST_FILE = re.compile(r"^\d{8}-\d{4}-trades\.parquet$")  # D2's runs (not swing, lab)
MIN_TRADES = 20  # fewer backtest trades than this: no odds for that direction
MIN_SCALE = 5  # stocks traded on both feeds needed to scale the live volume
PRE_START = time(4, 0)
NEWS_SCHEMA: dict[str, Any] = {
    "symbol": pl.String,
    "created_at": pl.Datetime("us", "UTC"),
    "headline": pl.String,
}
NAMES = {
    "orb5": "5-minute range breakout", "orb15": "15-minute range breakout",
    "orb30": "30-minute range breakout", "orb5_paper": "first-candle breakout",
    "gap_go": "gap-and-go", "gap_fade": "gap fade", "first_pullback": "first pullback",
    "vwap_reclaim": "VWAP reclaim", "vwap_reject": "VWAP reject", "failed_breakout": "failed breakout",
    "hod_momentum": "high-of-day momentum", "rs_leader": "strong stock, weak market",
    "snap_back": "overstretched snap-back", "nr7_orb": "narrow-range breakout",
    "earnings_drift": "earnings drift",
}  # fmt: skip
EXITS = {
    "EOD": "hold to 15:58 unless stopped",
    "PRO": "at +1R sell half and move the stop to your entry; the rest at the target",
    "TARGET": "out at the target",
    "TIMED": "out at the time stop",
}


class NotReady(RuntimeError):
    """Nothing to do yet (too early, no history, no stocks in play)."""


# --------------------------------------------------------------------------- the odds


@dataclass(frozen=True)
class Odds:
    """What D2's backtest measured for one setup and direction (side 0: both)."""

    setup: str
    side: int
    n: int
    win: float  # share of trades that made money after costs
    win_lo: float  # 90% range of that share
    win_hi: float
    avg_r: float  # average result in R, after US trading costs
    gross_r: float  # before costs
    late_r: float  # the same signals entered `copy_delay` minutes late (as by hand)
    random_r: float  # the random twin: same stock and risk, a random minute
    check_r: float  # the check year (2024) alone
    t: float
    gate: bool  # the setup passed D2's pre-registered gate
    source: str

    def grade(self) -> str:
        """How sure: HIGH only for a setup that passed the gate and survives a late entry;
        MEDIUM for a positive, significant average that also survives it; LOW otherwise."""
        if self.gate and self.late_r > 0:
            return "HIGH"
        if self.avg_r > 0 and self.t >= 2 and self.late_r > 0:
            return "MEDIUM"
        return "LOW"


def wilson(share: float, n: int, z: float = 1.645) -> tuple[float, float]:
    """The 90% range of a win rate measured on n trades."""
    if n <= 0:
        return math.nan, math.nan
    centre = (share + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(share * (1 - share) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return max(0.0, centre - half), min(1.0, centre + half)


def backtest_files(folder: Path) -> list[Path]:
    """D2's saved backtests, newest first."""
    if not folder.is_dir():
        return []
    return sorted((p for p in folder.iterdir() if BACKTEST_FILE.match(p.name)), reverse=True)


def _mean(series: pl.Series) -> float:
    return float(series.mean()) if series.len() else math.nan  # type: ignore[arg-type]


def _odds(rows: pl.DataFrame, setup: str, side: int, cfg: DeskConfig, gate: bool,
          source: str) -> Odds | None:  # fmt: skip
    r = cfg.research
    signal = rows.filter(pl.col("variant") == "signal")
    n = signal.height
    if n < MIN_TRADES:
        return None
    win = float((signal["r"] > 0).mean())  # type: ignore[arg-type]
    lo, hi = wilson(win, n)
    sd = float(signal["r"].std()) if n > 1 else math.nan  # type: ignore[arg-type]
    avg = _mean(signal["r"])
    t = avg / sd * math.sqrt(n) if sd and sd > 0 else math.nan
    late = rows.filter(pl.col("variant") == f"late{r.copy_delay}")
    check = signal.filter(pl.col("year") == r.validation_year)
    return Odds(
        setup=setup, side=side, n=n, win=win, win_lo=lo, win_hi=hi, avg_r=avg,
        gross_r=_mean(signal["r_gross"]), late_r=float(late["r"].sum()) / n if late.height else math.nan,
        random_r=_mean(rows.filter(pl.col("variant") == "random")["r"]), check_r=_mean(check["r"]),
        t=t, gate=gate, source=source,
    )  # fmt: skip


_CACHE: dict[tuple[str, float], dict[tuple[str, int], Odds]] = {}


def load_odds(folder: Path, cfg: DeskConfig) -> dict[tuple[str, int], Odds]:
    """Per setup and direction (and 0 for both), from the newest D2 backtest that has the
    setup: its trades in the trade windows on the development and check years (2016-2024;
    the sealed years stay sealed). Read once per file."""
    files = backtest_files(folder)
    key = (str(files[0]) if files else "", files[0].stat().st_mtime if files else 0.0)
    if key in _CACHE:
        return _CACHE[key]
    r = cfg.research
    years = list(range(r.dev_start.year, r.validation_year + 1))
    out: dict[tuple[str, int], Odds] = {}
    for path in files:
        trades = pl.read_parquet(path)
        present = set(trades.filter(pl.col("variant") == "signal")["setup"].unique().to_list())
        new = [s for s in cfg.helper.setups if s in present and (s, 0) not in out]
        if not new:
            continue
        gates = {c.setup: c.gate for c in cards(trades, cfg)}
        rows = trades.filter(
            pl.col("setup").is_in(new) & (pl.col("window") == "trade") & pl.col("year").is_in(years)
        )
        for (setup,), mine in rows.partition_by("setup", as_dict=True).items():
            for side in (0, 1, -1):
                part = mine if side == 0 else mine.filter(pl.col("side") == side)
                odds = _odds(part, str(setup), side, cfg, gates.get(str(setup), False), path.name)
                if odds is not None:
                    out[(str(setup), side)] = odds
    _CACHE.clear()
    _CACHE[key] = out
    return out


def clean(value: Any) -> Any:
    """JSON the database accepts: NaN and infinity become null."""
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {k: clean(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [clean(v) for v in value]
    return value


def odds_for(table: dict[tuple[str, int], Odds], setup: str, side: int) -> Odds | None:
    return table.get((setup, side)) or table.get((setup, 0))


def size_for(entry: float, stop: float, cfg: DeskConfig) -> dict[str, Any]:
    """The size shown with a call: risk `helper.risk_per_trade` of your Avanza money at the
    stop (at most `avanza.max_position` of it in the stock), and what Avanza's courtage and
    currency exchange cost for that size, in R."""
    av = cfg.avanza
    risk_share = abs(entry - stop) / entry if entry > 0 else 0.0
    if risk_share <= 0:
        return {
            "risk_share": 0.0,
            "position_sek": 0.0,
            "shares": 0,
            "risk_sek": 0.0,
            "avanza_cost_r": math.inf,
        }
    budget = av.capital_sek * cfg.helper.risk_per_trade
    position = min(budget / risk_share, av.capital_sek * av.max_position)
    shares = int(position / av.sek_per_usd // entry)
    position = shares * entry * av.sek_per_usd
    cost = avanza_round_trip(position, risk_share, av) if shares else None
    return {"risk_share": risk_share, "position_sek": position, "shares": shares,
            "risk_sek": position * risk_share, "avanza_cost_r": cost.cost_r if cost else math.inf}  # fmt: skip


def how_sure(odds: Odds | None, side: int, size: dict[str, Any]) -> dict[str, Any]:
    """The odds of one call, as stored with it and shown in the app and on Telegram."""
    if odds is None:
        return {
            "grade": "UNKNOWN",
            "verdict": "no backtest numbers for this setup yet (papertrader d backtest)",
        }
    avanza_r = odds.avg_r - size["avanza_cost_r"] if side == 1 and size["shares"] else None
    verdict = (
        "passed D2's gate: a measured edge"
        if odds.grade() == "HIGH"
        else "promising, not proven"
        if odds.grade() == "MEDIUM"
        else "no proven edge: paper only"
    )
    return {**{k: v for k, v in asdict(odds).items() if k not in ("setup", "source")},
            "grade": odds.grade(), "avanza_r": avanza_r, "verdict": verdict, "source": odds.source}  # fmt: skip


# --------------------------------------------------------------------------- live data


class LiveFeed(Protocol):
    def bars(self, symbols: Sequence[str], start: datetime, end: datetime, *,
             full_market: bool = False) -> pl.DataFrame: ...  # fmt: skip
    def news(self, symbols: Sequence[str], start: datetime, end: datetime) -> pl.DataFrame: ...


class AlpacaFeed:
    """System D's login: the free IEX feed live, the full market (SIP) once 15+ minutes old."""

    def __init__(self, api_key: str, secret_key: str, *, requests_per_minute: int = 150) -> None:
        from papertrader.d.history import AlpacaHistory

        self.live = AlpacaHistory(
            api_key, secret_key, requests_per_minute=requests_per_minute, feed="iex"
        )
        self.full = AlpacaHistory(
            api_key, secret_key, requests_per_minute=requests_per_minute, feed="sip"
        )

    def bars(self, symbols: Sequence[str], start: datetime, end: datetime, *,
             full_market: bool = False) -> pl.DataFrame:  # fmt: skip
        from papertrader.d.history import SourceError
        from papertrader.d.store import bars_frame

        source = self.full if full_market else self.live
        rows: list[dict[str, Any]] = []

        def fetch(chunk: list[str]) -> None:
            try:
                raw = source.stock_bars(chunk, "1Min", start, end, adjustment="raw")
            except SourceError as exc:  # one refused symbol must not sink the rest
                if exc.status not in (400, 404, 422) or len(chunk) == 1:
                    if len(chunk) == 1:
                        return
                    raise
                half = len(chunk) // 2
                fetch(chunk[:half])
                fetch(chunk[half:])
                return
            rows.extend({**bar, "symbol": symbol} for symbol, bars in raw.items() for bar in bars)

        wanted = sorted(set(symbols))
        for i in range(0, len(wanted), 200):
            fetch(wanted[i : i + 200])
        return bars_frame(rows)

    def news(self, symbols: Sequence[str], start: datetime, end: datetime) -> pl.DataFrame:
        rows = []
        wanted = sorted(set(symbols))
        for i in range(0, len(wanted), 50):
            chunk = wanted[i : i + 50]
            for item in self.live.news(chunk, start, end):
                for symbol in item.get("symbols") or []:
                    if symbol in chunk:
                        rows.append({"symbol": symbol, "created_at": str(item.get("created_at", "")),
                                     "headline": str(item.get("headline") or "")})  # fmt: skip
        if not rows:
            return pl.DataFrame(schema=NEWS_SCHEMA)
        return (
            pl.DataFrame(rows, schema={"symbol": pl.String, "created_at": pl.String, "headline": pl.String})
            .with_columns(pl.col("created_at").str.to_datetime(time_zone="UTC", time_unit="us", strict=False))
            .drop_nulls("created_at")
        )  # fmt: skip


# --------------------------------------------------------------------------- the morning


def history_days(store: Store, day: date, count: int) -> list[date]:
    """The latest `count` trading days before `day` whose first minutes are in the store."""
    days = [d.day for d in calendar(store) if d.day < day]
    found: list[date] = []
    for d in reversed(days):
        if store.exists("open", d.isoformat()):
            found.append(d)
            if len(found) == count:
                break
    return sorted(found)


def today_context(
    store: Store, cfg: DeskConfig, day: date, opens: dict[str, float]
) -> pl.DataFrame:
    """What D's setups know about each stock at today's open (yesterday's close and range,
    ATR, average dollar volume, the gap), from the stored daily bars and today's opens."""
    daily = store.daily("daily", day - timedelta(days=60), day - timedelta(days=1))
    if daily.is_empty() or not opens:
        return pl.DataFrame()
    names = sorted(opens)
    prices = [opens[s] for s in names]
    today = pl.DataFrame({"symbol": names, "day": [day] * len(names), "open": prices, "high": prices, "low": prices,
                          "close": prices, "volume": [0.0] * len(names), "trades": [0] * len(names),
                          "vwap": prices, "split": [1.0] * len(names)}, schema=DAILY_SCHEMA)  # fmt: skip
    both = pl.concat(
        [daily.select(list(DAILY_SCHEMA)).filter(pl.col("symbol").is_in(names)), today]
    )
    context = daily_context(both, cfg.research.atr_days, cfg.universe.adv_days)
    return context.filter(pl.col("day") == day)


def scan_list(store: Store, days: Sequence[date], cfg: DeskConfig) -> list[str]:
    """The stocks worth scanning: those in the latest stored first-minutes file."""
    if not days:
        return []
    symbols = set(store.read("open", days[-1].isoformat())["symbol"].unique().to_list())
    return sorted(symbols - set(cfg.data.fixed))


def choose(store: Store, cfg: DeskConfig, day: date, first: pl.DataFrame) -> pl.DataFrame:
    """Today's stocks in play (symbol, rvol, open), best first, from the live first minutes.

    Live dollar volume is on the IEX feed; the history is the full market's. Today's
    dollars are scaled by the median ratio between the two before ranking."""
    r = cfg.research
    days = history_days(store, day, r.rvol_days)
    if len(days) < 5:
        raise NotReady(
            "fewer than 5 earlier days of first minutes in the store (run the nightly data job)"
        )
    history = [first_five_dollars(store.read("open", d.isoformat()), d) for d in days]
    today = first_five_dollars(first, day)
    base = pl.concat(history).group_by("symbol").agg(pl.col("dv5").mean().alias("base"))
    ratio = today.join(base, on="symbol").filter((pl.col("base") > 0) & (pl.col("dv5") > 0))
    if ratio.height < MIN_SCALE:
        raise NotReady("too few stocks traded in the first 5 minutes on the live feed")
    scale = float(ratio.select((pl.col("dv5") / pl.col("base")).median()).item())
    scaled = today.with_columns(pl.col("dv5") / scale)
    opens = session(first, day).sort("ts").group_by("symbol").agg(pl.col("open").first())
    context = today_context(
        store, cfg, day, dict(zip(opens["symbol"].to_list(), opens["open"].to_list(), strict=True))
    )
    if context.is_empty():
        raise NotReady("no daily bars in the store before today")
    chosen = stocks_in_play(scaled, history, context, kinds_of(store), r)
    return chosen.join(opens, on="symbol", how="left").sort("rvol", descending=True)


# --------------------------------------------------------------------------- every minute


_CONTEXT: dict[date, pl.DataFrame] = {}  # today's context, computed once a day


def latest_minute(now: datetime, day: date) -> int:
    """The last finished minute bar's index (0 = 09:30)."""
    opens = at_new_york(day, time(9, 30))
    return int((now - opens).total_seconds() // 60) - 1


def signals_now(store: Store, cfg: DeskConfig, feed: LiveFeed, day: date, now: datetime,
                in_play: Sequence[str], context: pl.DataFrame, closes: datetime) -> tuple[pl.DataFrame, pl.DataFrame]:  # fmt: skip
    """The setups' first signals so far today (one per setup and stock), and the frame."""
    finished = now.replace(second=0, microsecond=0)
    bars = feed.bars([*in_play, "SPY"], at_new_york(day, PRE_START), finished)
    if bars.is_empty():
        return S.empty(), bars
    bars = bars.filter(pl.col("ts") < finished)
    stocks = bars.filter(pl.col("symbol").is_in(list(in_play)))
    minutes = session(stocks, day, closes)
    spy = session(bars.filter(pl.col("symbol") == "SPY"), day, closes)
    previous = [d.day for d in calendar(store) if d.day < day]
    since = at_new_york(previous[-1] if previous else day - timedelta(days=1), time(16, 0))
    known: list[str] = list(in_play)
    try:
        news = news_flags(feed.news(in_play, since, now), day)
    except Exception as exc:  # no news: the setups that need news sit out, the others go on
        log.warning("helper: no news", extra={"error": str(exc)[:200]})
        news, known = news_flags(pl.DataFrame(schema=NEWS_SCHEMA), day), []
    frame = frame_for_day(minutes, premarket(stocks, day), context, news, spy, known=known)
    wanted = set(cfg.helper.setups) & set(cfg.research.setups)
    return S.stock_signals(frame, wanted), frame


def _flat(day: date, closes: datetime) -> int:
    to_close = int((closes - at_new_york(day, time(9, 30))).total_seconds() // 60)
    return min(S.FLAT, to_close - 2)


def describe(call: DayCall, cfg: DeskConfig) -> dict[str, Any]:
    """What to do, in plain numbers: the entry, stop, target and time stop."""
    sig, side = call.signal, int(call.signal["side"])
    entry = sig["level"] if sig["entry"] == "stop" else sig["ref"]
    stop = entry - side * sig["stop_atr"] * call.atr if sig["stop_atr"] is not None else sig["stop"]
    risk = max(abs(entry - stop), cfg.research.min_risk_atr * call.atr)
    target = sig["target"] if sig["target"] is not None else (
        entry + side * sig["target_r"] * risk if sig["target_r"] is not None else None)  # fmt: skip
    end = ny_time(min(int(sig["end_m"]), S.FLAT))
    return {"entry": entry, "stop": stop, "target": target, "risk": risk, "by": f"{end:%H:%M}",
            "how": "stop order" if sig["entry"] == "stop" else "now", "exit": EXITS.get(sig["profile"], "")}  # fmt: skip


def call_text(call: DayCall, cfg: DeskConfig) -> str:
    d, o, sig = describe(call, cfg), call.odds, call.signal
    side = int(sig["side"])
    verb = "BUY" if side == 1 else "SELL SHORT"
    at = f"{ny_time(int(sig['m']) + 1):%H:%M}"
    entry = (f"{verb} STOP at ${d['entry']:,.2f} (only if it trades there by {d['by']})"
             if d["how"] == "stop order" else f"{verb} now, about ${d['entry']:,.2f}")  # fmt: skip
    lines = [
        f"CALL {at} New York: {call.symbol} {verb} ({NAMES.get(call.setup, call.setup)})",
        entry
        + f"; stop ${d['stop']:,.2f}"
        + (f"; target ${d['target']:,.2f}" if d["target"] is not None else "")
        + f"; out by {d['by']} at the latest. {d['exit'].capitalize()}.",
    ]
    if o.get("grade") == "UNKNOWN":
        lines.append(f"How sure: UNKNOWN ({o['verdict']}).")
    else:
        lines.append(
            f"How sure: {o['grade']}. Won {o['win']:.0%} ({o['win_lo']:.0%}-{o['win_hi']:.0%}) of {o['n']:,} "
            f"backtest trades; average {o['avg_r']:+.2f}R after costs"
            + (f", {o['late_r']:+.2f}R entered {cfg.research.copy_delay} minutes late." if o.get("late_r") is not None else ".")
        )  # fmt: skip
        size = o.get("size", {})
        if side == -1:
            lines.append("Avanza: shorting is not possible there.")
        elif size.get("shares"):
            lines.append(
                f"Avanza ({cfg.avanza.capital_sek:,.0f} SEK, {cfg.helper.risk_per_trade:.1%} risk): "
                f"{size['shares']} shares, about {size['position_sek']:,.0f} SEK; courtage and exchange "
                f"cost {size['avanza_cost_r']:.2f}R, so about {o['avanza_r']:+.2f}R a trade."
            )  # fmt: skip
        else:
            lines.append("Avanza: too expensive a share for that risk.")
        lines.append(f"Verdict: {o['verdict']}.")
    return "\n".join(lines)


def run_minute(sessions: sessionmaker[Session], store: Store, cfg: DeskConfig, feed: LiveFeed,
               now: datetime, day: date, closes: datetime) -> dict[str, Any]:  # fmt: skip
    """One pass of the helper: pick the stocks in play (once a day), then record and
    announce every new signal."""
    h = cfg.helper
    m_now = latest_minute(now, day)
    if m_now < minute_of(h.first_call) - 1:
        raise NotReady("before the first call")
    table = load_odds(store.root / "backtests", cfg)
    with sessions() as db:
        today = db.scalars(select(HelperDay).where(HelperDay.day == day)).first()
        if today is None:
            scan = scan_list(store, history_days(store, day, cfg.research.rvol_days), cfg)
            opens = at_new_york(day, time(9, 30))
            first = feed.bars(scan, opens, opens + timedelta(minutes=5))
            chosen = choose(store, cfg, day, first)
            if chosen.is_empty():
                raise NotReady("no stocks in play today")
            today = HelperDay(day=day, in_play=clean(chosen.to_dicts()), odds=clean([
                {**asdict(o), "grade": o.grade()} for o in table.values()]))  # fmt: skip
            db.add(today)
            db.commit()
        today_rows = list(today.in_play)
        in_play = [row["symbol"] for row in today_rows]
        query = select(DayCall.symbol, DayCall.setup).where(DayCall.day == day)
        seen = {(s, t) for s, t in db.execute(query).all()}
        sent = len(db.scalars(select(DayCall.id).where(DayCall.day == day, DayCall.alerted)).all())
    if m_now > minute_of(h.last_call):
        return {"summary": "after the last call", "calls": 0}
    context = _CONTEXT.get(day)
    if context is None:
        prices = {row["symbol"]: float(row["open"]) for row in today_rows if row.get("open")}
        context = today_context(store, cfg, day, prices)
        _CONTEXT.clear()
        _CONTEXT[day] = context
    signals, _ = signals_now(store, cfg, feed, day, now, in_play, context, closes)
    windows = trade_minutes(cfg)
    ctx = {row["symbol"]: row for row in context.to_dicts()}
    new = [
        s for s in signals.to_dicts()
        if (s["symbol"], s["setup"]) not in seen and window_of(int(s["m"]), windows) == "trade"
        and s["m"] < _flat(day, closes) and ctx.get(s["symbol"], {}).get("atr")
    ]  # fmt: skip
    made, alerted = 0, 0
    with sessions() as db:
        for sig in sorted(new, key=lambda s: (s["m"], s["symbol"])):
            fact = ctx[sig["symbol"]]
            call = DayCall(day=day, symbol=sig["symbol"], setup=sig["setup"], signal=clean(sig),
                           atr=float(fact["atr"]), adv=float(fact.get("adv") or 0.0), odds={})  # fmt: skip
            plan = describe(call, cfg)
            size = size_for(plan["entry"], plan["entry"] - int(sig["side"]) * plan["risk"], cfg)
            odds = odds_for(table, sig["setup"], int(sig["side"]))
            call.odds = clean({**how_sure(odds, int(sig["side"]), size), "size": size})
            fresh = sig["m"] >= m_now - h.fresh_minutes + 1
            if fresh and h.telegram and sent + alerted < h.max_alerts:
                call.alerted = True
                alerted += 1
            db.add(call)
            db.flush()
            if call.alerted:
                queue(
                    db,
                    "d_helper",
                    call_text(call, cfg),
                    dedup_key=f"d-call:{day}:{call.symbol}:{call.setup}",
                )
            made += 1
        db.commit()
    return {
        "summary": f"{made} new calls ({alerted} sent), {len(in_play)} stocks in play",
        "calls": made,
    }


# --------------------------------------------------------------------------- after the close


def score_day(sessions: sessionmaker[Session], cfg: DeskConfig, feed: LiveFeed, day: date,
              closes: datetime) -> dict[str, Any]:  # fmt: skip
    """How each of the day's calls turned out, on the full market's minute bars, with the
    backtest's exits and costs. Then one message with the day and the record so far."""
    with sessions() as db:
        calls = db.scalars(
            select(DayCall).where(DayCall.day == day, DayCall.status == "open")
        ).all()
        if not calls:
            raise NotReady("no calls to score today")
        bars = feed.bars(
            sorted({c.symbol for c in calls}), at_new_york(day, PRE_START), closes, full_market=True
        )
        minutes = session(bars, day, closes) if not bars.is_empty() else bars
        by_symbol = {s: Bars.of(g) for (s,), g in minutes.partition_by("symbol", as_dict=True).items()} if not minutes.is_empty() else {}  # fmt: skip
        flat = _flat(day, closes)
        for call in calls:
            if call.symbol not in by_symbol:
                call.status = "no_data"
                continue
            trade = simulate(
                by_symbol[call.symbol], plan_of(call.signal, call.atr, flat, cfg.research)
            )
            if trade is None:
                call.status = "no_fill"
                continue
            cost_r = stock_cost(trade, call.adv, cfg.costs) / trade.risk
            r = trade.r_gross - cost_r
            size = call.odds.get("size", {})
            avanza_r = None
            if trade.side == 1 and size.get("shares"):
                share = trade.risk / trade.entry.price
                cost = avanza_round_trip(size["position_sek"], share, cfg.avanza)
                avanza_r = r - cost.cost_r
            call.outcome = clean({"entry_m": trade.entry.m, "entry": trade.entry.price, "exit_m": trade.exit_m,
                                  "exit": trade.exit_price, "reason": trade.reason, "r_gross": trade.r_gross,
                                  "cost_r": cost_r, "r": r, "avanza_r": avanza_r})  # fmt: skip
            call.status = "scored"
        db.commit()
        scored = [c for c in calls if c.status == "scored"]
        total = sum(c.outcome["r"] for c in scored if c.outcome)
        alerted = [c for c in scored if c.alerted]
        rec = record(db)
        lines = [f"Helper, {day:%a %d %b}: {len(calls)} calls, {len(scored)} filled; "
                 f"{total:+.1f}R together after costs"
                 + (f" ({sum(c.outcome['r'] for c in alerted if c.outcome):+.1f}R on the {len(alerted)} sent)" if alerted else "")]  # fmt: skip
        if rec["n"]:
            lines.append(f"Record so far: {rec['n']} calls, won {rec['win']:.0%}, average {rec['avg_r']:+.2f}R "
                         f"after costs (the backtest's average for the same calls: {rec['expected_r']:+.2f}R).")  # fmt: skip
        queue(db, "d_helper", "\n".join(lines), dedup_key=f"d-helper-day:{day}")
        db.commit()
    return {"summary": lines[0], "scored": len(scored)}


def record(db: Session, setup: str | None = None) -> dict[str, Any]:
    """The helper's live record: every scored call (or one setup's)."""
    query = select(DayCall).where(DayCall.status == "scored")
    if setup:
        query = query.where(DayCall.setup == setup)
    calls = [c for c in db.scalars(query).all() if c.outcome]
    if not calls:
        return {"n": 0}
    rs = [float(c.outcome["r"]) for c in calls if c.outcome]
    expected = [float(c.odds["avg_r"]) for c in calls if c.odds.get("avg_r") is not None]
    return {"n": len(rs), "win": sum(r > 0 for r in rs) / len(rs), "avg_r": sum(rs) / len(rs),
            "total_r": sum(rs), "expected_r": sum(expected) / len(expected) if expected else math.nan}  # fmt: skip


__all__ = [
    "AlpacaFeed", "LiveFeed", "NotReady", "Odds", "backtest_files", "call_text", "choose", "describe",
    "how_sure", "load_odds", "record", "run_minute", "score_day", "size_for", "wilson",
]  # fmt: skip
