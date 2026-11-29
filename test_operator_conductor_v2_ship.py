"""Ship-side tests: verified handoff consumption with replay-safe delivery."""

import hashlib
import json
from pathlib import Path
import subprocess
import unittest

from operator_conductor_v2_client import NativeRuntimeClient
from operator_conductor_v2_ship import ship_candidate
from test_operator_conductor_v2_prepare import PrepareTests


class ShipTests(PrepareTests):
    def _ship_ready(self, dry_run_export=True):
        """Drive the full prepare -> native delivery -> verified export pipeline."""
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
        prepared = self.prepare(raw, dry_run=False, confirm=True)
        mid, digest = prepared["id"], prepared["contractSha256"]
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
        import select
        import time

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
            client.admit_delivery(mid, digest)
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                result = client.observe_delivery(mid, digest)
                if result["execution"] == "terminal":
                    break
                time.sleep(0.05)
            self.assertEqual(result["verification"], "verified", result)
            from operator_conductor_v2_handoff import export_candidate

            opts = dict(
                state_directory=self.state, mission_id=mid, contract_sha256=digest
            )
            if dry_run_export:
                export_candidate(**opts)
            handoff = export_candidate(**opts, confirm=True, dry_run=False)
            self.assertTrue(handoff["changed"])
            return mid, digest, handoff
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            proc.stdout.close()
            proc.stderr.close()

    def test_ship_dry_run_and_confirm_gate(self):
        mid, digest, handoff = self._ship_ready()
        opts = dict(state_directory=self.state, mission_id=mid, contract_sha256=digest)
        dry = ship_candidate(**opts)
        self.assertFalse(dry["changed"])
        self.assertTrue(dry["dry_run"])
        self.assertFalse(dry["conflict"])
        self.assertEqual(dry["commit"], None)
        self.assertFalse(dry["deliveryAcceptance"])
        self.assertIsNone(self._ref(mid))
        with self.assertRaises(PermissionError):
            ship_candidate(**opts, dry_run=False, confirm=False)
        self.assertIsNone(self._ref(mid))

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

    def test_ship_creates_deterministic_delivery_commit(self):
        mid, digest, handoff = self._ship_ready()
        opts = dict(state_directory=self.state, mission_id=mid, contract_sha256=digest)
        base = self.git("rev-parse", "HEAD").strip()
        receipt = ship_candidate(**opts, dry_run=False, confirm=True)
        self.assertTrue(receipt["changed"])
        commit = receipt["commit"]
        self.assertTrue(commit and len(commit) == 40)
        self.assertEqual(self._ref(mid), commit)
        # Delivery branch carries the expected candidate tree; source stays clean.
        tree = self.git("rev-parse", commit + "^{tree}").strip()
        self.assertEqual(tree, handoff["candidateTree"])
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), base)
        # Parent must be the base commit; single-parent, tree correct.
        self.assertEqual(self.git("rev-parse", commit + "^").strip(), base)
        self.assertEqual(
            self.git(
                "show", "-s", "--format=%an|%ae|%ad", "--date=iso8601-strict", commit
            ).strip(),
            "Conductor V2 Delivery|conductor-v2@delivery.invalid|"
            + self.git("show", "-s", "--format=%cI", base).strip(),
        )
        # math.mjs on the delivery branch carries the verified content.
        blob = self.git("show", commit + ":math.mjs")
        self.assertEqual(blob, "export const add=(a,b)=>a+b;\n")

    def test_ship_is_idempotent_and_refuses_divergence(self):
        mid, digest, _ = self._ship_ready()
        opts = dict(state_directory=self.state, mission_id=mid, contract_sha256=digest)
        first = ship_candidate(**opts, dry_run=False, confirm=True)
        self.assertTrue(first["changed"])
        # Duplicate ship of the same verified handoff is idempotent: the
        # commit is deterministic, so the retry converges on the identical id
        # (no second commit, ref unchanged).
        second = ship_candidate(**opts, dry_run=False, confirm=True)
        self.assertFalse(second["changed"])
        self.assertEqual(second["commit"], first["commit"])
        self.assertEqual(self._ref(mid), first["commit"])
        # Exactly one delivery ref exists for this mission, parented on base.
        refs = self.git(
            "for-each-ref", "--format=%(refname)", "refs/heads/conductor-v2/"
        ).split()
        self.assertEqual(refs, ["refs/heads/conductor-v2/" + mid])
        self.assertEqual(
            self.git("rev-parse", first["commit"] + "^").strip(),
            self.git("rev-parse", "HEAD").strip(),
        )

    def test_ship_reconciles_ambiguous_convergence(self):
        """A retry whose ref already landed at the derived commit converges."""
        mid, digest, _ = self._ship_ready()
        opts = dict(state_directory=self.state, mission_id=mid, contract_sha256=digest)
        first = ship_candidate(**opts, dry_run=False, confirm=True)
        self.assertTrue(first["changed"])
        # Simulate a lost reply: ref exists at the deterministic commit, retry
        # re-derives it and converges instead of raising or double-committing.
        retry = ship_candidate(**opts, dry_run=False, confirm=True)
        self.assertFalse(retry["changed"])
        self.assertEqual(retry["commit"], first["commit"])
        self.assertFalse(retry["deliveryAcceptance"])
        # A divergent delivery ref is a hard refusal, never a force.
        self.git("branch", "-f", "conductor-v2/" + mid, "HEAD~0")
        self.git(
            "update-ref",
            "refs/heads/conductor-v2/" + mid,
            self.git(
                "commit-tree",
                self.git("rev-parse", "HEAD^{tree}").strip(),
                "-p",
                self.git("rev-parse", "HEAD").strip(),
            ).strip(),
        )
        with self.assertRaisesRegex(PermissionError, "diverged"):
            ship_candidate(**opts, dry_run=False, confirm=True)

    def test_ship_refuses_tampered_handoff(self):
        mid, digest, _ = self._ship_ready()
        opts = dict(state_directory=self.state, mission_id=mid, contract_sha256=digest)
        patch_path = self.state / "handoff" / mid / "candidate.patch"
        patch_path.write_bytes(patch_path.read_bytes().replace(b"a+b", b"a-b"))
        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            ship_candidate(**opts, dry_run=False, confirm=True)
        self.assertIsNone(self._ref(mid))

    def test_ship_refuses_moved_base(self):
        mid, digest, _ = self._ship_ready()
        opts = dict(state_directory=self.state, mission_id=mid, contract_sha256=digest)
        self.git("commit", "--allow-empty", "-qm", "advance base")
        with self.assertRaisesRegex(ValueError, "HEAD moved"):
            ship_candidate(**opts, dry_run=False, confirm=True)
        self.assertIsNone(self._ref(mid))


if __name__ == "__main__":
    unittest.main()
