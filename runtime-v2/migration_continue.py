#!/usr/bin/env python3
"""Continuously resume the owner-authorized migration job, one writer only.

No production services are mutated here. Hermes cron owns execution claims;
flock serializes direct migration invocations. A disabled job is a stop fence
(including an explicit owner stop). Successful subprocess exit is NOT a
migration completion signal. Back off when the job cannot acquire authority.

Completion detection (2026-11-29 final-completion directive): when the
migration-acceptance marker exists, is schema-valid, and its pinned sha256
matches the marker file, emit migration_complete=true once and exit. A
missing or corrupt marker never yields completion - the loop continues.
"""

import hashlib
import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

JOB = "45f9f3180b6e"
ROOT = Path("/home/agent/.hermes")
WORKTREE = Path("/home/agent/.local/src/conductor-v2")
HERMES = Path("/home/agent/.local/bin/hermes")
ACCEPTANCE = WORKTREE / "runtime-v2" / "migration-acceptance.json"
ACCEPTANCE_PIN = WORKTREE / "runtime-v2" / "migration-acceptance.sha256"
sys.path.insert(0, str(ROOT / "hermes-agent"))
from cron.jobs import list_jobs  # noqa: E402 — sys.path bootstrap above is required


def emit(event, **fields):
    print(json.dumps({"event": event, **fields}, sort_keys=True), flush=True)


def migration_complete():
    """True only when the acceptance marker validates against its pinned sha256."""
    try:
        pin = ACCEPTANCE_PIN.read_text(encoding="utf-8").strip().split()[0]
        digest = hashlib.sha256(ACCEPTANCE.read_bytes()).hexdigest()
        marker = json.loads(ACCEPTANCE.read_text(encoding="utf-8"))
        return (
            marker.get("schema") == "conductor.v2.migration-acceptance/v1"
            and pin == digest
        )
    except (OSError, ValueError):
        return False



def current():
    return next((j for j in list_jobs(True) if j["id"] == JOB), None)


def running():
    with sqlite3.connect(
        (ROOT / "cron" / "executions.db").as_uri() + "?mode=ro", uri=True, timeout=5
    ) as db:
        rows = db.execute(
            "SELECT pid,status FROM executions WHERE job_id=? AND status='running'",
            (JOB,),
        ).fetchall()
    # A live PID is an additional conservative fence; the job claim remains
    # the authoritative guard against concurrent admission.
    return any(pid and Path(f"/proc/{pid}").exists() for pid, _ in rows)


def main():
    delay = 5
    while True:
        try:
            if migration_complete():
                emit(
                    "migration_complete",
                    job_id=JOB,
                    marker=str(ACCEPTANCE),
                    acceptance_sha256=ACCEPTANCE_PIN.read_text(
                        encoding="utf-8"
                    ).strip().split()[0],
                )
                return 0
            job = current()
            if not job or not job.get("enabled"):
                emit("stopped_by_job_fence")
                return 0
            if running():
                time.sleep(5)
                continue
            # Flock stays held across the child invocation. A concurrent
            # scheduled fire cannot create a second Hermes execution claim.
            emit("resume_attempt", job_id=JOB)
            result = subprocess.run(
                [
                    "/usr/bin/flock",
                    "-n",
                    str(WORKTREE / ".git-migration-writer.lock"),
                    str(HERMES),
                    "cron",
                    "run",
                    JOB,
                ],
                cwd=WORKTREE,
                check=False,
            )
            emit(
                "worker_returned",
                returncode=result.returncode,
                migration_complete=False,
            )
            delay = 5 if result.returncode == 0 else min(60, delay * 2)
        except (OSError, sqlite3.Error, ValueError) as exc:
            emit("retryable_supervisor_error", error_type=type(exc).__name__)
            delay = min(60, delay * 2)
        time.sleep(delay)


if __name__ == "__main__":
    raise SystemExit(main())
