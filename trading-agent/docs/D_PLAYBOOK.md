# System D's playbook: the setups, as exact rules

The craft of experienced day traders and the research, written so a computer can test
it. Every setup here is code in `src/papertrader/d/setups.py`, and the same code runs in
the backtest (phase D2) and, later, live (phase D5). Each card says where the idea comes
from. The numbers are the sources' own or plain defaults; **none was tuned on our data**.
Tuning comes in phase D3, on the training years only.

## Words used

- **Minute m**: minutes since 09:30 New York (bar m covers 09:30+m to 09:31+m). A signal
  at minute m uses only bars up to and including m; the trade starts at minute m+1.
- **ATR**: the average daily range of the last 14 days, in dollars, on today's terms
  (splits handled). **R**: the risk of a trade, entry to stop. Results are in R.
- **Stocks in play**: each day, the 20 stocks with the highest **relative volume** at
  09:35 (dollars traded in the first 5 minutes against the same 5 minutes of the 14 days
  before), among stocks at $5 or more, ATR $0.50 or more, relative volume 1 or more
  (Zarattini, Barbon, Aziz 2024; SMB Capital's "stocks in play").
- **VWAP**: the average price of the day, weighted by volume, from 09:30.
- **News**: something made public about the company since 16:00 the trading day before.
  In the backtest (2016-2024): an SEC filing, stamped to the second (8-K, 6-K, 10-Q, 10-K,
  20-F, 40-F, offerings 424B, takeovers SC TO-T / SC 14D9 / 425, activist stakes SC 13D);
  live: a headline (Alpaca / Benzinga, which has no older headlines for D's login).
  **Earnings news**: an 8-K with item 2.02 (results of operations), or a headline about
  results, EPS, revenue or guidance. A stock whose company is not found at the SEC has
  **unknown** news: the four news setups leave it alone.
- **Windows**: trades open 09:30-12:00 and 15:00-16:00. Signals in 12:00-15:00 are only
  scored ("midday", shadow). Everything is closed by 15:58, except the overnight sleeve.

## Exits (trade management)

| Profile | What happens |
|---|---|
| EOD | The stop, otherwise out at 15:58 (as in the opening-range research) |
| PRO | At +1R half is sold and the stop moves to break-even; the rest at the target, the stop or the time stop |
| TARGET | The stop or the target, otherwise the time stop |
| TIMED | The stop, otherwise out at a fixed time |
| TRAIL | Out at the next open after a close beyond the trail line (VWAP or the noise boundary, whichever is closer) |

Fills: a stop that the price jumps through fills at the worse opening price; targets are
limit orders, filled only when the price trades a cent through them. Minute bars do not
say whether the high or the low came first, so the results use the standard guess: a bar
that closed up went open, low, high, close; one that closed down went open, high, low,
close (a flat bar counts against the trade). Next to it the scorecard shows the worst
case (the stop always first; on the bar a stop order fills, only the stop is checked).
Every trade pays half the spread, slippage (more at the open and on stops) and the sell
fees (`papertrader d costs`); limit fills pay only fees.

(D2's first run used only the worst case. It decided the opening-range breakouts, whose
stops are a tenth of a day's range and often sit inside one minute's bar, so both are
now shown; the change was agreed before any rerun.)

R is never less than 5% of ATR (a stop a few cents away would make any result look
huge); for TRAIL, which has no fixed stop, R is at least a quarter of ATR. A trade whose
price target is less than 1R away is skipped. On half days (13:00 close) everything is
closed two minutes before the close.

## The setups

| # | Setup | Rules (long; short is the mirror image) | Exit | Source |
|---|---|---|---|---|
| 1 | Opening-range breakout `orb5`, `orb15`, `orb30` | In play. The opening range (first 5, 15 or 30 minutes) closed up -> buy stop at its high (closed down -> sell stop at its low), active until 12:00. Stop 10% of ATR from the entry | EOD | Zarattini, Barbon, Aziz 2024; Crabel 1990 |
| 1b | Opening-range breakout as published `orb5_paper` | In play. The first 5-minute candle closed up -> buy at 09:35's open (down -> sell; flat: nothing). Stop 10% of ATR from the entry. Added after D2's first run, to check our version (1) against the paper's own rule, unchanged | EOD | Zarattini, Barbon, Aziz 2024 |
| 2 | Gap-and-go `gap_go` | In play, news before the open, gap +3% or more. Minutes 5-60: a close above both the pre-market high and the 5-minute range high, above VWAP. Stop: the 5-minute range low (at most 1 ATR away). Target 2R | PRO | SMB Capital; Aziz; Chan 2003 (news moves continue) |
| 3 | Gap fade `gap_fade` | In play, **no** news, gap 3% or more. Minutes 15-90: a close below the 15-minute range low and below VWAP -> short. Stop: the 15-minute range high. Target: half the gap filled (skipped if less than 1R) | PRO | Chan 2003 (moves without news reverse) |
| 4 | First pullback `first_pullback` | In play. The day's high is at least 0.5 ATR above the open; since that high the price came back to within 0.1 ATR of VWAP or the 20-minute average without closing below VWAP; now a close above the bar before. Minutes 15-150. Stop: the low since the high. Target 2R | PRO | Bellafiore / SMB "first pullback"; Raschke (Holy Grail) |
| 5 | VWAP reclaim `vwap_reclaim` | In play, minute 30 on. The 15 bars before closed below VWAP; this bar closes above it on 1.5x their average volume. Stop: their lowest low. Target 2R | PRO | Brian Shannon (VWAP) |
| 6 | Failed breakout `failed_breakout` | In play, minutes 30-150. In the last 10 bars the price went 0.1 ATR or more above yesterday's high, and this bar closes back below it -> short. Stop: the highest high of those bars. Target 2R | PRO | Raschke & Connors, "Turtle Soup"; Crabel |
| 7 | High-of-day momentum `hod_momentum` | In play, long only, minutes 30-150 and 15:00-15:45. A new high of the day, closing in the top quarter of the bar, on 2x the day's average bar volume, above VWAP. Stop: the lowest low of the last 10 bars. Target 2R | PRO | Momentum traders; Aziz |
| 8 | Strong stock, weak market `rs_leader` | In play, long only, minutes 30-150. SPY down 0.4% or more from its open, the stock up 1% or more and above VWAP; SPY closes above its last 5 bars' high (the market bounces). Stop: VWAP - 0.1 ATR. Target 2R | PRO | Relative strength (SMB, Minervini) |
| 9 | Overstretched snap-back `snap_back` | In play, **no** news. Minutes 30-150 and 15:00-15:45. The close is 0.75 ATR or more above VWAP, then a down bar closing below the bar before -> short toward VWAP. Stop: the day's high. Target: VWAP (skipped if less than 1R) | TARGET | Chan 2003; mean reversion to VWAP |
| 10 | Narrow-range breakout `nr7_orb` | In play, and yesterday was the narrowest day of 7 or an inside day. The first close outside the 15-minute range, either way, minutes 15-150. Stop: the other side of the range. Target 2R. (Only stocks that are also in play have minute data: few trades) | PRO | Crabel 1990 (NR7) |
| 11 | Earnings day-1 drift `earnings_drift` | In play, earnings news before the open, gap 4% or more. Minutes 15-120: a close above the 15-minute range high, above VWAP. Stop: the 15-minute range low | EOD | Post-earnings drift; Zarattini et al. |
| 12 | Market noise-area momentum `noise_spy`, `noise_qqq` | Every 30 minutes from 10:00: a close above the "noise area" (the average move from the open at that minute over 14 days, around the open and yesterday's close) -> buy; below -> sell. Trail: VWAP or the boundary | TRAIL | Zarattini, Aziz, Barbon 2024 ("Beat the Market") |
| 13 | Last half hour `last_half`, `last_half_big` | SPY at 15:30 in the direction of its first half hour (yesterday's close to 10:00); `_big` only when SPY moved 1% or more by 15:30. Stop 0.25 ATR | TIMED (15:58) | Gao, Han, Li, Zhou 2018; Baltussen et al. 2021 |
| 14 | Overnight hold `overnight` (shadow) | At 15:55 the 3 in-play stocks up most from their open and within 1% of their high; sold at the next open. R = 1 ATR | next open | Lou, Polk, Skouras 2019 |
| 15 | Gold `noise_gld` | Setup 12 on GLD | TRAIL | as 12 |
| 16 | Bitcoin `noise_btc` | Setup 12 on BTC/USD, its "open" at 09:30 New York, only in the windows, Alpaca's crypto fee (from 2021) | TRAIL | as 12 |

## Swing: earnings drift held for days (after D2)

D2's day trades all lost after costs, but holding a stock in the direction of its
earnings gap paid a little whatever the entry minute. The research says that drift lasts
weeks: prices underreact to earnings (Bernard and Thomas 1989), and the stock's own
reaction around the release measures the surprise (Chan, Jegadeesh and Lakonishok 1996;
Brandt, Kishore, Santa-Clara and Venkatachalam 2008). Fixed before the first run
(`desk.swing`, `papertrader d swing`):

| Rule | |
|---|---|
| Signal | An earnings release (SEC 8-K item 2.02) is news for a session (16:00 the day before to 16:00), and the stock closes that day 1 ATR or more from the close before: up -> buy, down -> sell short |
| Stocks | D's trade universe: $5 or more, $20M a day or more on average |
| Entry | The next day's open (an alert the evening before; copyable on Avanza for longs) |
| Stop | 2 ATR from the entry, checked on each day's low or high; a gap through it fills at the open. That distance is R |
| Exit | The close after 20 trading days (judged on these); 5, 10, 40 and 60 days are shown |
| Next to it | A random twin (same stock and direction, a random day of the same year at least 5 days from its earnings, its own ATR), the same trade entered a day late, and SPY over the same days |
| Not scored | Trades that would run into the sealed holdout (2025 on) |

## Process rules (from experienced traders, enforced in code)

- Trade only stocks in play; one attempt per setup, stock and day.
- Grade every setup (from phase D3, by its measured edge); size up only on the best.
- Cut losers at the stop; never average down; never move a stop away.
- At +1R take half off and move the stop to break-even (PRO).
- Stop for the day after 3 losses in a row, or at -2% (risk manager, phase D5).

## Details the backtest needs

- The stocks in play are chosen at 09:35 among the 50 whose whole day was downloaded
  (the top 50 by relative volume, phase D1), so the backtest's top 20 is the same list
  the live desk would have had.
- News in the backtest comes from SEC filings (`papertrader d data filings`, matched to
  the stocks by ticker or by company name); without them the four news setups (2, 3, 9,
  11) sit out.
- Bitcoin: its "yesterday's close" is the last price before midnight New York, its ATR
  comes from its own 24-hour days.
- Random twins: a random minute of the setup's window (the same rules' minutes), with the
  stop and target the same distance from the entry; for the last half hour a coin flip
  for the direction instead; for the overnight sleeve a random stock in play.
- Late entries keep the alert's stop and target prices; R is measured from the late fill.

## How each setup is judged (phase D2 on, docs/PREREGISTRATION.md before trading)

- Years: develop on 2016-2023, check on 2024; **2025 onward is the sealed holdout**, opened
  once at the end. The backtester refuses those dates.
- Next to every setup: the same trades with **random entries** (same stocks, days,
  direction, risk and exits): the entries must beat chance.
- **Edge decay**: the same trades entered 1, 3, 5 and 10 minutes late. Only setups whose
  edge survives a 3-minute delay can be sent to you for copying.
- Gate to paper trading: 300+ trades, +0.08R or more per trade after costs, profit factor
  1.2+, positive in 5 of 8 development years and in 2024; then (phase D3) the deflated
  Sharpe ratio and the probability of backtest overfitting.
