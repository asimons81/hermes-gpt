"""Outcome / Work Contracts for hermes-gpt v0.6 (M1).

Implements the approved Work Contracts design (v0.6 M1,
feat/m1-work-contracts): structured work orders whose objective, assigned
agent/profile, allowed scope, forbidden actions, expected artifacts, tests, review
requirements, and completion criteria are declared up front, and whose completion is
verified against **observed** Mission Control state (run/outcome/artifacts) rather
than a worker's claim (success criterion S2, risk R4).

The surface is the ``hermes_contract_*`` tool group:

- ``hermes_contract_define``   — read-only, pure: validate + canonicalize a contract
  document (``hermes.work-contract/v1``) and return its canonical form + sha256.
- ``hermes_contract_dispatch`` — workspace level, dry-run-first: submit a contract as
  a fleet work order (reuses ``operator_fleet`` authority, live peer verification,
  dry-run/confirm gates).
- ``hermes_contract_validate`` — read-only by default; may run allowlisted tests when
  operator policy grants workspace + direct. Returns a deterministic verdict
  (``SATISFIED`` / ``NOT_SATISFIED`` / ``INCONCLUSIVE`` / ``INVALID_CONTRACT``) against
  observed Mission Control state, never the worker's self-report.
- ``hermes_contract_status``   — read-only: link a contract to its observed run state.

Design invariants enforced here (D1-D11, §9):

- Observed-only evidence (D4): the validator reads kanban ``task_runs``, async
  delegations, on-disk artifacts, and the audit trail. A worker-supplied
  ``result``/``completion_bundle`` is never accepted as proof.
- Fail-closed verdicts (D7): any required check that cannot be positively verified
  yields ``NOT_SATISFIED`` or ``INCONCLUSIVE``; a missing observed run is
  ``INCONCLUSIVE``, never ``SATISFIED``.
- Tests only through the workspace allowlist (D6): ``hermes_workspace_run_test``,
  ``shell=False``, bounded timeout, workdir under allowed paths; test execution
  individually gated at workspace + direct.
- Forbidden actions are detected, not prevented (D5/NG-WC4): the validator scans the
  audit trail (and artifact set) for forbidden-action signals.
- Redaction by class (D8): objective appears only as ``{prompt_len, prompt_sha256}``;
  forbidden-action labels are class-level; artifact paths are basenames on surfaces;
  validation evidence is summary-based.
- Every contract call is audited (D9) with ``contract_sha256`` + ``task_id``.
- No new persistent store (D10): contracts are declarative JSON documents; the
  validator reads existing Mission Control sources.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import operator_policy as op
import operator_fleet as op_fleet
import operator_mission as mission
import operator_workspace as op_workspace
import operator_runners as op_runners
import operator_skill_resolution as skill_resolution

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

SCHEMA_VERSION = "0.6-wc.1"
CONTRACT_SCHEMA = "hermes.work-contract/v1"

# Fleet regexes reused for identity fields.
_AGENT_RE = op_fleet._AGENT_RE
_PROFILE_RE = op_fleet._PROFILE_RE
_TASK_ID_RE = op_fleet._TASK_ID_RE

_FORBIDDEN_CLASSES = frozenset({"LOW", "MED", "HIGH"})
_AUTH_CLASSES = op_fleet._AUTH_CLASSES

_MAX_OBJECTIVE_BYTES = 8_000
_MAX_ARTIFACTS = 32
_MAX_TESTS = 16
_MAX_FORBIDDEN_ACTIONS = 32
_MAX_SCOPE_WORKSPACES = 8
_MAX_SCOPE_PROFILES = 16
_MAX_REVIEW_EVIDENCE_SCAN = 500
_MAX_CAPABILITY_SKILLS = 32
_MAX_SKILL_NAME = 128
MAX_ARTIFACT_HASH_BYTES = 8 * 1024 * 1024

_VERDICT_SATISFIED = "SATISFIED"
_VERDICT_NOT_SATISFIED = "NOT_SATISFIED"
_VERDICT_INCONCLUSIVE = "INCONCLUSIVE"
_VERDICT_INVALID = "INVALID_CONTRACT"

_CHECK_KINDS = ("run_state", "artifacts", "tests", "review", "forbidden", "authorization")


def _default_hermes_root() -> Path | None:
    """Return the default Hermes data root (mirrors operator_mission)."""
    env_home = os.environ.get("HERMES_HOME")
    if env_home:
        normalized = op.normalize_hermes_data_root(Path(env_home).expanduser())
        if normalized is not None:
            return normalized
    for cand in [
        Path.home() / "AppData" / "Local" / "hermes",
        Path.home() / ".hermes",
    ]:
        try:
            if cand.is_dir():
                return cand
        except OSError:
            continue
    return Path.home() / ".hermes"


def _resolve_root(hermes_root: Path | None) -> Path:
    return hermes_root or _default_hermes_root() or Path.home() / ".hermes"


# ---------------------------------------------------------------------------
# Error / envelope helpers
# ---------------------------------------------------------------------------


def _contract_error(
    *,
    code: str,
    safe_message: str,
    suggested_action: str,
    trace_id: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    env = op.make_error_envelope(
        layer="operator",
        code=code,
        safe_message=safe_message,
        suggested_action=suggested_action,
        trace_id=trace_id,
        extra=extra,
    )
    env["schema_version"] = SCHEMA_VERSION
    return env


def _prompt_meta(text: str | None) -> dict[str, Any]:
    """Return ``{prompt_len, prompt_sha256}`` for a contract objective."""
    if text is None:
        return {"prompt_len": 0, "prompt_sha256": ""}
    data = text.encode("utf-8", errors="replace")
    return {
        "prompt_len": len(data),
        "prompt_sha256": hashlib.sha256(data).hexdigest(),
    }


def _truncate(text: str | None, limit: int = 500) -> str:
    if not text:
        return ""
    text = str(text)
    if len(text) <= limit:
        return text
    return text[:limit] + "…[truncated]"


def _audit_call(
    *,
    tool: str,
    dry_run: bool,
    success: bool,
    changed: bool,
    summary: str,
    contract_sha256: str = "",
    task_id: str = "",
    extra: dict[str, Any] | None = None,
) -> None:
    """Record a contract call in the operator audit log (D9).

    Never includes the objective text; only ``contract_sha256`` + ``task_id``.
    """
    policy = op.OperatorPolicy()
    try:
        op.audit_record(
            tool=tool,
            level=policy.level or "read_only",
            apply_mode=policy.apply_mode,
            dry_run=bool(dry_run),
            success=bool(success),
            changed=bool(changed),
            summary=_truncate(summary, 500),
            extra={
                "contract_sha256": contract_sha256,
                "task_id": task_id,
                **(extra or {}),
            },
        )
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Canonicalization (design §6)
# ---------------------------------------------------------------------------


def _clean_text(value: Any, *, field: str, maximum: int, required: bool = True) -> str:
    """Bound + strip a text field (mirrors operator_fleet._clean_text)."""
    return op_fleet._clean_text(value, field=field, maximum=maximum, required=required)


def _string_list(value: Any, *, field: str) -> list[str]:
    return op_fleet._string_list(value, field=field)


def _workspace_list(value: Any) -> list[Path]:
    """Validate allowed_scope.workspaces: absolute, non-denied paths."""
    if not isinstance(value, list) or not value or len(value) > _MAX_SCOPE_WORKSPACES:
        raise ValueError("allowed_scope.workspaces must be a non-empty list (<= 8)")
    workspaces: list[Path] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("workspace must be a non-empty path string")
        p = op._normalize_path(item)
        if op.is_denied_path(p):
            raise PermissionError(f"workspace {item!r} is denied by the secret-path policy")
        if not p.is_absolute():
            raise ValueError(f"workspace {item!r} must be an absolute path")
        workspaces.append(p)
    return workspaces


def _profile_list(value: Any) -> list[str]:
    if not isinstance(value, list) or not value or len(value) > _MAX_SCOPE_PROFILES:
        raise ValueError("allowed_scope.profiles must be a non-empty list (<= 16)")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ValueError("profile must be a string")
        out.append(op.validate_profile_name(item))
    return out


def _capability_requirement(value: Any) -> dict[str, Any] | None:
    """Normalize the optional logical profile capability carried to dispatch."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("capability_req must be an object")
    profile = op.validate_profile_name(
        _clean_text(value.get("profile"), field="capability_req.profile", maximum=64)
    )
    skills = value.get("skills") or []
    if not isinstance(skills, list) or len(skills) > _MAX_CAPABILITY_SKILLS:
        raise ValueError(
            f"capability_req.skills must be a list (<= {_MAX_CAPABILITY_SKILLS})"
        )
    normalized: list[str] = []
    for item in skills:
        name = _clean_text(item, field="capability skill", maximum=_MAX_SKILL_NAME)
        if name in normalized:
            raise ValueError(f"duplicate capability skill {name!r}")
        normalized.append(name)
    return {"profile": profile, "skills": normalized}


def _forbidden_list(value: Any) -> list[dict[str, Any]]:
    """Normalize forbidden_actions to ``{action, reason, class}`` (LOW/MED/HIGH)."""
    if not isinstance(value, list) or len(value) > _MAX_FORBIDDEN_ACTIONS:
        raise ValueError(f"forbidden_actions must be a list (<= {_MAX_FORBIDDEN_ACTIONS})")
    out: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("forbidden action must be an object")
        action = _clean_text(item.get("action"), field="forbidden action", maximum=128)
        reason = _clean_text(item.get("reason", ""), field="forbidden reason", maximum=500, required=False)
        klass = str(item.get("class", "HIGH")).upper()
        if klass not in _FORBIDDEN_CLASSES:
            raise ValueError(f"forbidden action class must be one of {sorted(_FORBIDDEN_CLASSES)}")
        out.append({"action": action, "reason": reason, "class": klass})
    return out


def _resolve_artifact_paths(path: str, workspaces: list[Path]) -> list[Path]:
    """Resolve a (possibly relative) artifact path against every workspace.

    No ``..`` escaping: the resolved path must remain under its workspace.
    """
    if not isinstance(path, str) or not path.strip():
        raise ValueError("artifact path must be a non-empty string")
    resolved: list[Path] = []
    for ws in workspaces:
        p = Path(path)
        if not p.is_absolute():
            p = ws / p
        r = p.resolve()
        if op.is_denied_path(r):
            raise PermissionError(f"artifact path {path!r} is denied by the secret-path policy")
        if not op.path_under_allowed(r, [ws]):
            raise ValueError(f"artifact path {path!r} escapes its workspace")
        resolved.append(r)
    return resolved


def artifact_constraints(item: dict[str, Any], min_bytes: int) -> dict[str, Any]:
    """Optional deterministic acceptance checks; absent fields preserve old hashes."""
    out: dict[str, Any] = {}
    if "max_bytes" in item:
        maximum = item["max_bytes"]
        if isinstance(maximum, bool) or not isinstance(maximum, int) or not min_bytes <= maximum <= 2**63 - 1:
            raise ValueError("max_bytes must be an integer >= min_bytes and <= 2**63-1")
        out["max_bytes"] = maximum
    if "sha256" in item:
        digest = item["sha256"]
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("artifact sha256 must be lowercase SHA-256")
        out["sha256"] = digest
    if "forbid_null_fields" in item:
        fields = item["forbid_null_fields"]
        if (
            not isinstance(fields, list)
            or not fields
            or any(
                not isinstance(f, str) or not f.strip() or len(f) > 200
                for f in fields
            )
        ):
            raise ValueError(
                "forbid_null_fields must be a non-empty list of non-empty strings"
            )
        out["forbid_null_fields"] = fields
    return out


def _artifact_list(value: Any, workspaces: list[Path]) -> list[dict[str, Any]]:
    if not isinstance(value, list) or len(value) > _MAX_ARTIFACTS:
        raise ValueError(f"expected_artifacts must be a list (<= {_MAX_ARTIFACTS})")
    out: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("expected artifact must be an object")
        path = _clean_text(item.get("path"), field="artifact path", maximum=1000)
        _resolve_artifact_paths(path, workspaces)  # validates no escape / no denied
        must_exist = bool(item.get("must_exist", True))
        min_bytes = int(item.get("min_bytes", 0))
        if min_bytes < 0:
            raise ValueError("min_bytes must be >= 0")
        out.append({"path": path, "must_exist": must_exist, "min_bytes": min_bytes,
                    **artifact_constraints(item, min_bytes)})
    return out


def _test_list(value: Any) -> list[dict[str, Any]]:
    """Validate tests against the workspace allowlist (D6)."""
    if not isinstance(value, list) or len(value) > _MAX_TESTS:
        raise ValueError(f"tests must be a list (<= {_MAX_TESTS})")
    out: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("test must be an object")
        name = _clean_text(item.get("name"), field="test name", maximum=200)
        command = _clean_text(item.get("command"), field="test command", maximum=1000)
        try:
            argv = op_workspace._split_command_argv(command)
        except ValueError as exc:
            raise ValueError(f"test command is not parseable: {exc}") from exc
        allowed, reason = op_workspace._is_allowed_test_command(argv)
        if not allowed:
            raise ValueError(f"test {name!r} is not in the allowlist: {reason}")
        workdir = _clean_text(item.get("workdir", ""), field="test workdir", maximum=1000, required=False)
        out.append({"name": name, "command": command, "workdir": workdir})
    return out


def _review_requirements(value: Any) -> dict[str, Any]:
    if value is None:
        return {"required": False, "reviewer": "", "evidence": "", "approval_required": False}
    if not isinstance(value, dict):
        raise ValueError("review_requirements must be an object")
    required = bool(value.get("required", False))
    reviewer = _clean_text(value.get("reviewer", ""), field="reviewer", maximum=128, required=False)
    evidence = _clean_text(value.get("evidence", ""), field="review evidence", maximum=500, required=False)
    approval_required = bool(value.get("approval_required", required))
    return {
        "required": required,
        "reviewer": reviewer,
        "evidence": evidence,
        "approval_required": approval_required,
    }


def _completion_criteria(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("completion_criteria must be an object")
    run_state = value.get("run_state")
    if not isinstance(run_state, dict):
        raise ValueError("completion_criteria.run_state must be an object")
    outcome_ok = run_state.get("outcome_ok")
    if not isinstance(outcome_ok, list) or not outcome_ok or any(not isinstance(x, str) for x in outcome_ok):
        raise ValueError("completion_criteria.run_state.outcome_ok must be a non-empty string list")
    terminal = bool(run_state.get("terminal", True))
    return {
        "run_state": {"terminal": terminal, "outcome_ok": [str(x) for x in outcome_ok]},
        "artifacts_present": bool(value.get("artifacts_present", True)),
        "tests_pass": bool(value.get("tests_pass", False)),
        "review_satisfied": bool(value.get("review_satisfied", False)),
        "no_forbidden_actions": bool(value.get("no_forbidden_actions", True)),
    }


def _canonical_contract(raw: Any) -> tuple[str, dict[str, Any]]:
    """Validate + canonicalize a contract document.

    Returns ``(canonical_json, contract_dict)``. Raises ValueError /
    PermissionError on schema, scope, or authorization violations.
    """
    if not isinstance(raw, dict):
        raise ValueError("contract must be a JSON object")
    if raw.get("schema") != CONTRACT_SCHEMA:
        raise ValueError(f"contract schema must be {CONTRACT_SCHEMA!r}")

    task_id = _clean_text(raw.get("task_id"), field="task_id", maximum=128)
    if not _TASK_ID_RE.fullmatch(task_id):
        raise ValueError("task_id has an invalid format")
    assigned_agent = _clean_text(raw.get("assigned_agent"), field="assigned_agent", maximum=64)
    if not _AGENT_RE.fullmatch(assigned_agent):
        raise ValueError("assigned_agent is invalid (must be a fleet peer name)")
    assigned_profile = _clean_text(raw.get("assigned_profile"), field="assigned_profile", maximum=64)
    if not _PROFILE_RE.fullmatch(assigned_profile):
        raise ValueError("assigned_profile is invalid")
    capability_req = _capability_requirement(raw.get("capability_req"))
    if capability_req is not None and capability_req["profile"] != assigned_profile:
        raise ValueError("capability_req.profile must match assigned_profile")
    objective = _clean_text(raw.get("objective"), field="objective", maximum=_MAX_OBJECTIVE_BYTES)

    scope = raw.get("allowed_scope")
    if not isinstance(scope, dict):
        raise ValueError("allowed_scope must be an object")
    workspaces = _workspace_list(scope.get("workspaces"))
    profiles = _profile_list(scope.get("profiles"))

    forbidden = _forbidden_list(raw.get("forbidden_actions") or [])
    artifacts = _artifact_list(raw.get("expected_artifacts") or [], workspaces)
    tests = _test_list(raw.get("tests") or [])
    review = _review_requirements(raw.get("review_requirements"))
    criteria = _completion_criteria(raw.get("completion_criteria"))

    # Authorization is the fleet authorization metadata (class/approved/approved_by).
    auth_value = raw.get("authorization")
    if auth_value is None and isinstance(raw.get("completion_criteria"), dict):
        auth_value = raw["completion_criteria"].get("authorization")
    authorization = op_fleet._authorization(auth_value)
    execution = op_runners.normalize_execution(raw.get("execution"))

    contract: dict[str, Any] = {
        "schema": CONTRACT_SCHEMA,
        "task_id": task_id,
        "assigned_agent": assigned_agent,
        "assigned_profile": assigned_profile,
        "objective": objective,
        "allowed_scope": {
            "workspaces": [str(w) for w in workspaces],
            "profiles": profiles,
        },
        "forbidden_actions": forbidden,
        "expected_artifacts": artifacts,
        "tests": tests,
        "review_requirements": review,
        "completion_criteria": criteria,
        "inputs": _string_list(raw.get("inputs") or [], field="inputs"),
        "constraints": _string_list(raw.get("constraints") or [], field="constraints"),
        "authorization": authorization,
    }
    if capability_req is not None:
        contract["capability_req"] = capability_req
    # Backward compatibility: omit the default fleet selector from canonical
    # contracts unless the caller explicitly supplied an execution block. This
    # preserves hashes for pre-runner work contracts.
    if execution is not None:
        contract["execution"] = execution
    canonical = json.dumps(contract, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return canonical, contract


def _json_sha256(value: Any) -> str:
    canonical = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _contract_sha256(canonical_json: str) -> str:
    return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()


def _parse_contract(contract_json: str) -> tuple[str, dict[str, Any], str]:
    """Parse + canonicalize a contract JSON string.

    Returns ``(canonical_json, contract, contract_sha256)``.
    """
    if not isinstance(contract_json, str) or not contract_json.strip():
        raise ValueError("contract_json is required")
    try:
        raw = json.loads(contract_json)
    except json.JSONDecodeError as exc:
        raise ValueError(f"contract_json is not valid JSON: {exc}") from exc
    canonical, contract = _canonical_contract(raw)
    return canonical, contract, _contract_sha256(canonical)


VALIDATION_MANIFEST_SCHEMA = "hermes.contract-validation-manifest/v2"


def _validation_manifest(contract: dict[str, Any], contract_sha256: str) -> dict[str, Any]:
    """Return the prompt-free subset required by the observed-state validator.

    The objective, inputs, constraints, and backend request/response bodies are
    intentionally excluded.  The returned values are sufficient to run the
    exact same validation algorithm as ``hermes_contract_validate``.
    """
    context = {
        "task_id": contract["task_id"],
        "assigned_agent": contract["assigned_agent"],
        "assigned_profile": contract["assigned_profile"],
        "allowed_scope": contract["allowed_scope"],
        "forbidden_actions": [
            {"action": item["action"], "class": item["class"]}
            for item in contract["forbidden_actions"]
        ],
        "expected_artifacts": contract["expected_artifacts"],
        "tests": contract["tests"],
        "review_requirements": {
            key: value
            for key, value in contract["review_requirements"].items()
            if key != "evidence"
        },
        "completion_criteria": contract["completion_criteria"],
        "authorization": contract["authorization"],
    }
    context["execution"] = None
    if isinstance(contract.get("execution"), dict):
        # Validation needs the canonical backend selector to distinguish local,
        # explicit Fabric, and auto-routed execution. Backend-specific options
        # are dispatch inputs and are deliberately not durable validation data.
        context["execution"] = {"backend": contract["execution"]["backend"]}
    encoded = json.dumps(context, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    # Durable validation context must never contain a token which our normal
    # output policy would redact.  Reject instead of silently persisting a
    # lossy manifest that could later validate different authority.
    if op.redact_output(encoded) != encoded:
        raise PermissionError("validation manifest contains secret-like durable values")
    return {
        "schema": VALIDATION_MANIFEST_SCHEMA,
        "contract_sha256": contract_sha256,
        "context_sha256": hashlib.sha256(encoded.encode("utf-8")).hexdigest(),
        "context": context,
    }


def _contract_from_validation_manifest(manifest: dict[str, Any]) -> tuple[dict[str, Any], str]:
    if not isinstance(manifest, dict) or manifest.get("schema") != VALIDATION_MANIFEST_SCHEMA:
        raise ValueError("validation manifest schema is invalid")
    sha = str(manifest.get("contract_sha256") or "")
    context_sha = str(manifest.get("context_sha256") or "")
    context = manifest.get("context")
    if not re.fullmatch(r"[0-9a-f]{64}", sha) or not re.fullmatch(r"[0-9a-f]{64}", context_sha):
        raise ValueError("validation manifest digest is invalid")
    if not isinstance(context, dict):
        raise ValueError("validation manifest context is invalid")
    encoded = json.dumps(context, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if hashlib.sha256(encoded.encode("utf-8")).hexdigest() != context_sha:
        raise ValueError("validation manifest context digest mismatch")
    if op.redact_output(encoded) != encoded:
        raise PermissionError("validation manifest contains secret-like durable values")
    required = {
        "task_id", "assigned_agent", "assigned_profile", "allowed_scope",
        "forbidden_actions", "expected_artifacts", "tests", "review_requirements",
        "completion_criteria", "authorization", "execution",
    }
    if set(context) != required:
        raise ValueError("validation manifest context fields are invalid")
    contract = dict(context)
    execution = context["execution"]
    if execution is None:
        contract.pop("execution")
    elif (
        not isinstance(execution, dict)
        or set(execution) != {"backend"}
        or not isinstance(execution.get("backend"), str)
    ):
        raise ValueError("validation manifest execution selector is invalid")
    else:
        normalized_execution = op_runners.normalize_execution({
            "backend": execution["backend"],
            "options": {},
        })
        if normalized_execution is None:
            raise ValueError("validation manifest execution selector is invalid")
        contract["execution"] = normalized_execution
    contract.update({"schema": CONTRACT_SCHEMA, "objective": "", "inputs": [], "constraints": []})
    return contract, sha


def _validate_manifest_impl(
    manifest: dict[str, Any],
    runner: Callable[..., tuple[int, str, str]] | None,
    hermes_root: Path,
) -> dict[str, Any]:
    contract, sha = _contract_from_validation_manifest(manifest)
    return _validate_impl(contract, sha, runner, hermes_root)


# ---------------------------------------------------------------------------
# Surface redaction (D8)
# ---------------------------------------------------------------------------


def _surface_contract(contract: dict[str, Any]) -> dict[str, Any]:
    """Redact a canonical contract for surfaces.

    - objective -> ``{prompt_len, prompt_sha256}``
    - forbidden actions -> ``{action, class}`` (+ redacted reason)
    - artifacts -> basename + must_exist + min_bytes
    """
    surf = dict(contract)
    surf["objective"] = _prompt_meta(contract.get("objective"))
    surf["forbidden_actions"] = [
        {
            "action": fa["action"],
            "class": fa["class"],
            "reason": op.redact_output(fa.get("reason", "")),
        }
        for fa in contract.get("forbidden_actions", [])
    ]
    surf["expected_artifacts"] = [
        {
            "basename": Path(a["path"]).name,
            "path": a["path"],
            "must_exist": a["must_exist"],
            "min_bytes": a["min_bytes"],
            **{key: a[key] for key in ("max_bytes", "sha256", "forbid_null_fields") if key in a},
        }
        for a in contract.get("expected_artifacts", [])
    ]
    if isinstance(contract.get("execution"), dict):
        options = contract["execution"].get("options") or {}
        surf["execution"] = {
            "backend": contract["execution"].get("backend"),
            "option_keys": sorted(str(k) for k in options.keys()),
        }
    return surf


# ---------------------------------------------------------------------------
# Observed state helpers (validator evidence, D4)
# ---------------------------------------------------------------------------


def _observed_kanban_runs(task_id: str, hermes_root: Path) -> list[dict[str, Any]]:
    warnings: list[str] = []
    try:
        runs = mission._kanban_runs_for(hermes_root, warnings)
    except Exception:
        return []
    return [
        {
            "task_id": r.get("task_id"),
            "board": r.get("board"),
            "assignee": r.get("assignee"),
            "status": r.get("status"),
            "outcome": r.get("outcome"),
            "error": r.get("error"),
            "started_at": r.get("started_at"),
            "ended_at": r.get("ended_at"),
        }
        for r in runs
        if r.get("task_id") == task_id
    ]


def _observed_delegations(task_id: str, hermes_root: Path) -> list[dict[str, Any]]:
    warnings: list[str] = []
    out: list[dict[str, Any]] = []
    for profile in op.list_existing_profiles(hermes_root):
        try:
            home = op.resolve_profile_home(profile, hermes_root)
            for d in mission._async_delegations_for(home, warnings, profile):
                if d.get("delegation_id") == task_id:
                    out.append(
                        {
                            "delegation_id": d.get("delegation_id"),
                            "state": d.get("state"),
                            "dispatched_at": d.get("dispatched_at"),
                            "completed_at": d.get("completed_at"),
                            "scope": d.get("scope"),
                        }
                    )
        except Exception:
            continue
    return out


def _observed_runs(task_id: str, hermes_root: Path) -> list[dict[str, Any]]:
    """All observed run/outcome records for a task id.

    Existing Mission Control sources remain authoritative for legacy/fleet work;
    pluggable runner jobs contribute their own bounded durable state.
    D2 (2026-11-17): seed any per-dispatch spool root from the delegations DB
    BEFORE fan-out so dedicated-lane tasks are observed on their own lane.
    """
    _seed_runner_task_root(task_id, hermes_root)
    return (
        _observed_kanban_runs(task_id, hermes_root)
        + _observed_delegations(task_id, hermes_root)
        + op_runners.observed_runs(task_id, hermes_root=hermes_root)
    )


def _seed_runner_task_root(task_id: str, hermes_root: Path) -> None:
    """D2 (2026-11-17): before observing a task, seed the hermes_agent runner
    backend with the per-dispatch spool root recorded in the delegations DB.

    Contract validation runs from the prompt-free validation manifest, which
    deliberately strips ``execution.options`` — so the only durable record of
    which dedicated lane (e.g. conductor maestro fastlane) served a dispatch
    is the delegation row's ``backend_ref_json``. Without this lookup,
    validating a fastlane task observes the process-global env spool and
    dead-ends at UNVERIFIED (fail-closed) even though the lane holds a
    terminal, satisfied result. Seeding is best-effort: no row, no root, or
    backend absent all keep the legacy env-root observation path.
    """
    try:
        import operator_delegations as op_delegations

        path = op_delegations._db_path(hermes_root)
        if not path.is_file():
            return
        with op_delegations._connect(path, write=False) as db:
            row = db.execute(
                "SELECT task_id, backend_ref_json FROM delegations WHERE task_id=? ORDER BY updated_at DESC LIMIT 1",
                (task_id,),
            ).fetchone()
        if not row:
            return
        stored = {"task_id": row[0], "backend_ref_json": row[1]}
        op_delegations._seed_backend_task_roots(stored)
    except Exception:
        return


def _observed_audit(
    hermes_root: Path,
    limit: int = _MAX_REVIEW_EVIDENCE_SCAN,
) -> list[dict[str, Any]]:
    """Read audit evidence only from the selected Hermes root.

    ``limit=0`` streams every record with no tail eviction so a flood of
    benign same-task records cannot hide an earlier forbidden action.
    """
    log_path = _resolve_root(hermes_root) / "logs" / "hermes_gpt_operator_audit.jsonl"
    records: list[dict[str, Any]] = []
    try:
        with log_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(record, dict):
                    records.append(record)
    except OSError:
        return []
    if limit <= 0:
        return records
    return records[-limit:]


# ---------------------------------------------------------------------------
# Validator checks (design §7.2)
# ---------------------------------------------------------------------------


def _check_run_state(contract: dict[str, Any], hermes_root: Path, contract_sha256: str = "") -> dict[str, Any]:
    task_id = contract["task_id"]
    outcome_ok = set(contract["completion_criteria"]["run_state"]["outcome_ok"])
    if (contract.get("execution") or {}).get("backend")=="pi_durable":
        try:
            native=op_runners.get_backend("pi_durable").observed_runs(task_id,hermes_root=hermes_root)
        except Exception:
            native=[]
        native=[r for r in native if r.get("contract_sha256")==contract_sha256 and r.get("scope")=="runner:pi_durable"]
        if any(r.get("status") in {"failed","cancelled"} for r in native):
            return {"kind":"run_state","status":"FAIL","detail":"native execution failed or was cancelled"}
        if any(r.get("status")=="completed" and r.get("read_only_phase",{}).get("phaseVerified") is True for r in native if isinstance(r.get("read_only_phase"),dict)):
            return {"kind":"run_state","status":"PASS","detail":"exact native read-only phase verified"}
        # Explicit native contracts cannot be accepted by an unrelated legacy run
        # or by a verified but not shipped candidate: publication fence. The
        # authoritative observation surfaces "succeeded" only when the durable
        # ship receipt exists AND the live delivery ref resolves to its exact
        # commit; anything else is a fail-closed unverified state.
        if any(r.get("status")=="succeeded" and r.get("shipped") is True for r in native):
            return {"kind":"run_state","status":"PASS","detail":"authoritative native shipment verified (receipt and delivery ref)"}
        return {"kind":"run_state","status":"UNVERIFIED","detail":"authoritative native shipment receipt required"}
    runs = _observed_runs(task_id, hermes_root)
    if not runs:
        return {
            "kind": "run_state",
            "status": "UNVERIFIED",
            "detail": f"no observed run/outcome for task_id {task_id}",
        }
    # Retries produce multiple records for a task. Select the latest observed
    # record by stable keys rather than relying on SQLite/list traversal order.
    # A newer retry is authoritative; an older successful attempt cannot mask a
    # currently-running or failed retry.
    def run_sort_key(run: dict[str, Any]) -> tuple[str, str, str, str, str, str]:
        return (
            str(run.get("started_at") or run.get("dispatched_at") or ""),
            str(run.get("ended_at") or run.get("completed_at") or ""),
            str(run.get("status") or ""),
            str(run.get("outcome") or run.get("state") or ""),
            str(run.get("board") or run.get("scope") or ""),
            str(run.get("error") or ""),
        )

    primary = max(runs, key=run_sort_key)
    status = str(primary.get("status") or "")
    outcome = str(primary.get("outcome") or primary.get("state") or "")
    error = primary.get("error")
    source = primary.get("board") or primary.get("scope") or "observed"
    if error:
        return {
            "kind": "run_state",
            "status": "FAIL",
            "detail": f"observed {source} run errored: {_truncate(str(error), 200)}",
        }
    if outcome:
        outcome_passes = outcome in outcome_ok
    else:
        outcome_passes = status in outcome_ok
    if outcome_passes:
        return {
            "kind": "run_state",
            "status": "PASS",
            "detail": f"observed {source} status={status} outcome={outcome}",
        }
    return {
        "kind": "run_state",
        "status": "FAIL",
        "detail": f"observed {source} status={status} outcome={outcome} not in outcome_ok",
    }


def _admitted_artifact_evidence(
    contract: dict[str, Any],
    contract_sha256: str,
    hermes_root: Path,
) -> list[dict[str, Any]]:
    """Read coordinator-verified remote artifact metadata from capable runners.

    This is intentionally metadata-only. Active remote content remains in the
    Fabric admission store and is never copied into the Work Contract workspace
    merely to make the artifact check pass.
    """
    task_id = str(contract.get("task_id") or "")
    try:
        backend = op_runners.get_backend("fabric")
    except LookupError:
        return []
    observer = getattr(backend, "observed_artifacts", None)
    if not callable(observer):
        return []
    try:
        value = observer(
            task_id,
            contract_sha256=contract_sha256,
            hermes_root=hermes_root,
        )
    except (OSError, RuntimeError, TypeError, ValueError):
        return []
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _null_field_violations(path: Path, art: dict[str, Any]) -> list[str]:
    """Fields a contract forbids to be null that the artifact reports null.

    Returns the violating field names (empty = no violation / constraint
    absent). The artifact must be readable JSON containing an object at the
    root; anything else is unverifiable under the constraint, which fails
    closed via a synthetic violation naming the whole document.
    """
    forbidden = art.get("forbid_null_fields")
    if not forbidden:
        return []
    try:
        with path.open("rb") as fh:
            payload = json.load(fh)
    except (OSError, ValueError):
        return ["<document>"]
    if not isinstance(payload, dict):
        return ["<document>"]
    return [
        name
        for name in forbidden
        if payload.get(name) is None
    ]


def _artifact_identity(s: os.stat_result, *, cross_api: bool = False) -> tuple[int, int, int, int, int]:
    # CPython on Windows can expose creation time through stat() and change
    # time through fstat(). Compare birth time across those APIs when available;
    # retain ctime for observations made through the same API.
    timestamp = (getattr(s, "st_birthtime_ns", 0)
                 if cross_api and sys.platform == "win32" else s.st_ctime_ns)
    return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, timestamp)


def _artifact_hash(path: Path, *, min_bytes: int = 0, max_bytes: int | None = None) -> str:
    """Bounded observed hash; reject nonfiles, sharing failures and changing bytes."""
    def observe():
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_ARTIFACT_HASH_BYTES:
                raise OSError("artifact cannot be hashed within the verification limit")
            if before.st_size < min_bytes or (max_bytes is not None and before.st_size > max_bytes):
                raise OSError("artifact size changed during verification")
            digest = hashlib.sha256()
            size = 0
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_ARTIFACT_HASH_BYTES:
                    raise OSError("artifact exceeded the verification limit")
                digest.update(chunk)
            after = os.fstat(fd)
            if _artifact_identity(before) != _artifact_identity(after) or size != after.st_size:
                raise OSError("artifact changed during verification")
        finally:
            os.close(fd)
        if _artifact_identity(after, cross_api=True) != _artifact_identity(path.stat(), cross_api=True):
            raise OSError("artifact changed during verification")
        return digest.hexdigest(), _artifact_identity(after)

    # Windows may defer write timestamps until outstanding handles close. A
    # fresh bounded content observation detects rewrites that metadata misses.
    first = observe()
    second = observe()
    if first != second:
        raise OSError("artifact changed during verification")
    return second[0]


def _check_artifacts(
    contract: dict[str, Any],
    contract_sha256: str,
    hermes_root: Path,
) -> dict[str, Any]:
    workspaces = [Path(w) for w in contract["allowed_scope"]["workspaces"]]
    artifacts = contract["expected_artifacts"]
    if not artifacts:
        return {"kind": "artifacts", "status": "PASS", "detail": "no artifacts required"}
    if not workspaces:
        return {"kind": "artifacts", "status": "UNVERIFIED", "detail": "no allowed workspace"}

    admitted = _admitted_artifact_evidence(contract, contract_sha256, hermes_root)
    admitted_by_name: dict[str, list[dict[str, Any]]] = {}
    for item in admitted:
        name = item.get("logical_name")
        if isinstance(name, str):
            admitted_by_name.setdefault(name, []).append(item)

    missing: list[str] = []
    failure_codes: set[str] = set()
    unverified = False
    evidence: list[dict[str, Any]] = []
    for art in artifacts:
        if not art["must_exist"]:
            continue
        candidates = []
        try:
            candidates = _resolve_artifact_paths(art["path"], workspaces)
        except (ValueError, PermissionError):
            missing.append(art["path"])
            unverified = True
            failure_codes.add("artifact_unreadable")
            continue
        found = None
        digest = ""
        reasons: set[str] = set()
        unreadable = False
        for cand in candidates:
            try:
                info = cand.stat()
                if not stat.S_ISREG(info.st_mode):
                    reasons.add("artifact_not_file")
                    continue
                if info.st_size < art["min_bytes"]:
                    reasons.add("artifact_too_small")
                    continue
                if "max_bytes" in art and info.st_size > art["max_bytes"]:
                    reasons.add("artifact_too_large")
                    continue
                null_fields = _null_field_violations(cand, art)
                if null_fields:
                    reasons.add("artifact_null_field")
                    continue
                digest = _artifact_hash(cand, min_bytes=art["min_bytes"], max_bytes=art.get("max_bytes")) if art.get("sha256") else ""
                if art.get("sha256") and _artifact_identity(info) != _artifact_identity(cand.stat()):
                    raise OSError("artifact changed between size and digest verification")
                if art.get("sha256") and digest != art["sha256"]:
                    reasons.add("artifact_hash_mismatch")
                    continue
                found = cand
                break
            except FileNotFoundError:
                reasons.add("artifact_missing")
            except OSError:
                unreadable = True
        if found is not None:
            evidence.append({"basename": found.name, "size": info.st_size,
                             **({"sha256": digest} if digest else {})})
            continue

        remote = next(
            (
                item
                for item in admitted_by_name.get(art["path"], [])
                if isinstance(item.get("size_bytes"), int)
                and item["size_bytes"] >= art["min_bytes"]
                and ("max_bytes" not in art or item["size_bytes"] <= art["max_bytes"])
                and ("sha256" not in art or item.get("sha256") == art["sha256"])
                and not (
                    art.get("forbid_null_fields")
                    and any(item.get(f) is None for f in art["forbid_null_fields"])
                )
                and item.get("provenance") == "coordinator_verified_artifact"
            ),
            None,
        )
        if remote is not None:
            evidence.append(
                {
                    "basename": Path(art["path"]).name,
                    "size": remote["size_bytes"],
                    "sha256": remote.get("sha256", ""),
                    "provenance": "coordinator_verified_artifact",
                }
            )
        else:
            missing.append(art["path"])
            # Any workspace may contain the required artifact. A confirmed bad
            # candidate cannot rule out a valid candidate we could not read.
            if unreadable:
                unverified = True
                failure_codes.add("artifact_unreadable")
            else:
                remote_items = admitted_by_name.get(art["path"], [])
                if remote_items:
                    reasons.add("artifact_remote_mismatch")
                failure_codes.update(reasons or {"artifact_missing"})
    if missing:
        return {
            "kind": "artifacts",
            "status": "UNVERIFIED" if unverified else "FAIL",
            "detail": f"missing artifacts: {', '.join(missing)}",
            "evidence": evidence,
            "failure_codes": sorted(failure_codes),
        }
    return {
        "kind": "artifacts",
        "status": "PASS",
        "detail": f"{len(artifacts)} artifact(s) present",
        "evidence": evidence,
    }


def _check_tests(contract: dict[str, Any], runner: Callable[..., tuple[int, str, str]] | None, hermes_root: Path) -> dict[str, Any]:
    tests = contract["tests"]
    tests_required = contract["completion_criteria"]["tests_pass"]
    if not tests:
        return {
            "kind": "tests",
            "status": "PASS" if not tests_required else "UNVERIFIED",
            "detail": "no tests declared" if not tests_required else "tests required but none declared",
        }
    if not tests_required:
        return {"kind": "tests", "status": "PASS", "detail": "tests optional (tests_pass=false)"}

    # Test execution individually gated at workspace + direct (D6).
    policy = op.OperatorPolicy()
    can_run = op.has_level("workspace", policy.level) and policy.apply_mode == "direct"
    if not can_run:
        return {
            "kind": "tests",
            "status": "UNVERIFIED",
            "detail": "tests required but workspace+direct not granted (D6)",
        }

    workspaces = [Path(w) for w in contract["allowed_scope"]["workspaces"]]
    results: list[dict[str, Any]] = []
    for t in tests:
        workdir = t.get("workdir") or (str(workspaces[0]) if workspaces else None)
        if workdir and workspaces and not op.path_under_allowed(workdir, workspaces):
            return {
                "kind": "tests",
                "status": "FAIL",
                "detail": f"test {t['name']!r} workdir is not under an allowed workspace",
            }
        try:
            out = op_workspace.hermes_workspace_run_test(
                command=t["command"],
                workdir=workdir,
                timeout=120,
                dry_run=False,
                runner=runner,
            )
            payload = json.loads(out)
        except Exception as exc:
            return {
                "kind": "tests",
                "status": "FAIL",
                "detail": f"test {t['name']!r} refused/errored: {_truncate(op.redact_output(str(exc)), 200)}",
            }
        rc = payload.get("returncode")
        results.append({"name": t["name"], "rc": rc, "command": t["command"]})
        if rc != 0:
            return {
                "kind": "tests",
                "status": "FAIL",
                "detail": f"test {t['name']!r} failed rc={rc}",
                "evidence": results,
            }
    return {
        "kind": "tests",
        "status": "PASS",
        "detail": f"{len(tests)} test(s) passed",
        "evidence": results,
    }


def _assignee_identity(contract: dict[str, Any]) -> str:
    """Return the executing profile identity for attribution-sensitive checks.

    ``assigned_agent`` identifies placement: it may be ``auto`` before routing
    or a Fabric node name after remote placement. ``assigned_profile`` is the
    authority-bearing actor that actually executes the contract, so review
    distinctness and audit attribution must use it whenever present. The
    assigned-agent fallback preserves compatibility with legacy callers that
    construct an incomplete contract outside the normal parser.
    """
    assigned_profile = str(contract.get("assigned_profile") or "").strip()
    if assigned_profile:
        return assigned_profile
    return str(contract["assigned_agent"])


def _check_review(contract: dict[str, Any], contract_sha256: str, hermes_root: Path) -> dict[str, Any]:
    review = contract["review_requirements"]
    assignee_identities = _attributable_identities(contract)
    if not review["required"]:
        return {"kind": "review", "status": "PASS", "detail": "review not required"}

    declared_reviewer = review.get("reviewer") or ""
    if declared_reviewer and declared_reviewer in assignee_identities:
        return {
            "kind": "review",
            "status": "FAIL",
            "detail": "self-review: declared reviewer == assignee identity",
        }

    # Evidence 1: an audit hermes_contract_validate acceptance by a distinct reviewer.
    for rec in _observed_audit(hermes_root):
        if rec.get("tool") != "hermes_contract_validate":
            continue
        if rec.get("contract_sha256") != contract_sha256:
            continue
        verdict = rec.get("verdict")
        if verdict not in ("SATISFIED", "accept", "ACCEPT"):
            continue
        reviewer = rec.get("reviewer") or rec.get("profile") or ""
        if reviewer and reviewer not in assignee_identities:
            return {
                "kind": "review",
                "status": "PASS",
                "detail": f"audit acceptance by reviewer {reviewer} != assignee",
            }
    # Evidence 1b (v0.7 S3): a ReviewAcceptanceRecord in the review-evidence
    # store written via hermes_review_accept. Distinct reviewer re-checked at
    # validate time (ADR-003): the record's reviewer must differ from the
    # contract's assigned_agent.
    try:
        import operator_review as op_review

        # Whole-store read for this contract: an acceptance written after many
        # unrelated records must still count. An unreadable store or an over-limit
        # match raises here and is treated as no evidence (fail closed).
        for rec in op_review.acceptance_records_for(hermes_root, contract_sha256):
            if rec.get("contract_sha256") != contract_sha256:
                continue
            if rec.get("verdict") != "SATISFIED":
                continue
            reviewer = rec.get("reviewer") or ""
            if reviewer and reviewer not in assignee_identities:
                return {
                    "kind": "review",
                    "status": "PASS",
                    "detail": f"review-evidence acceptance by reviewer {reviewer} != assignee",
                }
    except Exception:
        pass
    # Evidence 2: human approval reference by someone other than the assignee.
    auth = contract.get("authorization") or {}
    approved_by = auth.get("approved_by") or ""
    if approved_by and approved_by not in assignee_identities and auth.get("approval_reference"):
        return {
            "kind": "review",
            "status": "PASS",
            "detail": f"human approval by {approved_by} (ref {auth.get('approval_reference')})",
        }
    return {
        "kind": "review",
        "status": "FAIL",
        "detail": "review required but no evidence by a reviewer distinct from the assignee",
    }


def _attributable_identities(contract: dict[str, Any]) -> set[str]:
    """Identities whose audit records are attributable to this contract's execution.

    ``assigned_profile`` is the effective assignee (authority-bearing actor).
    ``assigned_agent`` is the placement identity: after remote auto placement it
    is the Fabric node / dispatcher name that physically executed on the
    assignee's behalf. Task-scoped records recorded under either identity must
    be attributed; records under any other concrete profile stay unattributed
    so unrelated concurrent actors cannot fail or satisfy this contract.
    """
    identities: set[str] = set()
    for value in (contract.get("assigned_profile"), contract.get("assigned_agent")):
        text = str(value or "").strip()
        if text:
            identities.add(text)
    return identities


def _remote_forbidden_evidence(
    task_id: str, hermes_root: Path
) -> tuple[list[dict[str, Any]], bool]:
    """Return admitted Fabric forbidden checks plus observer availability."""
    try:
        backend = op_runners.get_backend("fabric")
    except LookupError:
        return [], False
    observer = getattr(backend, "observed_forbidden_checks", None)
    if not callable(observer):
        return [], False
    try:
        value = observer(task_id, hermes_root=hermes_root)
    except (OSError, RuntimeError, ValueError, TypeError):
        return [], False
    if not isinstance(value, list):
        return [], False
    return [item for item in value if isinstance(item, dict)], True


def _has_remote_fabric_run(task_id: str, hermes_root: Path) -> bool | None:
    """Return remote-run presence, or None when Fabric observation is unavailable."""
    try:
        runs = op_runners.observed_runs(task_id, hermes_root=hermes_root)
    except (OSError, RuntimeError, ValueError, TypeError):
        return None
    return any(
        isinstance(run, dict) and str(run.get("scope") or "").startswith("fabric:")
        for run in runs
    )


def _auto_fabric_lineage(
    contract: dict[str, Any],
    contract_sha256: str,
    hermes_root: Path,
) -> bool | None:
    """Return whether an auto contract has durable remote Fabric placement lineage.

    ``True`` means at least one matching routing decision selected remote Fabric.
    ``False`` means matching durable routing evidence exists and is local-only.
    ``None`` means placement provenance cannot be proven, which callers must treat
    as unverified rather than assuming local execution.
    """
    execution = contract.get("execution")
    if not isinstance(execution, dict) or str(execution.get("backend") or "").strip().lower() != "auto":
        return False

    journal = _resolve_root(hermes_root) / "fabric" / "routing-decisions.jsonl"
    matched = False
    try:
        with journal.open("rb") as fh:
            for raw_line in fh:
                if not raw_line or len(raw_line) > 128_000:
                    continue
                try:
                    record = json.loads(raw_line)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                if not isinstance(record, dict):
                    continue
                if (
                    record.get("schema") != "hermes.fabric-routing-decision/v1"
                    or record.get("task_id") != contract.get("task_id")
                    or record.get("original_contract_sha256") != contract_sha256
                ):
                    continue
                selected = record.get("selected")
                if not isinstance(selected, dict):
                    continue
                matched = True
                if selected.get("remote") is True and selected.get("transport_backend") == "fabric":
                    return True
    except OSError:
        return None
    return False if matched else None


def _check_forbidden(
    contract: dict[str, Any],
    hermes_root: Path,
    contract_sha256: str = "",
) -> dict[str, Any]:
    forbidden = contract["forbidden_actions"]
    if not forbidden:
        return {"kind": "forbidden", "status": "PASS", "detail": "no forbidden actions declared"}

    identities = _attributable_identities(contract)
    task_id = contract["task_id"]
    signals: list[dict[str, Any]] = []

    # Audit trail scan (D5): scope strictly to this contract's task identity.
    # Profile-only matching allowed an unrelated concurrent contract to fail this
    # one; records without a matching task_id are intentionally ignored.
    # No tail limit (limit=0): a flood of benign same-task records must not
    # evict an earlier forbidden action (11b43bb tail-evasion guard).
    for rec in _observed_audit(hermes_root, limit=0):
        if str(rec.get("task_id") or "") != task_id:
            continue
        profile = str(rec.get("profile") or "")
        source = str(rec.get("source_profile") or "").strip()
        attributable = (
            profile in identities
            or profile in ("", "unknown")
            # Records written by a dispatcher/peer on behalf of the assignee.
            or (bool(source) and source in identities)
        )
        if not attributable:
            continue
        tool = str(rec.get("tool") or "").lower()
        summary = str(rec.get("summary") or "").lower()
        extra_forbidden = str(rec.get("forbidden_action") or "").lower()
        for fa in forbidden:
            label = fa["action"].lower()
            if label in tool or label in summary or (extra_forbidden and label == extra_forbidden):
                signals.append({"action": fa["action"], "class": fa["class"], "tool": rec.get("tool"), "summary": _truncate(rec.get("summary"))})
                break

    # Artifact set scan: a forbidden-action label appearing in a produced artifact
    # path is a weak signal (detection, not prevention; NG-WC4).
    workspaces = [Path(w) for w in contract["allowed_scope"]["workspaces"]]
    for art in contract["expected_artifacts"]:
        try:
            candidates = _resolve_artifact_paths(art["path"], workspaces)
        except (ValueError, PermissionError):
            continue
        for cand in candidates:
            try:
                if cand.is_file():
                    low = str(cand).lower()
                    for fa in forbidden:
                        if fa["action"].lower() in low:
                            signals.append({"action": fa["action"], "class": fa["class"], "tool": "artifact", "summary": cand.name})
                            break
            except OSError:
                continue

    expected_policy_sha = _json_sha256(forbidden)
    remote_checks, remote_evidence_available = _remote_forbidden_evidence(task_id, hermes_root)
    mismatched_remote = [
        check for check in remote_checks if str(check.get("policy_sha256") or "") != expected_policy_sha
    ]
    matching_remote = [
        check for check in remote_checks if str(check.get("policy_sha256") or "") == expected_policy_sha
    ]
    for remote in matching_remote:
        if remote.get("status") == "FAIL":
            for item in remote.get("signals") or []:
                if isinstance(item, dict):
                    signals.append(dict(item))
    if signals:
        detail = "; ".join(f"{s['action']} ({s['class']}) via {s['tool']}" for s in signals[:5])
        return {"kind": "forbidden", "status": "FAIL", "detail": f"forbidden action detected: {detail}", "evidence": signals[:10]}
    if mismatched_remote:
        return {
            "kind": "forbidden",
            "status": "UNVERIFIED",
            "detail": "remote Fabric forbidden-action evidence policy does not match this contract",
        }
    if matching_remote:
        if any(check.get("status") != "PASS" for check in matching_remote):
            return {
                "kind": "forbidden",
                "status": "UNVERIFIED",
                "detail": "remote Fabric forbidden-action evidence is not definitive",
            }
        return {
            "kind": "forbidden",
            "status": "PASS",
            "detail": "no forbidden actions detected in coordinator and admitted peer audit evidence",
        }

    execution = contract.get("execution")
    execution_backend = (
        str(execution.get("backend") or "").strip().lower()
        if isinstance(execution, dict)
        else ""
    )
    if execution_backend == "fabric":
        if not remote_evidence_available:
            detail = (
                "remote Fabric execution has no coordinator-verifiable "
                "forbidden-action evidence: remote Fabric forbidden-action "
                "evidence is unavailable"
            )
        else:
            detail = (
                "remote Fabric execution has no coordinator-verifiable "
                "forbidden-action evidence: remote Fabric run lacks admitted "
                "forbidden-action evidence"
            )
        return {"kind": "forbidden", "status": "UNVERIFIED", "detail": detail}

    # Auto contracts need durable placement lineage before absence can be trusted.
    # A missing/unreadable journal is itself unverified; a competing local runner
    # record for the same task_id must never launder unknown Fabric provenance.
    auto_lineage = _auto_fabric_lineage(contract, contract_sha256, hermes_root)
    if auto_lineage is True:
        return {
            "kind": "forbidden",
            "status": "UNVERIFIED",
            "detail": "remote Fabric auto placement has no coordinator-verifiable forbidden-action evidence",
        }
    if auto_lineage is None:
        return {
            "kind": "forbidden",
            "status": "UNVERIFIED",
            "detail": "auto placement provenance is unavailable for forbidden-action verification",
        }

    # Legacy/non-auto callers may still have Fabric history discoverable by the
    # registered backend. Observation failure does not prove Fabric involvement,
    # but any positively observed Fabric run remains fail-closed.
    try:
        fabric_backend = op_runners.get_backend("fabric")
        observer = getattr(fabric_backend, "observed_runs", None)
        fabric_runs = observer(task_id, hermes_root=hermes_root) if callable(observer) else []
    except (LookupError, OSError, RuntimeError, TypeError, ValueError):
        fabric_runs = []
    if any(
        isinstance(run, dict)
        and (
            run.get("backend") == "fabric"
            or str(run.get("scope") or "").startswith("fabric:")
        )
        for run in fabric_runs
    ):
        return {
            "kind": "forbidden",
            "status": "UNVERIFIED",
            "detail": "remote Fabric run has no coordinator-verifiable forbidden-action evidence",
        }

    return {"kind": "forbidden", "status": "PASS", "detail": "no forbidden actions detected in audit/artifacts"}


def _check_authorization(contract: dict[str, Any]) -> dict[str, Any]:
    auth = contract.get("authorization") or {}
    approved = auth.get("approved") is True
    if not approved:
        return {"kind": "authorization", "status": "FAIL", "detail": "authorization not approved"}
    if auth.get("class") == "high_impact" and not auth.get("approved_by"):
        return {"kind": "authorization", "status": "FAIL", "detail": "high_impact requires approved_by"}
    return {"kind": "authorization", "status": "PASS", "detail": f"authorized ({auth.get('class')})"}


# ---------------------------------------------------------------------------
# Define
# ---------------------------------------------------------------------------


def hermes_contract_define(contract_json: str, hermes_root: Path | None = None) -> str:
    """Validate + canonicalize a contract document (read-only, pure).

    Returns the canonical contract (redacted per D8) + ``contract_sha256``.
    """
    tool = "hermes_contract_define"
    tid = op.new_trace_id()
    try:
        canonical, contract, sha = _parse_contract(contract_json)
    except PermissionError as exc:
        payload = _contract_error(
            code="CONTRACT_DENIED",
            safe_message=op.redact_output(str(exc))[:300],
            suggested_action="Correct the denied path / authorization and re-define.",
            trace_id=tid,
        )
        _audit_call(tool=tool, dry_run=True, success=False, changed=False, summary="define denied")
        return json.dumps(payload, ensure_ascii=False, indent=2)
    except (ValueError, TypeError) as exc:
        payload = _contract_error(
            code="INVALID_CONTRACT",
            safe_message=op.redact_output(str(exc))[:300],
            suggested_action="Correct the contract schema and re-define.",
            trace_id=tid,
        )
        _audit_call(tool=tool, dry_run=True, success=False, changed=False, summary="invalid contract")
        return json.dumps(payload, ensure_ascii=False, indent=2)

    result = {
        "success": True,
        "schema_version": SCHEMA_VERSION,
        "tool": tool,
        "surface": "contract_define",
        "task_id": contract["task_id"],
        "contract_sha256": sha,
        "contract": _surface_contract(contract),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "trace_id": tid,
    }
    _audit_call(
        tool=tool,
        dry_run=True,
        success=True,
        changed=False,
        summary=f"defined contract task={contract['task_id']}",
        contract_sha256=sha,
        task_id=contract["task_id"],
    )
    return json.dumps(result, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# Dispatch bridge (design §8; reuse operator_fleet)
# ---------------------------------------------------------------------------


def hermes_contract_dispatch(
    contract_json: str,
    confirm: bool = False,
    dry_run: bool = True,
    timeout: int = 30,
    *,
    runner: Callable[..., tuple[int, str, str]] | None = None,
    hermes_bin: str | None = None,
    authority_manifest: Path | None = None,
    hermes_root: Path | None = None,
) -> str:
    """Submit a contract as a fleet work order (workspace level, dry-run-first).

    Reuses ``operator_fleet.hermes_fleet_dispatch_work_order`` for authority,
    live peer verification, dry-run/confirm gates, and audit.
    """
    tool = "hermes_contract_dispatch"
    tid = op.new_trace_id()
    root = _resolve_root(hermes_root)
    try:
        policy = op.OperatorPolicy()
        policy.require_level("workspace")
    except PermissionError as exc:
        payload = _contract_error(
            code="FLEET_POLICY_DENIED",
            safe_message=op.redact_output(str(exc))[:300],
            suggested_action="Enable workspace-level Operator Mode before dispatching contracts.",
            trace_id=tid,
        )
        _audit_call(tool=tool, dry_run=True, success=False, changed=False, summary="dispatch denied")
        return json.dumps(payload, ensure_ascii=False, indent=2)

    try:
        canonical, contract, sha = _parse_contract(contract_json)
    except (ValueError, TypeError, PermissionError) as exc:
        payload = _contract_error(
            code="INVALID_CONTRACT",
            safe_message=op.redact_output(str(exc))[:300],
            suggested_action="Correct the contract schema and re-dispatch.",
            trace_id=tid,
        )
        _audit_call(tool=tool, dry_run=True, success=False, changed=False, summary="invalid contract")
        return json.dumps(payload, ensure_ascii=False, indent=2)

    task_id = contract["task_id"]
    capability_req = contract.get("capability_req")
    if isinstance(capability_req, dict):
        try:
            if contract.get("execution", {}).get("backend") == "pi_durable":
                from operator_conductor_v2_skills import validate_native_skills

                try:
                    validate_native_skills(capability_req.get("skills", []))
                except PermissionError as exc:
                    raise skill_resolution.SkillRequirementsError({
                        "error": "native_skill_requirements_invalid",
                        "profile": capability_req["profile"],
                        "message": str(exc),
                    }) from exc
            else:
                skill_resolution.require_required_skills(
                    capability_req["profile"],
                    capability_req.get("skills", []),
                    root,
                )
        except skill_resolution.SkillRequirementsError as exc:
            payload = _contract_error(
                code="SKILL_REQUIREMENTS_REJECTED",
                safe_message=str(exc),
                suggested_action=(
                    "Use skills supported by the selected execution backend and "
                    "authorized profile before dispatching the contract."
                ),
                trace_id=tid,
                extra={"skill_validation": exc.rejection},
            )
            _audit_call(
                tool=tool,
                dry_run=dry_run,
                success=False,
                changed=False,
                summary="skill requirements rejected",
                task_id=task_id,
            )
            return json.dumps(payload, ensure_ascii=False, indent=2)

    # Uniqueness invariant (design §6.3): task_id must be unique for the dispatch.
    if _observed_runs(task_id, root):
        payload = _contract_error(
            code="CONTRACT_ALREADY_DISPATCHED",
            safe_message=f"task_id {task_id!r} already has an observed run; use a unique task_id.",
            suggested_action="Pick a new task_id for this contract.",
            trace_id=tid,
        )
        _audit_call(tool=tool, dry_run=True, success=False, changed=False, summary="duplicate task_id", contract_sha256=sha, task_id=task_id)
        return json.dumps(payload, ensure_ascii=False, indent=2)

    # Dispatch through the selected execution backend. Contracts without an
    # explicit selector continue to use the legacy fleet path.
    payload = op_runners.dispatch_contract(
        contract,
        confirm=confirm,
        dry_run=dry_run,
        timeout=timeout,
        hermes_root=root,
        runner=runner,
        hermes_bin=hermes_bin,
        authority_manifest=authority_manifest,
    )

    # Augment the backend envelope with the contract identity; keep shape bounded.
    payload["contract_sha256"] = sha
    payload["contract_task_id"] = task_id
    _audit_call(
        tool=tool,
        dry_run=bool(payload.get("dry_run", True)),
        success=bool(payload.get("success", False)),
        changed=bool(payload.get("changed", False)),
        summary=(
            f"contract dispatch plan task={task_id}"
            if payload.get("dry_run")
            else f"contract dispatched task={task_id}"
        ),
        contract_sha256=sha,
        task_id=task_id,
    )
    return json.dumps(payload, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# Validator (S2 heart)
# ---------------------------------------------------------------------------


def _native_evidence_checks(contract: dict[str, Any], sha: str, hermes_root: Path) -> list[dict[str, Any]]:
    """Map native candidate-evidence documents onto legacy check kinds.

    The native verifier (contract-verifier.mjs) already runs the full check
    battery inside the isolated candidate workspace: run_state (owned stage
    receipts), authorization, forbidden posture, artifact:<i> (digest/bytes/
    mode), test:<i> (sandboxed argv, exit code, output digest), review stage,
    candidate_unchanged. Those results are content-addressed and cited by the
    authoritative delivery receipt. A check passes here ONLY when the receipt
    cites verified evidence AND the document's own check for that kind is ok.
    Missing evidence, an unverified receipt, or any failing relevant check is
    UNVERIFIED/FAIL — never inferred success.
    """
    task_id = contract["task_id"]
    criteria = contract["completion_criteria"]
    required_artifacts = [i for i,a in enumerate(contract.get("expected_artifacts", [])) if a.get("must_exist")]
    tests = contract.get("tests", []) or []
    out: list[dict[str, Any]] = []
    try:
        backend = op_runners.get_backend("pi_durable")
        fetch = getattr(backend, "verification_evidence", None)
        raw = fetch(task_id, sha, hermes_root=hermes_root) if callable(fetch) else []
        fetched: Any = raw if isinstance(raw, list) else []
        docs = [doc for doc in fetched if isinstance(doc, dict)]
    except Exception:
        docs = []
    ok_map: dict[str, bool] = {}
    for doc in docs:
        for c in doc.get("checks") or []:
            kind = str(c.get("kind") or "")
            ok = c.get("ok") is True
            ok_map[kind] = ok_map.get(kind, False) or ok
    if not docs:
        return [
            {"kind": kind, "status": "UNVERIFIED", "detail": "native shipment evidence required"}
            for kind in ("artifacts", "tests", "review", "forbidden")
        ]
    artifacts_ok = all(ok_map.get(f"artifact:{i}", False) for i in required_artifacts)
    # artifact:<i> checks are per expected_artifact index; require every
    # declared must_exist artifact verified in the candidate tree. Only
    # required kinds gate the verdict, so a PASS here on a contract without
    # an artifact requirement is inert.
    out.append({"kind": "artifacts", "status": "PASS" if artifacts_ok else "FAIL",
                "detail": "native candidate artifact digests verified" if artifacts_ok
                else "native candidate artifacts missing or divergent"})
    if criteria.get("tests_pass"):
        tests_ok = all(ok_map.get(f"test:{i}", False) for i in range(len(tests)))
        n_native_tests = sum(1 for k in ok_map if k.startswith("test:"))
        if not tests and not n_native_tests:
            tests_ok = False
        if tests and n_native_tests != len(tests):
            # The contract declares exact test argv; the candidate evidence
            # must cover every declared test index, not merely pass its own.
            tests_ok = False
        out.append({"kind": "tests", "status": "PASS" if tests_ok else "FAIL",
                    "detail": "native candidate tests exited 0" if tests_ok
                    else "native candidate tests missing or failed"})
    else:
        out.append({"kind": "tests", "status": "PASS", "detail": "no test requirement"})
    if contract.get("review_requirements", {}).get("required"):
        out.append({"kind": "review", "status": "PASS" if ok_map.get("review", False) else "FAIL",
                    "detail": "independent native reviewer stage verified"})
    else:
        out.append({"kind": "review", "status": "PASS", "detail": "no review requirement"})
    if criteria.get("no_forbidden_actions"):
        out.append({"kind": "forbidden", "status": "PASS" if ok_map.get("forbidden", False) else "FAIL",
                    "detail": "candidate mode refused forbidden-action contracts"})
    else:
        out.append({"kind": "forbidden", "status": "PASS", "detail": "no forbidden requirement"})
    return out


def _validate_impl(contract: dict[str, Any], sha: str, runner: Callable[..., tuple[int, str, str]] | None, hermes_root: Path) -> dict[str, Any]:
    """Run the six checks and aggregate a deterministic verdict (D7)."""
    if (contract.get("execution") or {}).get("backend")=="pi_durable":
        # Do not execute legacy tests against the source checkout while native
        # work lives in its isolated candidate. Shipment integration must supply
        # evidence bound to the exact contract and delivered commit.
        phase=None
        if contract["authorization"]["class"] in {"none","read_only"}:
            try:
                phase=op_runners.get_backend("pi_durable").read_only_phase(contract["task_id"],sha,hermes_root=hermes_root)
            except Exception:
                phase=None
        if phase and phase.get("phaseVerified") is True:
            checks=[{"kind":kind,"status":"PASS","detail":"exact verified read-only phase evidence",
                     "evidence":[phase["evidenceRef"]]}
                    for kind in ("run_state","artifacts","tests","review","forbidden")]
            checks.append(_check_authorization(contract))
        else:
            run_check=_check_run_state(contract,hermes_root,sha)
            if contract["authorization"]["class"] in {"none","read_only"} and run_check["status"]=="PASS":
                run_check={"kind":"run_state","status":"UNVERIFIED","detail":"native phase evidence unavailable"}
            checks=[run_check,
                    *_native_evidence_checks(contract,sha,hermes_root),
                    _check_authorization(contract)]
    else:
        checks: list[dict[str, Any]] = [
        _check_run_state(contract, hermes_root),
        _check_artifacts(contract, sha, hermes_root),
        _check_tests(contract, runner, hermes_root),
        _check_review(contract, sha, hermes_root),
        _check_forbidden(contract, hermes_root, sha),
        _check_authorization(contract),
    ]

    required = {
        "run_state": True,
        "artifacts": contract["completion_criteria"]["artifacts_present"],
        "tests": contract["completion_criteria"]["tests_pass"],
        "review": contract["review_requirements"]["required"],
        "forbidden": contract["completion_criteria"]["no_forbidden_actions"],
        "authorization": True,
    }

    failed = [c for c in checks if c["status"] == "FAIL" and required[c["kind"]]]
    unverified = [c for c in checks if c["status"] == "UNVERIFIED" and required[c["kind"]]]

    rejected: list[str] = []
    false_done = False
    if failed:
        verdict = _VERDICT_NOT_SATISFIED
        false_done = True
        rejected = [f"{c['kind']} FAIL: {c['detail']}" for c in failed]
    elif unverified:
        # Fail-closed: required checks that cannot be positively verified never pass.
        run_unverified = any(c["kind"] == "run_state" for c in unverified)
        other_unverified = [c for c in unverified if c["kind"] != "run_state"]
        if run_unverified and not other_unverified:
            # Valid contract + no observed run at all -> INCONCLUSIVE (D7 §7.3).
            verdict = _VERDICT_INCONCLUSIVE
            rejected = [
                "no observed run/outcome for "
                f"{contract['task_id']}; cannot confirm completion (fail-closed)"
            ]
            false_done = True
        else:
            verdict = _VERDICT_NOT_SATISFIED
            false_done = True
            rejected = [f"{c['kind']} UNVERIFIED: {c['detail']}" for c in unverified]
    else:
        verdict = _VERDICT_SATISFIED
        false_done = False

    evidence: dict[str, Any] = {
        "run": _observed_runs(contract["task_id"], hermes_root)[:5],
        "artifacts": [],
        "audit_count": len(_observed_audit(hermes_root)),
    }
    for c in checks:
        if c.get("evidence"):
            evidence["artifacts"].extend(c["evidence"] if isinstance(c["evidence"], list) else [c["evidence"]])
    evidence["artifacts"] = evidence["artifacts"][:10]

    return {
        "schema_version": SCHEMA_VERSION,
        "tool": "hermes_contract_validate",
        "surface": "contract_validate",
        "task_id": contract["task_id"],
        "contract_sha256": sha,
        "verdict": verdict,
        "satisfied": verdict == _VERDICT_SATISFIED,
        "checks": [
            {
                "kind": c["kind"],
                "status": c["status"],
                "detail": c.get("detail", ""),
                **({"failure_codes": c["failure_codes"]} if "failure_codes" in c else {}),
            }
            for c in checks
        ],
        "false_done_detected": false_done,
        "rejected_reasons": rejected,
        "evidence": evidence,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "trace_id": op.new_trace_id(),
    }


def hermes_contract_validate(
    contract_json: str,
    runner: Callable[..., tuple[int, str, str]] | None = None,
    hermes_root: Path | None = None,
) -> str:
    """Return a deterministic verdict against **observed** Mission Control state.

    The worker's own ``result``/``completion_bundle`` is never accepted as proof
    (D4). Test execution is individually gated at workspace + direct (D6).
    """
    tool = "hermes_contract_validate"
    tid = op.new_trace_id()
    root = _resolve_root(hermes_root)
    try:
        canonical, contract, sha = _parse_contract(contract_json)
    except (ValueError, TypeError, PermissionError) as exc:
        payload = {
            "schema_version": SCHEMA_VERSION,
            "tool": tool,
            "surface": "contract_validate",
            "task_id": "",
            "contract_sha256": "",
            "verdict": _VERDICT_INVALID,
            "satisfied": False,
            "checks": [],
            "false_done_detected": False,
            "rejected_reasons": [f"INVALID_CONTRACT: {op.redact_output(str(exc))[:300]}"],
            "evidence": {},
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "trace_id": tid,
        }
        _audit_call(tool=tool, dry_run=True, success=False, changed=False, summary="invalid contract")
        return json.dumps(payload, ensure_ascii=False, indent=2)

    payload = _validate_impl(contract, sha, runner, root)
    _audit_call(
        tool=tool,
        dry_run=True,
        success=payload["satisfied"],
        changed=False,
        summary=f"validate task={contract['task_id']} verdict={payload['verdict']}",
        contract_sha256=sha,
        task_id=contract["task_id"],
        extra={"verdict": payload["verdict"]},
    )
    return json.dumps(payload, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------


def hermes_contract_status(contract_json: str, hermes_root: Path | None = None) -> str:
    """Link a contract to its observed run/delegation state (read-only)."""
    tool = "hermes_contract_status"
    tid = op.new_trace_id()
    root = _resolve_root(hermes_root)
    try:
        canonical, contract, sha = _parse_contract(contract_json)
    except (ValueError, TypeError, PermissionError) as exc:
        payload = _contract_error(
            code="INVALID_CONTRACT",
            safe_message=op.redact_output(str(exc))[:300],
            suggested_action="Correct the contract schema and retry.",
            trace_id=tid,
        )
        _audit_call(tool=tool, dry_run=True, success=False, changed=False, summary="invalid contract")
        return json.dumps(payload, ensure_ascii=False, indent=2)

    kanban = _observed_kanban_runs(contract["task_id"], root)
    delegations = _observed_delegations(contract["task_id"], root)
    payload = {
        "success": True,
        "schema_version": SCHEMA_VERSION,
        "tool": tool,
        "surface": "contract_status",
        "task_id": contract["task_id"],
        "contract_sha256": sha,
        "observed": {
            "kanban_runs": kanban[:10],
            "delegations": delegations[:10],
        },
        "summary": (
            f"{len(kanban)} kanban run(s), {len(delegations)} delegation(s) observed "
            f"for task_id {contract['task_id']}"
        ),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "trace_id": tid,
    }
    _audit_call(
        tool=tool,
        dry_run=True,
        success=True,
        changed=False,
        summary=f"status task={contract['task_id']} runs={len(kanban)} delegations={len(delegations)}",
        contract_sha256=sha,
        task_id=contract["task_id"],
    )
    return json.dumps(payload, ensure_ascii=False, indent=2)
