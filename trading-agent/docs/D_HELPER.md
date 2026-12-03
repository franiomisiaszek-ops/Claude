# System D's day-trading helper

A helper for trading by hand: during the US session it watches the day's stocks in play,
and when one of D's day-trading setups fires it sends a **call**: buy or short, the
entry, the stop, the target, when to be out, a size for your Avanza money, and **how sure
it is**. It never places an order; you decide. Built 3 Dec 2026 (`papertrader.d.helper`).

## How sure: the honest part

"How sure" is not an opinion. It is what D2's backtest measured for that exact setup and
direction on 2016-2024, with the same code the helper runs live:

| Shown | Meaning |
|---|---|
| Won 48% (45-51%) of 1,355 trades | share of backtest trades that made money after costs, with its 90% range |
| average +0.02R after costs | the average result, in R (the risk to the stop; -1R is a full stop-out) |
| entered 3 minutes late | the same signals taken 3 minutes late, as when you copy by hand |
| Avanza: about -0.30R a trade | the same after Avanza's courtage and currency exchange for this call's size |
| Grade | **HIGH**: the setup passed D2's pre-registered test and still pays 3 minutes late. **MEDIUM**: positive and statistically clear (t >= 2), not proven. **LOW**: everything else |

D2 found that **none of the 15 setups made money after costs** (docs/D_RESEARCH.md), so
today every call is graded LOW and says "no proven edge: paper only". The calls are
still worth having as practice, and as a free live test: every call is scored after the
close, and the app shows the helper's live record next to what the backtest expected. A
setup needs about 100 calls before its record means much.

## What happens when (New York time; Sweden is 6 hours later)

- **09:36** (15:36 in Sweden): it picks the day's stocks in play: the top 20 by dollar volume in the first 5 minutes against
  the same minutes of the 14 days before ($5+, ATR $0.50+), as the backtest does.
- **Every minute to 15:45**: the minute bars so far go through D's setup detectors. A new
  signal in the trade windows (09:30-12:00 and 15:00-16:00) becomes a call. Fresh calls (the
  last 2 minutes) go to Telegram [D], at most 8 a day; the page shows all of them.
- **16:20**: each call is scored on the full market's minute bars with the backtest's own
  exits and costs; a Telegram message gives the day and the record so far.

## Where to see it

- The app: **More > Day trade helper** (`/day`): today's calls, the live record per setup,
  the stocks in play, and every setup's odds.
- `docker compose exec app-d papertrader d odds`: the odds table in the terminal.

## Settings (`desk.helper` in `config/d.yaml`)

`enabled`, `first_call` (09:36), `last_call` (15:45), `score_time` (16:20), `setups`,
`telegram`, `max_alerts` (8), `fresh_minutes` (2), `risk_per_trade` (0.5% of
`desk.avanza.capital_sek`, for the size shown).

## Known limits

- Live prices come from Alpaca's free IEX feed (one exchange, a few percent of all
  trading). Prices are close to the full market's; volume is not, so today's first-minute
  dollars are scaled to the full market's by the day's median ratio before ranking. The
  scoring uses the full market's bars.
- News comes from Alpaca's live headlines (available on D's login since 2026); the backtest
  used SEC filings in their place.
- Avanza cannot short US stocks, and Mini-class courtage and currency exchange cost about
  0.5% each way, so most intraday stops are too close for a trade to pay there.
