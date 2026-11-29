"""Real Node/SQLite Unix transport integration; never touches production."""

from pathlib import Path
import select
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from operator_conductor_v2_client import (
    NativeRuntimeClient,
    NativeRuntimeError,
    native_mission_id,
)

RUNTIME = Path(__file__).resolve().parent / "runtime-v2"
NODE = shutil.which("node")


@unittest.skipUnless(
    NODE and (RUNTIME / "node_modules/@earendil-works/pi-durable").is_dir(),
    "Node and pinned runtime dependencies required",
)
class ClientIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="cv2-client-")
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.proc = None
        self.addCleanup(self.stop)
        self.start()
        self.client = NativeRuntimeClient(self.dir / "runtime.sock", timeout=5)

    def start(self):
        script = """
import {openConductorService} from "./native-service.mjs";
import {createModels} from "@earendil-works/pi-ai/models";
const svc=await openConductorService({stateDirectory:process.argv[1],runtimeOptions:{models:createModels()}});
process.on("SIGTERM",async()=>{await svc.close();process.exit(0)});
console.log("READY");
"""
        self.proc = subprocess.Popen(
            [NODE, "--input-type=module", "-e", script, str(self.dir)],
            cwd=RUNTIME,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        ready, _, _ = select.select([self.proc.stdout], [], [], 15)
        self.assertTrue(ready, "service did not start")
        self.assertEqual(self.proc.stdout.readline().strip(), "READY")

    def stop(self, kill=False):
        if self.proc is None:
            return
        if self.proc.poll() is None:
            self.proc.kill() if kill else self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        self.proc.stdout.close()
        self.proc = None

    def test_live_transport_duplicate_conflict_and_recovery(self):
        self.assertTrue(self.client.health())
        mid = native_mission_id("task-123", "a" * 64)
        self.assertIsNone(self.client.observe(mid))
        first = self.client.admit(mid, "Unicode café 🧪", ["verify receipt"])
        self.assertEqual(first["acceptance"], "unverified")
        retry = self.client.admit(mid, "Unicode café 🧪", ["verify receipt"])
        self.assertEqual(first["submissionId"], retry["submissionId"])
        with self.assertRaises(NativeRuntimeError) as exc:
            self.client.admit(mid, "different", ["verify receipt"])
        self.assertEqual(exc.exception.code, "MISSION_ID_CONFLICT")
        self.assertFalse(exc.exception.ambiguous)
        self.stop(kill=True)
        self.start()
        result = self.client.observe(mid)
        self.assertEqual(first["submissionId"], result["submissionId"])
        self.assertEqual(
            first["submissionId"],
            self.client.admit(mid, "Unicode café 🧪", ["verify receipt"])[
                "submissionId"
            ],
        )

    def test_refuses_untrusted_socket_and_bad_id(self):
        with self.assertRaises(ValueError):
            self.client.observe("../bad")
        socket = self.dir / "runtime.sock"
        socket.chmod(0o666)
        with self.assertRaises(NativeRuntimeError) as exc:
            self.client.health()
        self.assertEqual(exc.exception.code, "UNTRUSTED_SOCKET")
        socket.chmod(0o600)

    def test_transport_failure_never_falls_back(self):
        self.stop(kill=True)
        with self.assertRaises(NativeRuntimeError) as exc:
            self.client.admit("mission-no-server", "test", ["evidence"])
        self.assertEqual(exc.exception.code, "TRANSPORT_FAILURE")
        self.assertFalse(exc.exception.ambiguous)


class IdentityTests(unittest.TestCase):
    def test_identity_includes_contract_digest(self):
        first = native_mission_id("task", "a" * 64)
        self.assertEqual(first, native_mission_id("task", "a" * 64))
        self.assertNotEqual(first, native_mission_id("task", "b" * 64))
        self.assertNotEqual(first, native_mission_id("other", "a" * 64))
        self.assertEqual(len(first), 64)
        with self.assertRaises(ValueError):
            native_mission_id("task", "bad")

    def test_forged_acceptance_rejected(self):
        with self.assertRaises(NativeRuntimeError) as exc:
            NativeRuntimeClient._receipt(
                {
                    "id": "mission-test",
                    "fingerprint": "a" * 64,
                    "conversationId": 8,
                    "submissionId": 15,
                    "admitted": True,
                    "execution": "done",
                    "acceptance": "verified",
                },
                "mission-test",
                mutation=True,
            )
        self.assertTrue(exc.exception.ambiguous)


if __name__ == "__main__":
    unittest.main()


class CancellationReceiptTests(unittest.TestCase):
    def test_malformed_cancel_receipt_is_ambiguous(self):
        client = NativeRuntimeClient(Path("/tmp/runtime.sock"))
        with patch.object(client, "_request", return_value=(200, {})):
            with self.assertRaises(NativeRuntimeError) as exc:
                client.cancel_delivery("cancel-fixture", "a" * 64)
            self.assertTrue(exc.exception.ambiguous)

    def test_wrong_identity_is_definitive_refusal(self):
        client = NativeRuntimeClient(Path("/tmp/runtime.sock"))
        with patch.object(
            client,
            "_request",
            return_value=(409, {"code": "DELIVERY_IDENTITY_CONFLICT"}),
        ):
            with self.assertRaises(NativeRuntimeError) as exc:
                client.cancel_delivery("cancel-fixture", "a" * 64)
            self.assertFalse(exc.exception.ambiguous)
