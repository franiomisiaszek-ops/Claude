# Ideas

Written by the weekly research run (`docs/RESEARCH_RUN.md`), at most three a week, most on
System D. Nothing here is built until the owner replies **"do idea N"** (in that run's session,
or in any session: "do idea N from docs/IDEAS.md"). "Park idea N" and "drop idea N" move it
below.

Each idea uses this format:

```
### N. Title (system; week of YYYY-MM-DD)
- What: the change in one or two sentences.
- Why it should work: the mechanism, with sources or our own numbers.
- Expected effect: an honest range, after costs (most ideas fail).
- Cost: money, AI spend per month, time to build.
- Risk: what could go wrong.
- Test (written before it runs): the rule, the data, the pass/fail line.
- Prompt: > the ready-to-use instruction for "do idea N".
```

## Open

None open.

The 13 Dec run also looked at, and did not write down: shadow-scoring a "news gap, open to close" trade
(its support is D2's random twins on 2016-2024, already-used data, and as a long-only day
trade it cannot pay Avanza's ~1%); an LLM-ranked stock portfolio (live evidence is under a
year and mixed, and it would need a new budget).

## Done

Built on 2026-12-13 ("do ideas 1 and 2"); live from the next update on the PC.

### 1. Credit the T-bill fund's payouts to the machine's paper record (D, data; week of 2026-12-13)
- What: `d_record` adds, next to the account's value, an "as if paid" value: for each SGOV
  (`desk.machine.cash_fund`) ex-date, the shares the paper account held at the close before it
  times the distribution per share, summed from 3 Dec 2026 and reinvested at T-bill rates.
  `d summary` and the /d page show the machine against SPY and T-bills on this value (the raw
  Alpaca value stays beside it). No change to how the machine decides or trades.
- Why it should work: Alpaca's paper accounts simulate no dividends or other corporate
  actions (Alpaca's paper-trading docs; `d/live.py` already notes it), while our T-bill and SPY
  benchmarks are recorded with dividends added back (`d/record.py`). So the machine's forward
  test is scored against benchmarks that get paid while it does not. SGOV's trailing yield is
  about 3.6% (Dec 2026); with most of the machine's money idle in SGOV, the record understates
  it by roughly 2-3% a year, more than the machine's whole holdout CAGR (+1.6%). Without this
  the forward test is biased toward "the machine lost to T-bills".
- Expected effect: no change to returns; the machine's paper record moves up by about 0.15-0.25%
  a month against both benchmarks, i.e. a fair verdict instead of a biased one. It will most
  likely not turn the machine into a winner (the holdout said it is weak), but it removes a
  known handicap.
- Cost: no money, no AI spend; about half a day to build (one new column in a new table, the
  distributions from Alpaca's corporate-actions API or the T-bill fund's total-return minus
  price-return closes already fetched).
- Risk: a wrong ex-date or share count over- or under-credits; the raw value is always shown
  next to it, so nothing is hidden. Existing D tables are frozen, so the credit goes in a new
  table (e.g. `machine_cash_credit`).
- Test (written before it runs): for each month from Dec 2026, the credit must equal, within
  0.02% of the account, (SGOV's dividend-added return minus its price return over the month)
  x the average SGOV value held, both from data the job already reads. Pass: every month
  within that line, checked by a unit test on a recorded month and by `d summary` showing
  both values. Fail: any month off by more, then the column is hidden until fixed.
- Prompt: > Do idea 1 from docs/IDEAS.md: add an "as if paid" value to D's machine record that
  credits the T-bill fund's distributions the paper account never receives, in a new table,
  shown next to the raw Alpaca value in `d summary` and on the /d page, with the monthly
  check as a test. Paper only; change nothing in how the machine decides or trades.

### 2. A pass/fail line, written now, for the helper's green-circle calls (D helper; week of 2026-12-13)
- What: write in `docs/D_HELPER.md` (and show on the Day helper page and in `d summary`) a
  pre-registered rule for the 🟢🟢🟢 calls (Claude says take, copyable on Avanza, backtest
  positive after Avanza): after **60** such calls scored, their mean result **after Avanza's
  costs** must be above 0R with t >= 2 (calls grouped by day, so one day's calls are one bet).
  Until then, and while it has not passed, the circle line adds "not proven yet: N of 60
  scored, so far x.xxR after Avanza". If after 60 the mean after Avanza is at or below 0R,
  the circles are dropped (the call still goes out with Claude's opinion, as now); between
  0R and t = 2, the count runs on to 120 once, then the same rule decides. Claude's second
  opinion stays on in every case; the take-vs-skip comparison is reported next to it.
- Why it should work: the circles are the one place where D asks the owner to put real
  money in, yet nothing written says when they have earned that. The backtest behind them is
  near break-even (gap-and-go +0.02R, earnings drift +0.01R before Avanza; about -0.30R after
  Avanza for a typical size, D_HELPER.md), and Claude's opinion can only be judged forward
  (D_RESEARCH.md fact 7). Live LLM stock-picking evidence is mixed: a nine-month live test
  looked good (Chen & Pu 2026, arXiv 2601.11958) while another live ten-month test found
  recurring reasoning failures (CNMV 2026, arXiv 2603.19944). A line fixed now stops a lucky
  or unlucky first few weeks from deciding, and caps what the owner can lose by copying an
  unproven signal.
- Expected effect: most likely the circles fail (no setup had an edge after costs, and
  Avanza's ~1% round trip is large against day-trade moves). Its value is the losses it
  avoids: at ~0.3R of Avanza costs a copied call, stopping after 60 instead of carrying on
  saves money for every later call the owner would have copied. Small chance (my guess
  10-20%) it passes and gives the first real evidence for a copyable edge.
- Cost: no money, no extra AI spend (it reads scores the helper already stores); about half a
  day (doc, a small function over the existing scored calls, the page and summary lines,
  tests).
- Risk: 60 circle calls may take months (they are a subset of the at most 8 sent a day), so
  the verdict is slow; until then the "not proven yet" line is the protection. t >= 2 is a
  loose bar for one pre-registered forward hypothesis, chosen so the test can end in a
  reasonable time; a pass still means "keep copying small", not "proven".
- Test (written before it runs): the rule above, on calls sent from the day it is built
  (earlier circle calls are shown, not counted), scored by the helper's existing 16:20
  scoring with Avanza's courtage and exchange for each call's size. Pass: mean > 0R after
  Avanza and t >= 2 at 60 (or at 120). Fail: mean <= 0R at 60, or t < 2 at 120.
- Prompt: > Do idea 2 from docs/IDEAS.md: write the pre-registered pass/fail rule for the
  helper's green-circle calls into docs/D_HELPER.md, add a "not proven yet: N of 60" line to
  the circle message, the Day helper page and `d summary`, and apply the rule automatically
  (drop the circles on a fail; Claude's opinion stays on). Count only calls sent from the
  build date; tests for the counting, the day-grouped t and each outcome.


## Parked

None yet.

## Dropped

None yet.

## Each run

- 2026-12-13: live numbers not read (no Remote Control folder access in this session); 2 ideas passed (1-2).
