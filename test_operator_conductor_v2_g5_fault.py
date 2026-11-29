"""G5 fault battery: plane-level crash, recovery, and duplicate-dispatch safety.

Drives the REAL plane chain (operator server over HTTP is replaced by the
in-process delegations module + runner backend, exactly as the tools call
them) against a REAL fixture native service, then:

1. SIGKILL the native service MID-DELIVERY — the plane must stay fail-closed
   (delegation never folds succeeded from absence; observation degrades to
   unknown, not to success).
2. Restart the service on the same state directory — the pending delivery
   replays from durable state (native admission replay), no duplicate.
3. Duplicate dispatch of the same contract+delegation id — idempotent
   no-op, exactly one native task.
4. Provider outage during delivery — the native side fails the mission; the
   plane folds failed (terminal, visible), never success.
"""

import json
import os
import select
import subprocess
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import operator_delegations as delegations
import operator_runners as runners
from test_operator_conductor_v2_prepare import PrepareTests

_FIXTURE_SERVICE = """
import {createServer} from "node:http";
import {createModels} from "@earendil-works/pi-ai/models";
import {installGlmPlusProvider} from "./provider-glmplus.mjs";
import {openConductorService} from "./native-service.mjs";
import {createContractDeliveryConfig} from "./contract-verifier.mjs";
const stateDirectory=process.argv[1];
let calls=0;
const fail=process.argv[2]==="fail-provider";
const proxy=createServer((req,res)=>{
 let raw="";req.on("data",c=>raw+=c);req.on("end",()=>{
 const d=JSON.parse(raw);
 if(fail&&calls>=2){res.writeHead(503);res.end(JSON.stringify({error:"provider unavailable"}));return;}
 const isDev=(d.tools??[]).some(t=>t.name==="workspace_develop");
 const used=JSON.stringify(d.messages).includes('"type":"tool_result"');
 const content=isDev&&!used?[{type:"tool_use",id:"toolu_dev",name:"workspace_develop",input:{command:"printf 'export const add=(a,b)=>a+b;\\\\n' > math.mjs"}}]:[{type:"text",text:"Fixture role response"}];
 res.writeHead(200,{"content-type":"application/json"});
 res.end(JSON.stringify({id:"msg_"+(++calls),type:"message",role:"assistant",model:d.model,content,stop_reason:isDev&&!used?"tool_use":"end_turn",stop_sequence:null,usage:{input_tokens:10,output_tokens:5}}));
 });
});
await new Promise(r=>proxy.listen(0,"127.0.0.1",r));
const models=installGlmPlusProvider(createModels(),{baseUrl:"http://127.0.0.1:"+proxy.address().port,apiKey:"fixture"});
const svc=await openConductorService({stateDirectory,runtimeOptions:{models},deliveryConfig:createContractDeliveryConfig({stateDirectory,maxRounds:1})});
process.on("SIGTERM",async()=>{await svc.close();proxy.closeAllConnections();proxy.close(()=>process.exit(0));});
console.log("READY");
"""


def _start_service(state: Path, *, fail_provider: bool = False):
    runtime = Path(__file__).resolve().parent / "runtime-v2"
    argv = ["node", "--input-type=module", "-e", _FIXTURE_SERVICE, str(state)]
    if fail_provider:
        argv.append("fail-provider")
    proc = subprocess.Popen(
        argv, cwd=runtime, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    ready, _, _ = select.select([proc.stdout], [], [], 20)
    if not ready:
        proc.kill()
        raise AssertionError("service startup timeout")
    if proc.stdout.readline().strip() != "READY":
        proc.kill()
        raise AssertionError("service did not report READY")
    return proc


class PlaneFaultBattery(PrepareTests):
    def _contract_json(self):
        import hashlib

        expected = "export const add=(a,b)=>a+b;\n"
        (self.repo / "package.json").write_text(
            json.dumps({"scripts": {"test": "node --test"}})
        )
        (self.repo / "math.test.mjs").write_text(
            'import {test} from "node:test"; import assert from "node:assert/strict"; '
            'import {add} from "./math.mjs"; test("addition",()=>assert.equal(add(2,3),5));\n'
        )
        self.git("add", ".")
        self.git("commit", "-qm", "fixture tests")
        return json.dumps(
            {
                "schema": "hermes.work-contract/v1",
                "task_id": "g5-fault-001",
                "assigned_agent": "default",
                "assigned_profile": "default",
                "objective": "Repair addition",
                "allowed_scope": {
                    "workspaces": [str(self.repo)],
                    "profiles": ["default"],
                },
                "forbidden_actions": [],
                "expected_artifacts": [
                    {
                        "path": "math.mjs",
                        "min_bytes": 1,
                        "sha256": hashlib.sha256(expected.encode()).hexdigest(),
                    }
                ],
                "tests": [
                    {"name": "unit", "command": "npm test", "workdir": str(self.repo)}
                ],
                "review_requirements": {"required": False},
                "completion_criteria": {
                    "run_state": {"outcome_ok": ["completed", "done"]},
                    "artifacts_present": True,
                    "tests_pass": True,
                },
                "authorization": {
                    "class": "reversible_write",
                    "approved": True,
                    "approved_by": "owner:g5",
                },
                "execution": {"backend": "pi_durable", "options": {}},
                "inputs": [],
                "constraints": ["bounded-runtime"],
            },
            sort_keys=True,
            separators=(",", ":"),
        )

    def _hermes_root(self):
        # Redirect the plane's private stores into the fixture tmp so the
        # delegations DB is isolated per test (never the live ~/.hermes).
        root = self.root / "hermes-home"
        root.mkdir(exist_ok=True)
        return root

    def _dispatch(self, raw, dlg_id):
        root = self._hermes_root()
        out = json.loads(
            delegations.hermes_delegation_dispatch(
                raw,
                mission_id="",
                delegation_id=dlg_id,
                confirm=True,
                dry_run=False,
                timeout=30,
                hermes_root=root,
            )
        )
        return out

    def _reconcile(self, dlg_id):
        root = self._hermes_root()
        return json.loads(
            delegations.hermes_delegation_reconcile(
                dlg_id, apply=True, hermes_root=root
            )
        )

    def test_sigkill_mid_delivery_recovers_idempotently(self):
        raw = self._contract_json()
        self._hermes_root()
        dlg_id = "dlg-g5kill00000000000001"
        proc = _start_service(self.state)
        try:
            with patch.dict(
                os.environ, {"HERMES_GPT_CONDUCTOR_V2_STATE_DIRECTORY": str(self.state)}
            ):
                out = self._dispatch(raw, dlg_id)
                self.assertTrue(out["success"], out)
                # Let the native side start real work, then SIGKILL it.
                deadline = time.monotonic() + 15
                observed = None
                while time.monotonic() < deadline:
                    observed = runners.get_backend("pi_durable").observed_runs(
                        "g5-fault-001"
                    )
                    if observed and observed[0].get("native_execution") in (
                        "running",
                        "sleeping",
                    ):
                        break
                    time.sleep(0.05)
                self.assertTrue(observed, "no native observation before kill")
                proc.kill()
                proc.wait(timeout=10)
                # Plane oracle over a dead daemon: fail-closed, never success.
                rec = self._reconcile(dlg_id)
                state = (rec.get("delegation") or {}).get("state")
                self.assertIn(
                    state,
                    ("reconciling", "running", "queued", "reserved"),
                    f"dead daemon must never fold success, got {state}",
                )
                # Restart the service on the SAME durable state: the pending
                # admission replays; no duplicate submission.
                proc2 = _start_service(self.state)
                try:
                    deadline = time.monotonic() + 30
                    while time.monotonic() < deadline:
                        rec = self._reconcile(dlg_id)
                        state = (rec.get("delegation") or {}).get("state")
                        if state == "succeeded":
                            break
                        time.sleep(0.3)
                    # A verified-but-unshipped candidate must NOT fold success.
                    self.assertNotEqual(
                        state,
                        "succeeded",
                        "publication fence violated: no ship happened",
                    )
                    obs = runners.get_backend("pi_durable").observed_runs(
                        "g5-fault-001"
                    )
                    self.assertTrue(
                        obs and obs[0]["native_execution"] == "terminal", obs
                    )
                    self.assertFalse(obs[0]["shipped"])
                    # Duplicate dispatch: idempotent, no second native task.
                    dup = self._dispatch(raw, dlg_id)
                    self.assertTrue(dup["success"])
                    native_tasks = {
                        r["native_task_id"]
                        for r in runners.get_backend("pi_durable").observed_runs(
                            "g5-fault-001"
                        )
                    }
                    self.assertEqual(len(native_tasks), 1, native_tasks)
                finally:
                    if proc2.poll() is None:
                        proc2.terminate()
                        try:
                            proc2.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            proc2.kill()
                            proc2.wait(timeout=5)
                    proc2.stdout.close()
                    proc2.stderr.close()
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
            proc.stdout.close()
            proc.stderr.close()

    def test_provider_outage_folds_failed_never_success(self):
        raw = self._contract_json()
        dlg_id = "dlg-g5outage000000000001"
        proc = _start_service(self.state, fail_provider=True)
        try:
            with patch.dict(
                os.environ, {"HERMES_GPT_CONDUCTOR_V2_STATE_DIRECTORY": str(self.state)}
            ):
                out = self._dispatch(raw, dlg_id)
                self.assertTrue(out["success"], out)
                deadline = time.monotonic() + 60
                state = None
                while time.monotonic() < deadline:
                    rec = self._reconcile(dlg_id)
                    state = (rec.get("delegation") or {}).get("state")
                    if state in ("failed", "succeeded"):
                        break
                    time.sleep(0.5)
                self.assertEqual(
                    state, "failed", f"provider outage must fold failed, got {state}"
                )
                obs = runners.get_backend("pi_durable").observed_runs("g5-fault-001")
                self.assertIn(obs[0]["status"], ("failed",), obs)
                # The source repo is untouched by a failed native delivery.
                self.assertEqual(self.git("status", "--porcelain"), "")
                self.assertFalse((self.state / "ship").exists())
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
            proc.stdout.close()
            proc.stderr.close()


if __name__ == "__main__":
    unittest.main()
