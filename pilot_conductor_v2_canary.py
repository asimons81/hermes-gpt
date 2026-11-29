"""Submit a harmless Git fixture through the deployed candidate service.
Requires explicit private service state directory. Never routes production.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile

from operator_conductor_v2_prepare import prepare_contract
from operator_conductor_v2_client import NativeRuntimeClient
import operator_policy as op


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--state", type=Path, required=True)
    p.add_argument("--fixture-parent", type=Path, required=True)
    args = p.parse_args()
    repo = Path(tempfile.mkdtemp(prefix="cv2-pilot-fixture-", dir=args.fixture_parent))

    def git(*argv):
        return subprocess.run(
            ["/usr/bin/git", "-C", str(repo), *argv],
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    git("init", "-q")
    git("config", "user.name", "V2 integration fixture")
    git("config", "user.email", "fixture@example.invalid")
    (repo / "math.mjs").write_text("export const add=(a,b)=>a-b;\n")
    (repo / "package.json").write_text(json.dumps({"scripts": {"test": "node --test"}}))
    (repo / "math.test.mjs").write_text(
        'import {test} from "node:test"; import assert from "node:assert/strict"; import {add} from "./math.mjs"; test("addition",()=>{assert.equal(add(2,3),5); assert.equal(add(-4,2),-2);});\n'
    )
    git("add", ".")
    git("commit", "-qm", "candidate live fixture")
    # Isolated test authority, scoped solely to the newly created fixture.
    # This process does not modify or grant production operator permissions.
    os.environ.update(
        {
            op.OPERATOR_ENABLED_ENV: "1",
            op.OPERATOR_LEVEL_ENV: "workspace",
            op.OPERATOR_APPLY_MODE_ENV: "direct",
            op.OPERATOR_ALLOWED_PATHS_ENV: str(repo),
            op.OPERATOR_ALLOWED_PROFILES_ENV: "default",
        }
    )
    expected = "export const add=(a,b)=>a+b;\n"
    contract = {
        "schema": "hermes.work-contract/v1",
        "task_id": "cv2-pilot-live-" + repo.name[-8:],
        "assigned_agent": "default",
        "assigned_profile": "default",
        "objective": "Fix the addition function in math.mjs. Write exactly export const add=(a,b)=>a+b; followed by a newline. Do not modify package.json or the tests. Developer must use workspace_develop; reviewer must inspect the actual code.",
        "allowed_scope": {"workspaces": [str(repo)], "profiles": ["default"]},
        "forbidden_actions": [],
        "expected_artifacts": [
            {
                "path": "math.mjs",
                "min_bytes": 1,
                "sha256": hashlib.sha256(expected.encode()).hexdigest(),
            },
            {
                "path": "math.test.mjs",
                "min_bytes": 1,
                "sha256": hashlib.sha256(
                    (repo / "math.test.mjs").read_bytes()
                ).hexdigest(),
            },
            {
                "path": "package.json",
                "min_bytes": 1,
                "sha256": hashlib.sha256(
                    (repo / "package.json").read_bytes()
                ).hexdigest(),
            },
        ],
        "tests": [
            {"name": "addition suite", "command": "npm test", "workdir": str(repo)}
        ],
        "review_requirements": {"required": False},
        "completion_criteria": {
            "run_state": {"outcome_ok": ["completed", "done"]},
            "artifacts_present": True,
            "tests_pass": True,
        },
        "authorization": {"class": "reversible_write", "approved": True},
        "execution": {"backend": "pi_durable"},
        "inputs": [],
        "constraints": ["Fixture only; no production changes or publication."],
    }
    prep = prepare_contract(
        json.dumps(contract),
        state_directory=args.state,
        dry_run=False,
        confirm=True,
        hermes_root=Path.home() / ".hermes",
    )
    result = NativeRuntimeClient(args.state / "runtime.sock").admit_delivery(
        prep["id"], prep["contractSha256"]
    )
    receipt = {
        "source": str(repo),
        "id": prep["id"],
        "contractSha256": prep["contractSha256"],
        "taskId": result["taskId"],
        "baseSha": prep["baseSha"],
    }
    fd = os.open(
        repo.parent / (repo.name + ".receipt.json"),
        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
        0o600,
    )
    with os.fdopen(fd, "w") as f:
        json.dump(receipt, f)
    print(json.dumps(receipt))


if __name__ == "__main__":
    main()
