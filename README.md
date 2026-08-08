# NEXUS (challenge submission)

A small, single-machine model of the NEXUS platform described in the
handbook: a job pipeline that persists work before acknowledging it, retries
with backoff, gives up in a controlled way (dead-letter), survives its own
restart, and explains what it did through an operator dashboard.

Python 3 standard library only. No pip installs, no Docker, no network
access required. Storage is a single SQLite file (`nexus.db`, WAL mode) that
you can inspect directly with the `sqlite3` CLI.

For what's built, what's deliberately left out, and why: see `ACCOUNT.md` —
the written engineering account (scope, decisions, failure behaviour,
limits, confidence, next steps) that the handbook asks for as a separate
deliverable, not just a code comment.
For build history and decision log: see `PROJECT_STATE.md`.

---

## Start

Requirements: Python 3.9+, nothing else.

```
cd nexus
python3 nexus.py
```

That's it — one process, no config, no environment variables required.
Success looks like this in the terminal:

```
NEXUS listening on http://127.0.0.1:8080  (db: nexus.db)
Lease duration: 15s | retry backoff: 5s base, cap 120s
Ctrl+C to stop.
```

`nexus.db` is created automatically on first run (from `schema.sql`) in the
current directory. To reset all state, stop the server and delete
`nexus.db` (and any `-wal` / `-shm` files next to it), then start again.

Leave this running in its own terminal for everything below.

---

## Use

Open **http://127.0.0.1:8080/** (or `/dashboard`) in a browser — this is the
operator view, see **Look** below. Leave it open in a tab; it polls every 2
seconds and updates on its own.

**Fastest path — everything from the dashboard, no other terminal needed:**
Under **Workers**, click **+ Normal** to start a real worker process (NEXUS
spawns it for you). Under **Submit a job**, click **Submit**. Within a
couple of seconds the status banner and job list update — PENDING → LEASED →
DONE — with no manual refresh. Click **Submit twice (R-03 demo)** to send
the same idempotency key back to back and see it resolve to one job. This is
the same `workers/worker.py` and `POST /jobs` you'd use from the command
line; the dashboard is just starting the process and making the request for
you so a demo doesn't need three terminal windows.

**Command-line path — same result, if you'd rather drive it by hand:**

```
cd nexus
python3 workers/worker.py
```
(second terminal — sits polling `/lease` until there's a job)

```
python3 scripts/producer.py --type demo --body '{"n": 1}'
```
(third terminal — submits one job)

To see duplicate-safe submission (R-03) end to end in one command:

```
python3 scripts/producer.py --type demo --body '{"n": 1}' \
    --idempotency-key demo-1 --retry-demo
```

This submits the same request twice (simulating a producer that timed out
and retried). The output shows one job created; the second call returns the
same job id with `"duplicate": true`.

---

## Break

Each failure below is triggered directly — no debugger, no log-file
spelunking. Watch the **worker's terminal log** (or the dashboard's
**Workers** panel) and the rest of the **dashboard** together; the dashboard
is what an operator would actually be looking at.

Every mode below can be started from the dashboard's **Workers** panel (**+
Normal**, **+ Slow**, **+ Fails on purpose**, **+ Crash-loop**, **+ Crash
once**) and, for workers started that way, killed or stopped with the
**Kill -9** / **Stop** buttons next to it in the same panel — no terminal
required. The equivalent CLI commands are given too, since a worker started
either way behaves identically (it's the same `workers/worker.py`, just
launched by NEXUS instead of by hand).

**Kill a worker mid-job.** Start a normal worker (dashboard: **+ Normal**;
CLI: `python3 workers/worker.py`), submit a job, and while it's processing
click **Kill -9** on that worker's row (or, for a CLI worker, `kill -9
<pid>` it yourself). Nothing acks. Watch the dashboard: the job sits LEASED
until its 15-second lease expires, then the dispatcher reclaims it into
RETRY_WAIT with a visible `last_error`, then promotes it back to PENDING
once backoff elapses. No work is lost.

**A worker that crashes every time it starts.** Dashboard: **+ Crash-loop**.
CLI:
```
python3 workers/worker.py --crash-loop
```
This is the literal INC-2291 scenario: lease a job, hard-exit
(`os._exit(1)`, no ack/fail), get respawned, crash again. Watch attempts
climb with widening backoff (5s → 10s → 20s → 40s) until `max_attempts` (5)
is hit and the job lands in **DEAD_LETTER** — a real terminal state, not
another retry. It shows up in the dashboard's dead-letter panel with its
full attempt history. Click **Stop** on the worker (or Ctrl+C the CLI
supervisor) to end the crash-loop.

**A worker that's just slow, not dead.** Dashboard: **+ Slow**. CLI:
```
python3 workers/worker.py --slow
```
Processes for 20 seconds against a 15-second lease. Watch it try to ack
after the lease has already been reclaimed — it gets back `409 stale or
unknown lease`, proving the platform tells "slow" and "dead" apart instead
of treating every silence the same way.

**A worker that fails on purpose (not a crash).** Dashboard: **+ Fails on
purpose**. CLI:
```
python3 workers/worker.py --fail
```
Calls `POST /fail` instead of crashing — a well-behaved failure report.
The job goes to RETRY_WAIT with the stated reason; the same backoff/limit
rules apply.

**Deliver the same job twice.** Use the `--retry-demo` command under
**Use** above. Also try resubmitting *without* an idempotency key — you'll
get two separate jobs, which is the honest, documented behavior when a
producer chooses not to opt in to dedup.

**Push a bad release and take it back.**
```
curl -X POST localhost:8080/releases -d '{"version":"v1"}'
curl -X POST localhost:8080/releases -d '{"version":"v2"}'   # v1 -> SUPERSEDED
curl -X POST localhost:8080/releases/rollback                # v2 -> ROLLED_BACK, v1 reactivated
curl -X POST localhost:8080/releases/rollback                # nothing left -> 409, readable error
```
> **Windows / PowerShell:** `curl` is aliased to `Invoke-WebRequest`, which
> takes different flags. Either use `curl.exe` (the real binary, ships with
> Windows 10/11) with escaped quotes, e.g.
> `curl.exe -X POST localhost:8080/releases -d '{\"version\":\"v1\"}'`, or use
> `Invoke-WebRequest -Uri "http://localhost:8080/releases" -Method POST -Body '{"version":"v1"}' -ContentType "application/json"`.
> The dashboard's release buttons avoid this entirely — prefer those unless
> you specifically want to see the raw HTTP.

The same actions are also available as buttons on the dashboard's release
panel.

**Restart the platform while it's holding work.** Submit a few jobs (or
leave one LEASED), `Ctrl+C` the `nexus.py` process, then run `python3
nexus.py` again. Nothing in `nexus.db` is lost; in-flight leases are
correctly reconciled by the dispatcher on the next tick rather than being
forgotten or given a fresh retry budget.

---

## Look

The **operator dashboard** is at **http://127.0.0.1:8080/** (also served at
`/dashboard`) — plain HTML/JS, no build step, served directly by
`nexus.py`. It polls the platform every 2 seconds; nothing here requires a
manual refresh.

What to notice first, top to bottom:

1. **The status banner.** Green ("all jobs healthy"), amber (backlog
   building, with how long the oldest item has been waiting), or red (one or
   more jobs dead-lettered, with the count). This is the platform stating
   what's wrong, not raw numbers left for you to interpret.
2. **Status-count chips** — how many jobs are PENDING / LEASED / DONE /
   RETRY_WAIT / DEAD_LETTER right now.
3. **The dead-letter table** — every job that hit its retry limit, with its
   last error and how long it's been sitting there. Click a row to load that
   job's full event history (every state transition, in order, with the
   reason recorded at the time).
4. **Submit a job / Workers** — demo controls so a reviewer can drive the
   whole thing without a terminal: submit jobs (including the R-03
   duplicate-key demo), and start/kill/stop worker processes in each of the
   modes described in **Break**. NEXUS spawns these workers itself and
   tracks them in memory only (not in `nexus.db`) — purely a convenience
   layer over the same `workers/worker.py` and `POST /jobs` used everywhere
   else; it isn't part of the platform's own persistence guarantees.
5. **The release panel** — current active release, deploy a new one, roll
   back, and history — so a release and what happened afterward are visible
   on the same screen instead of two.
6. **The event feed** — recent transitions across all jobs, newest first;
   click any row to jump to that job's detail.

If you can't tell what's wrong from this screen within about 90 seconds of
opening it, that's a gap worth reporting — see `ACCOUNT.md` for known
limits.

---

## Dashboard test checklist (no CLI needed after Start)

A step-by-step run-through of everything in **Break**, done entirely by
clicking, for testing or demoing without touching a second terminal. Do them
in order — each builds on the last. Two steps (marked below) do need the
terminal where `nexus.py` is running, because they involve stopping and
restarting the platform itself.

1. **Basic flow (R-01/R-02).** Workers panel → **+ Normal**. Submit a job
   panel → **Submit**. Expect: within ~2s, the event feed shows
   `PENDING → LEASED → DONE`, the status banner stays green, and the
   worker's row shows a green "running" badge throughout.

2. **Duplicate-safe submission (R-03).** Submit a job panel → **Submit
   twice (R-03 demo)**. Expect: a flash message confirming both submits
   resolved to the same job id and only one job was created.

3. **Kill a worker mid-job.** Workers panel → **+ Normal** (a fresh one).
   Submit a job, then *immediately* click **Kill -9** on that worker's row
   before it acks. Expect: worker badge turns red ("exited (-9)"); the job
   stays `LEASED` for ~15s, then the event feed shows it move to
   `RETRY_WAIT` with a `last_error`, then back to `PENDING`.

4. **Crash-loop to dead-letter.** Workers panel → **+ Crash-loop**. Submit a
   job. Expect: the status banner turns amber, then red, over about 90
   seconds as attempts climb 1→5 with widening backoff; the dead-letter
   table appears showing the job with its last error. Click the row to see
   the full 15-event history. Click **Stop** on the worker afterward.

5. **Slow vs. dead.** Workers panel → **+ Slow**. Submit a job. Expect: the
   job stays `LEASED` for the full 15s lease, then moves to `RETRY_WAIT` —
   same visible outcome as a killed worker on the dashboard, but for a
   different reason (a late ack, not a crash); the distinction is enforced
   server-side (`409 stale lease`) even though the dashboard shows both as
   a reclaim. Click **Stop** when done — this worker runs 20s per job by
   design and will otherwise keep looping.

6. **Well-behaved failure.** Workers panel → **+ Fails on purpose**. Submit
   a job. Expect: `RETRY_WAIT` immediately (no 15s wait, since the worker
   reported failure rather than going silent), with a `last_error` of
   `"worker deliberately failing (--fail flag)"`.

7. **Release deploy + rollback.** Release panel → type `v1` → **Deploy**.
   Type `v2` → **Deploy** (v1 becomes SUPERSEDED). Click **Roll back
   current release** (v2 → ROLLED_BACK, v1 reactivated). Click rollback
   again with nothing left → expect a readable error flash, not a raw JSON
   dump.

8. **Restart survival (needs the terminal).** Submit a job or leave one
   `LEASED`. In the terminal running `nexus.py`, press `Ctrl+C`, then run
   `python3 nexus.py` again. Reload the dashboard. Expect: no jobs
   disappeared; anything that was `LEASED` when you stopped the platform is
   correctly reconciled on the next tick, not silently forgotten or given a
   fresh retry budget.

**Note on worker logs:** workers spawned from the dashboard have their
console output suppressed (they're background processes NEXUS manages, not
processes attached to your terminal), so their day-to-day activity is only
visible through the dashboard's state changes above, not a log stream. For a
worker whose own log output you want to watch live, start it from the CLI
instead (see **Use** and **Break** above for the equivalent commands) — it
behaves identically either way, just with visible stdout.
