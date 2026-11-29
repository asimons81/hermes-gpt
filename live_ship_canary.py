"""Live GLMPlus canary for the full conductor-v2 delivery chain.

Drives a real disposable Git fixture through the DEPLOYED candidate service
(private socket), with the live GLMPlus proxy behind the native roles, then
exports the verified handoff and ships the deterministic delivery ref. This
never routes production and never claims delivery acceptance. Exit code is 0
only when every stage produced exact evidence.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from operator_conductor_v2_client import NativeRuntimeClient
from operator_conductor_v2_prepare import prepare_contract
from operator_conductor_v2_handoff import export_candidate
from operator_conductor_v2_ship import ship_candidate

import operator_policy as op


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", type=Path, required=True,
                        help="private candidate service state directory (must already exist)")
    parser.add_argument("--fixture-parent", type=Path, required=True,
                        help="directory under which the disposable fixture repo is created")
    parser.add_argument("--poll-timeout", type=float, default=900.0)
    args = parser.parse_args()

    fixture_parent = Path(tempfile.mkdtemp(prefix="cv2-live-ship-", dir=args.fixture_parent))

    def git(*argv: str, cwd: Path):
        return subprocess.run(["/usr/bin/git", "-C", str(cwd), *argv], check=True,
                              capture_output=True, text=True).stdout

    repo = fixture_parent / "repo"
    repo.mkdir()
    git("init", "-q", cwd=repo)
    git("config", "user.name", "V2 live canary fixture", cwd=repo)
    git("config", "user.email", "fixture@example.invalid", cwd=repo)
    (repo / "math.mjs").write_text("export const add=(a,b)=>a-b;\n")
    (repo / "package.json").write_text(json.dumps({"scripts": {"test": "node --test"}}))
    (repo / "math.test.mjs").write_text(
        'import {test} from "node:test"; import assert from "node:assert/strict"; '
        'import {add} from "./math.mjs"; '
        'test("addition",()=>{assert.equal(add(2,3),5); assert.equal(add(-4,2),-2); assert.equal(add(0,0),0);});\n')
    git("add", ".", cwd=repo)
    git("commit", "-qm", "live canary fixture", cwd=repo)

    # Scoped test authority for the disposable fixture only.
    os.environ.update({
        op.OPERATOR_ENABLED_ENV: "1", op.OPERATOR_LEVEL_ENV: "workspace",
        op.OPERATOR_APPLY_MODE_ENV: "direct", op.OPERATOR_ALLOWED_PATHS_ENV: str(repo),
        op.OPERATOR_ALLOWED_PROFILES_ENV: "default"})

    expected = "export const add=(a,b)=>a+b;\n"
    contract = {
        "schema": "hermes.work-contract/v1",
        "task_id": f"cv2-live-ship-{fixture_parent.name[-10:]}",
        "assigned_agent": "default", "assigned_profile": "default",
        "objective": ("Fix the addition function in math.mjs. Write exactly "
                      "export const add=(a,b)=>a+b; followed by a newline. "
                      "Do not modify package.json or the tests. The developer "
                      "must use workspace_develop to actually change the file; "
                      "the reviewer must inspect the actual code with "
                      "workspace_inspect."),
        "allowed_scope": {"workspaces": [str(repo)], "profiles": ["default"]},
        "forbidden_actions": [],
        "expected_artifacts": [
            {"path": "math.mjs", "min_bytes": 1,
             "sha256": hashlib.sha256(expected.encode()).hexdigest()},
            {"path": "math.test.mjs", "min_bytes": 1,
             "sha256": hashlib.sha256((repo / "math.test.mjs").read_bytes()).hexdigest()},
            {"path": "package.json", "min_bytes": 1,
             "sha256": hashlib.sha256((repo / "package.json").read_bytes()).hexdigest()}],
        "tests": [{"name": "addition suite", "command": "npm test", "workdir": str(repo)}],
        "review_requirements": {"required": False},
        "completion_criteria": {"run_state": {"outcome_ok": ["completed", "done"]},
                                "artifacts_present": True, "tests_pass": True},
        "authorization": {"class": "reversible_write", "approved": True},
        "execution": {"backend": "pi_durable"},
        "inputs": [],
        "constraints": ["Live canary fixture only; no production changes or publication."],
    }
    raw = json.dumps(contract)

    receipt: dict = {"fixtureRepo": str(repo)}
    try:
        prepared = prepare_contract(raw, state_directory=args.state, dry_run=False,
                                    confirm=True, hermes_root=Path.home() / ".hermes")
        receipt["prepare"] = prepared
        mid, digest = prepared["id"], prepared["contractSha256"]

        client = NativeRuntimeClient(args.state / "runtime.sock", timeout=30)
        client.health()
        admission = client.admit_delivery(mid, digest)
        receipt["admission"] = {"taskId": admission["taskId"],
                                "conversationId": admission["conversationId"]}

        deadline = time.monotonic() + args.poll_timeout
        while True:
            observed = client.observe_delivery(mid, digest)
            if observed is None:
                print(json.dumps({"error": "UNKNOWN_DELIVERY"}), file=sys.stderr)
                return 2
            if observed["execution"] == "terminal":
                receipt["outcome"] = observed
                break
            if time.monotonic() > deadline:
                print(json.dumps({"error": "TIMEOUT", "state": observed["execution"]}),
                      file=sys.stderr)
                return 3
            time.sleep(1.0)
        if observed["verification"] != "verified":
            print(json.dumps({"error": "NOT_VERIFIED", "receipt": observed}), file=sys.stderr)
            return 4

        handoff = export_candidate(state_directory=args.state, mission_id=mid,
                                   contract_sha256=digest, confirm=True, dry_run=False)
        receipt["handoff"] = handoff

        ship = ship_candidate(state_directory=args.state, mission_id=mid,
                              contract_sha256=digest, confirm=True, dry_run=False)
        receipt["ship"] = ship

        # Independent verification of the shipped ref, from git itself.
        commit = ship["commit"]
        shipped_content = git("show", f"{commit}:math.mjs", cwd=repo)
        head = git("rev-parse", "HEAD", cwd=repo).strip()
        status = git("status", "--porcelain", cwd=repo)
        base_ok = ship["base"] == head == prepared["baseSha"]
        content_ok = shipped_content == expected
        clean_ok = status == ""
        receipt["verification"] = {
            "shippedContentExact": content_ok, "headUnchanged": base_ok,
            "worktreeClean": clean_ok, "deliveryAcceptance": False}
    except Exception as error:  # noqa: BLE001 - explicit non-success reporting
        print(json.dumps({"error": str(error), "stage": "unknown"}), file=sys.stderr)
        return 5

    out = Path(fixture_parent) / "receipt.json"
    out.write_text(json.dumps(receipt, indent=2))
    print(json.dumps({"ok": receipt["verification"]["shippedContentExact"]
                      and receipt["verification"]["headUnchanged"]
                      and receipt["verification"]["worktreeClean"],
                      "receiptPath": str(out), "receipt": receipt}))
    ok = (receipt["verification"]["shippedContentExact"]
          and receipt["verification"]["headUnchanged"]
          and receipt["verification"]["worktreeClean"])
    return 0 if ok else 6


if __name__ == "__main__":
    raise SystemExit(main())
