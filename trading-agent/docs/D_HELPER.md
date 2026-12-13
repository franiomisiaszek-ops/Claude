# System D's day-trading helper

A helper for trading by hand: during the US session it watches the day's stocks in play,
and when one of D's day-trading setups fires it sends a **call**: buy or short, the
entry, the stop, the target, when to be out, a size for your Avanza money, and **how sure
it is**. On top of the setups it applies an experienced trader's rules, and each call it
sends gets **Claude's second opinion**. Only the setups on the Telegram list are sent (by
default gap-and-go, earnings drift and gap fade, the three near break-even in the backtest);
the others are recorded and scored in the app only. It never places an order; you decide. Built 3 Dec 2026
(`papertrader.d.helper`); rules and second opinion added 5 Dec 2026 (`papertrader.d.rules`,
`papertrader.d.review`).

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

## Copying a call on Avanza

Each long call that fits your Avanza money ends with the orders to place, in your time
(`desk.avanza.timezone`, Stockholm). For example:

```
On Avanza (your time):
1. Buy (Köp) 2 NVDA, limit $120.20, valid today. Not filled by 16:14: delete it, don't chase.
2. Once bought: stop loss order to SELL (Sälj) 2 when the last price is at or below $118.00, limit $117.60, valid today.
3. At $122.00 (+1R): delete the stop loss, sell 1, and put a new stop loss on the other 1 at $120.00 (your entry).
4. At $124.00 (the target): delete the stop loss and sell the rest.
5. By 21:58 at the latest: delete the stop loss and sell what is left.
```

- A breakout call ("BUY STOP") starts with a stop loss order set to **buy** when the price
  rises to the level; delete it if it has not bought by the cut-off.
- The buy limit is 0.1R above the price and the stop loss's sell limit 0.2R below the stop
  (`limit_slack_r`, `stop_slack_r`), so both fill on a fast move. "Don't chase" means the
  backtest's late-entry numbers are for 3 minutes late, not more.
- Avanza's stop loss works on US stocks only in regular hours (15:30-22:00 your time), and
  you accept its terms once before the first one. It does not trigger while a sell order is
  out on the same shares, so the target and the time stop are sold by hand after deleting it.
  The helper tells you when (below).
  Not confirmed: that Avanza's stop loss can **buy** (its help pages were out of reach when
  this was written). If the app only offers a sell, buy by hand once the price trades at
  the level.
- Shorts say "shorting is not possible there", and a share too expensive for the risk gets no
  steps. Calls held back by a rule show no steps in the app.

## Time to sell

For each call it sent with Avanza steps, the helper plays the trade on the live bars every
minute, with the backtest's own exits (the same code that scores it after the close), and
sends a Telegram [D] message the moment it is time to act:

| When | Message |
|---|---|
| +1R reached (PRO exits) | `SELL HALF NVDA (16:32): it reached +1R, $122.00. If you bought: delete the stop loss, sell 1 (limit $121.80), and put a new stop loss on the other 1 at your buy price (about $120.00).` |
| Target reached | `SELL NVDA (16:51): it reached the target, $124.00. If you bought: delete the stop loss, then sell 1 (limit $123.80).` |
| Stop hit | `NVDA hit the stop, $118.00 (16:40). Your Avanza stop loss should have sold it: check that it did, and sell now if not.` |
| 3 minutes before the time stop | `TIME TO SELL NVDA: out by 21:58 at the latest (the time stop). If you still hold it: delete the stop loss and sell what is left (last $121.30; a limit of $121.10 should fill).` |

- Each message goes once. One seen more than 2 minutes late (`fresh_minutes`, say after a
  restart) is not sent: the price may have moved on.
- It watches the IEX bars, so a target touched by a cent on another exchange can be missed,
  and the messages come up to a minute after the bar (the job runs each minute). The sell
  limit sits 0.1R under the price (`limit_slack_r`) so it fills if the price slips back.
- It does not know whether you bought, hence "if you bought". Shorts and calls too dear
  for your money get no messages. `telegram: false` turns these off with the calls.

## A trader's rules

What experienced day traders do besides spotting patterns: cutting the day short, staying
out of the scheduled market-wide news, and not trading a stock that is too expensive to get
in and out of. A call a rule holds back is **still recorded and scored** but sent to no one,
so the app can show whether each rule helped ("Do the rules and Claude help?").

| Rule | What it does |
|---|---|
| Day stop | No more calls today after 3 of the calls sent lost in a row, or once they lost 2% of the money together (-4R at 0.5% risk a call). Each call counts from its exit, played on the live bars with the backtest's exits and costs. A Telegram message says when it hits. |
| News calendar | Inflation (CPI) and jobs-report days (08:30): no calls before 10:00. Fed decision days (14:00, press conference 14:30): no calls from 13:30. Dates in `papertrader/d/events.py`, through Dec 2027; the page says how far they reach. |
| Wide spread | No call when the live spread is over a quarter of the risk (`max_spread_r`). The free plan's quote is IEX's, which is never tighter than the whole market's, so this errs on the side of skipping. |
| Halt | A busy stock with no trades for 5+ minutes in the 15 before the signal was probably halted (a limit up/down pause lasts 5 minutes): no call. |

These rules limit losses and bad fills; they do not create an edge.

## Claude's second opinion

Each call about to be sent (fresh, let through by the rules, on the Telegram list) goes to
Claude first. Claude reads what a
day trader looks at: the call and the backtest's odds, the stock's day so far (5-minute bars
and the last 15 minutes, VWAP, the day's high and low, the opening range, yesterday's levels,
the pre-market range, the gap and ATR), the market (SPY), and **today's headlines**, which
the rules alone cannot read (an offering is not an FDA approval). It answers **take or skip**,
how confident, whether the news supports the trade, why, and what would make it fail. The
answer goes out with the call:

```
AI second opinion (judged live, not tested): SKIP, medium confidence. News against the trade.
It is fading under VWAP after pricing an offering. Risk: a squeeze above the morning high.
```

- **The calls to look at first** start with three green circles, the only emoji in any
  message, so they show at a glance on the phone's lock screen:

  ```
  [D] 🟢🟢🟢 TAKE IT ON AVANZA: 12 NVDA (Claude says take, high confidence) 🟢🟢🟢
  ```

  That needs all three: Claude said **take**; the call can be copied on Avanza (a buy, since
  an ISK cannot short; at least one whole share within the risk; known backtest odds, so the
  message carries the Avanza steps); and the backtest's average is **still positive after
  Avanza's courtage and exchange costs** (the message's "so about +x.xxR a trade"). Every
  other call looks as before. The circles are not a proven edge: Claude's opinion is judged
  only live, and "How sure" still says how far the backtest can be trusted.
- **The green circles' test**, written down on 13 Dec 2026 before any call counted for it,
  and not changed once calls are counted. Every call sent with the circles from then on is
  counted (`d_circle_calls`) and judged on its own score **after Avanza's costs** (the 16:20
  scoring; calls that never filled do not count). The days are the bets: t is the average
  of each day's total over its spread across days.
  - After **60** counted calls: an average **at or below 0R** fails; **above 0R with t of at
    least 2** passes; anything in between runs on, once, to **120**, where the same line
    passes and anything else fails.
  - Until then each circle message carries a second line, "Not proven yet: N of 60
    green-circle calls scored, x.xxR a call after Avanza's costs so far".
  - On a **fail** the circles stop by themselves: calls go out as before, with Claude's
    opinion, just without the circles. On a **pass** they stay, with the result on the
    second line. A pass means "keep copying small", not a proven edge.
  - Expect a fail: no setup had an edge after costs, and Avanza's costs are large against a
    day trade's move. The point is to stop copying a signal that has not earned it. The Day
    helper page, the 16:20 message and `papertrader d summary` show where it stands.
- **Not tested on the past, on purpose**: a language model remembers the market it was
  trained on, so a backtest of it would be meaningless (D_RESEARCH.md, fact 7). It is judged
  only forward: the app compares the calls Claude said to take with those it said to skip.
  It sees only data up to the signal's minute.
- **Cost**: about 1-3 US cents a call with Claude Opus 5.5 at low effort; with about 15 fresh
  calls a trading day, roughly $5-15 a month. A cap of $20 a month (`ai.monthly_usd`) inside
  D's $60 budget stops it; the page shows the month's spend. Claude Sonnet 5.5 costs about
  half (`ai.model`). It uses the ANTHROPIC_API_KEY already in `.env`.
- **Speed**: the call waits for the answer at most 40 seconds (`ai.timeout_seconds`), then
  goes out with "no opinion". If Claude's safety filter declines, the API retries once on
  another model, as for systems A to C.

## What happens when (New York time; Sweden is 6 hours later)

- **09:36** (15:36 in Sweden): it picks the day's stocks in play: the top 20 by dollar volume in the first 5 minutes against
  the same minutes of the 14 days before ($5+, ATR $0.50+), as the backtest does.
- **Every minute to 15:45**: the minute bars so far go through D's setup detectors. A new
  signal in the trade windows (09:30-12:00 and 15:00-16:00) becomes a call. The rules may
  hold it back. The fresh ones (the last 2 minutes) that pass and are on the Telegram list
  (`telegram_setups`) are reviewed by Claude and go to Telegram [D], at most 8 a day. The
  page shows all of them; the rest are marked "not sent (app only)".
- **Every minute to the close**: the calls it sent are played on the live bars, with a
  message when it is time to sell (+1R, the target, the stop, or the time stop).
- **16:20**: each call is scored on the full market's minute bars with the backtest's own
  exits and costs; a Telegram message gives the day, the record so far, and how the calls
  held back and Claude's take and skip calls did.

## Where to see it

- The app: **System D > Day helper** (`/day`, the System D tab): today's calls, the live record per setup,
  the stocks in play, and every setup's odds.
- `docker compose exec app-d papertrader d odds`: the odds table in the terminal.
- `docker compose exec app-d papertrader d summary`: D's live record in plain text (the machine
  against SPY, its orders, the helper's record, Claude's take against skip, data and jobs).

## Settings (`desk.helper` in `config/d.yaml`)

`enabled`, `first_call` (09:36), `last_call` (15:45), `score_time` (16:20), `setups`,
`telegram`, `telegram_setups` (gap_go, earnings_drift, gap_fade: the only ones sent; add a
setup's name to have it sent too, or leave the list empty to send none), `max_alerts` (8),
`fresh_minutes` (2), `risk_per_trade` (0.5% of
`desk.avanza.capital_sek`, for the size shown). The Avanza steps use `desk.avanza`:
`limit_slack_r` (0.10), `stop_slack_r` (0.20), `timezone` (Europe/Stockholm).

`rules`: `enabled`, `losses_in_a_row` (3), `daily_loss` (0.02), `news_wait_minutes` (30),
`fed_cutoff` (13:30), `max_spread_r` (0.25), `halt_minutes` (5), `halt_lookback` (15).
`ai`: `enabled`, `model` (claude-opus-5-5), `effort` (low), `max_tokens`, `monthly_usd` (20),
`timeout_seconds` (40).

## Known limits

- Live prices come from Alpaca's free IEX feed (one exchange, a few percent of all
  trading). Prices are close to the full market's; volume is not, so today's first-minute
  dollars are scaled to the full market's by the day's median ratio before ranking. The
  scoring uses the full market's bars.
- News comes from Alpaca's live headlines (available on D's login since 2026); the backtest
  used SEC filings in their place.
- The day stop and the halt check read the IEX bars, so they can differ a little from the
  full market's; the scoring after the close uses the full market's.
- The release dates were collected from the BLS and Fed schedules on 5 Dec 2026 (the Fed
  calls its calendar tentative). The August 2027 jobs report is missing (not confirmed). Add
  the next year's dates each December.
- Avanza cannot short US stocks, and Mini-class courtage and currency exchange cost about
  0.5% each way, so most intraday stops are too close for a trade to pay there.
