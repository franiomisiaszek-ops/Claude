"""System D's machine, day to day, on its own Alpaca paper account (docs/D_LAB.md).

* Every trading evening at desk.machine.plan_time (21:30 New York, after the nightly
  data): refresh the free data, add the latest Bitcoin and Ether closes from Alpaca,
  recompute the machine with the backtest's own functions (papertrader.d.machine), and
  store tomorrow's targets: each holding's share of the account. The plan goes out on
  Telegram ([D]); Avanza amounts for the crypto part only if `avanza_copy` is on.
* Every trading day at desk.machine.trade_time (09:35): orders for what drifted from the
  plan, sells first: the volatility funds and T-bills with limit orders, the coins with
  market orders.

Paper only. Two known differences from the backtest: coins are traded once a trading day
at 09:35 New York (the backtest acted on each 00:00 UTC close, weekends included), and
Alpaca's paper account does not pay the T-bill fund's distributions (the daily record
credits them separately, papertrader.d.record).
"""

from __future__ import annotations

import itertools
import logging
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol

import numpy as np
import polars as pl
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from papertrader.config import DeskConfig
from papertrader.d import record
from papertrader.d.backtest import calendar
from papertrader.d.extra import CRYPTO_SCHEMA
from papertrader.d.lab import Prices
from papertrader.d.machine import (
    Machine,
    _read,
    combine,
    crypto_holding,
    crypto_trend,
    tbill_rates,
    to_trading_days,
    vol_gated,
    vol_signal,
)
from papertrader.d.models import MachinePlan
from papertrader.d.store import Store
from papertrader.notify.outbox import queue
from papertrader.trading import control
from papertrader.trading.broker import BrokerError, BrokerOrder

log = logging.getLogger(__name__)

COINS = {"BTC": "BTC/USD", "ETH": "ETH/USD"}
START = date(2016, 1, 4)


class NotReady(RuntimeError):
    """Nothing to do now, for a reason worth showing."""


class MachineBroker(Protocol):
    def account(self) -> Any: ...
    def clock(self) -> Any: ...
    def positions(self) -> list[Any]: ...
    def latest_prices(self, symbols: Sequence[str]) -> dict[str, float]: ...
    def latest_crypto_prices(self, symbols: Sequence[str]) -> dict[str, float]: ...
    def submit_limit(self, *, symbol: str, qty: float, side: str, limit_price: float,
                     client_order_id: str) -> BrokerOrder: ...  # fmt: skip
    def submit_crypto(
        self, *, symbol: str, qty: float, side: str, client_order_id: str
    ) -> BrokerOrder: ...


# --------------------------------------------------------------------------- the plan


def alpaca_daily_closes(days_back: int = 40, now: datetime | None = None) -> pl.DataFrame:
    """Bitcoin and Ether closes at 00:00 UTC for the last days, from Alpaca's hourly crypto
    bars (no keys needed): the days Binance's monthly files do not have yet."""
    from alpaca.data.historical.crypto import CryptoHistoricalDataClient
    from alpaca.data.requests import CryptoBarsRequest
    from alpaca.data.timeframe import TimeFrame

    end = (now or datetime.now(UTC)).replace(minute=0, second=0, microsecond=0)
    raw = CryptoHistoricalDataClient(raw_data=True).get_crypto_bars(CryptoBarsRequest(
        symbol_or_symbols=list(COINS.values()), timeframe=TimeFrame.Hour, start=end - timedelta(days=days_back),
        end=end))  # fmt: skip
    rows = []
    by_pair = {pair: coin for coin, pair in COINS.items()}
    for pair, bars in dict(raw).items():
        for bar in bars:
            stamp = datetime.fromisoformat(str(bar["t"]).replace("Z", "+00:00"))
            if stamp.hour == 23:  # the 23:00-24:00 bar closes the UTC day
                close = float(bar["c"])
                rows.append({"symbol": by_pair[pair], "day": stamp.date(), "open": close, "high": close,
                             "low": close, "close": close, "volume": 0.0})  # fmt: skip
    return pl.DataFrame(rows, schema=CRYPTO_SCHEMA)


@dataclass
class Targets:
    trade_day: date
    weights: dict[str, float]  # symbol -> share of the account
    details: dict[str, Any]


def plan_targets(store: Store, cfg: DeskConfig, today: date, trade_day: date,
                 recent_crypto: pl.DataFrame | None = None) -> Targets:  # fmt: skip
    """Tomorrow's holdings from the machine's rules, with the backtest's own functions."""
    m = cfg.machine
    cal = [d.day for d in calendar(store) if d.day <= today]
    every = [d for d in cal if d >= START - timedelta(days=420)]
    days = [d for d in every if d >= START]
    if len(days) < 300:
        raise NotReady("not enough history in D's store yet")
    daily = store.daily("daily", every[0], today).filter(pl.col("symbol").is_in(["SPY", "VIXY"]))
    prices = Prices.of(daily)
    rates = tbill_rates(store, every + [today - timedelta(days=k) for k in range(800)])
    vix = _read(store, "vix").filter(pl.col("day") <= today)
    crypto = _read(store, "crypto_daily").filter(pl.col("day") <= today)
    if recent_crypto is not None and not recent_crypto.is_empty():
        last = crypto["day"].max() if crypto.height else None
        newer = recent_crypto.filter(pl.col("day") > last) if last else recent_crypto
        crypto = pl.concat([crypto, newer.filter(pl.col("day") < today + timedelta(days=1))]).sort(
            ["symbol", "day"]
        )
    sleeves: dict[str, pl.DataFrame] = {}
    if "vol_gated" in m.sleeves:
        sleeves["vol_gated"] = vol_gated(prices, every, vix, rates, cfg).filter(
            pl.col("day") >= START
        )
    if "crypto_trend" in m.sleeves:
        sleeves["crypto_trend"] = to_trading_days(crypto_trend(crypto, rates), days)
    machine = Machine(list(sleeves))
    combine(sleeves, days, rates, machine)
    sleeve_weights, _ = machine.weights()
    details: dict[str, Any] = {
        "sleeves": {n: round(w, 4) for n, w in sleeve_weights.items()}, "level": machine.level(),
        "alarms": dict(machine.alarms), "data": {"daily": str(days[-1])},
    }  # fmt: skip
    weights: dict[str, float] = {}
    if "vol_gated" in sleeve_weights:
        levels = vix.drop_nulls().sort("day")
        spy = prices.bars["SPY"]
        closes = [float(c) for c in spy.close[-11:]]
        returns = [b / a - 1 for a, b in itertools.pairwise(closes)]
        v_day, v, v3 = levels.row(-1)
        state = vol_signal(v, v3, returns)
        details["vol"] = {"state": state, "vix": round(v, 2), "vix3m": round(v3, 2), "vix_day": str(v_day),
                          "realized": round(float(np.std(returns, ddof=1)) * math.sqrt(252) * 100, 2)}  # fmt: skip
        w = sleeve_weights["vol_gated"]
        if state == -1:
            weights[m.short_vol_fund] = w
        elif state == 1:
            weights[m.long_vol_fund] = 0.5 * w
    if "crypto_trend" in sleeve_weights:
        w = sleeve_weights["crypto_trend"]
        details["crypto"] = {}
        for coin, pair in COINS.items():
            g = crypto.filter(pl.col("symbol") == coin).sort("day")
            if g.height < 120:
                continue
            held = crypto_holding(g["close"].to_list())[-1]
            details["crypto"][coin] = {"held": round(held, 4), "close_day": str(g["day"][-1])}
            if held > 0:
                weights[pair] = 0.5 * w * held
    invested = sum(weights.values())
    weights[m.cash_fund] = max(0.0, 1.0 - m.cash_buffer - invested)
    return Targets(trade_day, {k: round(v, 4) for k, v in weights.items() if v > 0}, details)


def plan_text(t: Targets, cfg: DeskConfig, avanza_sek: float) -> str:
    m = cfg.machine
    lines = [
        f"THE MACHINE: plan for {t.trade_day:%a %d %b} (orders at {m.trade_time:%H:%M} New York)"
    ]
    vol = t.details.get("vol")
    if vol:
        what = {-1: f"SHORT volatility ({m.short_vol_fund})", 1: f"LONG volatility ({m.long_vol_fund})",
                0: "out (T-bills)"}[vol["state"]]  # fmt: skip
        lines.append(f"Volatility sleeve: {what}. VIX {vol['vix']} vs VIX3M {vol['vix3m']} "
                     f"(on {vol['vix_day']}), realized {vol['realized']}")  # fmt: skip
    crypto = t.details.get("crypto")
    if crypto:
        parts = [
            f"{coin} {t.weights.get(pair, 0.0):.1%}"
            for coin, pair in COINS.items()
            if coin in crypto
        ]
        lines.append("Crypto sleeve: " + ", ".join(parts))
    held = ", ".join(f"{s} {w:.1%}" for s, w in sorted(t.weights.items(), key=lambda x: -x[1]))
    lines.append(f"Holdings: {held}")
    alarms = [n for n, a in t.details.get("alarms", {}).items() if a]
    lines.append(f"Risk level {t.details.get('level', 1.0):.0%}"
                 + (f"; sleeves under review: {', '.join(alarms)}" if alarms else "; no sleeve alarms"))  # fmt: skip
    coins = [(pair, w) for pair, w in t.weights.items() if pair in COINS.values()]
    if not m.avanza_copy:
        lines.append("Paper only: the machine did not pass its sealed 2025-2026 test. "
                     "Nothing here is meant for Avanza.")  # fmt: skip
    elif coins:
        amounts = "; ".join(
            f"{m.avanza_crypto.get(pair, pair)}: about {w * avanza_sek:,.0f} SEK"
            for pair, w in coins
        )
        lines.append(f"Avanza ({avanza_sek:,.0f} SEK): {amounts}. The volatility part has no Avanza equivalent: "
                     "keep that share in cash.")  # fmt: skip
    return "\n".join(lines)


def make_plan(sessions: sessionmaker[Session], store: Store, cfg: DeskConfig, today: date, trade_day: date,
              *, recent_crypto: pl.DataFrame | None = None, avanza_sek: float = 10_500) -> dict[str, Any]:  # fmt: skip
    targets = plan_targets(store, cfg, today, trade_day, recent_crypto)
    with sessions() as session:
        plan = session.scalars(
            select(MachinePlan).where(MachinePlan.trade_day == trade_day)
        ).first()
        if plan is None:
            plan = MachinePlan(trade_day=trade_day, targets={}, details={}, orders=[])
            session.add(plan)
        plan.targets, plan.details, plan.status = targets.weights, targets.details, "planned"
        queue(
            session,
            "d_machine",
            plan_text(targets, cfg, avanza_sek),
            dedup_key=f"d-machine-plan:{trade_day}",
        )
        session.commit()
    return {"targets": targets.weights, "summary": f"plan for {trade_day}: " + ", ".join(
        f"{s} {w:.1%}" for s, w in targets.weights.items())}  # fmt: skip


# --------------------------------------------------------------------------- the orders


@dataclass(frozen=True)
class Order:
    symbol: str
    side: str
    qty: float
    price: float
    crypto: bool


def plain(symbol: str) -> str:
    return symbol.replace("/", "")


def orders_for(targets: Mapping[str, float], held: Mapping[str, float], prices: Mapping[str, float],
               equity: float, cfg: DeskConfig) -> list[Order]:  # fmt: skip
    """What to trade: only holdings that drifted (desk.machine.drift_band, min_order_usd)."""
    m = cfg.machine
    names = {plain(s): s for s in targets} | {
        s: s for s in held if s not in {plain(t) for t in targets}
    }
    out = []
    for key, symbol in sorted(names.items()):
        price = prices.get(symbol) or prices.get(key)
        if not price or equity <= 0:
            continue
        crypto = symbol in COINS.values() or key in {plain(p) for p in COINS.values()}
        have = held.get(key, 0.0) * price
        goal = targets.get(symbol, 0.0) * equity
        delta = goal - have
        if goal <= 0 < have:
            pass  # sell it all
        elif abs(delta) < max(m.min_order_usd, m.drift_band * goal):
            continue
        qty = abs(delta) / price
        qty = (
            round(qty, 6)
            if crypto
            else math.floor(qty)
            if delta > 0
            else min(held.get(key, 0.0), math.ceil(qty))
        )
        if qty <= 0:
            continue
        out.append(Order(COINS.get(key[:3], symbol) if crypto else symbol, "buy" if delta > 0 else "sell", qty,
                         price, crypto))  # fmt: skip
    return sorted(out, key=lambda o: o.side != "sell")


def trade(
    sessions: sessionmaker[Session], cfg: DeskConfig, broker: MachineBroker, now: datetime
) -> dict[str, Any]:
    from papertrader.ingest.timeutil import new_york_date

    today = new_york_date(now)
    with sessions() as session:
        plan = session.scalars(select(MachinePlan).where(MachinePlan.trade_day == today)).first()
        if plan is None or plan.status != "planned":
            raise NotReady("no plan is waiting for today")
        if (paused := control.paused(sessions)) is not None:
            raise NotReady(f"trading is paused ({paused.get('reason', '')})")
        if not broker.clock().is_open:
            raise NotReady("the market is closed")
        equity = float(broker.account().equity)
        held = {p.symbol: float(p.qty) for p in broker.positions() if float(p.qty)}
        funds = sorted(
            {s for s in plan.targets if s not in COINS.values()}
            | {s for s in held if "USD" not in s}
        )
        coins = sorted(
            {s for s in plan.targets if s in COINS.values()}
            | {p for p in COINS.values() if plain(p) in held}
        )
        prices = broker.latest_prices(funds) | broker.latest_crypto_prices(coins)
        placed, failed = [], []
        for o in orders_for(plan.targets, held, prices, equity, cfg):
            client_id = f"d-m{plan.id}-{plain(o.symbol)}-{o.side}"
            slip = cfg.machine.limit_slippage
            limit = (
                None
                if o.crypto
                else round(o.price * (1 + slip if o.side == "buy" else 1 - slip), 2)
            )
            try:
                if limit is None:
                    sent = broker.submit_crypto(
                        symbol=o.symbol, qty=o.qty, side=o.side, client_order_id=client_id
                    )
                else:
                    sent = broker.submit_limit(symbol=o.symbol, qty=o.qty, side=o.side, limit_price=limit,
                                               client_order_id=client_id)  # fmt: skip
            except BrokerError as exc:
                failed.append(f"{o.side} {o.symbol}: {exc}")
                record.refused(
                    session, plan.id, today, o.symbol, o.side, str(exc), now, qty=o.qty, limit=limit
                )
                continue
            record.placed(
                session, sent, plan.id, now
            )  # the app's trade history (papertrader.d.record)
            placed.append(
                {
                    "symbol": o.symbol,
                    "side": o.side,
                    "qty": o.qty,
                    "id": sent.id,
                    "status": sent.status,
                }
            )
        plan.orders, plan.status = placed, "done"
        if failed:
            plan.note = "; ".join(failed)[:2000]
        text = "THE MACHINE: " + (
            "orders placed: " + ", ".join(f"{p['side']} {p['qty']:g} {p['symbol']}" for p in placed)
            if placed else "nothing drifted enough to trade today"
        ) + (f". Failed: {'; '.join(failed)}" if failed else "")  # fmt: skip
        queue(session, "d_machine", text, dedup_key=f"d-machine-orders:{today}")
        session.commit()
    return {"orders": len(placed), "failed": len(failed), "summary": text}


def next_trading_day(store: Store, today: date) -> date:
    later = [d.day for d in calendar(store) if d.day > today]
    if later:
        return later[0]
    candidate = today + timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate += timedelta(days=1)
    return candidate


__all__ = ["NotReady", "Order", "Targets", "alpaca_daily_closes", "make_plan", "next_trading_day", "orders_for",
           "plan_targets", "plan_text", "trade"]  # fmt: skip
