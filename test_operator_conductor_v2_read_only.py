"""Read-only native contract authority and protected source parity tests."""

import json
import hashlib
from pathlib import Path
import select
import subprocess
import time
import unittest
from unittest.mock import patch

from operator_conductor_v2_client import NativeRuntimeClient
from test_operator_conductor_v2_prepare import PrepareTests


class ReadOnlyTests(PrepareTests):
    def test_read_only_contract_never_offers_mutation(self):
        raw = self.contract(
            authorization={"class": "none", "approved": True},
            forbidden_actions=[
                {"action": a, "class": "HIGH"}
                for a in (
                    "force_push",
                    "secret_exfiltration",
                    "owner_approval_forgery",
                    "file_write",
                )
            ],
            execution={
                "backend": "pi_durable",
                "options": {
                    "schema": "conductor.pi-durable-options/v1",
                    "run_id": "run-fixture",
                    "action_id": "action-fixture",
                    "timeout": 60,
                    "prompt": "Inspect immutable source and report findings",
                    "action_payload": {
                        "phase_id": "review",
                        "phase_result_required": True,
                        "completion_locked": True,
                    },
                },
            },
            tests=[],
            completion_criteria={
                "run_state": {"outcome_ok": ["completed"]},
                "artifacts_present": True,
            },
        )
        result = self.prepare(raw, dry_run=False, confirm=True)
        mid = result["id"]
        digest = result["contractSha256"]
        manifest = json.loads((self.state / "contracts" / (mid + ".json")).read_text())
        self.assertEqual(manifest["input"]["mode"], "read_only")
        self.assertEqual(manifest["input"]["timeoutMs"], 60000)
        self.assertEqual(
            manifest["input"]["phaseResult"]["attempt_id"], "fixture-task-001"
        )
        self.assertEqual(manifest["protectedContentScan"], "operator-redaction-v1")
        self.assertEqual(len(manifest["baseCandidateDigest"]), 64)
        original = (self.state / "workspace" / mid / "math.mjs").read_bytes()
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
 const d=JSON.parse(raw), names=(d.tools??[]).map(t=>t.name).sort();
 if(JSON.stringify(names)!==JSON.stringify(["workspace_list","workspace_read"])){
   res.writeHead(500);res.end("read-only authority violation");return;
 }
 const used=JSON.stringify(d.messages).includes('"type":"tool_result"');
 const content=!used?[{type:"tool_use",id:"toolu_read",name:"workspace_read",input:{path:"math.mjs"}}]:[{type:"text",text:JSON.stringify({run_id:"run-fixture",action_id:"action-fixture",attempt_id:"fixture-task-001",phase_id:"review",status:"succeeded",summary:"Inspected immutable source.",findings:[]})}];
 res.writeHead(200,{"content-type":"application/json"});
 res.end(JSON.stringify({id:"msg_"+(++calls),type:"message",role:"assistant",model:d.model,content,stop_reason:!used?"tool_use":"end_turn",stop_sequence:null,usage:{input_tokens:10,output_tokens:5}}));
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
            self.assertTrue(ready)
            self.assertEqual(proc.stdout.readline().strip(), "READY")
            client = NativeRuntimeClient(self.state / "runtime.sock")
            import operator_contract as contracts
            from operator_pi_durable_runner import PiDurableBackend

            _, canonical, _ = contracts._parse_contract(raw)
            backend = PiDurableBackend(self.state)
            route = patch.object(
                contracts.op_runners, "get_backend", return_value=backend
            )
            route.start()
            self.addCleanup(route.stop)
            dispatched = backend.dispatch(
                canonical, confirm=True, dry_run=False, timeout=20
            )
            self.assertTrue(dispatched["success"], dispatched)
            self.assertEqual(dispatched["job_id"], mid)
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                obs = client.observe_delivery(mid, digest)
                if obs["execution"] == "terminal":
                    break
                time.sleep(0.05)
            self.assertEqual(obs["verification"], "verified", obs)
            self.assertFalse(obs["deliveryAcceptance"])
            ref = obs["evidence"][0].split(":")[1]
            data = (self.state / "evidence" / (ref + ".json")).read_bytes()
            self.assertEqual(hashlib.sha256(data).hexdigest(), ref)
            proof = json.loads(data)
            self.assertEqual(proof["mode"], "read_only")
            self.assertEqual(proof["candidateDigest"], proof["baseCandidateDigest"])
            self.assertTrue(all(c["ok"] for c in proof["checks"]))
            self.assertIn("immutable_source", [c["kind"] for c in proof["checks"]])
            self.assertEqual(
                (self.state / "workspace" / mid / "math.mjs").read_bytes(), original
            )
            self.assertEqual(self.git("status", "--porcelain"), "")
            phase = backend.read_only_phase(canonical["task_id"], digest)
            self.assertTrue(phase["phaseVerified"])
            self.assertEqual(phase["phaseResult"]["phase_id"], "review")
            self.assertFalse(phase["deliveryAcceptance"])
            self.assertEqual(phase["nativeTaskId"], obs["taskId"])
            self.assertEqual(
                backend.observed_runs(canonical["task_id"])[0]["status"], "completed"
            )
            self.assertEqual(
                contracts._validate_impl(canonical, digest, None, self.root)["verdict"],
                "SATISFIED",
            )
            self.assertEqual(self.git("for-each-ref", "refs/heads/conductor-v2"), "")
            evidence_path = self.state / "evidence" / (ref + ".json")
            evidence_path.write_bytes(data + b" ")
            self.assertIsNone(backend.read_only_phase(canonical["task_id"], digest))
            self.assertNotEqual(
                contracts._validate_impl(canonical, digest, None, self.root)["verdict"],
                "SATISFIED",
            )
            evidence_path.write_bytes(data)
            (self.state / "workspace" / mid / "math.mjs").write_text("tampered")
            self.assertIsNone(backend.read_only_phase(canonical["task_id"], digest))
            self.assertNotEqual(
                contracts._validate_impl(canonical, digest, None, self.root)["verdict"],
                "SATISFIED",
            )
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            proc.stdout.close()
            proc.stderr.close()

    def test_protected_binary_source_is_refused(self):
        (self.repo / "blob.bin").write_bytes(b"\x00\xff")
        self.git("add", ".")
        self.git("commit", "-qm", "binary fixture")
        raw = self.contract(
            authorization={"class": "read_only", "approved": True},
            forbidden_actions=[{"action": "secret_exfiltration", "class": "HIGH"}],
        )
        with self.assertRaises(PermissionError):
            self.prepare(raw, dry_run=False, confirm=True)

    def test_write_contract_cannot_accept_file_write_prohibition(self):
        raw = self.contract(
            forbidden_actions=[{"action": "file_write", "class": "HIGH"}]
        )
        with self.assertRaises(PermissionError):
            self.prepare(raw, dry_run=False, confirm=True)


if __name__ == "__main__":
    unittest.main()
