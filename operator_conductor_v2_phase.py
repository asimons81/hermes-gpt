"""Read-only Work Contract phase receipt verification.

A read-only phase has no Git shipment. Its authoritative result must bind
the exact contract, native task and immutable staged source, and must carry
the independent verifier's complete evidence. It does not accept a mission
or grant publication authority.
"""

import hashlib
import json
from pathlib import Path
import re

from operator_conductor_v2_prepare import _private_dir
from operator_conductor_v2_handoff import _private_read, _candidate


def verify_phase(state, record, receipt, *, mode, require_adoption=True):
    if (
        receipt.get("id") != record["id"]
        or receipt.get("contractSha256") != record["contractSha256"]
        or receipt.get("execution") != "terminal"
        or receipt.get("outcome") != "completed"
        or receipt.get("verification") != "verified"
        or receipt.get("deliveryAcceptance") is not False
        or receipt.get("abortRequested") is True
    ):
        return None
    mid, digest = record["id"], record["contractSha256"]
    manifest = json.loads(
        _private_read(_private_dir(state / "contracts") / (mid + ".json"))
    )
    canonical = manifest["canonicalContract"]
    if (
        manifest["id"] != mid
        or manifest["contractSha256"] != digest
        or hashlib.sha256(canonical.encode()).hexdigest() != digest
        or manifest["taskId"] != record["taskId"]
        or manifest["source"] != record["source"]
        or manifest["input"].get("mode", "workspace_write") != mode
    ):
        return None
    contract = json.loads(canonical)
    if (
        contract["authorization"]["class"]
        not in ({"none", "read_only"} if mode == "read_only" else {"reversible_write"})
        or contract["authorization"]["approved"] is not True
        or contract["execution"]["backend"] != "pi_durable"
    ):
        return None
    refs = receipt.get("evidence")
    if (
        not isinstance(refs, list)
        or len(refs) != 1
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", refs[0])
    ):
        return None
    ref = refs[0]
    raw = _private_read(_private_dir(state / "evidence") / (ref[7:] + ".json"))
    if hashlib.sha256(raw).hexdigest() != ref[7:]:
        return None
    proof = json.loads(raw)
    baseline = manifest.get("baseCandidateDigest")
    if (
        proof.get("schema") != "conductor.candidate-evidence/v1"
        or proof.get("id") != mid
        or proof.get("contractSha256") != digest
        or proof.get("taskId") != receipt["taskId"]
        or proof.get("baseSha") != manifest["baseSha"]
        or proof.get("mode", "workspace_write") != mode
        or proof.get("baseCandidateDigest") != baseline
        or not isinstance(proof.get("candidateDigest"), str)
        or not re.fullmatch(r"[0-9a-f]{64}", proof["candidateDigest"])
        or proof.get("accepted") is not True
        or proof.get("deliveryAcceptance") is not False
    ):
        return None
    checks = proof.get("checks")
    if (
        not isinstance(checks, list)
        or not checks
        or not all(isinstance(c, dict) and c.get("ok") is True for c in checks)
    ):
        return None
    kinds = {c["kind"] for c in checks}
    required = {
        "run_state",
        "authorization",
        "forbidden",
        "review",
        "candidate_unchanged",
    }
    if mode == "read_only":
        required.add("immutable_source")
    required.update(
        f"artifact:{i}"
        for i, a in enumerate(contract["expected_artifacts"])
        if a["must_exist"]
    )
    required.update(f"test:{i}" for i, _ in enumerate(contract["tests"]))
    from operator_conductor_v2_options import native_options

    options, _, expected_phase = native_options(contract)
    phase_result = proof.get("phaseResult")
    if expected_phase is not None:
        required.add("phase_result")
        if (
            not isinstance(phase_result, dict)
            or any(phase_result.get(k) != v for k, v in expected_phase.items())
            or phase_result.get("status") != "succeeded"
        ):
            return None
    if not required <= kinds or len(kinds) != len(checks):
        return None
    shipment = None
    source = Path(record["source"])
    if mode == "read_only":
        # Reobserve the immutable candidate; a late mutation invalidates it.
        _, actual = _candidate(_private_dir(state / "workspace" / mid), source)
        if actual != baseline or proof["candidateDigest"] != baseline:
            return None
    elif mode == "workspace_write":
        from operator_conductor_v2_ship import (
            _load_ship_receipt,
            _load_handoff,
            _ref_exists,
        )

        shipment = _load_ship_receipt(state, mid)
        if shipment is None:
            return None
        handoff, _, _ = _load_handoff(state, mid, digest)
        if (
            shipment["contractSha256"] != digest
            or shipment["evidenceRef"] != ref
            or shipment["base"] != manifest["baseSha"]
            or handoff["taskId"] != receipt["taskId"]
            or handoff["evidenceRef"] != ref
            or handoff["candidateDigest"] != proof["candidateDigest"]
            or handoff["baseSha"] != shipment["base"]
            or handoff["candidateTree"] != shipment["tree"]
            or _ref_exists(source, shipment["branch"]) != shipment["commit"]
            or _ref_exists(source, shipment["commit"] + "^{tree}") != shipment["tree"]
            or _ref_exists(source, shipment["commit"] + "^") != shipment["base"]
        ):
            return None
        if options.get("auto_adopt") and require_adoption:
            from operator_conductor_v2_adopt import verified_adoption

            if not verified_adoption(state, manifest, shipment):
                return None
        actual = handoff["candidateDigest"]
    else:
        return None
    return {
        "schema": "conductor.read-only-phase/v1"
        if mode == "read_only"
        else "conductor.shipped-phase/v1",
        "id": mid,
        "contractSha256": digest,
        "nativeTaskId": receipt["taskId"],
        "conversationId": receipt["conversationId"],
        "baseSha": manifest["baseSha"],
        "candidateDigest": actual,
        "evidenceRef": ref,
        "phaseVerified": True,
        "deliveryAcceptance": False,
        **({"shipment": shipment} if shipment else {}),
        **({"phaseResult": phase_result} if expected_phase is not None else {}),
    }


def verify_read_only_phase(state, record, receipt):
    return verify_phase(state, record, receipt, mode="read_only")


def verify_shipped_phase(state, record, receipt, *, require_adoption=True):
    return verify_phase(
        state,
        record,
        receipt,
        mode="workspace_write",
        require_adoption=require_adoption,
    )
