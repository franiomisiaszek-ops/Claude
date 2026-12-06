# System D's strategy lab: rules fixed before testing

After D2's day trades and the swing test failed (docs/D_RESEARCH.md), five research reviews
(2 Dec 2026) agreed on where retail edges can still survive: trades that are nearly free
(index funds at the official open or close) and event trades held for weeks, where costs
are small next to the move. This file fixes every rule and the pass bar **before** any of
these strategies is run on our data (it is committed first; the git history shows it).
Nothing here may be tuned after seeing results; a changed rule is a new, separately
counted test.

## The pass bar (stricter than D2's: many tests have now been run)

On the development years 2016-2023, net of costs:

- at least 50 trades (or 60 months for the monthly portfolio);
- mean net return per trade above 0 with **t >= 3.0** (Harvey, Liu and Zhu 2016: with many
  tests, t = 2 is not enough); t >= 2 is reported as "promising", nothing more;
- better than its random twin (the same instrument, direction and holding time on random
  days of the same year, seeded);
- positive in at least 5 of the 8 years, and positive in 2024 (the check year);
- for long-only stock strategies: better than SPY over the same days.

2025 onward stays sealed (opened once, at the very end, for what passed).

## Costs

- Official open or close (market-on-open / market-on-close, Alpaca "opg"/"cls"): half of
  the half-spread for the instrument's liquidity (D1's spread tiers; SPY: 0.5 bp), plus the
  SEC and FINRA fees on sells.
- Any other time (e.g. 15:30): the half-spread, plus slippage (D1's cost model).
- Avanza: index ideas are copied with Avanza Markets certificates (no courtage at 1,000 SEK
  or more, no currency exchange); long stock trades pay about 1.0% a round trip
  (courtage 0.25% and currency exchange 0.25%, each way), shown as "after Avanza".

## The strategies (lab v1: data already downloaded)

| Name | Rule | Source |
|---|---|---|
| `tlt_month_end` | Buy TLT at the close of the 5th-to-last trading day of each month; sell at the close of the last trading day | Hartley & Schwarz (Treasury index extension) |
| `pension_pair` | At the close of the 5th-to-last trading day, SPY's return so far this month minus TLT's: if +2 points or more, own TLT and short SPY (equal dollars); if -2 points or less, the reverse; out at the last trading day's close | Harvey, Mazzoleni & Melone 2025; Etula et al. 2020 |
| `overnight_selloff` | SPY, QQQ and IWM separately: if the 15:49 price is 1% or more below the day's open, buy at the close and sell at the next open (judged on the three together; every night is shown as a baseline) | Boyarchenko, Larsen & Whelan 2023 |
| `rsi2` | SPY and QQQ: when RSI(2) of daily closes is below 10 and the close is above its 200-day average, buy at the close; sell at the first close above the 5-day average (no stop) | Connors |
| `activist_13d` | An original SC 13D (a 5%+ stake with intent) on a stock in D's trade universe: buy at the first open after the filing; hold 60 trading days (20 and 120 shown). One per stock per 60 days | Brav, Jiang, Partnoy & Thomas 2008 |
| `reversal_monthly` | At each month-end close, among liquid stocks ($5+, $20M+ a day): the 21-day return minus beta x SPY's, divided by its volatility (beta and volatility from the 252 days before). Own the 25 lowest (equal weight), leaving out stocks with an earnings release in those 21 days; a stock held stays while in the lowest 40%. Rebalance at the next month-end close; judged on its monthly return minus SPY's | Blitz et al. 2013; Da, Liu & Schaumburg 2014 |

Cheap re-checks, shown but not expected to pass (weak or decayed in recent evidence):

| Name | Rule |
|---|---|
| `turn_of_month` | Buy SPY at the last trading day's close, sell at the close of the 3rd trading day |
| `gld_overnight` | GLD from every close to the next open |
| `btc_night` | Bitcoin from 16:00 New York to 09:30 the next trading day (2021-2024; the cost of a spot-Bitcoin fund at the open and close, 2 bp a side) |

## How the rules meet the clock (implementation notes, not changes)

- Nothing trades at a price it has not seen. `overnight_selloff` and `rsi2` decide at
  15:49 (11 minutes before the close, when market-on-close orders must be in), with that
  minute's price in place of the close; `pension_pair` measures the month so far to the
  close of the day before it trades; `reversal_monthly` decides on the month-end close
  and trades at the next open; `activist_13d` buys at the first open after the filing.
- Random twins: the same instrument, direction and holding time from a random day of the
  same year; for the monthly portfolio, 25 random liquid stocks each month (compared
  before costs, since the selection is what is judged).

## Run it

```
docker compose exec app-d papertrader d lab                   # everything, 2016-2024
docker compose exec app-d papertrader d lab --only rsi2       # one strategy
```

The report and every trade are saved under `D_DATA_DIR/backtests/` (`*-lab-*`).

## Lab v2: premium sleeves and the machine (fixed 3 Dec 2026, before any test)

A second round of five research reviews (volatility premia, leveraged trend, crypto,
structural edges, combining edges) found the most robust remaining sources of return are
risk premia harvested with rules that avoid their crashes, combined into one portfolio
with a fixed risk budget. These are not "free money": each earns a premium for a risk,
so each is judged against simply holding that risk.

**Data (free, downloaded once, then nightly):** Cboe VIX and VIX3M daily closes; FRED
3-month T-bill rate (DTB3); Binance's public daily BTC/USDT and ETH/USDT bars (from
August 2017). Fund prices from D's daily bars (SPY, SSO, VIXY, SVXY).

| Sleeve | Rule | Benchmark | Source |
|---|---|---|---|
| `cash` | Idle money earns the 3-month T-bill rate (SGOV/BIL on Alpaca) | - | - |
| `spy_trend_2x` | At 15:49 each day: SPY above its 200-day average of closes (that minute's price as today's) -> hold 2x the S&P 500 (SSO) from the close; below -> T-bills. Also shown: the same at 1x and 1.5x | SPY held | Gayed & Bilello 2016; Faber 2007 |
| `vol_gated` | After each close: R = VIX / VIX3M, eVRP = VIX - 100 x sqrt(252) x stdev(SPY's last 10 daily returns). R < 1 and eVRP > 0 -> short volatility (-0.5x VIXY, as SVXY) from the next open to the next open; R > 1 and eVRP < 0 -> long volatility (+0.5x VIXY); otherwise T-bills | -0.5x VIXY always held | Zarattini, Aziz & Mele 2025; Simon & Campasano 2014 |
| `crypto_trend` | BTC and ETH, each half the sleeve's risk. For each lookback N in 20, 30, 60, 90, 150, 250, 360 days: in when the close is the highest of N closes, out when it falls below a trailing stop (the higher of the last stop and the middle of the N-day high-low range); signal = the average. Weight = signal x 25% / its 90-day volatility, at most 100%; rebalanced when the signal changes or the weight is 20% off. Costs 0.25% a side | BTC/ETH 50/50 held | Zarattini, Pagani & Barbon 2025 |

**A premium sleeve passes** if on 2016-2023 (crypto: 2018-2023): its Sharpe ratio over
T-bills is 0.4 or more and at least its benchmark's; its worst drawdown is at most 60% of
the benchmark's (`vol_gated`: at most 35% in absolute terms); and 2024 is positive.

**The machine** (`papertrader d machine`): the daily returns of every sleeve that passed
here or in lab v1, each scaled to the same risk (its 60-day volatility, at most 2x), then
the whole scaled to 10% yearly volatility (at most 1.5x gross); idle money in T-bills;
`vol_gated` at most 25% of the capital. Drawdown ladder from the high-water mark: risk
100% while the drop is under 8%, 75% to 12%, 50% to 16%, 25% beyond (one step back up
for every 4% recovered). Kill rule per sleeve: its risk is halved after a one-sided CUSUM
alarm on its volatility-scaled returns (reference: half its expected Sharpe), and it is
switched off at a second alarm. Reported against SPY and 60/40 (SPY/IEF): yearly return,
Sharpe, worst drawdown, worst year.

### Run lab v2

```
docker compose exec app-d papertrader d data extra     # once (and to refresh): Cboe, FRED, Binance
docker compose exec app-d papertrader d machine        # the sleeves, their verdicts, the machine
```

The report is saved under `D_DATA_DIR/backtests/` (`*-machine-report.txt`).

**Results (3 Dec 2026, 2016-2024):** `vol_gated` and `crypto_trend` passed, `spy_trend_2x`
did not (no better than holding SPY). The machine of the two: 12.7% a year, 8.3%
volatility, Sharpe 1.25, worst drawdown -8.9% (SPY: 12.6%, 17.6%, 0.65, -34.2%); 2024
+15.0%. Lab v1: nothing passed (near misses: `tlt_month_end` t = 2.3, `rsi2` t = 2.5).

**Opening the holdout (once):** `papertrader d machine --open-holdout` runs the same rules
and the same choice of sleeves on through the sealed years to the last day with data,
and records the opening with a fingerprint of the rules (`meta/holdout.json`); any later
opening says so. Improvements made after this are judged on 2016-2024 and on paper only.

**The holdout (opened 3 Dec 2026, 2025-01-01 to 2026-12-02): the machine did not hold up.**

| | CAGR | vol | Sharpe | worst |
|---|---|---|---|---|
| machine | +1.6% | 6.7% | -0.32 | -7.7% |
| SPY | +12.4% | 17.7% | 0.53 | -19.0% |
| 60/40 | +7.5% | 10.9% | 0.36 | -11.0% |
| `vol_gated` | -2.5% | 28.9% | -0.08 | -25.6% |
| `crypto_trend` | +1.8% | 10.0% | -0.16 | -12.3% |

By year: 2025 +5.4%, 2026 (to 2 Dec) -2.3%. It earned less than T-bills. With about two
years of data the Sharpe ratio is known only to about +/-0.7 to 1.0, so the result does not
prove there is no premium, but it is far below the backtest's 1.25 (a true 1.25 gives a
result this bad about 5% of the time; a true 0.7, about 10%; a true 0, about 33%). Reading: the 2016-2024 numbers were
flattered by choosing, among many tested ideas, the two that looked best there. Verdict:
**no real money**. The machine stays on D's paper account unchanged, as a free forward
test; its Telegram plan no longer shows Avanza amounts (`desk.machine.avanza_copy: false`).
The holdout is spent: nothing can be tested on 2025-2026 again.

## The machine on paper (from 3 Dec 2026)

`papertrader.d.live` runs the machine on D's own Alpaca paper account with the
backtest's own functions, so live and backtest cannot drift apart:

- **21:30 New York, trading days** (`d_plan`): refresh the free data, add the latest
  Bitcoin/Ether closes from Alpaca, recompute the machine, store the next trading day's
  targets (each holding's share of the account) and send the plan on Telegram [D]. Avanza
  amounts for the crypto part (low-fee ETPs: 21Shares CBTC or Virtune Bitcoin Prime;
  21Shares ETHC) only with `desk.machine.avanza_copy: true`, off since the holdout.
- **09:35 New York, trading days** (`d_trade`): orders only for holdings that drifted 20%
  or more (and by at least $50), sells first: SVXY / VIXY / SGOV with limit orders 0.5%
  through the last price, BTC/ETH with market orders. Respects the pause switch.
- Known differences from the backtest: coins trade once a trading day at 09:35 (the
  backtest acted at each 00:00 UTC close, weekends included); Alpaca's paper account does
  not pay SGOV's distributions. Switch it off with `desk.machine.enabled: false`.

## Lab v3: insider buying and takeover bids (fixed 6 Dec 2026, before any test)

A third research round (6 Dec 2026: costs, event studies, Sweden, AI-read news) asked
what could still work for a small account. Its findings, in short:

- The one certain gain is cost. A US stock round trip on Avanza costs about 1.05%; a
  Stockholm main-list stock on Avanza Start (savings under 50,000 SEK) about 0.1%; a
  cheap ISK broker about 0.2-0.5% for US stocks.
- Of the published stock events, two survive both the recent evidence and our costs,
  and both can be tested on data the PC has or the SEC gives away. Insider purchases
  that are not routine (Cohen, Malloy & Pomorski 2012; clusters: Alldredge & Blank 2019)
  and takeover bids paid in a tender offer (a deal-risk premium: Mitchell & Pulvino
  2001). Dead or too weak after 1% costs: the earnings-announcement premium, buybacks,
  splits, dividend starts, S&P 500 additions, industry momentum, seasonality.
- Not tested this round: `eod_reversal` (needs 15:30 prices for about 500 stocks a day;
  D keeps minute bars only for the stocks in play), "lazy prices" (the 10-K texts are a
  very large download), index deletions (too few events), Swedish strategies (no free
  price history that keeps delisted stocks), AI-read news (only a forward test can judge
  it; the backtest years are before the models).

About 41 ideas have been tested on these years, so the bar is higher than lab v1's.

### The pass bar (lab v3)

On 2016-2023, after D's US costs (lab v1's cost model):

- at least 100 trades;
- the mean of (net return minus SPY's return over the same days) above 0 with **t >= 3.5**,
  where t counts each calendar month once: the trades bought in a month are averaged
  into one number, and t is taken over the months (so 30 stocks bought in the same crash
  are one bet, not 30);
- better than its random twin (net);
- net minus SPY positive in at least 5 of the 8 years, and in 2024.

A pass earns a forward test on paper, nothing more: lab v2's machine passed on these
years and then failed its holdout. Shown, never judged: the result after Avanza's ~1.05%
and after a cheap broker's ~0.40% a round trip, the other holding times, and the
diagnostics below. 2025 onward cannot be used (the holdout is spent).

### `insider_clusters` (the rule announced after lab v2, made exact)

- Data: the SEC's Insider Transactions Data Sets (Forms 3, 4 and 5 by quarter, free),
  2013 Q1 to 2024 Q4. Original Form 4 filings only (no amendments, no Form 5).
- A purchase: a non-derivative transaction coded P, acquired (A), with shares and price
  above 0; its value is shares x price.
- An insider: a reporting owner whose relationship includes Officer or Director (a
  ten-percent owner or "other" alone does not count). A filing counts as one insider (its
  first such owner by SEC number), so a joint filing by a director and a family trust is
  one person.
- Routine: an insider whose open-market trades (P or S) at that company fell in the same
  calendar month in each of the three calendar years before. Their purchases are left out.
  Insiders without that history count.
- A cluster: on a filing date F, the non-routine purchases filed in the 10 trading days up
  to and including F come from 2 or more different insiders and add up to $100,000 or
  more. The event is the first such F. Buy at the open of the first trading day after F:
  the data carries no time, and a filing dated F is public by 17:30 New York that day.
  One trade per stock per 63 trading days.
- The stock: the company's symbol in D's history, by its SEC number (D's SEC map). If
  that gives several symbols, the one filed on the form; otherwise the busiest one. It must
  be in D's trade universe on the entry day ($5+, $20M+ a day).
- Hold 63 trading days and sell at the close (21 and 42 shown). A stock that stops
  trading is sold at its last close.
- Random twin: the same stock, a random 63-day window starting in the same year.
- Diagnostics (shown): entering one day later; clusters with the CEO or CFO among the
  buyers (by title).

### `tender_offer` (takeover bids paid through a tender offer)

- The event: the first SC TO-T (a third party's tender offer for the shares) or SC 14D9
  (the company's answer to one) on a company in D's SEC filings. Buy at the first open
  after the filing was accepted. One per stock per 252 trading days. The stock must be in
  D's trade universe on the entry day.
- Sell at the close on its last trading day (the deal closed and the shares were bought
  out), or after 120 trading days, whichever comes first. A trade still open at the end of
  the window is not scored.
- Random twin: the same stock and the same holding time, from a random start in the same
  year.
- Diagnostics (shown): the holding time, the share of bids that ended in a buyout (the
  stock stopped trading within 120 days), and the mean return when it did not.

### Run lab v3

```
docker compose exec app-d papertrader d data insiders   # once: the SEC's insider files, about 600 MB
docker compose exec app-d papertrader d lab3            # both strategies, 2016-2024
```

The report and every trade are saved under `D_DATA_DIR/backtests/` (`*-lab3-*`).

**Results (December 2026, 2016-2024): nothing passed.**

| | trades | net minus SPY | t (by month) | good years | 2024 | net | random twin |
|---|---|---|---|---|---|---|---|
| `insider_clusters` | 1,480 | +2.2% | 0.8 | 5/8 | +0.4% | +7.2% | +9.1% |
| `tender_offer` | 138 | -3.3% | -2.5 | 2/8 | -12.5% | +0.8% | +8.7% |

- `insider_clusters`: the average beats SPY, but it is noise. Half the trades beat SPY,
  the years swing from +8% to -6%, and t is 0.8 against the 3.5 needed. The same stocks on
  random days of the same year did better (+9.1% against +7.2%), so the gain comes from
  the kind of stock insiders buy (small, beaten down, risky), not from their timing. The
  CEO/CFO subgroup looked better (+3.2% against SPY), but that is a subgroup picked after
  seeing the results, and with the holdout spent it cannot be checked on other years.
- `tender_offer`: clearly negative. Note on the implementation: SEC filing histories list
  an SC TO-T under the bidder as well as the target, and the data does not say which is
  which. So most of the 138 trades were bidders: only 27% stopped trading within 120 days.
  This does not change the verdict. The deals that did close, the best case, made +0.1%
  net (-1.3% against SPY): by the first open after the filing, the bid is already in the
  price.

With lab v3, about 43 ideas have been tested on 2016-2024, and none has a verified edge
after costs. No further stock-event tests are planned on these years.
