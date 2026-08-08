"""
NEXUS worker.

A real, standalone OS process that leases jobs from NEXUS over HTTP,
"processes" them, and reports back. Exists specifically so failure
scenarios (kill -9, crash-on-start, slow-but-alive) can be demoed against
a real process instead of curl standing in for one.

Run:
  python worker.py                        normal operation
  python worker.py --crash-after-lease     lease one job, then hard-exit
                                            immediately (no ack/fail) and stop
  python worker.py --crash-loop            lease, crash, respawn, forever
                                            (INC-2291: dies every restart)
  python worker.py --slow                  process much longer than the
                                            lease duration, without crashing
  python worker.py --fail                  lease, then POST /fail instead
                                            of /ack (well-behaved failure)

All flags except --crash-after-lease loop forever until Ctrl+C / kill.
Stdlib only (urllib), matching nexus.py's zero-dependency policy.
"""

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

DEFAULT_URL = "http://127.0.0.1:8080"


def log(worker_id, msg):
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] [{worker_id}] {msg}", flush=True)


def _request(method, url, payload=None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else b"{}"
    req = urllib.request.Request(url, data=data, method=method,
                                  headers={"Content-Type": "application/json"})
    try:
        resp = urllib.request.urlopen(req)
        status = resp.status
        raw = resp.read()
        body = json.loads(raw) if raw else None
        return status, body
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            body = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            body = {"raw": raw.decode("utf-8", "replace")}
        return e.code, body


def try_lease(base_url):
    """One lease attempt. Returns job dict, or None if nothing PENDING."""
    status, body = _request("POST", base_url + "/lease")
    if status == 204:
        return None
    if status != 200:
        raise RuntimeError(f"unexpected /lease response {status}: {body}")
    return body


def lease_loop(base_url, worker_id, poll_interval):
    """Blocks, polling /lease, until it actually gets a job."""
    while True:
        job = try_lease(base_url)
        if job is not None:
            return job
        time.sleep(poll_interval)


def ack(base_url, job_id, lease_id):
    return _request("POST", f"{base_url}/jobs/{job_id}/ack", {"lease_id": lease_id})


def fail(base_url, job_id, lease_id, reason):
    return _request("POST", f"{base_url}/jobs/{job_id}/fail", {"lease_id": lease_id, "reason": reason})


# ---------------------------------------------------------------------------
# Modes
# ---------------------------------------------------------------------------

def run_normal(args, worker_id):
    log(worker_id, "starting normal worker; polling for jobs...")
    while True:
        job = lease_loop(args.url, worker_id, args.poll_interval)
        log(worker_id, f"leased job {job['id']} (type={job['type']}, attempt "
                        f"{job['attempts']}), processing for {args.process_time}s...")
        time.sleep(args.process_time)
        if args.fail:
            status, body = fail(args.url, job["id"], job["lease_id"],
                                 reason="worker deliberately failing (--fail flag)")
            log(worker_id, f"reported failure for {job['id']} -> {status} {body}")
        else:
            status, body = ack(args.url, job["id"], job["lease_id"])
            log(worker_id, f"acked {job['id']} -> {status} {body}")


def run_slow(args, worker_id):
    log(worker_id, f"starting SLOW worker (process_time={args.slow_seconds}s, "
                    f"likely exceeds NEXUS's lease duration) — will not crash, just late")
    while True:
        job = lease_loop(args.url, worker_id, args.poll_interval)
        log(worker_id, f"leased job {job['id']} (attempt {job['attempts']}), "
                        f"'processing' for {args.slow_seconds}s (slow, not dead)...")
        time.sleep(args.slow_seconds)
        status, body = ack(args.url, job["id"], job["lease_id"])
        if status == 409:
            log(worker_id, f"tried to ack {job['id']} but lease was already reclaimed "
                            f"(too slow) -> {status} {body}")
        else:
            log(worker_id, f"acked {job['id']} in time after all -> {status} {body}")


def run_crash_after_lease(args, worker_id):
    log(worker_id, "starting; will crash immediately after leasing exactly one job")
    job = lease_loop(args.url, worker_id, args.poll_interval)
    log(worker_id, f"leased job {job['id']} (attempt {job['attempts']}) — "
                    f"CRASHING now (hard exit, no ack/fail, lease left dangling)")
    sys.stdout.flush()
    os._exit(1)  # hard kill-style exit; no cleanup, no ack/fail sent


def run_crash_once(args, worker_id):
    """Internal mode used by --crash-loop's child processes: one lease
    attempt (not a blocking loop), and if a job is found, crash immediately.
    If nothing is PENDING, exit cleanly so the parent can respawn and retry."""
    job = try_lease(args.url)
    if job is None:
        time.sleep(args.poll_interval)
        sys.exit(0)
    log(worker_id, f"leased job {job['id']} (attempt {job['attempts']}) — "
                    f"CRASHING now (simulated kill on restart, INC-2291 style)")
    sys.stdout.flush()
    os._exit(1)


def run_crash_loop(args, worker_id):
    log(worker_id, "CRASH-LOOP mode: this worker will lease a job, crash, and "
                    "be respawned as a fresh process, forever — exactly the "
                    "INC-2291 'dies on every restart' scenario. Ctrl+C to stop.")
    child_args = [sys.executable, os.path.abspath(__file__),
                  "--crash-once", "--url", args.url, "--worker-id", worker_id,
                  "--poll-interval", str(args.poll_interval)]
    try:
        while True:
            proc = subprocess.Popen(child_args)
            proc.wait()
            time.sleep(0.3)  # brief pause between respawns, avoid pure busy-loop
    except KeyboardInterrupt:
        log(worker_id, "crash-loop supervisor stopped.")


# ---------------------------------------------------------------------------

def main():
    p = argparse.ArgumentParser(description="NEXUS worker process")
    p.add_argument("--url", default=DEFAULT_URL, help="NEXUS base URL")
    p.add_argument("--worker-id", default=None, help="worker identifier for logs")
    p.add_argument("--poll-interval", type=float, default=1.0,
                    help="seconds between /lease polls when nothing is PENDING")
    p.add_argument("--process-time", type=float, default=2.0,
                    help="seconds to 'process' a job in normal/--fail mode")
    p.add_argument("--slow-seconds", type=float, default=20.0,
                    help="seconds to 'process' a job in --slow mode (should exceed "
                         "NEXUS's LEASE_DURATION_SECONDS, default 15s, to prove the point)")
    p.add_argument("--crash-after-lease", action="store_true",
                    help="lease one job, hard-exit immediately, then stop")
    p.add_argument("--crash-loop", action="store_true",
                    help="lease, crash, respawn as a new process, forever")
    p.add_argument("--crash-once", action="store_true",
                    help=argparse.SUPPRESS)  # internal: used by --crash-loop's children
    p.add_argument("--slow", action="store_true",
                    help="process much longer than the lease duration, without crashing")
    p.add_argument("--fail", action="store_true",
                    help="call /fail instead of /ack (well-behaved failure reporting)")
    args = p.parse_args()

    worker_id = args.worker_id or f"worker-{os.getpid()}"

    modes = [args.crash_after_lease, args.crash_loop, args.crash_once, args.slow]
    if sum(bool(m) for m in modes) > 1:
        p.error("choose at most one of --crash-after-lease / --crash-loop / --slow")

    try:
        if args.crash_once:
            run_crash_once(args, worker_id)
        elif args.crash_after_lease:
            run_crash_after_lease(args, worker_id)
        elif args.crash_loop:
            run_crash_loop(args, worker_id)
        elif args.slow:
            run_slow(args, worker_id)
        else:
            run_normal(args, worker_id)
    except KeyboardInterrupt:
        log(worker_id, "stopped.")


if __name__ == "__main__":
    main()
