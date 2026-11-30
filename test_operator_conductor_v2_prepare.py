import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from operator_conductor_v2_prepare import prepare_contract
import operator_policy as op


class PrepareTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="cv2-prepare-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "source"
        self.repo.mkdir()
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.git("init", "-q")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        (self.repo / "math.mjs").write_text("export const add=(a,b)=>a-b;\n")
        self.git("add", ".")
        self.git("commit", "-qm", "fixture")
        self.env = patch.dict(
            os.environ,
            {
                op.OPERATOR_ENABLED_ENV: "1",
                op.OPERATOR_LEVEL_ENV: "workspace",
                op.OPERATOR_APPLY_MODE_ENV: "direct",
                op.OPERATOR_ALLOWED_PATHS_ENV: str(self.repo),
                op.OPERATOR_ALLOWED_PROFILES_ENV: "default",
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def git(self, *args):
        return subprocess.run(
            ["/usr/bin/git", "-C", str(self.repo), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    def contract(self, **kwargs):
        doc = {
            "schema": "hermes.work-contract/v1",
            "task_id": "fixture-task-001",
            "assigned_agent": "default",
            "assigned_profile": "default",
            "objective": "Repair addition",
            "allowed_scope": {"workspaces": [str(self.repo)], "profiles": ["default"]},
            "forbidden_actions": [],
            "expected_artifacts": [{"path": "math.mjs", "min_bytes": 1}],
            "tests": [
                {"name": "unit", "command": "npm test", "workdir": str(self.repo)}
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
            "constraints": [],
        }
        doc.update(kwargs)
        return json.dumps(doc)

    def prepare(self, raw=None, **kwargs):
        return prepare_contract(
            raw or self.contract(), state_directory=self.state, **kwargs
        )

    def test_dry_run_and_immutable_staging(self):
        dry = self.prepare()
        self.assertFalse(dry["changed"])
        self.assertEqual(list(self.state.iterdir()), [])
        result = self.prepare(dry_run=False, confirm=True)
        self.assertTrue(result["changed"])
        mid = result["id"]
        staged = self.state / "workspace" / mid
        self.assertEqual(
            (staged / "math.mjs").read_text(), (self.repo / "math.mjs").read_text()
        )
        self.assertFalse((staged / ".git").exists())
        self.assertEqual(staged.stat().st_mode & 0o777, 0o700)
        manifest = json.loads((self.state / "contracts" / (mid + ".json")).read_text())
        self.assertEqual(manifest["contractSha256"], result["contractSha256"])
        self.assertEqual(manifest["baseSha"], self.git("rev-parse", "HEAD").strip())
        self.assertFalse(manifest["deliveryAcceptance"])
        (staged / "math.mjs").write_text("changed candidate")
        self.assertEqual(self.git("status", "--porcelain"), "")
        retry = self.prepare(dry_run=False, confirm=True)
        self.assertFalse(retry["changed"])
        self.assertEqual((staged / "math.mjs").read_text(), "changed candidate")

    def test_native_required_skills_are_bound_and_unknown_skills_rejected(self):
        raw = self.contract(capability_req={"profile": "default", "skills": ["ce-plan", "ce-work", "ce-review"]})
        result = self.prepare(raw, dry_run=False, confirm=True)
        manifest = json.loads((self.state / "contracts" / (result["id"] + ".json")).read_text())
        self.assertEqual(manifest["input"]["requiredSkills"], ["ce-plan", "ce-work", "ce-review"])
        with self.assertRaises(PermissionError):
            self.prepare(self.contract(capability_req={"profile": "default", "skills": ["unknown-native-skill"]}))

    def test_memory_write_requires_explicit_authority_and_no_conflicting_rule(self):
        execution = {"backend": "pi_durable", "options": {"schema": "conductor.pi-durable-options/v1", "run_id": "fixture-run", "action_id": "fixture-action", "memory_write": True}}
        for extra in (
            {"authorization": {"class": "read_only", "approved": True}},
            {"authorization": {"class": "reversible_write", "approved": False}},
            {"forbidden_actions": [{"action": "write_outside_workspace", "reason": "fixture", "class": "HIGH"}]},
        ):
            with self.assertRaises(PermissionError):
                self.prepare(self.contract(execution=execution, **extra))
        bad = {**execution, "options": {**execution["options"], "memory_write": "true"}}
        with self.assertRaises(ValueError):
            self.prepare(self.contract(execution=bad))
        result = self.prepare(self.contract(execution=execution), dry_run=False, confirm=True)
        manifest = json.loads((self.state / "contracts" / (result["id"] + ".json")).read_text())
        self.assertIs(manifest["input"]["memoryWrite"], True)

    def test_authorization_and_confirmation_fail_closed(self):
        with self.assertRaises(PermissionError):
            self.prepare(
                self.contract(
                    authorization={"class": "reversible_write", "approved": False}
                ),
                dry_run=False,
                confirm=True,
            )
        with self.assertRaises(PermissionError):
            self.prepare(dry_run=False, confirm=False)
        with self.assertRaises(PermissionError):
            self.prepare(
                self.contract(execution={"backend": "fleet"}),
                dry_run=False,
                confirm=True,
            )
        self.assertEqual(list(self.state.iterdir()), [])

    def test_dirty_and_unsupported_contracts_fail_closed(self):
        with self.assertRaises(PermissionError):
            self.prepare(
                self.contract(
                    forbidden_actions=[{"action": "publish", "class": "HIGH"}]
                )
            )
        (self.repo / "math.mjs").write_text("dirty")
        with self.assertRaises(PermissionError):
            self.prepare()

    def test_symlink_and_secret_files_are_not_staged(self):
        (self.repo / "alias").symlink_to(self.root / "outside")
        self.git("add", "alias")
        self.git("commit", "-qm", "symlink")
        with self.assertRaises(PermissionError):
            self.prepare(dry_run=False, confirm=True)


if __name__ == "__main__":
    unittest.main()
