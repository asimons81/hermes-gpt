"""End-to-end orchestration tests: contract -> native delivery -> shipped ref."""

import hashlib
import json
from pathlib import Path
import select
import subprocess
import unittest

from operator_conductor_v2_deliver import deliver_contract, DeliveryOrchestrationError
from test_operator_conductor_v2_prepare import PrepareTests


class DeliverTests(PrepareTests):
    def _service(self):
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
        proc = subprocess.Popen(
            ["node", "--input-type=module", "-e", script, str(self.state)],
            cwd=runtime,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        readable, _, _ = select.select([proc.stdout], [], [], 15)
        self.assertTrue(readable, "service startup timeout")
        self.assertEqual(proc.stdout.readline().strip(), "READY")
        self.addCleanup(self._stop, proc)
        return proc

    @staticmethod
    def _stop(proc):
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        proc.stdout.close()
        proc.stderr.close()

    def test_end_to_end_delivery_orchestration(self):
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
                    "sha256": hashlib.sha256(expected.encode()).hexdigest(),
                }
            ]
        )
        self._service()
        base = self.git("rev-parse", "HEAD").strip()

        # Full authorized chain in one call.
        result = deliver_contract(
            raw,
            state_directory=self.state,
            confirm=True,
            dry_run=False,
            poll_timeout_s=60,
        )
        self.assertEqual(result["stage"], "shipped")
        self.assertFalse(result["deliveryAcceptance"])
        commit = result["ship"]["commit"]
        self.assertTrue(commit)
        self.assertTrue(result["ship"]["changed"])
        self.assertEqual(
            result["ship"]["branch"], "refs/heads/conductor-v2/" + result["id"]
        )
        self.assertEqual(result["ship"]["base"], base)
        self.assertEqual(self.git("show", commit + ":math.mjs"), expected)
        # Source checkout untouched: HEAD same, tree clean.
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), base)
        self.assertEqual(self.git("status", "--porcelain"), "")
        # Exact receipts threaded through the chain.
        self.assertEqual(result["evidence"][0][:7], "sha256:")
        self.assertEqual(result["handoff"]["baseSha"], base)
        # Idempotent replay of the entire chain converges without a second ship.
        replay = deliver_contract(
            raw,
            state_directory=self.state,
            confirm=True,
            dry_run=False,
            poll_timeout_s=60,
        )
        self.assertEqual(replay["stage"], "shipped")
        self.assertFalse(replay["ship"]["changed"])
        self.assertEqual(replay["ship"]["commit"], commit)
        refs = self.git(
            "for-each-ref", "--format=%(refname)", "refs/heads/conductor-v2/"
        ).split()
        self.assertEqual(len(refs), 1)

    def test_orchestration_dry_run_stops_at_prepare(self):
        raw = self.contract()
        result = deliver_contract(raw, state_directory=self.state, dry_run=True)
        self.assertEqual(result["stage"], "prepared")
        self.assertTrue(result["dry_run"])
        self.assertFalse(result["changed"])
        self.assertEqual(list(self.state.iterdir()), [])
        self.assertIsNone(self._ref(result["id"]))

    def test_orchestration_fails_closed_without_service(self):
        raw = self.contract()
        with self.assertRaisesRegex(
            DeliveryOrchestrationError, "NATIVE_ADMISSION_FAILED"
        ):
            deliver_contract(
                raw,
                state_directory=self.state,
                confirm=True,
                dry_run=False,
                poll_timeout_s=30,
            )

    def _ref(self, mid):
        result = subprocess.run(
            [
                "/usr/bin/git",
                "-C",
                str(self.repo),
                "rev-parse",
                "--verify",
                "--quiet",
                "refs/heads/conductor-v2/" + mid,
            ],
            capture_output=True,
            text=True,
        )
        return result.stdout.strip() or None


if __name__ == "__main__":
    unittest.main()
