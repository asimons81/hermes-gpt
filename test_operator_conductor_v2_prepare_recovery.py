import subprocess
import sys
from pathlib import Path

from test_operator_conductor_v2_prepare import PrepareTests


class PrepareRecoveryTests(PrepareTests):
    def _crash_prepare(self, phase):
        source = """
import os, sys, signal
from pathlib import Path
from operator_conductor_v2_prepare import prepare_contract
phase, raw, state = sys.argv[1:]
original_rename, original_replace = os.rename, os.replace
def rename(a,b):
    if phase == 'before_workspace' and Path(a).name.startswith('.prepare-'):
        os.kill(os.getpid(), signal.SIGKILL)
    return original_rename(a,b)
def replace(a,b):
    if phase == 'before_manifest' and Path(a).name.startswith('.pending-'):
        os.kill(os.getpid(), signal.SIGKILL)
    return original_replace(a,b)
os.rename, os.replace = rename, replace
prepare_contract(raw,state_directory=Path(state),confirm=True,dry_run=False)
"""
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                source,
                phase,
                self.contract(),
                str(self.state),
            ],
            cwd=Path(__file__).parent,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(result.returncode, -9, result.stderr)
        pending = list((self.state / "contracts").glob(".pending-*.json"))
        self.assertEqual(len(pending), 1)
        return pending[0]

    def test_crash_before_workspace_rename(self):
        pending = self._crash_prepare("before_workspace")
        result = self.prepare(confirm=True, dry_run=False)
        self.assertTrue(result["recovered"])
        self.assertFalse(pending.exists())
        self.assertEqual(
            (self.state / "workspace" / result["id"] / "math.mjs").read_bytes(),
            (self.repo / "math.mjs").read_bytes(),
        )

    def test_crash_before_manifest_publication(self):
        pending = self._crash_prepare("before_manifest")
        result = self.prepare(confirm=True, dry_run=False)
        self.assertTrue(result["recovered"])
        self.assertFalse(pending.exists())
        self.assertFalse(self.prepare(confirm=True, dry_run=False)["changed"])

    def test_tampered_orphan_refused(self):
        pending = self._crash_prepare("before_manifest")
        import json

        mid = json.loads(pending.read_text())["id"]
        (self.state / "workspace" / mid / "math.mjs").write_text("tampered")
        with self.assertRaisesRegex(RuntimeError, "workspace changed"):
            self.prepare(confirm=True, dry_run=False)
        self.assertFalse((self.state / "contracts" / (mid + ".json")).exists())
        self.assertTrue(pending.exists())
