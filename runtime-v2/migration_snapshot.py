#!/usr/bin/env python3
"""Read-only rehearsal snapshots for the Conductor V2 migration.

This intentionally does not mutate, quiesce, or import any production state.
Each SQLite backup is consistent independently, not a cross-database cutover
snapshot. Production cutover must freeze all execution writers and reconcile
IDs/obligations across these databases and any additional discovered stores.
"""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time
from datetime import datetime, timezone

SOURCES = {
    "missions": ("missions/missions.db", ("missions", "mission_plans", "plan_nodes", "attachments", "mission_events")),
    "delegations": ("delegations/delegations.db", ("delegations",)),
    "maestro": ("conductor-gateway/maestro-engineering.db", ("runs", "attempts", "work_units", "work_receipts", "run_leases", "completion_delivery_ledger", "delegation_sessions", "evidence")),
    "events": ("conductor/events.state.sqlite", ("event_processed_ids", "event_source_cursor")),
}

def stamp():
    return datetime.now(timezone.utc).isoformat()

def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()

def inspect_copy(path, tables):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)) as conn:
        result = conn.execute("PRAGMA quick_check").fetchall()
        if result != [("ok",)]:
            raise RuntimeError(f"{path.name}: quick_check failed")
        counts = {}
        for table in tables:
            counts[table] = conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
        return counts

def snapshot(root, destination, deadline_seconds=120):
    root = root.resolve(strict=True)
    destination = destination.resolve()
    if destination == root or root in destination.parents:
        raise ValueError("Rehearsal destination must be outside the production Hermes data root")
    # Fail if any required source is absent, before creating a destination.
    sources = {}
    for label, (rel, tables) in SOURCES.items():
        path = (root / rel).resolve(strict=True)
        if root not in path.parents or not path.is_file():
            raise ValueError(f"Invalid source for {label}")
        sources[label] = (path, tables)
    old_umask = os.umask(0o077)
    try:
        destination.mkdir(mode=0o700, parents=False, exist_ok=False)
        manifest = {"kind": "independent-sqlite-rehearsal", "cross_database_consistent": False, "cutover_authorized": False,
                    "started_at": stamp(), "sources": {}}
        for label, (source, tables) in sources.items():
            target = destination / (label + ".sqlite")
            started = stamp()
            deadline = time.monotonic() + deadline_seconds
            def progress(status, remaining, total):
                if time.monotonic() > deadline:
                    raise TimeoutError(f"{label}: backup deadline exceeded")
            with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=3)) as src:
                with closing(sqlite3.connect(target, timeout=3)) as dst:
                    src.backup(dst, pages=256, progress=progress, sleep=0.05)
                    dst.execute("PRAGMA journal_mode=DELETE")
            # Explicit reopen in read-only mode demonstrates the copy is readable.
            counts = inspect_copy(target, tables)
            manifest["sources"][label] = {"source": str(source), "file": target.name,
                "bytes": target.stat().st_size, "sha256": sha256(target), "quick_check": "ok",
                "counts": counts, "started_at": started, "finished_at": stamp()}
        manifest["finished_at"] = stamp()
        partial = destination / ".manifest.tmp"
        partial.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
        os.replace(partial, destination / "manifest.json")
        return manifest
    finally:
        os.umask(old_umask)

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", type=Path, required=True)
    p.add_argument("--destination", type=Path, required=True)
    p.add_argument("--deadline-seconds", type=int, default=120)
    args = p.parse_args()
    if args.deadline_seconds <= 0:
        p.error("--deadline-seconds must be positive")
    result = snapshot(args.root, args.destination, args.deadline_seconds)
    print(json.dumps(result, sort_keys=True))
if __name__ == "__main__":
    main()
