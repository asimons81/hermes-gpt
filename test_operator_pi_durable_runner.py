"""Integration of explicit pi_durable routing with existing runner authority."""

import hashlib
import json
import os
from pathlib import Path
import select
import subprocess
import time
import unittest
from unittest.mock import patch

import operator_contract as contracts
import operator_delegations as delegations
import operator_runners as runners
from operator_pi_durable_runner import STATE_DIRECTORY_ENV
from operator_conductor_v2_client import NativeRuntimeError
from test_operator_conductor_v2_prepare import PrepareTests


class RunnerIntegration(PrepareTests):
    def test_native_route_and_authoritative_observation(self):
        expected = "export const add=(a,b)=>a+b;\n"
        (self.repo / "package.json").write_text(
            json.dumps({"scripts": {"test": "node --test"}})
        )
        (self.repo / "math.test.mjs").write_text(
            'import {test} from "node:test"; import assert from "node:assert/strict"; import {add} from "./math.mjs"; test("addition",()=>assert.equal(add(2,3),5));\n'
        )
        self.git("add", ".")
        self.git("commit", "-qm", "fixture tests")
        raw = self.contract(
            expected_artifacts=[
                {
                    "path": "math.mjs",
                    "min_bytes": 1,
                    "sha256": hashlib.sha256(expected.encode()).hexdigest(),
                }
            ]
        )
        _, contract, digest = contracts._parse_contract(raw)
        task = contract["task_id"]
        runtime = Path(__file__).resolve().parent / "runtime-v2"
        script = """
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
 const content=isDev&&!used?[{type:"tool_use",id:"toolu_dev",name:"workspace_develop",input:{command:"printf 'export const add=(a,b)=>a+b;\\n' > math.mjs"}}]:[{type:"text",text:"Fixture role response"}];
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
        proc = subprocess.Popen(
            ["node", "--input-type=module", "-e", script, str(self.state)],
            cwd=runtime,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            ready, _, _ = select.select([proc.stdout], [], [], 15)
            self.assertTrue(ready, "service startup timeout")
            self.assertEqual(proc.stdout.readline().strip(), "READY")
            with patch.dict(os.environ, {STATE_DIRECTORY_ENV: str(self.state)}):
                backend = runners.get_backend("pi_durable")
                self.assertTrue(backend.availability()["available"])
                self.assertTrue(backend.proven_absent(task, digest))
                plan = runners.dispatch_contract(
                    contract, confirm=False, dry_run=True, timeout=20
                )
                self.assertTrue(plan["success"], plan)
                self.assertFalse(plan["changed"])
                self.assertFalse((self.state / "runner-index").exists())
                result = runners.dispatch_contract(
                    contract, confirm=True, dry_run=False, timeout=20
                )
                self.assertTrue(result["success"], result)
                duplicate = runners.dispatch_contract(
                    contract, confirm=True, dry_run=False, timeout=20
                )
                self.assertTrue(duplicate["success"], duplicate)
                self.assertFalse(duplicate["changed"])
                self.assertEqual(duplicate["native_task_id"], result["native_task_id"])
                conflict = runners.dispatch_contract(
                    dict(contract, objective="different"),
                    confirm=True,
                    dry_run=False,
                    timeout=20,
                )
                self.assertEqual(conflict["code"], "NATIVE_TASK_ID_CONFLICT")
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    obs = backend.observed_runs(task)
                    if obs and obs[0].get("native_execution") == "terminal":
                        break
                    time.sleep(0.05)
                self.assertTrue(obs[0]["candidate_verified"], obs)
                self.assertEqual(obs[0]["status"], "running")
                self.assertIsNone(obs[0]["ended_at"])
                self.assertFalse(obs[0]["delivery_acceptance"])
                self.assertFalse(backend.proven_absent(task, digest))
                self.assertEqual(
                    contracts._check_run_state(contract, self.root, digest)["status"],
                    "UNVERIFIED",
                )
                self.assertEqual(
                    backend.cancel(task)["code"], "NATIVE_PUBLICATION_FENCE_REQUIRED"
                )
                with patch.object(
                    contracts,
                    "_observed_runs",
                    return_value=[{"status": "completed", "outcome": "completed"}],
                ):
                    self.assertEqual(
                        contracts._check_run_state(contract, self.root, digest)[
                            "status"
                        ],
                        "UNVERIFIED",
                    )
                bound = delegations._bound_observation(
                    {
                        "task_id": task,
                        "contract_sha256": digest,
                        "backend": "pi_durable",
                    },
                    self.root,
                )
                self.assertEqual(bound["native_task_id"], result["native_task_id"])
                wrong = delegations._bound_observation(
                    {
                        "task_id": task,
                        "contract_sha256": "b" * 64,
                        "backend": "pi_durable",
                    },
                    self.root,
                )
                self.assertEqual(wrong["status"], "unknown")
                self.assertEqual(self.git("status", "--porcelain"), "")
                proc.terminate()
                proc.wait(timeout=10)
                self.assertFalse(backend.proven_absent(task, digest))
                self.assertEqual(backend.observed_runs(task)[0]["status"], "unknown")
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


class NativeGateTests(unittest.TestCase):
    def test_disabled_backend_cannot_license_replay(self):
        with patch.object(
            runners.get_backend("pi_durable"),
            "_state",
            side_effect=NativeRuntimeError("NATIVE_RUNTIME_NOT_CONFIGURED"),
        ):
            row = {
                "task_id": "test-task",
                "contract_sha256": "a" * 64,
                "backend": "pi_durable",
                "state": "reserved",
                "dispatch_phase": "invoking",
            }
            self.assertFalse(
                delegations._invocation_unreached_backend(row, Path("/tmp"))
            )


if __name__ == "__main__":
    unittest.main()
