-- NEXUS job model.
--
-- STATE MACHINE (job.status):
--   PENDING     -> waiting to be leased to a worker
--   LEASED      -> a worker has it, lease_expires_at set. If lease expires
--                  without an ack/fail, the dispatcher reclaims it -> PENDING
--                  (or RETRY_WAIT/DEAD_LETTER, see below).
--   DONE        -> terminal. Worker acked success.
--   RETRY_WAIT  -> worker failed it (or lease expired) and attempts < MAX_ATTEMPTS.
--                  Waits until next_attempt_at, then dispatcher moves it -> PENDING.
--   DEAD_LETTER -> terminal. attempts reached MAX_ATTEMPTS. Needs an operator.
--
-- Transitions:
--   (insert)      -> PENDING
--   PENDING       -> LEASED      (via POST /lease)
--   LEASED        -> DONE        (via POST /jobs/<id>/ack)
--   LEASED        -> RETRY_WAIT  (via POST /jobs/<id>/fail, attempts < MAX)
--   LEASED        -> DEAD_LETTER (via POST /jobs/<id>/fail, attempts >= MAX)
--   LEASED        -> RETRY_WAIT  (via dispatcher: lease expired, attempts < MAX)
--   LEASED        -> DEAD_LETTER (via dispatcher: lease expired, attempts >= MAX)
--   RETRY_WAIT    -> PENDING     (via dispatcher: next_attempt_at has passed)
--
-- There is no other way in or out of any state. This is deliberate (R-04:
-- "trying again has a limit" -- DEAD_LETTER is a real terminal state, not a
-- state that loops back to PENDING).

CREATE TABLE IF NOT EXISTS jobs (
    id                 TEXT PRIMARY KEY,   -- uuid4, always NEXUS-generated
    idempotency_key    TEXT UNIQUE,        -- optional, caller-supplied (R-03). NULL if the
                                            -- producer didn't send one (no dedup for that job).
                                            -- A resubmit with the same key returns the existing
                                            -- job's current state instead of creating a new row.
    type               TEXT NOT NULL,
    body               TEXT NOT NULL,      -- raw JSON text, opaque to NEXUS
    status             TEXT NOT NULL DEFAULT 'PENDING',
    attempts           INTEGER NOT NULL DEFAULT 0,
    max_attempts       INTEGER NOT NULL DEFAULT 5,
    lease_id           TEXT,               -- uuid4, identifies the current lease; NULL if not leased
    lease_expires_at   TEXT,               -- ISO8601 UTC; NULL if not leased
    next_attempt_at    TEXT,               -- ISO8601 UTC; when RETRY_WAIT becomes eligible again
    last_error         TEXT,               -- last failure reason, for operator visibility
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);

-- Every state transition writes one row here. This is the raw material for
-- R-05 ("the past can be reconstructed") -- logged as transitions happen,
-- not reconstructed after the fact from job rows (which only hold current state).
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      TEXT NOT NULL,
    from_status TEXT,                      -- NULL for the initial insert event
    to_status   TEXT NOT NULL,
    reason      TEXT NOT NULL,             -- human-readable, e.g. "leased by worker W1"
    created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_events_job_id ON events(job_id);
CREATE INDEX IF NOT EXISTS idx_jobs_idempotency_key ON jobs(idempotency_key);

-- R-06: release management + rollback.
-- STATE MACHINE (release.status):
--   ACTIVE      -> the currently deployed release. Exactly one row has this
--                  status at a time (enforced in code, not SQL, to keep the
--                  same single-lock pattern as jobs).
--   SUPERSEDED  -> was ACTIVE, replaced by a newer release via POST /releases.
--                  Still eligible to be rolled back TO.
--   ROLLED_BACK -> was ACTIVE, explicitly rolled back via POST /releases/rollback.
--                  Terminal for that release; a fresh POST /releases is how
--                  you'd deploy it again if needed (new row, not a revival).
CREATE TABLE IF NOT EXISTS releases (
    id                TEXT PRIMARY KEY,   -- uuid4
    version           TEXT NOT NULL,      -- caller-supplied label, e.g. "v1.2.3"
    notes             TEXT,               -- optional free text
    status            TEXT NOT NULL DEFAULT 'ACTIVE',
    deployed_at       TEXT NOT NULL,
    superseded_at     TEXT,
    rolled_back_at    TEXT,
    rollback_reason   TEXT
);

CREATE INDEX IF NOT EXISTS idx_releases_status ON releases(status);
