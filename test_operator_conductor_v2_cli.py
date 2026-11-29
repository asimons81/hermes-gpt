"""Admission CLI must honor operator authority and never mutate on dry-run."""

import io
import json
from contextlib import redirect_stdout, redirect_stderr
from unittest.mock import patch
from operator_conductor_v2_prepare import prepare_contract
from operator_conductor_v2_cli import main
from test_operator_conductor_v2_prepare import PrepareTests


class AdmissionCLITests(PrepareTests):
    def test_cli_admission_requires_confirmation_and_direct(self):
        receipt = prepare_contract(
            self.contract(), state_directory=self.state, confirm=True, dry_run=False
        )
        argv = [
            "cv2",
            "--state",
            str(self.state),
            "admit",
            "--mission-id",
            receipt["id"],
            "--contract-sha256",
            receipt["contractSha256"],
        ]

        def run(extra):
            stdout, stderr = io.StringIO(), io.StringIO()
            with (
                patch("sys.argv", argv + extra),
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                rc = main()
            return rc, stdout.getvalue(), stderr.getvalue()

        with patch("operator_conductor_v2_cli.NativeRuntimeClient") as client:
            rc, output, _ = run([])
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(output)["dry_run"])
            client.assert_not_called()
            rc, _, _ = run(["--no-dry-run"])
            self.assertEqual(rc, 2)
            client.assert_not_called()
            client.return_value.admit_delivery.return_value = {"taskId": 9}
            rc, output, _ = run(["--no-dry-run", "--confirm"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(output)["taskId"], 9)
            client.return_value.admit_delivery.assert_called_once_with(
                receipt["id"], receipt["contractSha256"]
            )
