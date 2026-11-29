"""Cross-language candidate admission, native execution and canonical evidence."""

import hashlib
import json
from pathlib import Path
import select
import subprocess
import time
import unittest

from operator_conductor_v2_client import NativeRuntimeClient, NativeRuntimeError
from test_operator_conductor_v2_prepare import PrepareTests


class NativeContractIntegration(PrepareTests):
    # Exercise a single end-to-end integration; inherited fixture tests are
    # harmless but not counted as distinct new coverage.
    def test_contract_to_native_candidate(self):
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
        prepared = self.prepare(raw, dry_run=False, confirm=True)
        mid = prepared["id"]
        digest = prepared["contractSha256"]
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
            readable, _, _ = select.select([proc.stdout], [], [], 15)
            self.assertTrue(readable, "service startup timeout")
            self.assertEqual(proc.stdout.readline().strip(), "READY")
            client = NativeRuntimeClient(self.state / "runtime.sock", timeout=5)
            with self.assertRaises(NativeRuntimeError):
                client.admit_delivery(mid, "f" * 64)
            first = client.admit_delivery(mid, digest)
            self.assertFalse(first["deliveryAcceptance"])
            self.assertEqual(
                client.admit_delivery(mid, digest)["taskId"], first["taskId"]
            )
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                result = client.observe_delivery(mid, digest)
                if result["execution"] == "terminal":
                    break
                time.sleep(0.05)
            self.assertEqual(result["verification"], "verified", result)
            self.assertFalse(result["deliveryAcceptance"])
            ref = result["evidence"][0].split(":", 1)[1]
            evidence = (self.state / "evidence" / (ref + ".json")).read_bytes()
            self.assertEqual(hashlib.sha256(evidence).hexdigest(), ref)
            doc = json.loads(evidence)
            self.assertTrue(doc["accepted"])
            self.assertTrue(all(c["ok"] for c in doc["checks"]))
            self.assertIn("test:0", [c["kind"] for c in doc["checks"]])
            self.assertEqual(
                (self.state / "workspace" / mid / "math.mjs").read_text(), expected
            )
            self.assertEqual(self.git("status", "--porcelain"), "")
            self.assertNotEqual((self.repo / "math.mjs").read_text(), expected)
            from operator_conductor_v2_handoff import export_candidate

            opts = dict(
                state_directory=self.state, mission_id=mid, contract_sha256=digest
            )
            preview = export_candidate(**opts)
            self.assertFalse(preview["changed"])
            handoff = export_candidate(**opts, confirm=True, dry_run=False)
            self.assertTrue(handoff["changed"])
            self.assertFalse(handoff["deliveryAcceptance"])
            self.assertEqual(self.git("status", "--porcelain"), "")
            self.assertFalse(
                export_candidate(**opts, confirm=True, dry_run=False)["changed"]
            )
            (self.state / "workspace" / mid / "math.mjs").write_text("tampered")
            with self.assertRaisesRegex(ValueError, "changed after verification"):
                export_candidate(**opts)

        finally:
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
