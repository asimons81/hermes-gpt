"""Exercise managed worktree adoption through the real native plane."""

import hashlib
import json
import os
import subprocess
import time
from unittest.mock import patch

import operator_delegations as delegations
import operator_runners as runners
from test_operator_conductor_v2_g5_fault import PlaneFaultBattery, _start_service


class ManagedAdoptionTests(PlaneFaultBattery):
    def test_exact_managed_worktree_advances_only_on_apply(self):
        contract = json.loads(self._contract_json())
        run = "fixture-run"
        base = "run-" + run[:12]
        canonical = self.repo.resolve()
        repo_dir = (
            canonical.name
            + "-"
            + hashlib.sha256(str(canonical).encode()).hexdigest()[:10]
        )
        worktree = (
            self._hermes_root()
            / "conductor-worktrees"
            / repo_dir
            / (base + "-" + run[:8])
        )
        worktree.parent.mkdir(parents=True)
        self.git("worktree", "add", "-b", "conductor/" + base, str(worktree), "HEAD")
        original = self.git("rev-parse", "HEAD").strip()
        original_text = (canonical / "math.mjs").read_bytes()
        contract["allowed_scope"]["workspaces"] = [str(worktree)]
        contract["tests"][0]["workdir"] = str(worktree)
        contract["execution"]["options"] = {
            "schema": "conductor.pi-durable-options/v1",
            "run_id": run,
            "action_id": "fixture-action",
            "auto_ship": True,
            "auto_adopt": True,
        }
        dlg = "dlg-g5autoadopt00000001"
        proc = _start_service(self.state)
        try:
            with patch.dict(
                os.environ,
                {
                    "HERMES_GPT_CONDUCTOR_V2_STATE_DIRECTORY": str(self.state),
                    "HERMES_GPT_OPERATOR_ALLOWED_PATHS": str(worktree),
                },
            ):
                out = self._dispatch(json.dumps(contract), dlg)
                self.assertTrue(out["success"], out)
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    obs = runners.get_backend("pi_durable").observed_runs(
                        contract["task_id"]
                    )
                    if obs and obs[0].get("native_execution") == "terminal":
                        break
                    time.sleep(0.1)
                self.assertTrue(obs[0]["candidate_verified"], obs)
                self.assertFalse(obs[0]["shipped"])
                def _head():
                    return subprocess.check_output(
                        ["git", "-C", str(worktree), "rev-parse", "HEAD"], text=True
                    ).strip()

                head = _head
                preview = json.loads(
                    delegations.hermes_delegation_reconcile(
                        dlg, apply=False, hermes_root=self._hermes_root()
                    )
                )
                self.assertNotEqual(preview["delegation"]["state"], "succeeded")
                self.assertEqual(head(), original)
                self.assertFalse((self.state / "adoption").exists())
                result = self._reconcile(dlg)
                self.assertEqual(result["delegation"]["state"], "succeeded", result)
                self.assertEqual(
                    result["delegation"]["validation_verdict"], "SATISFIED"
                )
                self.assertNotEqual(head(), original)
                self.assertEqual(
                    (worktree / "math.mjs").read_text(),
                    "export const add=(a,b)=>a+b;\n",
                )
                self.assertEqual(self.git("rev-parse", "HEAD").strip(), original)
                self.assertEqual((canonical / "math.mjs").read_bytes(), original_text)
                self.assertEqual(
                    self._reconcile(dlg)["delegation"]["state"], "succeeded"
                )
                self.assertEqual(len(list((self.state / "adoption").glob("*.json"))), 1)
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=15)
            proc.stdout.close()
            proc.stderr.close()
