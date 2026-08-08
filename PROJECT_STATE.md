# NEXUS Project State

> **Read this file first.** This is the persistent memory of the project.
> If you are a new Claude session with no access to prior conversation: read this file,
> README.md, and ACCOUNT.md, inspect the code, then jump straight to `NEXT TASK` below.
> Do not redesign the architecture unless something here is proven wrong.

Last updated: Full re-verification pass completed (all P0 claims from the
previous round actually tested, including in a real headless browser via
Playwright — not just curl). One real bug found and fixed. Then built and
tested a proactive status summary on the dashboard (dead-letter list +
backlog age), closing the last known R-05 gap.

---

## Current Status

- **Time budget:** 6 hours total. Elapsed so far: ~2h 15min.
- **Overall completion:** ~80% (all P0 built AND independently re-verified,
  including in a real browser; P1/P2 not started, may be dropped per
  Decision #5 — re-confirm at hour 4)
- **P0 requirements — ALL IMPLEMENTED AND RE-VERIFIED:**
  - R-01: persistence + restart survival — proven (kill -9 mid-lease, restart, reclaimed)
  - R-02: every job ends somewhere — proven with a real worker, all 5 statuses reached
  - R-03: duplicate detection — proven via `producer.py --retry-demo`: 2 submits,
    1 job, 1 "submitted" event
  - R-04: retry limits + DEAD_LETTER — proven with a real self-supervising
    crash-loop worker driven through all 5 attempts to DEAD_LETTER (155s,
    correct widening backoff 5/10/20/40s)
  - R-05: operator dashboard — **now fully verified in a real headless
    browser (Playwright)**, zero console errors, all three status states
    (healthy/backlog-warning/dead-lettered) rendered and screenshotted.
    Also now has a proactive status summary (see below) — an operator sees
    what's wrong within ~2 seconds of page load, no clicking required.
  - R-06: release management + rollback — deploy → supersede → rollback →
    correct 409 on no-previous-release, all verified via curl. Dashboard
    UI buttons for this still only code-reviewed, not click-tested — see
    Known Problems.
- **P1 remaining:** R-07 (release→event link), R-08 (disagreement detection) — not started
- **P2 remaining:** R-09, R-11, R-12, R-13, R-14 — not started, may be dropped entirely

---

## Architecture

```
Producer (CLI) --HTTP POST /jobs--> NEXUS PLATFORM (single Python process)
                                       - HTTP API (stdlib http.server)
                                       - Dispatcher thread (lease timeouts,
                                         retry/backoff, dead-letter)
                                       - SQLite (WAL mode) - jobs, events,
                                         releases, workers tables
Worker A/B (separate OS processes) <--HTTP lease/ack/fail--> NEXUS
Operator Dashboard (browser)       <--HTTP-->                NEXUS
nexusctl (CLI failure injector)    --kills/HTTP-->            workers/NEXUS
```

**Components:**
- `nexus.py` — the platform: HTTP server, SQLite access, dispatcher/retry thread
- `schema.sql` — jobs, events, releases, workers tables
- `workers/worker.py` — standalone worker process, leases jobs over HTTP, can be
  told to crash / crash-loop / go slow via env var or CLI flag
- `scripts/producer.py` — submits jobs
- `scripts/nexusctl.py` — failure injection CLI (kill worker, bad release, rollback, etc.)
- `dashboard/` — operator view (served by nexus.py itself, plain HTML/JS, no build step)

**Data flow:** Producer submits job → NEXUS persists to SQLite BEFORE responding
200 OK → job sits PENDING → dispatcher hands it to a polling worker via lease →
worker acks or fails → dispatcher retries with backoff or dead-letters.

**Technologies chosen:**
- **Python 3 stdlib only** (sqlite3, http.server, threading, subprocess, uuid, json).
  No pip installs → no dependency drift on a reviewer's machine, no network needed to set up.
- **SQLite WAL mode** for persistence → crash-safe via a single file, easy for a
  reviewer to inspect directly, gives R-01 almost for free.
- **Workers as separate OS processes**, not threads → lets us `kill -9` a worker for
  real during the demo (handbook explicitly lists this as a failure reviewers will try).
  A caught exception in a thread would not be a convincing demo of this.

**Why NOT Docker/Kafka/Redis/etc:** handbook explicitly says no technology is
prescribed and rewards simplicity/explainability over infrastructure. Every extra
moving part is hackathon time we don't have and a setup step that can fail on a
reviewer's clean machine.

---

## Implementation Status

| Feature | Status |
|---|---|
| Persistent job acceptance | DONE — POST /jobs + GET /jobs/<id>, SQLite WAL, restart-tested |
| Job state management | DONE — full state machine in schema.sql comments + nexus.py |
| Worker delivery (lease) | DONE — POST /lease, 15s lease duration, tested |
| Acknowledgement | DONE — POST /jobs/<id>/ack, checks lease_id matches (rejects stale acks) |
| Retry/backoff | DONE — exponential backoff (5s base, 120s cap), dispatcher promotes RETRY_WAIT->PENDING |
| Retry limits | DONE — max_attempts=5 default, DEAD_LETTER is real terminal state |
| Duplicate detection/idempotency | DONE — optional `idempotency_key` on POST /jobs; a resubmit with the same key returns the existing job (`"duplicate": true`) instead of creating a new one; UNIQUE constraint as a backstop behind the `_db_lock` check |
| Dead-letter/failed jobs | DONE and RE-VERIFIED — crash-loop worker driven through all 5 attempts to DEAD_LETTER on the current schema, twice, in two separate sessions |
| NEXUS restart recovery | DONE — tested: kill -9 mid-lease, restart, dispatcher correctly reclaims |
| Worker failure handling (crash/slow/crash-loop) | DONE — workers/worker.py implements normal, --crash-after-lease, --crash-loop (now self-supervising, spawns its own child subprocess and respawns it — no external bash loop needed), --slow, --fail; all re-tested live this round |
| Event/history recording | DONE — events table + GET /events; confirmed a 15-event trail (5 attempts) renders correctly in the dashboard's job-detail history table |
| Operator view (dashboard) | DONE and VERIFIED IN A REAL BROWSER (Playwright, headless Chromium) — `dashboard/index.html`, no build step, served at `GET /` and `GET /dashboard`; polls `/events`, `/releases`, and `/jobs/summary` every 2s; click any event row OR any dead-letter row to load that job's full detail + history; color-coded status badges. **New this round:** a status banner at the top (green/amber/red) plus status-count chips plus a dedicated dead-lettered-jobs table, so "what's wrong, since when" is visible within ~2 seconds of page load with zero clicks — this is the actual R-12 "90-second guess" test, done informally and passing. Zero console errors confirmed across all three banner states (healthy/backlog-warning/dead-lettered). |
| Status summary endpoint | DONE — new `GET /jobs/summary`: counts by status, backlog_count (PENDING+RETRY_WAIT), oldest_backlog_age_seconds, full dead_letter list with last_error per job. Computed server-side (SQL GROUP BY + one ORDER BY LIMIT query), not client-side — stays fast regardless of job count. |
| Release management | DONE — `releases` table; `POST /releases` deploys (auto-supersedes prior ACTIVE); `GET /releases` (history), `GET /releases/current` |
| Rollback | DONE — `POST /releases/rollback`: current ACTIVE -> ROLLED_BACK, most recent SUPERSEDED -> reactivated to ACTIVE; correctly 409s if there's nothing to roll back to |
| Data disagreement detection (P1) | TODO |
| Recovery/backlog speed control (P2) | TODO |

---

## Tests

### This round: independent re-verification + dead-letter dashboard summary

- **Full re-verification pass of everything claimed DONE in the previous
  round, from scratch, on a clean checkout: ALL PASSED.**
  - Python syntax check on nexus.py, worker.py, producer.py: clean.
  - Dashboard JS extracted and syntax-checked with `node --check`: clean.
  - `producer.py --retry-demo`: 2 submits, 1 job created, `duplicate: true`
    on the 2nd, only 1 "submitted" event logged. R-03 confirmed correct.
  - Normal worker (flag is `--worker-id`, not `--name` — see Known Problems)
    against the current, larger schema: PENDING -> LEASED -> DONE, no curl involved.
  - **Crash-loop -> DEAD_LETTER re-run on the CURRENT codebase (this worker.py
    now self-supervises via subprocess.Popen, no external bash loop needed):**
    submitted, crash-looped, reached DEAD_LETTER after 155s with correct
    widening backoff (5/10/20/40s), 15-event trail confirmed accurate.
  - Release deploy -> supersede -> rollback -> re-rollback (correct 409,
    "no previous release to roll back to"): all correct via curl.
  - **10 concurrent `/lease` requests fired at once against a single PENDING
    job: exactly 1 succeeded, 9 got 204.** This was flagged as reasoned-about-
    but-untested in the previous round; now actually proven under real
    concurrency, not just "the lock should prevent this."
  - **Dashboard rendered in an actual headless browser (Playwright/Chromium),
    not just checked for correct HTTP bytes.** This was the single biggest
    gap flagged by the previous round ("never opened in an actual browser").
    Confirmed zero JS console errors and zero page errors across all states.
- **New: status summary + dead-letter dashboard panel, built and tested this round.**
  1. `GET /jobs/summary` on empty DB: all counts 0, dead_letter: [], backlog
     null — correct baseline. ✓
  2. Submitted 2 jobs with no worker running: `backlog_count: 2`,
     `oldest_backlog_age_seconds` climbing correctly in real time. ✓
  3. Drove 3 jobs to DEAD_LETTER: summary's `dead_letter` array correctly
     lists all 3 with type, attempts, last_error, timestamps. ✓
  4. **Browser test, healthy state:** banner renders green, "All jobs
     healthy", zero console errors. ✓
  5. **Browser test, dead-letter state:** banner renders red, "1 job
     dead-lettered — needs an operator", dead-letter table shows the job
     with its last_error and a human-readable age; clicking the row
     correctly jumps to and populates the full job detail + history panel. ✓
  6. **Browser test, backlog-warning state:** submitted 1 job, waited 65s
     with no worker, banner renders amber, correct copy. **One real bug
     found and fixed here:** the sub-text originally read "sitting for 1m
     ago" (grammatically wrong — that's a duration being described with a
     point-in-time phrase). Split `fmtAge` into `fmtAgo` (for points in
     time, e.g. dead-letter table's "Since" column) and `fmtDuration` (for
     spans, e.g. "waiting for X"). Re-tested after the fix: reads correctly
     as "sitting for 1m". ✓
  - Screenshots of all three states saved during testing for visual
    confirmation (not shipped as part of the deliverable, just used to verify).

### Earlier rounds (kept for history)

- **R-01 smoke test: PASSED** (basic accept-and-restart, see prior log below).
- **Lease-reclaim test: PASSED.**
  1. Submit job -> PENDING ✓
  2. POST /lease -> job LEASED, attempts=1, lease_expires_at set ✓
  3. `kill -9` the platform WHILE the job is LEASED (worker never got to ack) ✓
  4. Restart `python nexus.py` ✓
  5. Immediately after restart: job still shows LEASED (correct — dispatcher
     hasn't ticked past the original lease_expires_at yet, and that timestamp
     survived the restart in SQLite) ✓
  6. Wait past LEASE_DURATION_SECONDS (15s): dispatcher reclaims it ->
     RETRY_WAIT, attempts stays at 1, last_error explains why, next_attempt_at
     set via backoff ✓
  7. Wait past backoff (5s more): dispatcher promotes RETRY_WAIT -> PENDING ✓
  8. GET /events for the job shows all 4 transitions in order with human-
     readable reasons (submitted -> leased -> retry_wait -> pending) ✓
- Bugs discovered: none in this pass. One environment note (not a code bug):
  background processes in the dev sandbox get killed when a shell command
  finishes unless started with `setsid nohup ... & < /dev/null`. Already
  documented for whoever runs tests in this sandbox; irrelevant on a normal
  machine/terminal.
- **Worker process tests: ALL PASSED (this session).**
  1. Normal `python worker.py` end-to-end: submitted a job, watched a real
     worker process take it PENDING -> LEASED -> DONE. No curl involved. ✓
  2. `python worker.py --crash-after-lease`: worker leased, hard-exited
     (`os._exit(1)`, no ack/fail), process confirmed gone; dispatcher
     reclaimed the lease into RETRY_WAIT after 15s with the expected
     last_error. ✓
  3. `python worker.py --crash-loop`: a supervisor process repeatedly spawned
     real child OS processes (`--crash-once`) that each leased a job then
     hard-exited — genuine process crashes, not a caught exception. Watched
     a job go through all 5 attempts (backoff 5s/10s/20s/40s observed exactly
     as computed) and land in DEAD_LETTER for real, ~160s end to end. GET
     /events for that job shows the complete, correctly-ordered 15-event
     trail from submitted through DEAD_LETTER. **This is the first real
     proof of R-04 ("trying again has a limit").** ✓
  4. External `kill -9 <pid>` on a *normal* (not deliberately crashing)
     worker mid-lease: process confirmed gone via `ps`, dispatcher reclaimed
     after 15s exactly as with the self-crashing modes — proves it's the
     dispatcher's lease-expiry logic doing the work, not any cooperation
     from the worker's own exit path. ✓
  - Bonus (not in the original test list, checked anyway since the flags
    exist): `--fail` correctly calls /fail and lands in RETRY_WAIT with
    `last_error = "worker deliberately failing (--fail flag)"`. `--slow`
    with process time under the lease duration acks successfully; with the
    default (20s, over the 15s lease) the worker's late ack correctly gets
    `409 stale or unknown lease` because the dispatcher had already reclaimed
    it — concretely demonstrates "slow but alive" vs "dead" are handled
    differently, as the handbook calls out. ✓
- **Idempotency tests (R-03): ALL PASSED (this session).**
  1. `POST /jobs` with no `idempotency_key` still works exactly as before
     (backward compatible; key stored as NULL). ✓
  2. Same `idempotency_key` submitted twice via `scripts/producer.py
     --retry-demo`: both calls return HTTP 200 with the *same* job id; the
     second response has `"duplicate": true`. ✓
  3. DB-level check: exactly one row in `jobs` and exactly one
     `"submitted by producer"` row in `events` for that key — confirmed by
     direct query, not just by trusting the API response. ✓
  4. Wrong-type `idempotency_key` (e.g. a number) is rejected with 400. ✓
  5. Empty-string `idempotency_key` bug found and fixed during testing: it
     was being treated as falsy by the dedup *check* but still stored as a
     real (non-NULL) value on *insert*, so a second `""` submit would
     collide via the UNIQUE-constraint fallback and get treated as a
     duplicate of the first — meaning all future empty-string submits would
     permanently resolve to that one job. Fixed by normalizing `""` to
     `None` up front; re-tested, now each empty-string submit is correctly
     independent. ✓
  6. Regression check: `workers/worker.py` still processes jobs correctly
     against the updated schema (new column didn't break lease/ack/fail). ✓
- **Dashboard + release/rollback (R-05, R-06): SMOKE-TESTED ONLY, not the
  full pass.** Time-boxed this round at the user's request (batching all
  remaining P0 work before one final test pass). What was actually checked:
  - `nexus.py` parses cleanly (`ast.parse`) and starts without error against
    the updated schema (new `releases` table created via the same
    `executescript` path as before, no migration issues on a fresh DB).
  - `GET /` and `GET /dashboard` both return HTTP 200 with
    `Content-Type: text/html`.
  - Release lifecycle via curl: deploy v1 (ACTIVE) -> deploy v2 (v1 becomes
    SUPERSEDED, v2 ACTIVE) -> rollback (v2 -> ROLLED_BACK, v1 reactivated to
    ACTIVE) -> rollback again with nothing left to roll back to -> correct
    `409 {"error": "no previous release to roll back to"}`. All responses
    matched expected shape and status codes.
  - Confirmed `GET /jobs/<id>` and `GET /events` (which the dashboard's JS
    consumes directly) still return the exact shape the dashboard's
    `lookupJob()`/`refreshEvents()` functions expect, including the new
    `idempotency_key` field.
  - **NOT done this round** (left for the user's final pass, flagging
    explicitly rather than silently skipping):
    - Never opened the dashboard in an actual browser — only checked that
      the HTML bytes come back correctly over HTTP. Untested: whether the
      JS actually runs without console errors, whether the 2s polling loop
      behaves, whether clicking an event row correctly populates the job
      detail panel, whether the release deploy/rollback buttons work when
      clicked (vs. curl'd directly).
    - Did not re-run the full worker.py failure-mode suite (crash-loop to
      DEAD_LETTER, kill -9, etc.) against the *now-larger* schema — only
      confirmed nexus.py starts cleanly. Low risk (releases table is
      unrelated to jobs table) but not actually re-verified end-to-end.
    - Did not test triggering a release deploy/rollback *while* jobs are
      actively in flight (concurrent dashboard use + worker activity).
    - Did not test the dashboard's "click event row -> job detail" flow
      against a job that has gone through many transitions (e.g. a
      DEAD_LETTER job with 15 events) to confirm the history list renders
      sensibly at that length.

---

## Known Problems

- **RESOLVED this round:** dashboard never opened in a real browser — now
  verified with Playwright/headless Chromium, zero console errors, all three
  status states screenshotted. Concurrency under real load — now proven with
  a 10-way concurrent lease race, not just reasoned about. DEAD_LETTER path
  re-verified on the exact current codebase, not an earlier snapshot.
- **`workers/worker.py`'s flag is `--worker-id`, not `--name`.** If any
  earlier notes, README drafts, or muscle memory from testing sessions use
  `--name`, that will fail with an argparse error. Grep for `--name` across
  README.md/ACCOUNT.md before final submission and fix if found — this is
  exactly the kind of small thing that costs a reviewer their first 30
  seconds of goodwill.
- Release/rollback logic assumes exactly one ACTIVE release at a time,
  enforced in application code (the `_db_lock`-guarded deploy/rollback
  handlers), not by a SQL constraint. Consistent with the same pattern used
  for jobs, but concurrent *release* requests specifically (as opposed to
  concurrent job leases, which ARE now tested) haven't been stress-tested.
  Low risk — an operator deploying two releases in the same instant is a
  much rarer scenario than two workers racing for one job.
- **Dashboard release buttons (Deploy / Roll back) have been code-reviewed
  and the underlying API calls curl-tested, but never actually clicked in a
  browser.** The Playwright pass this round covered the status
  banner/dead-letter panel/job lookup; it did not click the release panel's
  buttons. This is the same category of gap that was just closed for the
  rest of the dashboard — worth closing the same way before final submission.
- Releases are a fully separate table from jobs/events with no FK or join
  between them. That may or may not be what R-07 (P1, not started) wants —
  flagging now so it's a decision, not a surprise, if P1 gets picked up.
- Existing `nexus.db` files predate the `releases` table and
  `idempotency_key` column. Delete `nexus.db` (+ `-wal`/`-shm`) before
  running this version against an old database.

---

## NEXT TASK

**Click-test the release panel's Deploy/Roll back buttons in a real browser**
(Playwright), the same way the status banner and dead-letter panel were just
verified. This is the last piece of R-05/R-06 that's been API-tested but not
UI-tested. Concretely:
1. Fresh DB, load dashboard, click Deploy with a version string typed into
   the input — confirm the current-release panel and history update within
   ~2s without a manual refresh, and the flash message shows success.
2. Click "Roll back current release" — confirm it works from the UI (not
   just curl) and the panel updates correctly.
3. With nothing to roll back to, click rollback again — confirm the error
   surfaces as a readable flash message in the UI, not a raw JSON dump or a
   silent failure.

After that, per Decision #5: re-confirm the hour-4 cutoff before touching P1
(R-07, R-08) at all. At ~2h15m elapsed, there's a reasonable amount of
runway left, but the honest move is to finish verifying what's built (this
task, plus the grep-for-`--name` cleanup in Known Problems) before adding
anything new — a fully verified P0 beats a P0+P1 with unverified corners.

If time allows after that, in priority order:
1. Grep README/ACCOUNT.md drafts for `--name` and fix to `--worker-id`.
2. Consider R-07 (link releases into the job event timeline) — low effort,
   since events already have timestamps; could just be "when listing a
   job's events, also show any release deployed/rolled-back in that time
   window" rendered inline, no schema change required.
3. Start README.md / ACCOUNT.md in earnest (Phase 7) — there's enough now
   that is DONE-and-verified to write these honestly rather than aspirationally.

If everything above holds, P0 (R-01–R-06) is genuinely done, not just
implemented. At that point, per Decision #5: re-confirm the hour-4 cutoff
before touching P1 (R-07, R-08) at all.

---

## Important Decisions Log

1. **Storage: SQLite (WAL mode), no ORM.** Simplicity, crash safety, inspectable
   by a reviewer with the `sqlite3` CLI, zero setup.
2. **Workers are real OS subprocesses**, not threads/async tasks, specifically so
   "kill a worker mid-job" is a real, undeniable demo action.
3. **No pip dependencies at all.** Removes the #1 risk of a reviewer's clean
   machine failing to run the project.
4. **Idempotency key = a separate optional column, NOT the job id
   (revised in Phase 3).** The original plan was to reuse `id` itself as
   the idempotency key. Implemented instead as its own nullable, UNIQUE
   `idempotency_key` column, decoupled from `id`. Reasons: (a) `id` is
   used throughout the URL routing (`/jobs/<id>`, `/jobs/<id>/ack`, etc.)
   via a `[a-f0-9-]+` regex — accepting caller-supplied ids would mean
   validating arbitrary producer input against that regex or risk breaking
   routing/lease/ack code paths that assume NEXUS-generated UUIDs; (b) a
   separate column means a producer that doesn't care about dedup can just
   omit the key entirely (`idempotency_key` stays NULL) with zero extra
   validation burden, vs. every producer being forced to mint its own UUID.
   `id` remains 100% NEXUS-owned everywhere. Empty string (`""`) is
   normalized to NULL on submit — otherwise it would silently and
   permanently "claim" one job for all future empty-string submits, which
   surfaced as a real (if minor) bug during testing and was fixed before
   marking R-03 done.
5. **Scope cut:** if P0 (R-01–R-06) is not solid by hour 4, P1/P2 are dropped
   entirely, no exceptions. This is a standing instruction from the mentor role,
   not a one-time note — re-confirm this at every phase boundary.
6. **Lease-based delivery instead of push delivery.** Workers pull jobs via
   `POST /lease` rather than NEXUS pushing jobs to them. This means a dead or
   unreachable worker never blocks NEXUS — it just stops leasing, and the
   dispatcher reclaims its abandoned lease on a timer. Simpler to reason about
   and test than push-with-acknowledgement-timeout.
7. **All writes go through one process-wide `_db_lock`.** At this project's
   scale (thousands of jobs, per the handbook's sizing note) a single lock
   serializing writes is simpler and more obviously correct than fine-grained
   row locking, and SQLite itself only allows one writer at a time regardless
   — so the lock mostly just avoids `database is locked` exceptions and retry
   loops. Trade-off: no write parallelism, but that's not this project's
   bottleneck at this size.
8. **DEAD_LETTER is truly terminal — no automatic path back to PENDING.**
   Matches the handbook's explicit complaint in INC-2291 (Finding 01:
   "restarting never stopped"). An operator must be the one to requeue a
   dead-lettered job, once we build that operator action (not yet built —
   currently DEAD_LETTER jobs just sit there, visible via GET /jobs/<id> and
   GET /events, with no requeue endpoint yet).
9. **Status summary (`GET /jobs/summary`) is computed server-side with SQL
   aggregation (GROUP BY + one ORDER BY LIMIT query), not by having the
   dashboard fetch every job row and count client-side.** Stays fast
   regardless of job count, and keeps the "what's wrong" logic in one place
   (the backend) rather than duplicated into the frontend's JS.
10. **Backlog is defined as PENDING + RETRY_WAIT, explicitly excluding
    LEASED.** LEASED means a worker is actively holding the job right now —
    that's work in progress, not work waiting. Conflating the two would make
    the backlog-age warning fire during completely normal processing.
11. **Playwright (already available in this environment) was used to verify
    the dashboard, not just curl.** HTTP-level testing (does the server
    return the right bytes/content-type) cannot catch JS runtime errors,
    broken event bindings, or CSS that silently fails to apply. A "verified"
    frontend claim should mean rendered-and-checked-in-a-real-engine, not
    just "the HTTP response looked right" — worth carrying forward as the
    bar for any future frontend work on this project, including the release
    panel buttons flagged in NEXT TASK.
