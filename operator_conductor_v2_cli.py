"""Stage-wise CLI over the conductor-v2 delivery chain.

Invoked by the legacy Conductor plane as a fixed-argv subprocess (never a
shell). Each subcommand is idempotent and prints one JSON receipt on stdout;
errors print one JSON object on stderr and exit non-zero. Exit codes:
0 = success, 2 = typed execution error, 3 = usage/validation error.

The caller (legacy delivery authority) keeps dispatch authority: this CLI is
transport only. It never claims delivery acceptance.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from operator_conductor_v2_client import NativeRuntimeClient, NativeRuntimeError
from operator_conductor_v2_prepare import prepare_contract, _private_dir
from operator_conductor_v2_handoff import _private_read
from operator_conductor_v2_ship import _mission_id
from operator_conductor_v2_client import native_mission_id
import operator_contract as contracts
import operator_policy as policy_module
from operator_conductor_v2_handoff import export_candidate
from operator_conductor_v2_ship import ship_candidate


def main() -> int:
    parser = argparse.ArgumentParser(prog="operator_conductor_v2_cli")
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--hermes-root", type=Path, default=None)
    sub = parser.add_subparsers(dest="stage", required=True)

    p_prepare = sub.add_parser("prepare")
    p_prepare.add_argument("--contract-file", type=Path, required=True)
    p_prepare.add_argument("--confirm", action="store_true")
    p_prepare.add_argument("--dry-run", dest="dry_run", action="store_true")
    p_prepare.add_argument("--no-dry-run", dest="dry_run", action="store_false")
    p_prepare.set_defaults(dry_run=True)

    for name in ("admit", "export", "ship"):
        stage = sub.add_parser(name)
        stage.add_argument("--mission-id", required=True)
        stage.add_argument("--contract-sha256", required=True)
        stage.add_argument("--confirm", action="store_true")
        stage.add_argument("--dry-run", dest="dry_run", action="store_true")
        stage.add_argument("--no-dry-run", dest="dry_run", action="store_false")
        stage.set_defaults(dry_run=True)

    p_observe = sub.add_parser("observe")
    p_observe.add_argument("--mission-id", required=True)
    p_observe.add_argument("--contract-sha256", required=True)

    p_phase = sub.add_parser("phase-result")
    p_phase.add_argument("--task-id", required=True)
    p_phase.add_argument("--contract-sha256", required=True)

    args = parser.parse_args()
    state: Path = args.state

    try:
        if args.stage == "prepare":
            raw = args.contract_file.read_text(encoding="utf-8")
            receipt = prepare_contract(
                raw,
                state_directory=state,
                confirm=args.confirm,
                dry_run=args.dry_run,
                hermes_root=args.hermes_root,
            )
        elif args.stage == "admit":
            policy = policy_module.OperatorPolicy()
            policy.require_level("workspace")
            policy.require_mutation(args.dry_run)
            mid = _mission_id(args.mission_id)
            state = _private_dir(state)
            manifest = json.loads(
                _private_read(_private_dir(state / "contracts") / (mid + ".json"))
            )
            canonical, contract, digest = contracts._parse_contract(
                manifest["canonicalContract"]
            )
            if (
                manifest.get("id") != mid
                or manifest.get("contractSha256") != digest
                or digest != args.contract_sha256
                or native_mission_id(contract["task_id"], digest) != mid
                or canonical != manifest["canonicalContract"]
                or contract.get("execution", {}).get("backend") != "pi_durable"
                or not contract.get("authorization", {}).get("approved")
            ):
                raise PermissionError("Admission identity or authorization mismatch")
            for source in contract["allowed_scope"]["workspaces"]:
                policy.require_workspace_path(source)
            for profile in contract["allowed_scope"]["profiles"]:
                policy.require_profile(profile, args.hermes_root)
            if policy.effective_dry_run(args.dry_run):
                receipt = {
                    "success": True,
                    "changed": False,
                    "dry_run": True,
                    "id": mid,
                    "contractSha256": digest,
                    "deliveryAcceptance": False,
                }
            else:
                if not args.confirm:
                    raise PermissionError("Native admission requires confirm=true")
                policy_module.require_conductor_authority_not_transferred(args.hermes_root, state_directory=state)
                client = NativeRuntimeClient(state / "runtime.sock", timeout=30)
                client.health()
                receipt = client.admit_delivery(mid, digest)
        elif args.stage == "phase-result":
            from operator_pi_durable_runner import PiDurableBackend

            receipt = PiDurableBackend(state).phase_result(
                args.task_id, args.contract_sha256, hermes_root=args.hermes_root
            )
            if receipt is None or not isinstance(receipt.get("phaseResult"), dict):
                print(
                    json.dumps(
                        {"error": "PHASE_RESULT_UNAVAILABLE", "stage": "phase-result"}
                    ),
                    file=sys.stderr,
                )
                return 2
        elif args.stage == "observe":
            client = NativeRuntimeClient(state / "runtime.sock", timeout=30)
            receipt = client.observe_delivery(args.mission_id, args.contract_sha256)
            if receipt is None:
                print(
                    json.dumps({"error": "UNKNOWN_DELIVERY", "stage": "observe"}),
                    file=sys.stderr,
                )
                return 2
        elif args.stage == "export":
            receipt = export_candidate(
                state_directory=state,
                mission_id=args.mission_id,
                contract_sha256=args.contract_sha256,
                confirm=args.confirm,
                dry_run=args.dry_run,
            )
        else:  # ship
            receipt = ship_candidate(
                state_directory=state,
                mission_id=args.mission_id,
                contract_sha256=args.contract_sha256,
                confirm=args.confirm,
                dry_run=args.dry_run,
            )
        print(json.dumps(receipt, ensure_ascii=False, separators=(",", ":")))
        return 0
    except NativeRuntimeError as error:
        print(
            json.dumps(
                {
                    "error": str(error),
                    "code": error.code,
                    "ambiguous": error.ambiguous,
                    "stage": args.stage,
                }
            ),
            file=sys.stderr,
        )
        return 2
    except (ValueError, PermissionError, RuntimeError, OSError) as error:
        print(
            json.dumps(
                {"error": str(error), "stage": args.stage, "kind": type(error).__name__}
            ),
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
