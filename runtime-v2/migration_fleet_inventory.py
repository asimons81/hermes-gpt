"""Inventory all legacy fleet run stores and retain nonterminal obligations.

No replay, terminalization, route switch or mutation of a legacy database.
The original databases remain authoritative history. The inventory and
verified copies are independent observations, not a cutover authorization.
"""
import argparse
import hashlib
import json
import os
import sqlite3
import time
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from migration_snapshot import sha256

TERMINAL = {"complete", "completed", "failed", "cancelled", "superseded", "succeeded", "aborted"}
SUFFIXES = {".db", ".sqlite", ".sqlite3"}


def stamp():
    return datetime.now(timezone.utc).isoformat()


def discover(roots):
    inventory = []
    seen = set()
    for root in roots:
        root = root.resolve(strict=True)
        for path in sorted(root.rglob("*")):
            if path.is_symlink() or not path.is_file() or path.suffix not in SUFFIXES:
                continue
            if set(path.relative_to(root).parts) & {"backups", "archive", ".git", "node_modules"}:
                continue
            path = path.resolve(strict=True)
            if path in seen or path.stat().st_size < 4096:
                continue
            seen.add(path)
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if {"runs", "attempts"} <= tables:
                    db.row_factory = sqlite3.Row
                    runs = [dict(r) for r in db.execute("SELECT id,status FROM runs ORDER BY id")]
                    active = [r for r in runs if r["status"] not in TERMINAL]
                    inventory.append({"path": str(path), "kind": "run_store", "run_counts": dict(Counter(r["status"] for r in runs)),
                                      "nonterminal": active, "bytes": path.stat().st_size})
                elif "event_processed_ids" in tables:
                    inventory.append({"path": str(path), "kind": "event_store",
                                      "processed_ids": db.execute("SELECT count(*) FROM event_processed_ids").fetchone()[0],
                                      "bytes": path.stat().st_size})
                else:
                    inventory.append({"path": str(path), "kind": "other", "bytes": path.stat().st_size})
    return inventory


def snapshot_active(inventory, dest, deadline_seconds):
    active = [r for r in inventory if r.get("nonterminal")]
    deadline = time.monotonic() + deadline_seconds
    for row in active:
        source = Path(row["path"])
        name = hashlib.sha256(str(source).encode()).hexdigest() + ".sqlite"
        target = dest / name

        def progress(status, remaining, total):
            if time.monotonic() > deadline:
                raise TimeoutError("Active fleet backup deadline exceeded")

        with (closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=1)) as src,
              closing(sqlite3.connect(target, timeout=1)) as dst):
            src.backup(dst, pages=256, progress=progress, sleep=0.03)
            dst.execute("PRAGMA journal_mode=DELETE")
        with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise RuntimeError("Active store backup failed integrity check")
            db.row_factory = sqlite3.Row
            active_copy = [dict(r) for r in db.execute("SELECT id,status FROM runs ORDER BY id") if r["status"] not in TERMINAL]
            if active_copy != row["nonterminal"]:
                raise RuntimeError("Live run obligations changed during copy; retry with admission fence")
            row["snapshot"] = {"file": name, "sha256": sha256(target), "quick_check": "ok"}
            ids = {r["id"] for r in active_copy}
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            obligations = []
            for item in db.execute("SELECT id,status FROM runs ORDER BY id"):
                if item["id"] in ids:
                    obligations.append({"kind": "run", "identity": item["id"], "status": item["status"], "executionAuthorized": False})
            for table in ("attempts", "run_leases"):
                if table not in tables:
                    continue
                columns = {r[1] for r in db.execute("PRAGMA table_info(" + table + ")")}
                if "run_id" not in columns:
                    raise RuntimeError("Unsupported live obligation schema: " + table)
                for ident in sorted(ids):
                    # Retain exact rows via the verified backup. Export only
                    # aggregate counts, not arbitrary prompt/credential fields.
                    count = db.execute("SELECT count(*) FROM " + table + " WHERE run_id=?", (ident,)).fetchone()[0]
                    obligations.append({"kind": table, "run_id": ident, "count": count, "executionAuthorized": False})
            row["quarantined_obligations"] = obligations
    return active


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", action="append", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--deadline-seconds", type=int, default=120)
    args = parser.parse_args()
    roots = [r.resolve(strict=True) for r in args.root]
    dest = args.destination.resolve()
    if any(dest == r or r in dest.parents for r in roots):
        raise ValueError("Destination cannot be inside a scanned legacy store root")
    if not 1 <= args.deadline_seconds <= 300:
        raise ValueError("Invalid bounded backup deadline")
    os.umask(0o077)
    dest.mkdir(mode=0o700, parents=False, exist_ok=False)
    started = stamp()
    inventory = discover(roots)
    active = snapshot_active(inventory, dest, args.deadline_seconds)
    # Re-read all stores; the initial inventory is invalid if new active
    # stores or run identities appeared during backup. This is not a global
    # writer lock and must not be represented as one.
    final = discover(roots)
    def live_set(rows):
        return {r["path"]: r["nonterminal"] for r in rows if r.get("nonterminal")}
    if live_set(inventory) != live_set(final):
        raise RuntimeError("Live run set changed during inventory; no completion receipt")
    manifest = {"schema": "conductor.legacy-fleet-inventory/v1", "started_at": started, "finished_at": stamp(),
                "cross_database_consistent": False, "activation_authorized": False, "roots": list(map(str, roots)),
                "store_counts": dict(Counter(r["kind"] for r in inventory)),
                "active_stores": len(active), "nonterminal_runs": sum(len(r["nonterminal"]) for r in active),
                "stores": inventory}
    partial = dest / ".manifest.tmp"
    partial.write_text(json.dumps(manifest, sort_keys=True, indent=2) + "\n")
    os.replace(partial, dest / "manifest.json")
    print(json.dumps({k: manifest[k] for k in ("store_counts", "active_stores", "nonterminal_runs", "activation_authorized")}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
