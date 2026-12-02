# System D, "The Desk": the AI day-trading desk

D is a day trader for US stocks. It finds the day's best opportunities, trades them on
its **own Alpaca paper account** and sends you alerts you can copy by hand on Avanza.
It is **not part of the A/B/C experiment** and never changes how they decide. It is
built in eight phases; each ends with tests, these docs, a commit and a short report.

Everything is **paper trading**. There is no live-trading code path.

## What it will be (all phases)

```
data plant -> stocks in play + today's regime -> playbook setups (code)
  -> pattern intelligence (models + look-alikes, which also filter)
  -> the AI desk for the best few (quick check -> bull and bear -> head trader)
  -> risk manager (fixed rules) -> execution (Alpaca paper) -> trade manager
  -> journal -> weekly research lab and tournament -> back into the playbook
side by side: D0 rules only, D1 + models, D2 the full desk (trades), D-AI, SPY, you
```

Running cost target: about $50 a month (Claude about $45-55 with a $60 cap; free data).

| Phase | What | Status |
|---|---|---|
| D1 | Foundations: D as a system, its data plant, universe, cost models | **built** (needs your set-up, below) |
| D2 | The playbook (setup cards) and an honest minute backtester | **built**; its first numbers wait for your OK |
| D3 | Pattern intelligence: features, meta-labeler, look-alikes, chart model | next |
| D4 | The AI desk (Claude), with its budget | stops for your OK on the budget |
| D5 | The live loop: streaming, risk manager, orders, trade manager | |
| D6 | Your side: Telegram alerts, the Avanza mirror, the "Day desk" page | |
| D7 | Self-improvement: weekly research lab, tournament, journal | |
| D8 | Pre-registration, 2 weeks of practice, then paper trading | |

## Facts it is designed around (researched Nov 2026)

1. **Most day traders lose.** In Brazil, 97% of people who day-traded for 300+ days lost
   money (Chague, De-Losso, Giovannetti). In Taiwan the large majority lose after costs
   (Barber, Lee, Liu, Odean). In 2025's Alpha Arena, most AI accounts trading real money
   lost. D can only beat this with selectivity, low costs and discipline.
2. **Where the evidence is best:**
   - Opening-range breakouts on "stocks in play" (Zarattini, Barbon, Aziz 2024): strong
     in their 2016-2023 test, much weaker in replications once slippage at the open is
     counted.
   - Market intraday momentum: the first half-hour predicts the last (Gao, Han, Li, Zhou
     2018), linked to hedging flows (Baltussen et al. 2021); "Beat the Market"
     (Zarattini, Aziz, Barbon 2024) on SPY.
   - Big moves with news tend to continue; big moves without news tend to reverse (Chan
     2003).
   - Much of momentum's return is earned overnight (Lou, Polk, Skouras 2019).
   - Published edges shrink after publication, roughly by half (McLean, Pontiff 2016).
3. **Costs decide everything.** Alpaca's paper fills are at the quote with no market
   impact, so paper looks better than reality: D also reports results after a "realism
   haircut". On Avanza (US stocks in an ISK) courtage plus currency exchange is about 1%
   per round trip on small trades, and shorting is impossible.
4. The US pattern-day-trader rule ($25,000) was retired on 4 June 2026.
5. Alpaca allows about 3 paper accounts per login, and A, B and C use them: **D has its own
   login**, which also gives it its own data allowance.
6. Free real-time data is IEX only (a few % of US volume). D starts on it anyway ("scan
   wide, stream narrow") and measures what it misses; history from all exchanges (SIP)
   is free for backtests.
7. Language models memorize history, and masking names and dates does not stop it
   (Lopez-Lira, Tang, Zhu): the AI layer is only judged forward, never on replayed dates.
8. General time-series foundation models do poorly on stock returns zero-shot; tree
   ensembles are strong baselines (Rahimikia et al. 2025). Kronos (2025) gets a trial.
9. Reported LLM trading gains often vanish on longer, broader tests (FINSABER, 2025).

## Phase D1: the data plant (built)

D's market history lives in **Parquet files** (compressed, fast for minute data) in the
folder `D_DATA_DIR` from `.env` (inside the container: `/app/d-data`). The database only
keeps their manifest (table `d_data_parts` in the schema `sys_d`).

| Files | What | Why |
|---|---|---|
| `meta/symbols.parquet` | every US stock and ETF Alpaca lists, **delisted ones included**; kind stock / etf / other | warrants, rights, units, preferred and OTC are never traded |
| `meta/calendar.parquet` | trading days with open and close (half days too) | |
| `daily/2024.parquet` | daily bars as they traded, one file a year, with a `split` column | prices filters must be point-in-time |
| `open/2024/2024-03-15.parquet` | the first 15 minutes of every stock worth scanning, plus the pre-market of those that opened 1%+ away from the last close | picking stocks in play at 09:35, as a trader would |
| `full/2024/2024-03-15.parquet` | whole minute days (04:00-20:00) for the day's top 50 stocks in play and the fixed list (SPY, QQQ, IWM, DIA, GLD, VIXY, SMH, the sector funds) | the backtests of phase D2 |
| `crypto/2024/2024-03-15.parquet` | Bitcoin minute bars for the New York day | the Bitcoin "trader" |

How it stays honest:

- **Point-in-time universe.** On each day only stocks that traded the day before, cost
  at least $5 *as they traded then* (not split-adjusted: a stock that later did a reverse
  split really was cheap) and had enough dollar volume over the previous 20 days are
  scanned. Nothing from the day itself is used except its opening price (known at 09:30).
- **Splits.** Alpaca's split-adjusted prices change every time a company splits, so they
  are never stored. Instead each daily bar records the split since the bar before
  (measured from one download, with one day of overlap at year boundaries). A split is
  then never mistaken for a gap or a crash.
- **Survivorship.** Alpaca keeps delisted tickers, and `symbol_asof: "-"` turns its
  ticker mapping off so each ticker keeps the prices it traded under. `papertrader d data
  status` measures how many delisted tickers the history holds.
- **Stocks in play** are ranked by dollar volume in the first 5 minutes against the same
  minutes of the 14 days before (dollars, so splits do not matter), like the opening-range
  research. The first two weeks of the history are warm-up (too little before them).
- **Bad ticks** are flagged (`suspect`), never deleted, using only earlier bars: a high or
  low 15% away from the recent closes while the bar's own close stays near them.
- **Resumable.** Every finished file is recorded; a run first completes the latest days,
  then backfills from 2016. One download writes at a time (a lock file). Files are written
  whole (temporary name, then renamed). Stops with an alert before passing 30 GB.

**Cost models** (`papertrader d costs`):

- Backtests pay half the bid-ask spread by liquidity (1 bp for $500M+ a day up to 15 bp
  for thin stocks), three times wider in the first 5 minutes, plus extra slippage (half
  of that again; a full half-spread for stop exits), plus the SEC fee ($20.60 per $1M
  sold) and the FINRA fee on sells. Bitcoin pays Alpaca's 0.25% fee.
- Paper results get the "realism haircut": the slippage part, which paper fills leave out.
- Avanza: courtage 0.25% (minimum 1 dollar) and currency exchange 0.25%, both ways. A
  5,200 SEK position with its stop 3.9% below costs about 52 SEK, 0.26R: just over the
  0.25R limit for alerts worth copying. A 5% stop brings it to 0.20R.

**What runs:** the app-d container, with one job, `d_data`, at 20:30 New York (02:30 your
time) on trading days: it brings the history up to date, then backfills for up to two
hours. Its failures reach you on Telegram tagged [D]. D does not appear in the web app
or the hub's commands yet (phase D6).

Commands (run inside app-d):

```
docker compose exec app-d papertrader d data estimate     # measure, then: how big, how long
docker compose exec app-d papertrader d data download     # everything now (resumable)
docker compose exec app-d papertrader d data status       # what is there, survivorship
docker compose exec app-d papertrader d costs             # what trades cost
docker compose exec app-d papertrader d data filings      # D2: SEC filings, the news of 2016-2024
docker compose exec app-d papertrader d backtest          # D2: every setup over 2016-2024
docker compose exec app-d papertrader d swing             # earnings drift held for days
```

Set-up steps for your PC: [WINDOWS.md](WINDOWS.md), section "System D".

## Phase D2: the playbook and the backtester (built)

**The playbook** ([D_PLAYBOOK.md](D_PLAYBOOK.md)): 16 setups (22 variants, with the published breakout) from the
research and from experienced day traders, each written as exact rules in
`d/setups.py`: opening-range breakouts, gap-and-go and the gap fade (news decides which),
the first pullback, VWAP reclaim and reject, the failed breakout, high-of-day momentum,
strong stock in a weak market, the overstretched snap-back, narrow-range breakouts, the
earnings drift, the market's noise-area momentum (SPY, QQQ, gold, Bitcoin), the last half
hour, and the overnight hold (shadow). None of their numbers was tuned on our data.

**The backtester** (`papertrader d backtest`) replays every day from 2016 to 2024 the way
the live desk will trade it (phase D5), with the same code:

- At 09:35 it picks the 20 stocks in play (relative volume of the first 5 minutes, $5+,
  ATR $0.50+) among the 50 whose whole day was downloaded.
- Indicators are computed bar by bar from that bar and the ones before. A test cuts days
  short at many minutes and checks that no earlier value or signal changes.
- Fills: next open; stops jumped through fill at the worse open; targets need a tick
  through; inside a bar the standard guess (a bar that closed up went low first, then
  high), with the worst case shown next to it. Every trade pays spreads, slippage and fees
  (D1's cost model), and results are in R after costs.
- Next to every trade: a **random twin** (same stock, day, direction, risk and exits; a
  random minute of the setup's window, seeded) and the same trade **entered 1, 3, 5 and 10
  minutes late**, as when you copy an alert by hand.
- Each trade is labelled by which barrier it hit first (target, stop or time): the
  "triple-barrier" labels phase D3's models learn from.
- **2025 onward is sealed**: the backtester refuses those dates. It is opened once, at
  the end (phase D8).

**The scorecard** it prints: per setup, the trades and wins on 2016-2023, the average R
after costs, what costs took, the profit factor, in how many years it made money, 2024
alone, the random twin, the edge left 3 minutes late, the midday shadow, and the gate:
300+ trades, +0.08R or more, profit factor 1.2+, positive in 5 of 8 years and in 2024,
better than random; and how much rides on the fill guess (the worst case). Trades and
the report are saved under `D_DATA_DIR/backtests/`.

**First run (1 Dec 2026, 2016-2024, worst-case fills, no headlines yet): nothing passed.**
Before costs, the stock setups earned about 0R a trade (between -0.01R and +0.03R; the
opening-range breakouts -0.3R to -0.6R), so costs (0.1R to 0.4R a trade, about 1R for the
breakouts with their tiny stops) made every one of them lose. Only the market's
noise-area momentum had a small edge before costs (QQQ +0.12R, SPY +0.09R), and after
costs it was about zero. None beat its random twin by enough, and almost none was cheap
enough to copy on Avanza. What happened next (agreed with you): download the headlines,
add the standard fill guess next to the worst case, add the breakout exactly as
published (`orb5_paper`), run again, and only then decide on phase D3.

**Final D2 run (1 Dec 2026: standard fills, SEC news known for 93% of the stocks in play):
nothing passed.** The fairer fill guess lifted the opening-range breakouts (orb5 -1.65R to
-0.58R; the worst case is still -1.25R, so minute bars cannot settle trades with stops
that tight), and the published rule (`orb5_paper`, -0.69R) did no better than ours: their
small edge before costs (about +0.3R to +0.4R) is eaten by about 1R of costs at the open.
The news setups came out near zero: gap-and-go +0.02R (1,355 trades), earnings drift
+0.01R (2,505), gap fade -0.03R (282), snap-back -0.40R; none beat its random twin. The
twins of gap-and-go and earnings drift earned +0.07R and +0.08R: holding a stock in the
direction of its news gap paid a little, whatever the entry minute, and their costs were
small (0.03R to 0.06R, wide stops). No setup passed the gate or kept an edge 3 minutes late.

**The swing test (2 Dec 2026): nothing passed either.** Earnings drift held for days
(`papertrader d swing`; rules in [D_PLAYBOOK.md](D_PLAYBOOK.md), "Swing"), 10,308 long and
9,668 short trades in 2016-2023: held 20 days, longs +0.02R (profit factor 1.03, 3 of 8
good years) and shorts -0.03R; held 60 days, longs +0.11R, but every horizon trailed SPY
over the same days (-0.3% to -0.4% a trade) and the random same-stock twins did better
(+0.12R): what little the longs made was the market rising, not the earnings news. This
matches the newer research: the post-earnings drift found in older data (Bernard and
Thomas 1989) has largely disappeared in liquid US stocks (Martineau 2022, "Rest in Peace
Post-Earnings Announcement Drift"). Costs were not the problem here (0.05R).

**Where D stood after D2:** 22 day-trading setups and the swing test, on nine years of
minute and daily data with honest costs, found no edge that beats chance.

**Next (2 Dec 2026): the strategy lab.** Five research reviews agreed that retail edges
survive only where trades are nearly free (index funds at the official open or close) or
held for weeks around big events. The lab tests those ideas with rules fixed before the
run and a stricter bar (t >= 3, because many ideas have now been tried):
[D_LAB.md](D_LAB.md).

**Honest limits, known before the first run:**

- Survivorship: the symbol list grows from about 5,100 (2016) to 11,400 (2024), so the
  early years still miss some delisted stocks (D1's status). Compare the years.
- News: Alpaca's headlines reach back only to spring 2026 on D's login (checked 1 Dec 2026
  with `papertrader d data news-check`), so for 2016-2024 the news setups (gap-and-go, gap
  fade, snap-back, earnings drift) read SEC filings instead (`papertrader d data
  filings`): every company's material filings, stamped to the second, from the SEC's free
  nightly file. Stocks are matched to companies by ticker, else by name; a stock not
  matched has unknown news and those setups leave it alone. The report says for what
  share of the stocks in play the news is known. Filings are not all news (and not all
  news is filed), so these four setups are tested on a stand-in.
- Avanza: with courtage and currency exchange about 1% a round trip, a day trade's stop
  must be about 4% away before copying costs 0.25R or less. Most intraday stops are much
  closer, so few day trades are worth copying by hand. The market and gold setups trade
  US funds (SPY, QQQ, GLD), which Avanza does not sell to Swedish savers.
- Minute bars hide what happens inside a minute; the conservative fills above make up for
  part of it. Paper and live trading (D5, D8) are the real test.

## Sources

- Zarattini, Barbon, Aziz (2024), "A Profitable Day Trading Strategy For The U.S. Equity Market"; Zarattini, Aziz (2023), "Can Day Trading Really Be Profitable?" (SSRN 4416622); Zarattini, Aziz, Barbon (2024), "Beat the Market" (SSRN 4824172)
- Gao, Han, Li, Zhou (2018), "Market Intraday Momentum", Journal of Financial Economics 129(2)
- Baltussen, Da, Lammers, Martens (2021), "Hedging Demand and Market Intraday Momentum", JFE 142
- Chan (2003), "Stock price reaction to news and no-news", JFE 70(2)
- Lou, Polk, Skouras (2019), "A tug of war: Overnight versus intraday expected returns", JFE 134
- McLean, Pontiff (2016), "Does Academic Research Destroy Stock Return Predictability?", Journal of Finance
- Chague, De-Losso, Giovannetti, "Day trading for a living?"; Barber, Lee, Liu, Odean, day traders in Taiwan
- Lopez-Lira, Tang, Zhu, "The Memorization Problem: Can We Trust LLMs' Economic Forecasts?" (arXiv 2504.14765)
- Li, Kim, Cucuringu, Ma, "FINSABER" (arXiv 2505.07078); Rahimikia, Ni, Wang, "Re(Visiting) Time Series Foundation Models in Finance" (arXiv 2511.18578); Kronos (arXiv 2508.02739)
- Jiang, Kelly, Xiu (2023), "(Re-)Imag(in)ing Price Trends", Journal of Finance
- Bailey, Borwein, López de Prado, Zhu (2017), "The Probability of Backtest Overfitting"
- FINRA Regulatory Notice 26-10 (intraday margin replaces the PDT rule, effective 4 June 2026); SEC Section 31 fee rate advisory 2026-2 ($20.60 per million from 4 April 2026)
- Alpaca docs: market data plans, paper trading, crypto fees; Avanza and ISK guides for courtage and currency exchange
