"""
NEXUS producer.

A small CLI for submitting jobs to a running NEXUS instance. Exists mainly
to make R-03 (duplicate detection / idempotency) demonstrable without a
reviewer having to hand-craft curl commands.

Run:
  python producer.py --type demo --body '{"n": 1}'
      submit one job, no idempotency key (no dedup protection for this job)

  python producer.py --type demo --body '{"n": 1}' --idempotency-key abc123
      submit one job tagged with idempotency key "abc123"

  python producer.py --type demo --body '{"n": 1}' --idempotency-key abc123 --retry-demo
      submits the SAME request twice in a row, simulating a producer that
      timed out waiting for the first response and retried. Prints both
      responses side by side so you can see: one job created, one row in
      the DB, second call returns the same id with "duplicate": true.

Stdlib only (urllib), matching the rest of the project's zero-dependency policy.
"""

import argparse
import json
import urllib.error
import urllib.request

DEFAULT_URL = "http://127.0.0.1:8080"


def submit(base_url, job_type, body, idempotency_key=None):
    payload = {"type": job_type, "body": body}
    if idempotency_key:
        payload["idempotency_key"] = idempotency_key
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(base_url + "/jobs", data=data, method="POST",
                                  headers={"Content-Type": "application/json"})
    try:
        resp = urllib.request.urlopen(req)
        return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def main():
    p = argparse.ArgumentParser(description="NEXUS producer CLI")
    p.add_argument("--url", default=DEFAULT_URL, help="NEXUS base URL")
    p.add_argument("--type", required=True, help="job type")
    p.add_argument("--body", default="{}", help="job body as a JSON string")
    p.add_argument("--idempotency-key", default=None,
                    help="optional key; resubmitting the same key is safe (R-03)")
    p.add_argument("--retry-demo", action="store_true",
                    help="submit the same request twice to demonstrate dedup "
                         "(requires --idempotency-key)")
    args = p.parse_args()

    try:
        body = json.loads(args.body)
    except json.JSONDecodeError:
        p.error(f"--body is not valid JSON: {args.body!r}")

    if args.retry_demo:
        if not args.idempotency_key:
            p.error("--retry-demo requires --idempotency-key")
        print("Submitting the SAME request twice, simulating a producer that "
              "timed out and retried...\n")
        status1, resp1 = submit(args.url, args.type, body, args.idempotency_key)
        print(f"[1st submit] HTTP {status1}: {resp1}")
        status2, resp2 = submit(args.url, args.type, body, args.idempotency_key)
        print(f"[2nd submit] HTTP {status2}: {resp2}")
        print()
        if resp1.get("id") == resp2.get("id") and resp2.get("duplicate") is True:
            print(f"OK: both submits resolved to the same job ({resp1['id']}). "
                  f"Only one job was created; the retry was safe.")
        else:
            print("UNEXPECTED: the two submits did not resolve to the same "
                  "job as expected -- check NEXUS's /jobs and /events for this key.")
        return

    status, resp = submit(args.url, args.type, body, args.idempotency_key)
    print(f"HTTP {status}: {resp}")


if __name__ == "__main__":
    main()
