# The iPhone web app (phase X5)

A private web app for A, B and C, made for the iPhone first ("Add to Home Screen"), and
fine on the PC too. It replaces the old Streamlit dashboard.

## What it shows

| Tab | What is on it |
|---|---|
| **Today** | A, B and C side by side: account value, today's change, today vs SPY, since the start vs SPY, open positions, Claude spend, alerts, whether each system is running or paused |
| **Compare** | The experiment: return after costs, return vs SPY, drawdown (charts), and the numbers: Sharpe, hit rate, IC, Brier, trades, dollars traded, estimated trading costs, Claude and data costs, net profit at $1,000, the pre-registered tests |
| **Trades** | Open positions with live P&L, entry, target, stop and time left; closed trades with how they ended and which agents were right; C's orders |
| **Planned** | What is about to be bought or sold, why, and when: A's and B's ideas before 09:35, sells waiting, B's intraday plans (with **Skip**), C's weekly plan |
| **System D** | System D on its own, apart from the A/B/C experiment. **Machine** (`/d`): D's value since the machine's first trade against SPY and T-bills (chart with 1M / 3M / All, total return, vs SPY, biggest drop, days since the start), D's paper account (value, today, holdings), the machine's plan (target holdings, risk level, sleeves, volatility and crypto signals, orders), the trade history (every machine order with its fill, refused and unfilled ones too), the day helper's live record and its result in R over time (calls, not trades), D's jobs and data plant (failures flagged), the plan log and the research record. **Day helper** (`/day`): the helper's calls with their odds |
| **More** | C portfolio (weekly plan, the Avanza list, its backtest) · Decisions and reports (every agent report with its sources) · News on held stocks · Post-mortems · Agents · Pattern model · Costs · Jobs and messages · Settings and buttons |

Live prices come from the hub, which stores each paper account's numbers every 2 minutes
while the market is open. The page says how old they are. Today, Trades and Planned
reload themselves while they are on screen; the ↻ button reloads any page.

Colours mean the same everywhere: **green up, red down**, amber for caution, cyan for what
you can tap, magenta for System D. Systems in charts are sky blue (A), orange (B), violet (C)
and grey (SPY), always with their names.

**Read-only by default.** Only three buttons change something: **Pause** or **Resume** a
system, and **Skip** one of B's planned intraday trades. Each one opens a "Please confirm"
page first, is written to the activity log (Settings), and sends you a Telegram message.
Skip buttons for every order come with the Telegram upgrade (phase X6).

## System D's value chart and trade history

**Where the numbers come from.** A daily job, `d_record` (16:30 New York, trading days,
`desk.machine.record_time`), copies them from D's own Alpaca paper login into tables of D's
own, and the page reads only those:

* `d_machine_values`: the account's value after each close, read from the account; SPY's
  and the T-bill fund's (`desk.machine.cash_fund`, SGOV) daily closes with dividends added
  back, asked for again on every run so the whole series stays on one basis. On its first
  run (and after any day the PC was off) it fills in the missing days from Alpaca's
  portfolio history, from a week before the machine's first trade.
* `d_machine_orders`: every order whose client id starts with `d-m` (the machine's), with
  the filled quantity, the average fill price and Alpaca's final status (filled, expired,
  canceled, rejected). The machine also writes each order there the moment it places it,
  including the ones Alpaca refused (status `refused`, with Alpaca's reason); orders
  refused before this existed are read back from the plans' notes.
* `d_machine_payouts`: the T-bill fund's payouts, which Alpaca's paper account never pays.
  The job compares the fund's closes with and without payouts added back; on an ex-date the
  difference is the payout per share, credited for the shares the machine held at the close
  before it (from its filled orders). The page shows D's return with them added back (each
  kept in the fund from its ex-date) next to the raw return: that is the fair comparison,
  since SPY's and T-bills' closes include their payouts.

**Why a table of our own, not Alpaca's history at each page view.** The web app holds no
Alpaca keys and makes no outside calls (see Security), so the page stays fast and keeps
working when Alpaca is slow or down. The tables are in the nightly database backup, while
a paper account's history is gone if the account is ever reset. Alpaca's portfolio
history is recomputed on its side and has had gaps. And it is how A, B and C record their
own closing values. Alpaca is still the source: the job only copies what it reports.

**How it is drawn.** The line starts at the close before the machine's first trade, one
point per trading day. SPY (grey, dashed) and T-bills (blue, dashed) start at D's value on
the chart's first day, so the three can be compared by eye; each range (1M, 3M, All)
starts them again at its own first day. D's line is green when it is above where the chart
starts and red when below. The numbers above the chart are always since the start: total
return, vs SPY (D's return minus SPY's, in percentage points), biggest drop (the deepest
fall from a peak) and calendar days since the first trade. Before the second close is
recorded there is no chart, only a note.

**Trade history.** Newest first, 50 per page (10 shown, the rest one tap away, then
**Older ›**). Each order shows the date, buy or sell, the symbol and what it is (T-bills,
short volatility, long volatility, Bitcoin, Ether), the quantity, the fill price, the
value (shares filled times the fill price) and the status. Orders placed today show at
once; their fills appear after the 16:30 record.

**The day helper is separate.** It never places an order and is not in the value. Its
card says "calls, not trades" and adds a chart of its live result in R, added up day by
day over every scored call (the same calls as its live record).

## Hosting: what was chosen

| Option | Cost a month | |
|---|---|---|
| **(a) On your PC, reached through Tailscale** | **$0** | **Chosen.** Nothing is open to the internet. Works whenever the PC is on. |
| (b) A small server for the web app only, fed a read-only copy of the data | about $5-7 | Works when the PC is off, but only shows data up to the last copy |
| (c) Everything on a server, 24/7, without your PC | roughly $8-50 (4 vCPU and 8 GB RAM for the weekly model retraining; cheapest at European hosts) | Only worth it if the PC can't stay on |

## Security

* **Only your devices can reach it.** It listens on the PC only (`127.0.0.1:8501`, never
  on your home network). Tailscale makes a private network of your own devices and
  carries the app to your iPhone. No router port is opened.
* **HTTPS**, with a real certificate from Tailscale for your PC's private name
  (`your-pc.your-tailnet.ts.net`).
* **A login** with a long password (16+ characters). Only a slow, salted hash (scrypt) is
  stored, in the app's data folder. After 5 wrong passwords in a row, logins lock for 1
  minute, then 2, 4 and so on up to an hour, and you get a Telegram alert.
* **Nothing is visible without logging in** except the login page, the icons and an
  "offline" page. The session cookie is HttpOnly, Secure and signed; forms carry a CSRF
  token; strict security headers forbid framing and outside scripts.
* **No keys in the app.** The web container gets only the database address. Live prices
  come from the hub, which already holds the paper keys. The browser never sees any key.
* **The database is never exposed.** It has no port outside Docker, and the pages read it
  through connections that refuse writes.

## Set it up (once)

### 1. Update and start

In PowerShell, in the `trading-agent` folder:

```bash
git pull
```

```bash
docker compose up -d --build --remove-orphans
```

`--remove-orphans` removes the old dashboard container.

### 2. Choose the password

```bash
docker compose exec web papertrader web set-password
```

Type it twice (nothing shows while you type). Four or five unrelated words with spaces
work well. Save it in your iPhone's **Passwords** app.

Check on the PC: open <http://localhost:8501> and log in.

### 3. Tailscale on the PC (free)

1. Go to <https://tailscale.com>, **Get started**, and sign in (Google, Microsoft or Apple).
2. Download and install **Tailscale for Windows**. Sign in with the same account. A
   Tailscale icon appears next to the clock.
3. In the Tailscale admin page (<https://login.tailscale.com/admin/dns>), turn on
   **MagicDNS** and **HTTPS Certificates**.
4. In PowerShell:

   ```bash
   tailscale serve --bg 8501
   ```

   It prints your app's address, like `https://your-pc.tail1234.ts.net`. The `--bg` makes
   it stay on after restarts. (Only your Tailscale devices can open it; this is not
   `tailscale funnel`, which would put it on the internet. Never use funnel for this.)

### 4. On the iPhone

1. Install **Tailscale** from the App Store, sign in with the **same** account, and switch
   it on.
2. In **Safari**, open the address from step 3 (`https://your-pc....ts.net`).
3. Tap **Share** (the square with an arrow), then **Add to Home Screen**, then **Add**.
4. Open **papertrader** from the home screen and log in once (the iPhone can fill the
   saved password with Face ID). It stays logged in for 30 days.

### If it doesn't open

| Problem | Fix |
|---|---|
| "Can't reach your PC" | Tailscale on the phone is off, or the PC / Docker Desktop is not running |
| The address doesn't load at all | In PowerShell: `tailscale serve status`. If empty, run `tailscale serve --bg 8501` again |
| "No password is set yet" | Step 2 |
| "Too many wrong passwords" | Wait the minutes shown. If it wasn't you: check the devices in the Tailscale admin page, and run `docker compose exec web papertrader web logout-all` |
| Lost phone | Remove it in the Tailscale admin page (Machines), then `docker compose exec web papertrader web logout-all` |

## For developers

* Code: `src/papertrader/web/` (`app.py` routes and security, `auth.py` password,
  sessions, CSRF, lockout, `data.py` page queries, `live.py` the hub's snapshot,
  `actions.py` the confirmed buttons and the activity log, `templates/`, `static/`).
* Run without Docker: `uv run papertrader web serve` (then <http://localhost:8501>).
* Settings: `web:` in `config.yaml` (session length, minimum password length, allowed host
  names, lockout).
* Icons: `uv run --with pillow python scripts/make_icons.py`.
