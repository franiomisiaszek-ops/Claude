"""What a trade really costs: for backtests, for the realism haircut, and on Avanza.

Three views of the same trade:

* Backtest (minute bars, no quotes): half the bid-ask spread, extra slippage, and the
  regulatory fees on sells. Spreads depend on liquidity and are widest at the open.
* Paper (Alpaca paper fills at the quote, with no market impact): only the extra
  slippage is missing, so that is the "realism haircut" taken off paper results.
* Avanza (copying by hand, in an ISK): courtage and currency exchange, each way. A trade
  is worth copying only when these are small next to its risk (desk.avanza.max_cost_r).

Prices and fees are in dollars and basis points (1 bp = 0.01%).
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from papertrader.config import DeskAvanza, DeskCosts

SESSION_MINUTES = 390


@dataclass(frozen=True)
class SideCost:
    """One buy or one sell."""

    spread_bps: float  # half the bid-ask spread
    slippage_bps: float  # beyond the quote
    fees: float  # dollars (SEC and FINRA, sells only; crypto fees)
    notional: float

    @property
    def total(self) -> float:
        return self.notional * (self.spread_bps + self.slippage_bps) / 10_000 + self.fees

    @property
    def total_bps(self) -> float:
        return self.total / self.notional * 10_000 if self.notional else 0.0

    @property
    def haircut(self) -> float:
        """What paper fills leave out: the slippage beyond the quote, in dollars."""
        return self.notional * self.slippage_bps / 10_000


def half_spread_bps(adv: float, cfg: DeskCosts) -> float:
    """Half the bid-ask spread for a stock with this average dollar volume."""
    for floor, bps in cfg.spread_tiers:
        if adv >= floor:
            return bps
    return cfg.spread_tiers[-1][1]


def time_multiplier(
    minutes_after_open: float, cfg: DeskCosts, session_minutes: int = SESSION_MINUTES
) -> float:
    """Spreads are widest right after the open and a little wider just before the close."""
    for limit, multiplier in cfg.open_multipliers:
        if minutes_after_open < limit:
            return multiplier
    if session_minutes - minutes_after_open <= 5:
        return cfg.close_multiplier
    return 1.0


def stock_side(
    price: float,
    shares: float,
    side: str,
    adv: float,
    minutes_after_open: float,
    cfg: DeskCosts,
    *,
    stop: bool = False,
    limit: bool = False,
    session_minutes: int = SESSION_MINUTES,
) -> SideCost:
    """One side of a US stock trade. `stop`: a stop order (it slips more). `limit`: a limit
    order filled at its price (no spread crossed, no slippage; only the fees)."""
    notional = abs(price * shares)
    spread = half_spread_bps(adv, cfg) * time_multiplier(minutes_after_open, cfg, session_minutes)
    slip = spread * (cfg.stop_slippage_share if stop else cfg.slippage_share)
    if limit:
        spread = slip = 0.0
    fees = 0.0
    if side == "sell":
        fees += notional * cfg.sec_fee_per_million / 1_000_000
        fees += min(abs(shares) * cfg.finra_taf_per_share, cfg.finra_taf_max)
    return SideCost(spread, slip, fees, notional)


def stock_round_trip(
    price_in: float,
    price_out: float,
    shares: float,
    adv: float,
    minutes_in: float,
    minutes_out: float,
    cfg: DeskCosts,
    *,
    stop_exit: bool = False,
) -> tuple[SideCost, SideCost]:
    """Buy then sell (a long). For a short the same costs apply in the other order."""
    buy = stock_side(price_in, shares, "buy", adv, minutes_in, cfg)
    sell = stock_side(price_out, shares, "sell", adv, minutes_out, cfg, stop=stop_exit)
    return buy, sell


def crypto_side(notional: float, cfg: DeskCosts, *, maker: bool = False) -> SideCost:
    """One side of a Bitcoin trade on Alpaca: its fee plus half the spread (a maker, a
    resting limit order, crosses no spread)."""
    fee = abs(notional) * (cfg.crypto_maker if maker else cfg.crypto_taker)
    return SideCost(0.0 if maker else cfg.crypto_half_spread_bps, 0.0, fee, abs(notional))


# --------------------------------------------------------------------------- Avanza


@dataclass(frozen=True)
class AvanzaCost:
    position_sek: float
    courtage_sek: float  # buy + sell
    fx_sek: float  # exchange to dollars and back
    risk_sek: float  # lost at the stop

    @property
    def total_sek(self) -> float:
        return self.courtage_sek + self.fx_sek

    @property
    def cost_r(self) -> float:
        """Costs as a share of the risk: 0.25 means a quarter of what the stop would lose."""
        return self.total_sek / self.risk_sek if self.risk_sek else math.inf


def avanza_round_trip(position_sek: float, stop_distance: float, cfg: DeskAvanza) -> AvanzaCost:
    """Buying and selling a US stock in an ISK: courtage (with its minimum) and currency
    exchange, both ways. `stop_distance`: how far below the entry the stop is (0.039 = 3.9%)."""
    minimum = cfg.courtage_min_usd * cfg.sek_per_usd
    courtage = 2 * max(position_sek * cfg.courtage, minimum)
    fx = 2 * position_sek * cfg.fx_fee
    return AvanzaCost(position_sek, courtage, fx, position_sek * stop_distance)


def worth_copying(position_sek: float, stop_distance: float, cfg: DeskAvanza) -> bool:
    return avanza_round_trip(position_sek, stop_distance, cfg).cost_r <= cfg.max_cost_r
