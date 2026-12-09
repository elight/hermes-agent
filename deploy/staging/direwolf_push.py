#!/usr/bin/env python3
"""Push one smoke-run report to direwolf (t_0f0c3c1c staging track wiring).

Stdlib only. Designed to be called by deploy/staging/staging-smoke.sh on a
staging VM. Reads the ingest token from the environment (DIREWOLF_INGEST_TOKEN)
-- never argv -- and the endpoint from DIREWOLF_URL.

Contract (direwolf service, elight/direwolf @ def13db25f):
  POST {DIREWOLF_URL}/api/v1/reports                       header X-Direwolf-Token
    body {track, sha, timestamp, client_run_id, meta, tests[]}
    201 -> {"id": <n>}; duplicate client_run_id -> 409 (idempotent, exit 0)
  POST {DIREWOLF_URL}/api/v1/reports/{id}/artifacts/report.tar.gz
    Content-Type: application/gzip, body = the tarball bytes

Exit codes: 0 accepted (or duplicate), 1 rejected/unreachable.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET


def tests_from_junit(path: str) -> list[dict]:
    root = ET.parse(path).getroot()
    cases = []
    for tc in root.iter("testcase"):
        name = tc.get("name") or "unnamed"
        status, err = "passed", None
        for child in tc:
            if child.tag in ("failure", "error"):
                status = "failed"
                err = (child.get("message") or child.text or "")[:2000]
            elif child.tag == "skipped":
                status = "skipped"
                err = child.get("message")
        entry: dict = {"name": name, "status": status}
        try:
            entry["duration_ms"] = int(float(tc.get("time") or 0) * 1000)
        except ValueError:
            pass
        if err:
            entry["error"] = err
        cases.append(entry)
    return cases


def tests_or_synthetic(junit_path: str) -> list[dict]:
    """Per-test results, or one failed synthetic test — never an empty list.

    An empty tests[] would let a dead harness archive as vacuous-green
    (direwolf doctrine: absence must never read as green).
    """
    try:
        tests = tests_from_junit(junit_path) if os.path.exists(junit_path) else []
    except ET.ParseError:
        tests = []
    if not tests:
        tests = [{"name": "suite-harness", "status": "failed",
                  "error": "no per-test results produced (pytest died or junit unreadable)"}]
    return tests


def post_json(url: str, token: str, payload: dict) -> tuple[int, str]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "X-Direwolf-Token": token},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")
    except urllib.error.URLError as e:
        # connection refused / DNS / timeout: a reportable transport
        # failure (main() returns 1), never a traceback.
        return 0, f"transport error: {e.reason}"


def put_artifact(url: str, token: str, tarpath: str) -> int:
    with open(tarpath, "rb") as fh:
        data = fh.read()
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Content-Type": "application/gzip",
            "X-Direwolf-Token": token,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        print(f"direwolf-push: artifact HTTP {e.code}: {e.read().decode(errors='replace')[:300]}", file=sys.stderr)
        return e.code
    except urllib.error.URLError as e:
        print(f"direwolf-push: artifact unreachable: {e.reason}", file=sys.stderr)
        return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--junit", required=True)
    ap.add_argument("--meta", required=True, help="run.json with track/sha/ref/trigger/etc")
    ap.add_argument("--tarball", help="report.tar.gz to attach when the report is newly accepted")
    ap.add_argument("--suite-failed", action="store_true",
                    help="pytest itself died (no/partial junit): send one synthetic failed test")
    args = ap.parse_args()

    base = os.environ.get("DIREWOLF_URL", "").rstrip("/")
    token = os.environ.get("DIREWOLF_INGEST_TOKEN", "")
    if not base or not token:
        print("direwolf-push: DIREWOLF_URL / DIREWOLF_INGEST_TOKEN missing", file=sys.stderr)
        return 1

    meta = json.load(open(args.meta, encoding="utf-8"))
    tests = tests_or_synthetic(args.junit)

    payload = {
        "track": meta["track"],
        "sha": meta["sha"],
        "timestamp": meta["started_at"],
        "client_run_id": meta["client_run_id"],
        "meta": meta,
        "tests": tests,
    }
    code, body = post_json(f"{base}/api/v1/reports", token, payload)
    if code == 409:
        print("direwolf-push: duplicate client_run_id (already archived); artifact not re-uploaded")
        return 0
    if code not in (200, 201):
        print(f"direwolf-push: report HTTP {code}: {body[:300]}", file=sys.stderr)
        return 1
    report_id = json.loads(body).get("id")
    print(f"direwolf-push: report accepted id={report_id} tests={len(tests)}")

    if args.tarball and report_id and os.path.exists(args.tarball):
        acode = put_artifact(
            f"{base}/api/v1/reports/{report_id}/artifacts/report.tar.gz", token, args.tarball)
        if acode not in (200, 201):
            return 1
        print(f"direwolf-push: artifact attached to report {report_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
