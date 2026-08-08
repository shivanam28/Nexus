# NEXUS — Engineering Account

## Scope

**Built, and re-verified end to end (not just code-reviewed):**

- **R-01 — Accepted work is safe.** `POST /jobs` writes to SQLite (WAL) and
  commits *before* the 200 response is sent. Proven by `kill -9` on the
  platform mid-lease, restart, and confirming the dispatcher correctly
  reconciles the in-flight lease from disk rather than losing or
  double-counting it.
- **R-02 — Every job ends somewhere.** Full state machine (`schema.sql`):
  PENDING → LEASED → {DONE | RETRY_WAIT → PENDING (loop) | DEAD_LETTER}.
  Every accepted job reaches DONE or DEAD_LETTER; there is no path that
  drops a job silently.
- **R-03 — Doing it twice is harmless.** Optional caller-supplied
  `idempotency_key`; a resubmit with the same key returns the existing job
  with `"duplicate": true` instead of creating a second row. Verified at the
  DB level (one `jobs` row, one `events` row per key), not just via the API
  response.
- **R-04 — Trying again has a limit.** `max_attempts` (default 5) with
  exponential backoff (5s base, doubling, capped at 120s). Hitting the limit
  is a real terminal state (`DEAD_LETTER`), not another retry. Proven with a
  self-crashing worker driven through all 5 attempts with the correct
  backoff sequence (5/10/20/40s) observed, not just computed.
- **R-05 — You can ask about the past.** Every state transition is written
  to an `events` table in the same transaction as the state change, so a
  job's history can never disagree with the job's current state. Dashboard
  surfaces this as a status banner (what's wrong, stated in plain language),
  a dead-letter table, and a per-job event history — verified rendering
  correctly in a real headless browser (Playwright), zero console errors.
- **R-06 — Changes can be undone.** `releases` table with ACTIVE /
  SUPERSEDED / ROLLED_BACK states. Deploy auto-supersedes the prior active
  release; rollback is one action (`POST /releases/rollback`) that
  reactivates the most recent superseded release, and correctly 409s with a
  readable error when there's nothing to roll back to.

**Deliberately not built (P1/P2 in the handbook's terms):**

- **R-07 — Changes linked to what followed.** Releases and job events are
  separate tables with no join between them. An operator can see both
  timelines but has to compare them by eye — the handbook explicitly calls
  this out as costly (INC-2291's biggest single time sink), so this is a
  real, acknowledged gap, not a minor one.
- **R-08 — Disagreements are found.** No second copy of any fact exists in
  this build (no cache, no second data store), so there is nothing to
  compare and nothing to reconcile. Section 3.3 of the handbook is entirely
  unaddressed.
- **R-09 (cache aging), R-11 (speed-limited recovery), R-13 (order
  provenance), R-14 (ask-the-platform-what-it-believes)** — not started.
  R-11 in particular is a known real gap: draining a large backlog after
  workers come back is not rate-limited, so a big recovery could in
  principle slow down healthy components, which is exactly the failure mode
  Finding 06 in the handbook's incident review describes.

**Cut at the time budget, per a standing decision made early on:** if P0
(R-01–R-06) wasn't solid by hour 4, P1/P2 would be dropped entirely with no
exceptions. P0 was solid by then, so that's where this submission stops.

**Added after the original P0 build — dashboard-driven job/worker
controls.** The dashboard can now submit jobs and spawn/kill/stop worker
processes (`POST /workers/spawn`, `/workers/<id>/kill`, `/workers/<id>/stop`,
`GET /workers`) directly, so every failure in **Break** (see `README.md`)
can be triggered from the browser instead of a terminal. This is explicitly
a demo convenience, not a platform capability: the worker registry backing
it is in-memory only, not in `nexus.db`, and resets on restart. It doesn't
add anything to R-01 through R-06 — a worker spawned this way is the exact
same `workers/worker.py` OS process talking to NEXUS over the exact same
HTTP endpoints as one started by hand.

---

## Decisions

1. **SQLite (WAL mode), no ORM, no external DB.** Crash-safe via a single
   file, directly inspectable with the `sqlite3` CLI, zero setup for a
   reviewer. Rejected: Postgres/Redis/etc. — correct choices at real scale,
   but an unnecessary moving part and failure point at this size, and the
   handbook explicitly rewards simplicity here.
2. **Workers are real OS subprocesses, not threads.** So "kill a worker
   mid-job" (a failure the handbook says reviewers will specifically try)
   is a real, undeniable `kill -9`, not a caught exception standing in for
   one.
3. **No pip dependencies anywhere**, including the worker-spawning feature —
   `subprocess.Popen` and stdlib only. Removes the single biggest risk to
   Rule 01 ("a reviewer must be able to start it... on a machine that is not
   yours"): a clean machine with no internet failing a `pip install`.
4. **Idempotency key is a separate nullable column, not the job id.**
   Keeps `id` 100% NEXUS-owned (used throughout URL routing), and lets a
   producer that doesn't care about dedup omit the key entirely with zero
   extra work. Rejected: reusing `id` as the key — would have meant
   validating arbitrary caller input against the same regex used for
   routing, for no real benefit.
5. **Lease-based pull delivery, not push.** Workers call `POST /lease`
   rather than NEXUS pushing jobs to them. A dead or unreachable worker
   therefore never blocks NEXUS — it just stops leasing, and the dispatcher
   reclaims its abandoned lease on a timer. Simpler to reason about and test
   than push-with-ack-timeout.
6. **One process-wide write lock (`_db_lock`), not row-level locking.**
   SQLite only allows one writer at a time regardless, so a single lock
   mostly just avoids `database is locked` retry loops rather than adding
   real contention. Verified under load: 10 concurrent `/lease` requests
   against one PENDING job, exactly 1 succeeded, 9 got a clean 204.
7. **DEAD_LETTER is truly terminal — no automatic path back to PENDING.**
   Directly matches the handbook's Finding 01 ("restarting never stopped").
   An operator has to be the one to decide a dead-lettered job is worth
   retrying; NEXUS will not guess.
8. **The worker/job-spawn dashboard controls call `subprocess.Popen`
   directly from the HTTP handler thread, with their own in-memory registry
   and lock, entirely separate from `_db_lock`.** Rejected: persisting
   spawned-worker state to SQLite — it would blur the line between "what
   the platform guarantees" (survives restart, R-01) and "a convenience the
   dashboard offers" (does not need to survive restart, and arguably
   shouldn't pretend to).

---

## Failure behaviour

Every failure below is triggered on demand, from either the dashboard's
**Workers** panel or the CLI — see `README.md`'s **Break** section for exact
steps.

| Failure | Handled? | What happens |
|---|---|---|
| Kill a worker mid-job (`kill -9`) | Yes | Lease sits until its 15s timeout, dispatcher reclaims into RETRY_WAIT with a stated reason, retries with backoff. No work lost. |
| Worker crashes on every start | Yes | Attempts climb with widening backoff (5/10/20/40s); on hitting `max_attempts` the job becomes DEAD_LETTER — visible, not retried forever. |
| Worker is slow, not dead | Yes | Late ack after lease reclaim gets a `409`, distinct from a dead worker's silence — proves the platform tells the two apart. |
| Worker fails on purpose (well-behaved) | Yes | `POST /fail` — RETRY_WAIT immediately with the given reason, same backoff/limit rules as any other failure. |
| Same job delivered twice | Yes, if the caller opts in | With `idempotency_key`: second submit returns the same job, `"duplicate": true`. Without one: two separate jobs — an honest, documented choice, not a silent gap. |
| Bad release, then rollback | Yes | One-action rollback via `POST /releases/rollback`, correct `409` with a readable error when there's nothing to roll back to. |
| Platform restarts while holding work | Yes | In-flight leases are reconciled from SQLite on the next dispatcher tick; no cleanup step needed. |
| Two copies of data disagreeing | **Not handled** | No second copy of any fact exists in this build; R-08 is out of scope (see Scope). |
| Backlog drain harming healthy components | **Not handled** | No speed limit on backlog clearing; R-11 is out of scope. |

---

## Limits

- **Single-process, single-machine.** No clustering, no leader election, no
  distributed anything — matches Rule 01/02 (runs entirely on one machine,
  no cloud services), but means this does not demonstrate behaviour under
  multi-node failure, only single-process failure.
- **In-memory worker registry resets on NEXUS restart.** A worker spawned
  from the dashboard that's still running after a NEXUS restart keeps
  working fine (it's a normal HTTP client, doesn't need NEXUS to remember
  it), but it drops out of the dashboard's Workers list until re-spawned or
  until it's separately tracked — the *list* is not durable, the *worker
  process* is unaffected.
- **No release-to-event linkage (R-07).** An operator has to compare the
  release history and event feed by eye to notice "this release, then this
  behaviour" — the exact cost the handbook's incident review calls out as
  the single biggest time sink in INC-2291.
- **No disagreement detection (R-08), no cache-aging (R-09), no
  speed-limited recovery (R-11).** All out of scope; see Scope above for
  why.
- **Concurrent *release* requests specifically (as opposed to concurrent job
  leases, which are tested) haven't been stress-tested.** Enforced by
  `_db_lock` the same way job writes are, but two operators deploying at the
  exact same instant is a much rarer scenario than two workers racing for
  one job, and wasn't prioritized for testing at this time budget.
- **The dashboard's job/worker controls have no auth.** Anyone who can reach
  port 8080 can spawn or kill worker processes on the host machine. Fine for
  a local single-reviewer demo; would need real access control before this
  idea went anywhere near a shared or networked environment.

---

## Confidence

- **Tested for real, not just reasoned about:** R-01 (kill -9 + restart +
  reclaim), R-02 (full state machine walked with a real worker), R-03
  (DB-level duplicate check, not just API response), R-04 (crash-loop driven
  to DEAD_LETTER with backoff timing observed), R-05 (dashboard rendered in
  a real headless browser, zero console errors, across all three status
  states), R-06 (deploy → supersede → rollback → re-rollback via curl, all
  correct status codes), 10-way concurrent lease race (exactly 1 winner).
- **Tested this round, for the worker-management addition:** spawned a
  worker via `POST /workers/spawn`, submitted a job, `SIGKILL`'d it via
  `POST /workers/<id>/kill` while the job was leased, and watched the
  dispatcher correctly reclaim → retry → re-lease → eventually DEAD_LETTER
  the job after 5 attempts with the same backoff sequence as the CLI path —
  confirming the API-spawned worker behaves identically to a hand-started
  one. Also confirmed the 409 (killing an already-exited worker) and 404
  (unknown worker id) error paths.
- **Only reasoned about, not stress-tested:** concurrent release deploys
  (see Limits); behaviour under sustained high job volume beyond the
  handbook's stated sizing (a few thousand jobs, ~10k backlog).
- **Assumed:** a reviewer's machine has Python 3.9+ on PATH as `python3` (or
  `python` on Windows) and port 8080 free.

---

## Next

In priority order, if given another six hours:

1. **R-07 — link releases into the event timeline.** Lowest effort of the
   remaining gaps: events already have timestamps, so this could be "when
   listing a job's events, also surface any release deployed/rolled-back in
   that time window," rendered inline — no schema change required.
2. **R-11 — speed-limited recovery.** Rate-limit how fast a large backlog is
   drained after workers come back, so recovery can't harm a currently
   healthy component. Directly addresses Finding 06 from the handbook's own
   incident review.
3. **R-08 — disagreement detection.** Would need an actual second copy of
   some fact to exist first (e.g. a simple read-through cache in front of
   job status) before there's anything to compare — this is the largest
   remaining piece of net-new design, not just wiring.
4. **Auth on the dashboard's job/worker controls**, if this were ever run
   anywhere other than a reviewer's local machine — currently deliberately
   out of scope per Rule 01/02 (local, no accounts), but worth flagging
   before this pattern gets reused anywhere else.
