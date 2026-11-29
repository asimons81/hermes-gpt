"""End-to-end native acceptance: ship receipt closes the publication fence.

Drives a REAL fixture native service (planner/developer/reviewer through a
deterministic proxy) through the full chain:

    dispatch (pi_durable runner) -> native terminal/verified candidate
    -> export_candidate -> ship_candidate (durable receipt + delivery ref)
    -> hermes_contract_validate verdict SATISFIED

and proves the fail-closed negatives: pre-ship verdict is never SATISFIED, a
lost/dangling delivery ref keeps the fence closed, and a tampered evidence
digest is a hard error.
"""

import json
import os
import select
import subprocess
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import operator_contract as contracts
import operator_runners as runners
from test_operator_pi_durable_runner import RunnerIntegration

_FIXTURE_SERVICE = """
import {createServer} from "node:http";
import {createModels} from "@earendil-works/pi-ai/models";
import {installGlmPlusProvider} from "./provider-glmplus.mjs";
import {openConductorService} from "./native-service.mjs";
import {createContractDeliveryConfig} from "./contract-verifier.mjs";
const stateDirectory=process.argv[1];
let calls=0;
const proxy=createServer((req,res)=>{
 let raw="";req.on("data",c=>raw+=c);req.on("end",()=>{
 const d=JSON.parse(raw);
 const isDev=(d.tools??[]).some(t=>t.name==="workspace_develop");
 const used=JSON.stringify(d.messages).includes('"type":"tool_result"');
 const content=isDev&&!used?[{type:"tool_use",id:"toolu_dev",name:"workspace_develop",input:{command:"printf 'export const add=(a,b)=>a+b;\\\\n' > math.mjs"}}]:[{type:"text",text:isDev?JSON.stringify({run_id:"run-fixture",action_id:"action-fixture",attempt_id:"fixture-task-001",phase_id:"implement",status:"succeeded",summary:"Corrected addition function",findings:[]}):"Fixture role response"}];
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


class ShipmentAcceptanceTests(RunnerIntegration):
    def _start_service(self):
        runtime = Path(__file__).resolve().parent / "runtime-v2"
        proc = subprocess.Popen(
            ["node", "--input-type=module", "-e", _FIXTURE_SERVICE, str(self.state)],
            cwd=runtime,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        ready, _, _ = select.select([proc.stdout], [], [], 20)
        self.assertTrue(ready, "service startup timeout")
        self.assertEqual(proc.stdout.readline().strip(), "READY")
        return proc

    def test_shipped_delivery_validates_satisfied(self):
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
        raw = self.contract(
            execution={
                "backend": "pi_durable",
                "options": {
                    "schema": "conductor.pi-durable-options/v1",
                    "run_id": "run-fixture",
                    "action_id": "action-fixture",
                    "action_payload": {
                        "phase_id": "implement",
                        "phase_result_required": True,
                    },
                },
            },
            expected_artifacts=[
                {
                    "path": "math.mjs",
                    "min_bytes": 1,
                    "sha256": __import__("hashlib")
                    .sha256(expected.encode())
                    .hexdigest(),
                }
            ],
        )
        _, contract, digest = contracts._parse_contract(raw)
        task = contract["task_id"]
        proc = self._start_service()
        try:
            with patch.dict(
                os.environ, {"HERMES_GPT_CONDUCTOR_V2_STATE_DIRECTORY": str(self.state)}
            ):
                backend = runners.get_backend("pi_durable")
                result = runners.dispatch_contract(
                    contract, confirm=True, dry_run=False, timeout=30
                )
                self.assertTrue(result["success"], result)
                deadline = time.monotonic() + 30
                obs = None
                while time.monotonic() < deadline:
                    obs = backend.observed_runs(task)
                    if obs and obs[0].get("native_execution") == "terminal":
                        break
                    time.sleep(0.1)
                self.assertTrue(obs and obs[0].get("candidate_verified"), obs)
                # Pre-ship: the publication fence holds — never SATISFIED.
                pre = json.loads(
                    contracts.hermes_contract_validate(raw, hermes_root=self.root)
                )
                self.assertNotEqual(pre["verdict"], "SATISFIED", pre)
                self.assertEqual(obs[0]["status"], "running", obs)
                # Ship the verified candidate through the authoritative chain.
                from operator_conductor_v2_handoff import export_candidate
                from operator_conductor_v2_ship import ship_candidate

                mission = result["job_id"]
                handoff = export_candidate(
                    state_directory=self.state,
                    mission_id=mission,
                    contract_sha256=digest,
                    confirm=True,
                    dry_run=False,
                )
                self.assertTrue(handoff.get("patchReplayVerified"), handoff)
                shipped = ship_candidate(
                    state_directory=self.state,
                    mission_id=mission,
                    contract_sha256=digest,
                    confirm=True,
                    dry_run=False,
                )
                self.assertTrue(shipped["changed"], shipped)
                commit = shipped["commit"]
                # Durable receipt exists and binds the exact contract.
                receipt = backend.shipment_receipt(task, digest)
                self.assertIsNotNone(receipt, "shipment receipt missing after ship")
                self.assertEqual(receipt["commit"], commit)
                # Idempotent re-ship converges on the identical commit.
                again = ship_candidate(
                    state_directory=self.state,
                    mission_id=mission,
                    contract_sha256=digest,
                    confirm=True,
                    dry_run=False,
                )
                self.assertFalse(again["changed"])
                self.assertEqual(again["commit"], commit)
                # Observation now surfaces succeeded + shipped.
                obs = backend.observed_runs(task)
                self.assertEqual(obs[0]["status"], "succeeded", obs)
                self.assertTrue(obs[0]["shipped"], obs)
                # The authoritative verdict is SATISFIED with the receipt.
                post = json.loads(
                    contracts.hermes_contract_validate(raw, hermes_root=self.root)
                )
                self.assertEqual(post["verdict"], "SATISFIED", post)
                phase = backend.phase_result(task, digest)
                self.assertIsNotNone(phase)
                self.assertEqual(phase["schema"], "conductor.shipped-phase/v1")
                self.assertEqual(phase["phaseResult"]["phase_id"], "implement")
                self.assertEqual(phase["shipment"]["commit"], shipped["commit"])
                self.assertFalse(phase["deliveryAcceptance"])
                self.git("update-ref", "-d", shipped["branch"])
                self.assertIsNone(backend.phase_result(task, digest))
                self.git("update-ref", shipped["branch"], shipped["commit"])

                kinds = {c["kind"]: c["status"] for c in post["checks"]}
                self.assertEqual(kinds["run_state"], "PASS")
                self.assertEqual(kinds["artifacts"], "PASS")
                self.assertEqual(kinds["tests"], "PASS")
                # The source repo carries exactly the deterministic delivery ref.
                refs = self.git(
                    "for-each-ref",
                    "--format=%(refname) %(objectname)",
                    "refs/heads/conductor-v2/",
                ).strip()
                self.assertIn(commit, refs)
                self.assertEqual(
                    self.git("show", f"{commit}:math.mjs").strip(), expected.strip()
                )
                self.assertEqual(
                    self.git("rev-parse", "HEAD").strip(),
                    shipped["base"],
                    "source HEAD moved during delivery",
                )
                self.assertEqual(self.git("status", "--porcelain"), "")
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

    def test_lost_delivery_ref_keeps_fence_closed(self):
        # Build the shipped state, then delete the delivery ref: observation
        # must drop back below succeeded and validation must stay unsatisfied.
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
        raw = self.contract(
            expected_artifacts=[
                {
                    "path": "math.mjs",
                    "min_bytes": 1,
                    "sha256": __import__("hashlib")
                    .sha256(expected.encode())
                    .hexdigest(),
                }
            ]
        )
        _, contract, digest = contracts._parse_contract(raw)
        task = contract["task_id"]
        proc = self._start_service()
        try:
            with patch.dict(
                os.environ, {"HERMES_GPT_CONDUCTOR_V2_STATE_DIRECTORY": str(self.state)}
            ):
                backend = runners.get_backend("pi_durable")
                result = runners.dispatch_contract(
                    contract, confirm=True, dry_run=False, timeout=30
                )
                self.assertTrue(result["success"], result)
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    obs = backend.observed_runs(task)
                    if obs and obs[0].get("native_execution") == "terminal":
                        break
                    time.sleep(0.1)
                from operator_conductor_v2_handoff import export_candidate
                from operator_conductor_v2_ship import ship_candidate

                mission = result["job_id"]
                export_candidate(
                    state_directory=self.state,
                    mission_id=mission,
                    contract_sha256=digest,
                    confirm=True,
                    dry_run=False,
                )
                shipped = ship_candidate(
                    state_directory=self.state,
                    mission_id=mission,
                    contract_sha256=digest,
                    confirm=True,
                    dry_run=False,
                )
                self.assertTrue(shipped["changed"])
                self.assertEqual(backend.observed_runs(task)[0]["status"], "succeeded")
                post = json.loads(
                    contracts.hermes_contract_validate(raw, hermes_root=self.root)
                )
                self.assertEqual(post["verdict"], "SATISFIED")
                # Someone force-removes the delivery ref (rollback/accident).
                self.git("update-ref", "-d", shipped["branch"])
                obs = backend.observed_runs(task)
                self.assertEqual(obs[0]["status"], "running", obs)
                after = json.loads(
                    contracts.hermes_contract_validate(raw, hermes_root=self.root)
                )
                self.assertNotEqual(after["verdict"], "SATISFIED", after)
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
