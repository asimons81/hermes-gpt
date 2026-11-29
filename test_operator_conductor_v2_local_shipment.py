"""Automatic local shipment under the exact applied delegation authority."""

import json
import os
import time
from unittest.mock import patch
import operator_delegations as delegations
import operator_runners as runners
from test_operator_conductor_v2_g5_fault import PlaneFaultBattery, _start_service


class LocalShipmentTests(PlaneFaultBattery):
    def test_apply_only_advances_authorized_local_shipment(self):
        contract = json.loads(self._contract_json())
        contract["execution"]["options"] = {
            "schema": "conductor.pi-durable-options/v1",
            "run_id": "fixture-run",
            "action_id": "fixture-action",
            "auto_ship": True,
        }
        raw = json.dumps(contract)
        dlg = "dlg-g5autoship0000000001"
        proc = _start_service(self.state)
        try:
            with patch.dict(
                os.environ, {"HERMES_GPT_CONDUCTOR_V2_STATE_DIRECTORY": str(self.state)}
            ):
                out = self._dispatch(raw, dlg)
                self.assertTrue(out["success"], out)
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    obs = runners.get_backend("pi_durable").observed_runs(
                        contract["task_id"]
                    )
                    if obs and obs[0].get("native_execution") == "terminal":
                        break
                    time.sleep(0.1)
                self.assertTrue(obs[0]["candidate_verified"])
                self.assertFalse(obs[0]["shipped"])
                preview = json.loads(
                    delegations.hermes_delegation_reconcile(
                        dlg, apply=False, hermes_root=self._hermes_root()
                    )
                )
                self.assertNotEqual(preview["delegation"]["state"], "succeeded")
                self.assertFalse((self.state / "ship").exists())
                result = self._reconcile(dlg)
                self.assertEqual(result["delegation"]["state"], "succeeded", result)
                self.assertEqual(
                    result["delegation"]["validation_verdict"], "SATISFIED"
                )
                self.assertTrue(result["observed"]["shipped"])
                self.assertEqual(
                    self._reconcile(dlg)["delegation"]["state"], "succeeded"
                )
                self.assertEqual(self.git("status", "--porcelain"), "")
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=15)
            proc.stdout.close()
            proc.stderr.close()

    def test_guard_refuses_stale_or_cancelled_authority(self):
        from unittest.mock import Mock

        obs = {
            "native_execution": "terminal",
            "native_outcome": "completed",
            "candidate_verified": True,
        }
        stored = {"backend": "pi_durable", "state": "running", "cancel_requested": True}
        backend = Mock()
        with patch.object(runners, "get_backend", return_value=backend):
            self.assertEqual(
                delegations._advance_native_local_shipment(None, None, stored, obs), obs
            )
            backend.finalize_local_delivery.assert_not_called()

    def test_cancel_wins_before_ref_publication(self):
        contract = json.loads(self._contract_json())
        contract["execution"]["options"] = {
            "schema": "conductor.pi-durable-options/v1",
            "run_id": "fixture-run",
            "action_id": "fixture-action",
            "auto_ship": True,
        }
        dlg = "dlg-g5cancelship0000001"
        proc = _start_service(self.state)
        try:
            with patch.dict(
                os.environ, {"HERMES_GPT_CONDUCTOR_V2_STATE_DIRECTORY": str(self.state)}
            ):
                out = self._dispatch(json.dumps(contract), dlg)
                self.assertTrue(out["success"], out)
                backend = runners.get_backend("pi_durable")
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    obs = backend.observed_runs(contract["task_id"])
                    if obs and obs[0].get("native_execution") == "terminal":
                        break
                    time.sleep(0.1)
                self.assertTrue(obs[0]["candidate_verified"])
                root = self._hermes_root()
                path = delegations._db_path(root)
                import operator_conductor_v2_ship as ship

                original = ship.ship_candidate

                def cancel_before_commit(**kwargs):
                    # Concurrent terminal authority write in the disposable fixture DB.
                    with delegations._connect(path, write=True) as db:
                        db.execute(
                            "UPDATE delegations SET state='cancelled',cancel_requested=1,authority_version=authority_version+1 WHERE delegation_id=?",
                            (dlg,),
                        )
                        db.commit()
                    return original(**kwargs)

                with patch.object(
                    ship, "ship_candidate", side_effect=cancel_before_commit
                ):
                    self._reconcile(dlg)
                self.assertFalse((self.state / "ship").exists())
                self.assertEqual(
                    self.git("for-each-ref", "refs/heads/conductor-v2"), ""
                )
                self.assertFalse(
                    backend.observed_runs(contract["task_id"])[0]["shipped"]
                )
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=15)
            proc.stdout.close()
            proc.stderr.close()
