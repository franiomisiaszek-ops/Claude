# The weekly research run

Every Sunday morning a scheduled run, in the Claude session that set it up (it has the
repository and can push), looks for ways to make the systems better, with
the most effort on System D. It writes at most three ideas to `docs/IDEAS.md`, each one a
ready-to-use prompt, and changes no code. Nothing is built until the owner replies
"do idea N". This file is the run's standing instructions.

## 1. Get the code

The project is `trading-agent/` in the GitHub repository `franiomisiaszek-ops/Claude`, on branch
`claude/intelligent-lamport-g6gwc7` (the branch the PC runs). If it is not already checked out,
attach it with `add_repo` (owner `franiomisiaszek-ops`, repo `Claude`), clone it and check out
that branch. Read `CLAUDE.md` first if there is one, then this file, `docs/IDEAS.md` (to avoid
repeating ideas), `docs/PREREGISTRATION.md`, `docs/D_LAB.md`, `docs/D_HELPER.md`,
`docs/D_RESEARCH.md` and `docs/EXPERIMENT.md`.

## 2. Look at the live numbers (optional, read-only)

The cloud cannot see the PC's database. If the owner shared the folder through Remote Control,
call `list_computer_folders`, then `request_computer_folder` for
`C:\Users\frani\Documents\Claude\trading-agent` (the owner taps "allow" on their phone; if they
do not answer, carry on without the numbers and say so). As of 13 Dec 2026 the PC does not
offer the folder to cloud sessions; then use the `d summary` output the owner pasted into the
session, if any, or carry on without it (no card for the research run itself: reading the
numbers is not worth waking the owner on a Sunday morning). Once attached, run only these, which read and change
nothing:

```
docker compose exec app-d papertrader d summary
docker compose exec hub papertrader experiment report
docker compose run --rm app papertrader jobs history
docker compose ps
```

Never run anything else on the PC during a research run: no `up`, `restart`, `down`, `rm`,
`git`, `schtasks`, no edits, and never read `.env` or anything under `secrets/`. Never use the
old folder `C:\Users\frani\Claude\trading-agent`.

## 3. Research

Work in this order of effort: D's day-trading helper and money machine first, then data and
reliability for all systems, then anything else. Use web search for papers, practitioner
write-ups and data sources; some sites are blocked by the network rules, which is fine.

Take the time it needs: a run of a few minutes is too short. Look at several candidates
before choosing, read the sources rather than only the search results, and check every number
an idea quotes against its source or against our own code and docs.

The rules every idea must respect:

- **Paper trading only.** Nothing that adds a live-trading path, ever.
- **A, B and C do not change how they decide** while the experiment runs. Ideas for them are
  limited to data, reliability, messages and the app, or are parked for after the experiment.
- **No new paid service or dependency** without the owner's yes; say the price.
- **The holdout is spent.** An idea must say how it will be judged without it: usually a rule
  written down now (pre-registered) and judged on live paper results from that date, or on data
  not yet used. Existing D tables are frozen; new work gets new tables.
- **Costs count.** Results are judged after costs: US costs for D's paper account, Avanza's
  courtage and exchange costs for anything the owner copies by hand.
- **The helper's Claude second opinion stays on.**
- Lab v2 follow-up (#49) and machine v2.1 (#53) may be proposed, never started.

The bar for an idea to be written down: a clear reason why it should work (a mechanism, not
just a backtest), evidence (sources or our own numbers), an honest expected effect (most ideas
fail; say so), its cost in money and AI spend per month, the main risk, and a test with the
pass/fail line stated before any test runs. Rank by expected value after costs. **Zero ideas
is a valid week**: write "nothing passed the bar" rather than a weak idea.

## 4. Write it down

Add the ideas to "Open" in `docs/IDEAS.md`, numbered on from the highest number already used,
in the format shown there. Also add one line under "Each run" with the date, whether the live
numbers were read, and how many ideas passed. Change no other file.

Commit with a message like `Weekly research: ideas N-M` and push to
`claude/intelligent-lamport-g6gwc7`. If the push is rejected, `git fetch origin
claude/intelligent-lamport-g6gwc7`, merge, and push again. End the session with a short message:
each idea's number, title, expected effect and cost, and how to answer ("do idea N", "park
idea N" or "drop idea N").

## 5. When the owner says "do idea N"

1. Build it in the cloud with tests. Run `ruff format --check .`, `ruff check .` (whole
   project), mypy and the full test suite; all must pass. Commit (no secrets, no model names)
   and push to `claude/intelligent-lamport-g6gwc7`, then wait for CI to pass.
2. Install it on the PC only outside trading hours: before 12:00 or after 23:30 Swedish time,
   or at weekends. Either give the owner the command:

   ```
   schtasks /run /tn pt-update
   ```

   or, if they approve the Remote Control attach, run it there (in Git Bash:
   `MSYS_NO_PATHCONV=1 schtasks /run /tn pt-update`). If the folder cannot be attached, the
   step runs in a session on the PC itself, which the owner starts with one tap:
   - put a card in the app with `start_session` (target `local`, host `DESKTOP-TT2HU7E`,
     initiation `user_asked`), titled "Tap to run: ..." and with this prompt: "In
     C:\Users\frani\Documents\Claude\trading-agent, run schtasks /run /tn pt-update, wait
     3 minutes, then show docker compose ps and docker compose exec app-d papertrader d
     summary. Change nothing and run nothing else.";
   - right after, send a push notification that says what to tap and why, in one line;
   - if it is trading hours, do neither now: schedule a `send_later` reminder to this session
     for the next allowed time (23:35, or 09:00 at weekends), and put the card and the
     notification out then;
   - if the card does not start on that PC, give the same prompt for the owner to paste into
     a session started from their phone (Claude app > Code > new session > DESKTOP-TT2HU7E,
     folder trading-agent).

   Wait about three minutes, then check
   `docker compose ps` (every service Up, `app` still on `papertrader:a-frozen`) and the end of
   `C:\Users\frani\pt-update.log`.
3. Move the idea to "Done" in `docs/IDEAS.md` with the commit and the date it went live.

"Park idea N" moves it to "Parked"; "drop idea N" moves it to "Dropped" with the reason, so
later runs do not suggest it again.
