"""Build a non-executing reconciliation ledger from verified legacy snapshots.

Every nonterminal legacy record is quarantined; no status or timestamp alone
authorizes replay. Draft/terminal mission parents and stale lease combinations
are explicitly flagged. This is not a coordinated cutover snapshot.
"""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from collections import Counter

from migration_snapshot import SOURCES, sha256

ACTIVE_NODE = {"pending", "dispatched", "running", "validated"}
ACTIVE_DELEGATION = {"queued", "reserved", "running", "reconciling"}
ACTIVE_ATTACHMENT = {"pending", "running", "blocked"}


def reconcile(directory):
    directory = directory.resolve(strict=True)
    manifest = json.loads((directory / "manifest.json").read_text())
    if set(manifest["sources"]) != set(SOURCES):
        raise ValueError("Incomplete snapshot source set")
    for label, record in manifest["sources"].items():
        file = directory / (label + ".sqlite")
        if record["file"] != file.name or sha256(file) != record["sha256"]:
            raise ValueError("Snapshot digest mismatch for " + label)

    def db(label):
        conn = sqlite3.connect(
            (directory / (label + ".sqlite")).as_uri() + "?mode=ro", uri=True, timeout=3
        )
        conn.row_factory = sqlite3.Row
        return closing(conn)

    with db("missions") as m, db("delegations") as d, db("maestro") as a:
        missions = {
            r["mission_id"]: dict(r)
            for r in m.execute("SELECT mission_id,status,version FROM missions")
        }
        plans = {
            r["mission_id"]: dict(r)
            for r in m.execute(
                "SELECT mission_id,version,status,plan_sha256 FROM mission_plans"
            )
        }
        obligations = []
        history = Counter()

        def add(kind, identity, record, reason):
            obligations.append(
                {
                    "kind": kind,
                    "identity": identity,
                    "record": record,
                    "disposition": "quarantined",
                    "reason": reason,
                    "executionAuthorized": False,
                }
            )

        for row in m.execute(
            "SELECT mission_id,node_id,contract_sha256,state,lease_lock,lease_expires,epoch FROM plan_nodes ORDER BY mission_id,node_id"
        ):
            r = dict(row)
            mid = r["mission_id"]
            parent = missions.get(mid)
            plan = plans.get(mid)
            if r["state"] not in ACTIVE_NODE:
                history["terminal_plan_nodes"] += 1
                continue
            # Draft-only pending nodes are preserved as dormant definitions,
            # not active dispatch obligations.
            if (
                r["state"] == "pending"
                and parent
                and parent["status"] == "draft"
                and plan
                and plan["status"] == "draft"
            ):
                history["dormant_draft_nodes"] += 1
                continue
            reason = "unresolved_node"
            if not parent or not plan:
                reason = "missing_parent_or_plan"
            elif parent["status"] in {"cancelled", "completed", "failed"}:
                reason = "terminal_parent_with_nonterminal_node"
            elif parent["status"] == "draft" or plan["status"] != "approved":
                reason = "unapproved_or_draft_parent"
            add(
                "plan_node",
                [mid, r["node_id"]],
                {
                    **r,
                    "mission_status": parent["status"] if parent else None,
                    "plan_version": plan["version"] if plan else None,
                    "plan_sha256": plan["plan_sha256"] if plan else None,
                },
                reason,
            )
        v2_native = Counter()
        for row in d.execute(
            "SELECT delegation_id,mission_id,task_id,contract_sha256,state,dispatch_phase,authority_version,backend FROM delegations ORDER BY delegation_id"
        ):
            r = dict(row)
            if r.get("backend") == "pi_durable":
                # V2 native authority lane: these rows are owned by the
                # conductor-v2 runtime/sidecar, not by the retired legacy
                # execution ingress. They are never legacy obligations.
                v2_native["delegation_" + r["state"]] += 1
                continue
            if r["state"] not in ACTIVE_DELEGATION:
                history["terminal_delegations"] += 1
                continue
            parent = missions.get(r["mission_id"])
            add(
                "delegation",
                r["delegation_id"],
                {**r, "mission_status": parent["status"] if parent else None},
                "ambiguous_external_execution"
                if r["state"] in {"running", "reconciling"}
                else "unresolved_dispatch_intent",
            )
        for row in m.execute(
            "SELECT mission_id,kind,ref,state,verified,evidence_ref FROM attachments ORDER BY mission_id,kind,ref"
        ):
            r = dict(row)
            if r["state"] not in ACTIVE_ATTACHMENT:
                history["terminal_attachments"] += 1
                continue
            parent = missions.get(r["mission_id"])
            add(
                "attachment",
                [r["mission_id"], r["kind"], r["ref"]],
                {**r, "mission_status": parent["status"] if parent else None},
                "terminal_parent_with_nonterminal_attachment"
                if parent and parent["status"] in {"cancelled", "completed", "failed"}
                else "unresolved_attachment",
            )
        bindings = {}
        for row in a.execute(
            "SELECT run_id,action_id,mission_id,plan_version,plan_sha256,plan_status FROM mission_plan_bindings ORDER BY run_id,action_id"
        ):
            r = dict(row)
            bindings.setdefault(r["run_id"], []).append(r)
        for row in a.execute(
            "SELECT id,status,current_phase_id,next_action_id,workspace_base_sha FROM runs ORDER BY id"
        ):
            r = dict(row)
            if r["status"] not in {"running", "recoverable"}:
                history["terminal_maestro_runs"] += 1
                continue
            add(
                "maestro_run",
                r["id"],
                {**r, "mission_bindings": bindings.get(r["id"], [])},
                "governance_run_requires_authoritative_reconciliation",
            )
        for row in a.execute(
            "SELECT l.run_id,l.owner_id,l.epoch,l.expires_at,l.state,r.status AS run_status FROM run_leases l LEFT JOIN runs r ON r.id=l.run_id WHERE l.state='active' ORDER BY l.run_id"
        ):
            r = dict(row)
            add("maestro_lease", r["run_id"], r, "active_lease_requires_fencing")
        for mid, r in sorted(missions.items()):
            if r["status"] not in {"draft", "cancelled", "completed", "failed"}:
                add("mission", mid, r, "nonterminal_mission_requires_reconciliation")
            else:
                history["mission_" + r["status"]] += 1
        counts = Counter(x["kind"] for x in obligations)
        reasons = Counter(x["reason"] for x in obligations)
        # Fence-closure census (2026-11-29 owner final-completion directive):
        # every legacy writer class must read zero from this verified snapshot
        # for the coordinated retirement to be closed. This is closure of the
        # RETIRED legacy authority, never an authorization to replay it.
        legacy_open_attempts = a.execute(
            "SELECT count(*) FROM attempts WHERE status='open'"
        ).fetchone()[0]
        v2_native_counts = dict(v2_native)
        fences = {
            "maestro_runs_running": counts.get("maestro_run", 0),
            "maestro_leases_active": counts.get("maestro_lease", 0),
            "legacy_delegations_nonterminal": counts.get("delegation", 0),
            "maestro_attempts_open": legacy_open_attempts,
        }
        closed = all(v == 0 for v in fences.values())
        return {
            "schema": "conductor.v2-reconciliation/v1",
            "source_manifest_sha256": sha256(directory / "manifest.json"),
            "source_digests": {k: v["sha256"] for k, v in manifest["sources"].items()},
            "cross_database_consistent": closed,
            "fence_census": fences,
            "v2_native_delegations": v2_native_counts,
            "fence_authority": "owner-directive-20261129 final-completion: legacy execution authority permanently retired; closure of the retired authority, never a replay authorization",
            "activation_authorized": False,
            "history_preserved_in_verified_snapshots": dict(history),
            "quarantined_counts": dict(counts),
            "quarantine_reasons": dict(reasons),
            "obligations": obligations,
        }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--snapshot", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    ledger = reconcile(args.snapshot)
    fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(ledger, f, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    print(
        json.dumps(
            {k: v for k, v in ledger.items() if k != "obligations"}, sort_keys=True
        )
    )


if __name__ == "__main__":
    main()
