"""Authorized end-to-end delivery orchestration for Conductor V2.

This is the thin, host-driven flow the existing delivery authority calls for a
``pi_durable``-backend work contract. One call drives the full chain with
exact receipts at each hop and no model involvement in any accept/decision:

    prepare_contract  (immutable candidate + contract manifest; fail-closed)
      -> NativeRuntimeClient.admit_delivery  (native task-owned roles)
      -> poll observe_delivery until terminal  (never converts absence into
         success; timeout is an explicit non-success outcome)
      -> export_candidate  (verified, content-addressed patch handoff)
      -> ship_candidate  (deterministic delivery ref in the source repo)

Each step is idempotent/replay-safe on its own; the orchestrator only threads
receipts and refuses to continue on any non-verified or ambiguous state. The
final receipt never claims delivery acceptance — GitHub publication and
contract validation remain with the existing authorities.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from operator_conductor_v2_client import NativeRuntimeClient, NativeRuntimeError
from operator_conductor_v2_prepare import prepare_contract
from operator_conductor_v2_handoff import export_candidate
from operator_conductor_v2_ship import ship_candidate


class DeliveryOrchestrationError(RuntimeError):
    """Explicit, non-success outcome. Never converted into success."""


def deliver_contract(
    contract_json: str,
    *,
    state_directory: Path,
    confirm: bool = False,
    dry_run: bool = True,
    poll_timeout_s: float = 180.0,
    poll_interval_s: float = 0.25,
) -> dict[str, Any]:
    state = Path(state_directory)
    # Step 1: immutable candidate + contract manifest (fail-closed on any
    # unsupported capability; dry-run stops here with the preview receipt).
    prepared = prepare_contract(
        contract_json, state_directory=state, confirm=confirm, dry_run=dry_run
    )
    mid, digest = prepared["id"], prepared["contractSha256"]
    if prepared.get("dry_run"):
        return {
            "stage": "prepared",
            "dry_run": True,
            "changed": False,
            "id": mid,
            "contractSha256": digest,
            "baseSha": prepared["baseSha"],
            "receipt": prepared,
        }
    if not prepared.get("changed"):
        # Idempotent re-invocation: the candidate already existed.
        pass

    # Step 2: native admission of the delivery workflow.
    client = NativeRuntimeClient(state / "runtime.sock")
    try:
        client.health()
        admission = client.admit_delivery(mid, digest)
    except NativeRuntimeError as error:
        raise DeliveryOrchestrationError(
            f"NATIVE_ADMISSION_FAILED:{error.code}"
        ) from error
    if not admission.get("taskId"):
        raise DeliveryOrchestrationError("NATIVE_ADMISSION_NOT_ACCEPTED")

    # Step 3: observe until terminal. Absence, timeout and failure are all
    # explicit non-success outcomes — never success by omission.
    deadline = time.monotonic() + poll_timeout_s
    outcome = None
    while True:
        try:
            outcome = client.observe_delivery(mid, digest)
        except NativeRuntimeError as error:
            raise DeliveryOrchestrationError(
                f"NATIVE_OBSERVATION_FAILED:{error.code}"
            ) from error
        if outcome is None:
            raise DeliveryOrchestrationError("NATIVE_DELIVERY_UNKNOWN")
        execution = outcome.get("execution")
        if execution == "terminal":
            break
        if time.monotonic() >= deadline:
            raise DeliveryOrchestrationError(f"NATIVE_DELIVERY_TIMEOUT:{execution}")
        time.sleep(poll_interval_s)
    if outcome.get("verification") != "verified":
        raise DeliveryOrchestrationError(
            f"NATIVE_VERIFICATION_NOT_VERIFIED:{outcome.get('reason')}"
        )

    # Step 4: verified, content-addressed handoff export.
    try:
        handoff = export_candidate(
            state_directory=state,
            mission_id=mid,
            contract_sha256=digest,
            confirm=confirm,
            dry_run=dry_run,
        )
    except (ValueError, PermissionError) as error:
        raise DeliveryOrchestrationError(f"HANDOFF_EXPORT_FAILED:{error}") from error
    if handoff.get("dry_run"):
        return {
            "stage": "exported",
            "dry_run": True,
            "id": mid,
            "contractSha256": digest,
            "taskId": admission.get("taskId"),
            "handoff": handoff,
        }

    # Step 5: deterministic, replay-safe ship into the source repository.
    try:
        ship = ship_candidate(
            state_directory=state,
            mission_id=mid,
            contract_sha256=digest,
            confirm=confirm,
            dry_run=dry_run,
        )
    except (ValueError, PermissionError) as error:
        raise DeliveryOrchestrationError(f"SHIP_FAILED:{error}") from error
    return {
        "stage": "shipped",
        "dry_run": False,
        "id": mid,
        "contractSha256": digest,
        "taskId": admission.get("taskId"),
        "conversationId": outcome.get("conversationId"),
        "evidence": outcome.get("evidence"),
        "handoff": {
            k: handoff.get(k)
            for k in (
                "baseSha",
                "candidateTree",
                "candidateDigest",
                "patchSha256",
                "evidenceRef",
            )
        },
        "ship": {
            k: ship.get(k) for k in ("changed", "commit", "branch", "base", "tree")
        },
        "deliveryAcceptance": False,
    }
