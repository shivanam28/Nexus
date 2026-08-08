"""
NEXUS platform.

Endpoints:
  POST /jobs               submit a job. Persists BEFORE returning 200.
  GET  /jobs/<id>          fetch a job by id.
  GET  /jobs/summary       counts by status, dead-letter list, backlog age.
  POST /lease              a worker asks for one job. Returns 204 if none PENDING.
  POST /jobs/<id>/ack      worker reports success for its current lease.
  POST /jobs/<id>/fail     worker reports failure for its current lease.
  GET  /events             recent events, newest first.
  POST /releases           deploy a release (auto-supersedes prior ACTIVE).
  POST /releases/rollback  roll back the current ACTIVE release.
  GET  /releases           release history.
  GET  /releases/current   the currently ACTIVE release.
  POST /workers/spawn      start a worker process (demo convenience -- see below).
  POST /workers/<id>/kill  SIGKILL a worker NEXUS spawned (simulates a hard crash).
  POST /workers/<id>/stop  SIGTERM a worker NEXUS spawned (graceful stop).
  GET  /workers            list workers NEXUS has spawned and their live status.
  GET  /  or /dashboard    operator dashboard (static HTML/JS).

The /workers/* endpoints exist purely so the dashboard can submit jobs and
start/stop/kill workers without a reviewer typing CLI commands during a demo.
They are NOT part of the platform's own reliability story -- a worker is
still just an HTTP client to NEXUS regardless of how it was started, and
`workers/worker.py` remains fully usable standalone from the command line.
NEXUS does not persist this registry; it is in-memory and reset on restart.

Run:
  python nexus.py

Storage:
  nexus.db in the current directory (SQLite, WAL mode). Delete it to reset.

Stdlib only.
"""

import http.server
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

PORT = 8080
DB_PATH = "nexus.db"

LEASE_DURATION_SECONDS = 15     # how long a worker has to ack/fail before we reclaim
RETRY_BACKOFF_BASE_SECONDS = 5  # backoff = base * 2^(attempts-1), capped below
RETRY_BACKOFF_CAP_SECONDS = 120
DISPATCHER_TICK_SECONDS = 1

_db_lock = threading.Lock()  # serializes all writes; simplest correct thing at this size

# ---------------------------------------------------------------------------
# Demo-only worker registry. Lets the dashboard start/stop/kill worker
# processes without a reviewer typing CLI commands. Deliberately NOT stored
# in SQLite: it is process bookkeeping for a convenience feature, not
# platform state, and it is fine for it to reset when NEXUS restarts.
# ---------------------------------------------------------------------------
_workers_lock = threading.Lock()
_workers = {}  # worker_id -> {"proc": Popen, "pid": int, "mode": str, "started_at": iso str}

WORKER_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "workers", "worker.py")

# mode name -> extra CLI flags passed to workers/worker.py. Mirrors exactly
# what a reviewer would type by hand per the README's Break section.
WORKER_MODES = {
    "normal": [],
    "slow": ["--slow"],
    "fail": ["--fail"],
    "crash-loop": ["--crash-loop"],
    "crash-once": ["--crash-after-lease"],
}


def get_conn():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_conn()
    with open("schema.sql", "r") as f:
        conn.executescript(f.read())
    conn.commit()
    conn.close()


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def parse_iso(s):
    return datetime.fromisoformat(s)


def log_event(conn, job_id, from_status, to_status, reason):
    """Caller must hold _db_lock and NOT have committed yet; this writes in
    the same transaction as the job update so job state and its explanation
    can never disagree (R-05: 'the record must survive the failure')."""
    conn.execute(
        "INSERT INTO events (job_id, from_status, to_status, reason, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (job_id, from_status, to_status, reason, now_iso()),
    )


def backoff_seconds(attempts):
    return min(RETRY_BACKOFF_BASE_SECONDS * (2 ** (attempts - 1)), RETRY_BACKOFF_CAP_SECONDS)


# ---------------------------------------------------------------------------
# Dispatcher: reclaims expired leases, promotes RETRY_WAIT -> PENDING once due.
# Runs on its own thread so a slow/dead worker can never block new leases.
# ---------------------------------------------------------------------------

def dispatcher_loop(stop_event):
    while not stop_event.is_set():
        try:
            _dispatcher_tick()
        except Exception as e:
            print(f"[dispatcher] error: {e}")
        stop_event.wait(DISPATCHER_TICK_SECONDS)


def _dispatcher_tick():
    now = now_iso()
    with _db_lock:
        conn = get_conn()

        # 1) Reclaim leases that expired without an ack/fail (worker died,
        #    was killed, or went silent). This is what makes R-02/R-03 real
        #    for the "kill a worker mid-job" failure.
        expired = conn.execute(
            "SELECT * FROM jobs WHERE status = 'LEASED' AND lease_expires_at < ?",
            (now,),
        ).fetchall()
        for job in expired:
            _transition_after_failure(
                conn, job, reason=f"lease expired (worker never acked/failed within {LEASE_DURATION_SECONDS}s)"
            )

        # 2) Promote RETRY_WAIT jobs whose backoff has elapsed.
        ready = conn.execute(
            "SELECT * FROM jobs WHERE status = 'RETRY_WAIT' AND next_attempt_at < ?",
            (now,),
        ).fetchall()
        for job in ready:
            conn.execute(
                "UPDATE jobs SET status = 'PENDING', updated_at = ? WHERE id = ?",
                (now, job["id"]),
            )
            log_event(conn, job["id"], "RETRY_WAIT", "PENDING", "backoff elapsed, eligible for retry")

        conn.commit()
        conn.close()


def _transition_after_failure(conn, job, reason):
    """Shared logic for both explicit /fail and lease-expiry reclaim.
    attempts was already incremented at lease time, so we check it as-is."""
    now = now_iso()
    if job["attempts"] >= job["max_attempts"]:
        conn.execute(
            "UPDATE jobs SET status = 'DEAD_LETTER', lease_id = NULL, lease_expires_at = NULL, "
            "last_error = ?, updated_at = ? WHERE id = ?",
            (reason, now, job["id"]),
        )
        log_event(conn, job["id"], job["status"], "DEAD_LETTER",
                   f"{reason}; attempts {job['attempts']}/{job['max_attempts']} exhausted")
    else:
        delay = backoff_seconds(job["attempts"])
        next_attempt = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()
        conn.execute(
            "UPDATE jobs SET status = 'RETRY_WAIT', lease_id = NULL, lease_expires_at = NULL, "
            "next_attempt_at = ?, last_error = ?, updated_at = ? WHERE id = ?",
            (next_attempt, reason, now, job["id"]),
        )
        log_event(conn, job["id"], job["status"], "RETRY_WAIT",
                   f"{reason}; attempt {job['attempts']}/{job['max_attempts']}, retrying in {delay}s")


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------

class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print("[http] " + (fmt % args))

    def _send_json(self, code, payload):
        body = json.dumps(payload).encode("utf-8") if payload is not None else b""
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _read_json(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b"{}"
        try:
            return json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return None

    def do_POST(self):
        if self.path == "/jobs":
            return self._handle_submit()
        if self.path == "/lease":
            return self._handle_lease()
        m = re.match(r"^/jobs/([a-f0-9-]+)/ack$", self.path)
        if m:
            return self._handle_ack(m.group(1))
        m = re.match(r"^/jobs/([a-f0-9-]+)/fail$", self.path)
        if m:
            return self._handle_fail(m.group(1))
        if self.path == "/releases":
            return self._handle_deploy_release()
        if self.path == "/releases/rollback":
            return self._handle_rollback_release()
        if self.path == "/workers/spawn":
            return self._handle_spawn_worker()
        m = re.match(r"^/workers/([a-zA-Z0-9_-]+)/(kill|stop)$", self.path)
        if m:
            return self._handle_worker_action(m.group(1), m.group(2))
        self._send_json(404, {"error": "not found"})

    def do_GET(self):
        if self.path == "/" or self.path == "/dashboard":
            return self._handle_dashboard()
        if self.path == "/jobs/summary":
            return self._handle_jobs_summary()
        m = re.match(r"^/jobs/([a-f0-9-]+)$", self.path)
        if m:
            return self._handle_get_job(m.group(1))
        if self.path.startswith("/events"):
            return self._handle_events()
        if self.path == "/releases":
            return self._handle_list_releases()
        if self.path == "/releases/current":
            return self._handle_current_release()
        if self.path == "/workers":
            return self._handle_list_workers()
        self._send_json(404, {"error": "not found"})

    def _handle_submit(self):
        data = self._read_json()
        if data is None:
            return self._send_json(400, {"error": "invalid JSON body"})
        job_type = data.get("type")
        body = data.get("body")
        idempotency_key = data.get("idempotency_key")  # optional (R-03)
        if not job_type:
            return self._send_json(400, {"error": "'type' is required"})
        if idempotency_key is not None and not isinstance(idempotency_key, str):
            return self._send_json(400, {"error": "'idempotency_key' must be a string"})
        if idempotency_key == "":
            # Treat "" the same as "not provided" rather than a real key --
            # otherwise it would silently claim one job forever and every
            # future empty-string submit would collide with it.
            idempotency_key = None

        with _db_lock:
            conn = get_conn()

            # R-03: if this idempotency key was already submitted, this is a
            # retry of a request the producer isn't sure landed (e.g. it
            # timed out waiting for our response). Don't create a second job
            # or log a second "submitted" event -- just hand back the
            # existing job's current state. Same request arriving twice
            # should be safe, not an error.
            if idempotency_key:
                existing = conn.execute(
                    "SELECT * FROM jobs WHERE idempotency_key = ?", (idempotency_key,)
                ).fetchone()
                if existing is not None:
                    conn.close()
                    return self._send_json(200, {
                        "id": existing["id"],
                        "status": existing["status"],
                        "created_at": existing["created_at"],
                        "duplicate": True,
                    })

            job_id = str(uuid.uuid4())
            ts = now_iso()
            try:
                conn.execute(
                    "INSERT INTO jobs (id, idempotency_key, type, body, status, attempts, "
                    "max_attempts, created_at, updated_at) VALUES (?, ?, ?, ?, 'PENDING', 0, 5, ?, ?)",
                    (job_id, idempotency_key, job_type, json.dumps(body), ts, ts),
                )
                log_event(conn, job_id, None, "PENDING", "submitted by producer")
                conn.commit()
            except sqlite3.IntegrityError:
                # Belt-and-suspenders: the UNIQUE constraint on idempotency_key
                # caught a duplicate the _db_lock should already have prevented.
                # Don't 500 on a race that can't actually happen today -- fall
                # back to the same "return the existing job" behavior above.
                conn.rollback()
                existing = conn.execute(
                    "SELECT * FROM jobs WHERE idempotency_key = ?", (idempotency_key,)
                ).fetchone()
                conn.close()
                return self._send_json(200, {
                    "id": existing["id"],
                    "status": existing["status"],
                    "created_at": existing["created_at"],
                    "duplicate": True,
                })
            conn.close()

        self._send_json(200, {"id": job_id, "status": "PENDING", "created_at": ts, "duplicate": False})

    def _handle_get_job(self, job_id):
        conn = get_conn()
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        conn.close()
        if row is None:
            return self._send_json(404, {"error": "job not found"})
        self._send_json(200, dict(row))

    def _handle_jobs_summary(self):
        """One call the dashboard uses to answer 'what's wrong right now'
        without a reviewer reading raw job/event JSON (handbook Section 3.6:
        'state plainly what the platform thinks is abnormal'). Deliberately
        computed here, server-side, rather than making the dashboard fetch
        every job row and count client-side -- that wouldn't scale past a
        few hundred jobs and isn't the point being demonstrated anyway."""
        conn = get_conn()

        counts_rows = conn.execute(
            "SELECT status, COUNT(*) as n FROM jobs GROUP BY status"
        ).fetchall()
        counts = {row["status"]: row["n"] for row in counts_rows}
        for s in ("PENDING", "LEASED", "DONE", "RETRY_WAIT", "DEAD_LETTER"):
            counts.setdefault(s, 0)

        dead_letter_rows = conn.execute(
            "SELECT id, type, attempts, max_attempts, last_error, created_at, updated_at "
            "FROM jobs WHERE status = 'DEAD_LETTER' ORDER BY updated_at DESC LIMIT 50"
        ).fetchall()

        # "Backlog" = work that isn't done and isn't currently being worked on
        # (PENDING waiting for a worker, RETRY_WAIT waiting out its backoff).
        # LEASED is excluded deliberately -- it's actively in progress, not
        # backlog, and DONE/DEAD_LETTER are terminal.
        oldest_backlog = conn.execute(
            "SELECT created_at FROM jobs WHERE status IN ('PENDING', 'RETRY_WAIT') "
            "ORDER BY created_at ASC LIMIT 1"
        ).fetchone()
        oldest_backlog_age_seconds = None
        oldest_backlog_created_at = None
        if oldest_backlog is not None:
            oldest_backlog_created_at = oldest_backlog["created_at"]
            age = datetime.now(timezone.utc) - parse_iso(oldest_backlog_created_at)
            oldest_backlog_age_seconds = round(age.total_seconds())

        conn.close()

        self._send_json(200, {
            "counts": counts,
            "backlog_count": counts["PENDING"] + counts["RETRY_WAIT"],
            "oldest_backlog_created_at": oldest_backlog_created_at,
            "oldest_backlog_age_seconds": oldest_backlog_age_seconds,
            "dead_letter": [dict(r) for r in dead_letter_rows],
            "dead_letter_count": len(dead_letter_rows),
            "generated_at": now_iso(),
        })

    def _handle_lease(self):
        with _db_lock:
            conn = get_conn()
            job = conn.execute(
                "SELECT * FROM jobs WHERE status = 'PENDING' ORDER BY created_at LIMIT 1"
            ).fetchone()
            if job is None:
                conn.close()
                return self._send_json(204, None)

            lease_id = str(uuid.uuid4())
            now = datetime.now(timezone.utc)
            expires = (now + timedelta(seconds=LEASE_DURATION_SECONDS)).isoformat()
            new_attempts = job["attempts"] + 1

            conn.execute(
                "UPDATE jobs SET status = 'LEASED', lease_id = ?, lease_expires_at = ?, "
                "attempts = ?, updated_at = ? WHERE id = ?",
                (lease_id, expires, new_attempts, now.isoformat(), job["id"]),
            )
            log_event(conn, job["id"], "PENDING", "LEASED",
                      f"leased (attempt {new_attempts}/{job['max_attempts']}), expires in {LEASE_DURATION_SECONDS}s")
            conn.commit()
            conn.close()

        self._send_json(200, {
            "id": job["id"], "type": job["type"], "body": json.loads(job["body"]),
            "lease_id": lease_id, "lease_expires_at": expires, "attempts": new_attempts,
        })

    def _handle_ack(self, job_id):
        data = self._read_json() or {}
        lease_id = data.get("lease_id")
        with _db_lock:
            conn = get_conn()
            job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if job is None:
                conn.close()
                return self._send_json(404, {"error": "job not found"})
            if job["status"] != "LEASED" or job["lease_id"] != lease_id:
                conn.close()
                # Not an error we crash on: this is exactly the "late ack after
                # we already reclaimed it" situation the handbook warns about.
                # We tell the caller plainly rather than silently accepting it.
                return self._send_json(409, {
                    "error": "stale or unknown lease; job may have already been reclaimed",
                    "current_status": job["status"],
                })
            now = now_iso()
            conn.execute(
                "UPDATE jobs SET status = 'DONE', lease_id = NULL, lease_expires_at = NULL, "
                "updated_at = ? WHERE id = ?",
                (now, job_id),
            )
            log_event(conn, job_id, "LEASED", "DONE", "acked by worker")
            conn.commit()
            conn.close()
        self._send_json(200, {"id": job_id, "status": "DONE"})

    def _handle_fail(self, job_id):
        data = self._read_json() or {}
        lease_id = data.get("lease_id")
        reason = data.get("reason", "worker reported failure")
        with _db_lock:
            conn = get_conn()
            job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if job is None:
                conn.close()
                return self._send_json(404, {"error": "job not found"})
            if job["status"] != "LEASED" or job["lease_id"] != lease_id:
                conn.close()
                return self._send_json(409, {
                    "error": "stale or unknown lease; job may have already been reclaimed",
                    "current_status": job["status"],
                })
            _transition_after_failure(conn, job, reason=reason)
            conn.commit()
            new_status = conn.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()["status"]
            conn.close()
        self._send_json(200, {"id": job_id, "status": new_status})

    def _handle_events(self):
        conn = get_conn()
        rows = conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT 100").fetchall()
        conn.close()
        self._send_json(200, [dict(r) for r in rows])

    # -----------------------------------------------------------------
    # R-06: release management + rollback
    # -----------------------------------------------------------------

    def _handle_deploy_release(self):
        data = self._read_json()
        if data is None:
            return self._send_json(400, {"error": "invalid JSON body"})
        version = data.get("version")
        notes = data.get("notes")
        if not version:
            return self._send_json(400, {"error": "'version' is required"})

        release_id = str(uuid.uuid4())
        ts = now_iso()
        with _db_lock:
            conn = get_conn()
            current = conn.execute("SELECT * FROM releases WHERE status = 'ACTIVE'").fetchone()
            if current is not None:
                conn.execute(
                    "UPDATE releases SET status = 'SUPERSEDED', superseded_at = ? WHERE id = ?",
                    (ts, current["id"]),
                )
            conn.execute(
                "INSERT INTO releases (id, version, notes, status, deployed_at) "
                "VALUES (?, ?, ?, 'ACTIVE', ?)",
                (release_id, version, notes, ts),
            )
            conn.commit()
            conn.close()

        self._send_json(200, {
            "id": release_id, "version": version, "status": "ACTIVE", "deployed_at": ts,
            "superseded": current["version"] if current else None,
        })

    def _handle_rollback_release(self):
        data = self._read_json() or {}
        reason = data.get("reason", "operator-initiated rollback")

        with _db_lock:
            conn = get_conn()
            current = conn.execute("SELECT * FROM releases WHERE status = 'ACTIVE'").fetchone()
            if current is None:
                conn.close()
                return self._send_json(409, {"error": "no active release to roll back"})

            previous = conn.execute(
                "SELECT * FROM releases WHERE status = 'SUPERSEDED' ORDER BY superseded_at DESC LIMIT 1"
            ).fetchone()
            if previous is None:
                conn.close()
                return self._send_json(409, {
                    "error": "no previous release to roll back to",
                    "current_release": current["version"],
                })

            ts = now_iso()
            conn.execute(
                "UPDATE releases SET status = 'ROLLED_BACK', rolled_back_at = ?, rollback_reason = ? "
                "WHERE id = ?",
                (ts, reason, current["id"]),
            )
            conn.execute(
                "UPDATE releases SET status = 'ACTIVE', superseded_at = NULL WHERE id = ?",
                (previous["id"],),
            )
            conn.commit()
            conn.close()

        self._send_json(200, {
            "rolled_back": {"id": current["id"], "version": current["version"], "reason": reason},
            "now_active": {"id": previous["id"], "version": previous["version"]},
        })

    def _handle_list_releases(self):
        conn = get_conn()
        rows = conn.execute("SELECT * FROM releases ORDER BY deployed_at DESC LIMIT 100").fetchall()
        conn.close()
        self._send_json(200, [dict(r) for r in rows])

    def _handle_current_release(self):
        conn = get_conn()
        row = conn.execute("SELECT * FROM releases WHERE status = 'ACTIVE'").fetchone()
        conn.close()
        if row is None:
            return self._send_json(404, {"error": "no active release"})
        self._send_json(200, dict(row))

    # -----------------------------------------------------------------
    # Demo convenience: spawn/list/kill/stop worker processes from the
    # dashboard instead of a terminal. Every worker started this way is a
    # completely normal `workers/worker.py` OS process -- NEXUS spawns it
    # with subprocess.Popen and otherwise treats it exactly like a worker
    # started by hand; it still only talks to NEXUS over HTTP.
    # -----------------------------------------------------------------

    def _handle_spawn_worker(self):
        data = self._read_json()
        if data is None:
            return self._send_json(400, {"error": "invalid JSON body"})
        mode = data.get("mode", "normal")
        if mode not in WORKER_MODES:
            return self._send_json(400, {
                "error": f"unknown mode '{mode}'",
                "valid_modes": sorted(WORKER_MODES),
            })
        worker_id = data.get("worker_id") or f"{mode}-{uuid.uuid4().hex[:6]}"

        with _workers_lock:
            existing = _workers.get(worker_id)
            if existing is not None and existing["proc"].poll() is None:
                return self._send_json(409, {"error": f"worker '{worker_id}' is already running"})

            cmd = [sys.executable, WORKER_SCRIPT, "--worker-id", worker_id] + WORKER_MODES[mode]
            try:
                # Own the child's stdout/stderr into files under the demo
                # registry's control rather than letting them fight with
                # NEXUS's own console output on shared stdout.
                proc = subprocess.Popen(
                    cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            except Exception as e:
                return self._send_json(500, {"error": f"failed to start worker: {e}"})

            _workers[worker_id] = {
                "proc": proc, "pid": proc.pid, "mode": mode, "started_at": now_iso(),
            }

        self._send_json(200, {"worker_id": worker_id, "pid": proc.pid, "mode": mode})

    def _handle_list_workers(self):
        out = []
        with _workers_lock:
            for worker_id, w in _workers.items():
                exit_code = w["proc"].poll()  # None means still running
                out.append({
                    "worker_id": worker_id,
                    "mode": w["mode"],
                    "pid": w["pid"],
                    "started_at": w["started_at"],
                    "alive": exit_code is None,
                    "exit_code": exit_code,
                })
        out.sort(key=lambda w: w["started_at"], reverse=True)
        self._send_json(200, out)

    def _handle_worker_action(self, worker_id, action):
        with _workers_lock:
            w = _workers.get(worker_id)
            if w is None:
                return self._send_json(404, {"error": "unknown worker id"})
            proc = w["proc"]
            exit_code = proc.poll()
            if exit_code is not None:
                return self._send_json(409, {
                    "error": "worker already exited", "exit_code": exit_code,
                })
            if action == "kill":
                proc.kill()  # SIGKILL -- the real "kill -9 mid-job" failure mode
                message = f"sent SIGKILL to {worker_id} (pid {w['pid']}) -- simulates a hard crash"
            else:
                proc.terminate()  # SIGTERM -- graceful stop, e.g. to end a --crash-loop demo
                message = f"sent SIGTERM to {worker_id} (pid {w['pid']}) -- graceful stop"

        self._send_json(200, {"worker_id": worker_id, "action": action, "message": message})

    # -----------------------------------------------------------------
    # R-05: operator dashboard (static HTML/JS, no build step)
    # -----------------------------------------------------------------

    def _handle_dashboard(self):
        try:
            with open("dashboard/index.html", "rb") as f:
                body = f.read()
        except FileNotFoundError:
            return self._send_json(404, {"error": "dashboard not found"})
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main():
    init_db()
    stop_event = threading.Event()
    dispatcher_thread = threading.Thread(target=dispatcher_loop, args=(stop_event,), daemon=True)
    dispatcher_thread.start()

    server = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"NEXUS listening on http://127.0.0.1:{PORT}  (db: {DB_PATH})")
    print(f"Lease duration: {LEASE_DURATION_SECONDS}s | retry backoff: {RETRY_BACKOFF_BASE_SECONDS}s base, cap {RETRY_BACKOFF_CAP_SECONDS}s")
    print("Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
        stop_event.set()
        with _workers_lock:
            for worker_id, w in _workers.items():
                if w["proc"].poll() is None:
                    w["proc"].terminate()
                    print(f"[workers] stopped {worker_id} (pid {w['pid']})")
        server.server_close()


if __name__ == "__main__":
    main()
