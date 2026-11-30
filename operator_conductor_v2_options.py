"""Bounded native dispatch context, without legacy execution selectors."""

import json
import math


def native_options(contract):
    options = (contract.get("execution") or {}).get("options") or {}
    if not options:
        return {}, None, None
    allowed = {
        "schema",
        "run_id",
        "action_id",
        "intent",
        "role",
        "affinity_key",
        "resume",
        "attempt_seq",
        "timeout",
        "context",
        "prompt",
        "action_payload",
        "session_binding",
        "auto_ship",
        "auto_adopt",
        "memory_write",
    }
    if (
        not isinstance(options, dict)
        or set(options) - allowed
        or options.get("schema") != "conductor.pi-durable-options/v1"
    ):
        raise PermissionError("Unsupported native execution options")
    if len(json.dumps(options, ensure_ascii=False).encode()) > 64000:
        raise ValueError("Native options exceed bound")
    for name in (
        "run_id",
        "action_id",
        "intent",
        "role",
        "affinity_key",
        "context",
        "prompt",
    ):
        if name in options and (
            not isinstance(options[name], str) or len(options[name]) > 64000
        ):
            raise ValueError("Invalid native text option")
    for name in ("run_id", "action_id"):
        if not options.get(name) or len(options[name]) > 128:
            raise ValueError("Native phase identity required")
    if "attempt_seq" in options and (
        type(options["attempt_seq"]) is not int or options["attempt_seq"] < 1
    ):
        raise ValueError("Invalid attempt sequence")
    if "auto_ship" in options and type(options["auto_ship"]) is not bool:
        raise ValueError("Invalid local shipment option")
    if (
        options.get("auto_ship")
        and contract["authorization"]["class"] != "reversible_write"
    ):
        raise PermissionError("Local shipment requires reversible-write authority")
    if "auto_adopt" in options and (
        type(options["auto_adopt"]) is not bool
        or (options["auto_adopt"] and not options.get("auto_ship"))
    ):
        raise PermissionError("Managed adoption requires local shipment authority")
    if "memory_write" in options and type(options["memory_write"]) is not bool:
        raise ValueError("Invalid project memory option")
    if options.get("memory_write") and (
        contract["authorization"]["class"] != "reversible_write"
        or contract["authorization"]["approved"] is not True
        or any(a["action"] in {"write_outside_workspace", "file_write", "config_write", "file_deletion"}
               for a in contract["forbidden_actions"])
    ):
        raise PermissionError("Project memory mutation requires explicit approved authority without a conflicting forbidden action")
    if "resume" in options and type(options["resume"]) is not bool:
        raise ValueError("Invalid native resume option")
    # Prior external sessions are not native durable task state. Never claim
    # to resume them; same-attempt recovery is handled by the native harness.
    if options.get("resume"):
        raise PermissionError(
            "Cross-attempt external session resume requires migration evidence"
        )
    session = options.get("session_binding", {})
    if not isinstance(session, dict):
        raise ValueError("Invalid session binding")
    if session.get("resume"):
        raise PermissionError("External session resume unsupported")
    timeout = options.get("timeout")
    if timeout is not None:
        if (
            type(timeout) not in (int, float)
            or not math.isfinite(timeout)
            or not 1 <= timeout <= 86400
        ):
            raise ValueError("Native timeout out of range")
        timeout = int(timeout * 1000)
    payload = options.get("action_payload", {})
    allowed_payload = {
        "phase_result_required",
        "phase_id",
        "evidence_expectations",
        "unit_key",
        "session_affinity_key",
        "autonomous_questions",
        "completion_locked",
        "maintenance",
    }
    if not isinstance(payload, dict) or set(payload) - allowed_payload:
        raise PermissionError("Unsupported native action context")
    for name in ("phase_result_required", "completion_locked"):
        if name in payload and type(payload[name]) is not bool:
            raise ValueError("Invalid native phase control")
    phase = None
    if payload.get("phase_result_required"):
        phase_id = payload.get("phase_id")
        if not isinstance(phase_id, str) or not phase_id or len(phase_id) > 128:
            raise ValueError("Required phase result lacks phase identity")
        phase = {
            "run_id": options["run_id"],
            "action_id": options["action_id"],
            "attempt_id": contract["task_id"],
            "phase_id": phase_id,
        }
    return options, timeout, phase
