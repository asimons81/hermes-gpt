"""First-class durable Mission runtime for Hermes GPT v0.9.

A Mission is the durable parent object for coordinated work.  It does not
replace Work Contracts, Swarms, Fabric, or delegation runners; it binds those
objects together under one bounded lifecycle while preserving their existing
authority/evidence semantics.

Security properties:
- reads require Operator read_only; mutations require workspace + direct + confirm;
- final approval is Owner-gated when ``final_approval_required`` is true;
- context is reference-only and bounded (no fetched source bodies are persisted);
- skills are explicit bounded manifests;
- child evidence is referenced, never copied;
- restart reconciliation is fail-closed and never fabricates child success.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import operator_policy as op

SCHEMA_VERSION = "0.9-mission.2"
MISSION_SPEC_SCHEMA = "hermes.mission-spec/v1"
MISSION_SCHEMA = "hermes.mission/v1"
MISSION_EVENT_SCHEMA = "hermes.mission-event/v1"

MISSION_ID_RE = re.compile(r"^msn-[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,255}$")
WORKFLOW_REF_RE = re.compile(r"^sw-[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")

STATUSES = (
    "draft",
    "running",
    "paused",
    "blocked",
    "awaiting_approval",
    "completed",
    "failed",
    "cancelled",
)
TERMINAL_STATUSES = {"completed", "failed", "cancelled"}
ATTACHMENT_KINDS = {"workflow", "contract", "delegation", "evidence", "artifact"}
# A delegation attachment whose attempt was replaced by a successor (a bounded
# Autopilot retry/replan) carries ``relationship = "superseded_by:<successor>"``.
# The marker is only ever written by ``supersede_delegation_attachment`` and is
# only honored by ``_observe_attachments`` when it verifies (see there); public
# ``hermes_mission_attach`` refuses to write it.
SUPERSEDED_PREFIX = "superseded_by:"
MAX_SUPERSEDE_CHAIN = 16
ATTACHMENT_STATES = {"unknown", "pending", "running", "blocked", "succeeded", "failed", "cancelled"}
MISSION_TRANSITIONS = {
    "draft": {"running", "paused", "blocked", "failed", "cancelled"},
    "running": {"paused", "blocked", "failed", "cancelled"},
    "paused": {"running", "blocked", "failed", "cancelled"},
    "blocked": {"running", "paused", "failed", "cancelled"},
    "awaiting_approval": {"running", "blocked", "failed", "cancelled"},
}

MAX_TITLE = 200
MAX_OBJECTIVE = 8_000
MAX_ACCEPTANCE = 32
MAX_ACCEPTANCE_ITEM = 500
MAX_CONTEXT = 64
MAX_SKILLS = 64
MAX_ATTACHMENTS = 512
MAX_LIST = 200

_ALLOWED_SPEC_KEYS = {
    "schema",
    "mission_id",
    "title",
    "objective",
    "owner_profile",
    "acceptance_criteria",
    "context_refs",
    "skills",
    "final_approval_required",
    "approval_policy",
}
_ALLOWED_PATCH_KEYS = {
    "title",
    "objective",
    "owner_profile",
    "acceptance_criteria",
    "context_refs",
    "skills",
}
_ALLOWED_CONTEXT_KEYS = {"kind", "ref", "label", "sha256"}
_ALLOWED_SKILL_KEYS = {"name", "version", "ref", "sha256"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _root(hermes_root: Path | None) -> Path:
    if hermes_root is not None:
        return Path(hermes_root)
    env_home = os.environ.get("HERMES_HOME")
    if env_home:
        normalized = op.normalize_hermes_data_root(Path(env_home).expanduser())
        if normalized is not None:
            return normalized
    return Path.home() / ".hermes"


def _db_path(hermes_root: Path | None) -> Path:
    return _root(hermes_root) / "missions" / "missions.db"


class _ClosingConnection(sqlite3.Connection):
    """Commit/rollback normally, then release the database file immediately."""

    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


def _connect(path: Path, *, write: bool) -> sqlite3.Connection:
    if write:
        op.require_conductor_authority_not_transferred(path.parent.parent)
        path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(path, factory=_ClosingConnection)
        _init_db(db)
    else:
        if not path.is_file():
            raise FileNotFoundError(path)
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, factory=_ClosingConnection)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db


def _init_db(db: sqlite3.Connection) -> None:
    db.executescript(
        """
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS missions (
            mission_id TEXT PRIMARY KEY,
            spec_json TEXT NOT NULL,
            status TEXT NOT NULL,
            version INTEGER NOT NULL,
            approval_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS attachments (
            mission_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            ref TEXT NOT NULL,
            relationship TEXT NOT NULL,
            state TEXT NOT NULL,
            evidence_ref TEXT NOT NULL DEFAULT '',
            verified INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (mission_id, kind, ref),
            FOREIGN KEY (mission_id) REFERENCES missions(mission_id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS mission_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            mission_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            from_status TEXT NOT NULL DEFAULT '',
            to_status TEXT NOT NULL DEFAULT '',
            reason_sha256 TEXT NOT NULL DEFAULT '',
            details_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            FOREIGN KEY (mission_id) REFERENCES missions(mission_id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_missions_status ON missions(status, updated_at);
        CREATE INDEX IF NOT EXISTS idx_attachments_mission ON attachments(mission_id, kind,state);
        CREATE INDEX IF NOT EXISTS idx_events_mission ON mission_events(mission_id, seq);
        """
    )
    columns = {str(row[1]) for row in db.execute("PRAGMA table_info(attachments)").fetchall()}
    if "verified" not in columns:
        db.execute("ALTER TABLE attachments ADD COLUMN verified INTEGER NOT NULL DEFAULT 0")
    db.commit()


def _begin_write(db: sqlite3.Connection) -> None:
    db.execute("BEGIN IMMEDIATE")


def _closed(value: dict[str, Any], allowed: set[str], name: str) -> None:
    unknown = set(value) - allowed
    if unknown:
        raise ValueError(f"{name} contains unknown fields: {', '.join(sorted(unknown))}")


def _bounded_text(value: Any, field: str, maximum: int, *, required: bool = False) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise TypeError(f"{field} must be a string")
    value = value.strip()
    if required and not value:
        raise ValueError(f"{field} is required")
    if len(value) > maximum:
        raise ValueError(f"{field} exceeds {maximum} characters")
    return value


def _normalize_acceptance(raw: Any) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_ACCEPTANCE:
        raise ValueError(f"acceptance_criteria must be a list with at most {MAX_ACCEPTANCE} items")
    return [_bounded_text(v, "acceptance_criteria item", MAX_ACCEPTANCE_ITEM, required=True) for v in raw]


def _normalize_context(raw: Any) -> list[dict[str, str]]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_CONTEXT:
        raise ValueError(f"context_refs must be a list with at most {MAX_CONTEXT} items")
    out: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise TypeError("context_refs items must be objects")
        _closed(item, _ALLOWED_CONTEXT_KEYS, "context ref")
        kind = _bounded_text(item.get("kind"), "context kind", 64, required=True)
        ref = _bounded_text(item.get("ref"), "context ref", 256, required=True)
        if not REF_RE.fullmatch(ref):
            raise ValueError("context ref contains unsupported characters")
        normalized = {"kind": kind, "ref": ref}
        label = _bounded_text(item.get("label"), "context label", 160)
        if label:
            normalized["label"] = label
        sha = _bounded_text(item.get("sha256"), "context sha256", 64)
        if sha:
            if not SHA_RE.fullmatch(sha):
                raise ValueError("context sha256 must be lowercase SHA-256")
            normalized["sha256"] = sha
        out.append(normalized)
    return out


def _normalize_skills(raw: Any) -> list[dict[str, str]]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_SKILLS:
        raise ValueError(f"skills must be a list with at most {MAX_SKILLS} items")
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise TypeError("skills items must be objects")
        _closed(item, _ALLOWED_SKILL_KEYS, "skill")
        name = _bounded_text(item.get("name"), "skill name", 128, required=True)
        if name in seen:
            raise ValueError(f"duplicate skill {name!r}")
        seen.add(name)
        normalized = {"name": name}
        for key, limit in (("version", 64), ("ref", 256), ("sha256", 64)):
            value = _bounded_text(item.get(key), f"skill {key}", limit)
            if value:
                if key == "ref" and not REF_RE.fullmatch(value):
                    raise ValueError("skill ref contains unsupported characters")
                if key == "sha256" and not SHA_RE.fullmatch(value):
                    raise ValueError("skill sha256 must be lowercase SHA-256")
                normalized[key] = value
        out.append(normalized)
    return out


def _normalize_approval_policy(raw: Any) -> dict[str, Any]:
    """Typed, mint-time approval policy. Default is owner-gated (today's behavior).

    ``owner`` (or missing): the Mission parks at ``awaiting_approval`` until the
    Owner approves — unchanged semantics. ``auto_when_evidence_verified``: an
    owner-side resolver MAY resolve the gate once the Mission's evidence is
    independently re-verified (terminal children, verified successes, digest-
    checked artifacts). The policy is immutable after mint (not patchable) and
    grants no new authority inside Autopilot: the frontier and Autopilot itself
    still never approve anything.
    """
    default = {"policy": "owner"}
    if raw is None:
        return default
    if isinstance(raw, str):
        raw = {"policy": raw}
    if not isinstance(raw, dict):
        raise TypeError("approval_policy must be an object or the string 'owner'")
    _closed(raw, {"policy", "max_wait_seconds"}, "approval_policy")
    policy = raw.get("policy", "owner")
    if policy not in {"owner", "auto_when_evidence_verified"}:
        raise ValueError("approval_policy.policy must be 'owner' or 'auto_when_evidence_verified'")
    wait = raw.get("max_wait_seconds", 900)
    if not isinstance(wait, int) or isinstance(wait, bool) or not 0 <= wait <= 86400:
        raise TypeError("approval_policy.max_wait_seconds must be an int in [0, 86400]")
    return {"policy": policy, "max_wait_seconds": wait} if policy != "owner" else default


def _normalize_spec(raw: dict[str, Any], *, mission_id: str | None = None) -> dict[str, Any]:
    _closed(raw, _ALLOWED_SPEC_KEYS, "mission spec")
    schema = raw.get("schema", MISSION_SPEC_SCHEMA)
    if schema != MISSION_SPEC_SCHEMA:
        raise ValueError(f"mission spec schema must be {MISSION_SPEC_SCHEMA!r}")
    mid = mission_id or _bounded_text(raw.get("mission_id"), "mission_id", 68)
    if not mid:
        digest = hashlib.sha256(
            (str(raw.get("title") or "") + "\0" + str(raw.get("objective") or "") + "\0" + _now()).encode()
        ).hexdigest()[:20]
        mid = f"msn-{digest}"
    if not MISSION_ID_RE.fullmatch(mid):
        raise ValueError("mission_id is invalid")
    final_approval = raw.get("final_approval_required", True)
    if not isinstance(final_approval, bool):
        raise TypeError("final_approval_required must be boolean")
    approval_policy = _normalize_approval_policy(raw.get("approval_policy"))
    return {
        "schema": MISSION_SPEC_SCHEMA,
        "mission_id": mid,
        "title": _bounded_text(raw.get("title"), "title", MAX_TITLE, required=True),
        "objective": _bounded_text(raw.get("objective"), "objective", MAX_OBJECTIVE, required=True),
        "owner_profile": _bounded_text(raw.get("owner_profile") or "default", "owner_profile", 128, required=True),
        "acceptance_criteria": _normalize_acceptance(raw.get("acceptance_criteria")),
        "context_refs": _normalize_context(raw.get("context_refs")),
        "skills": _normalize_skills(raw.get("skills")),
        "final_approval_required": final_approval,
        "approval_policy": approval_policy,
    }


def _row_to_mission(db: sqlite3.Connection, row: sqlite3.Row, *, include_events: bool = False) -> dict[str, Any]:
    spec = json.loads(row["spec_json"])
    attachments = [
        dict(r)
        for r in db.execute(
            "SELECT kind,ref,relationship,state,evidence_ref,verified,created_at,updated_at "
            "FROM attachments WHERE mission_id=? ORDER BY kind,ref",
            (row["mission_id"],),
        ).fetchall()
    ]
    approval = json.loads(row["approval_json"] or "{}")
    value: dict[str, Any] = {
        "schema": MISSION_SCHEMA,
        "schema_version": SCHEMA_VERSION,
        **spec,
        "status": row["status"],
        "version": int(row["version"]),
        "approval": approval,
        "attachments": attachments,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    if include_events:
        value["events"] = [
            {
                "schema": MISSION_EVENT_SCHEMA,
                **dict(r),
                "details": json.loads(r["details_json"] or "{}"),
            }
            for r in db.execute(
                "SELECT seq,event_type,from_status,to_status,reason_sha256,details_json,created_at "
                "FROM mission_events WHERE mission_id=? ORDER BY seq DESC LIMIT 200",
                (row["mission_id"],),
            ).fetchall()
        ]
    return value


def _get_row(db: sqlite3.Connection, mission_id: str) -> sqlite3.Row:
    if not MISSION_ID_RE.fullmatch(mission_id):
        raise ValueError("mission_id is invalid")
    row = db.execute("SELECT * FROM missions WHERE mission_id=?", (mission_id,)).fetchone()
    if row is None:
        raise LookupError(f"mission {mission_id!r} not found")
    return row


def _event(
    db: sqlite3.Connection,
    mission_id: str,
    event_type: str,
    *,
    from_status: str = "",
    to_status: str = "",
    reason: str = "",
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    reason_sha = hashlib.sha256(reason.encode()).hexdigest() if reason else ""
    detail_value = details or {}
    db.execute(
        "INSERT INTO mission_events(mission_id,event_type,from_status,to_status,reason_sha256,details_json,created_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (mission_id, event_type, from_status, to_status, reason_sha, json.dumps(detail_value, sort_keys=True), _now()),
    )
    return {
        "mission_id": mission_id,
        "event_type": event_type,
        "from_status": from_status,
        "to_status": to_status,
        "reason_sha256": reason_sha,
        "details": detail_value,
    }


def _publish_live_event(notice: dict[str, Any] | None, hermes_root: Path | None) -> None:
    """Publish a wake-up only after the authoritative Mission commit succeeds."""
    if notice is None:
        return
    try:
        import operator_live_events as live_events

        live_events.publish_event(
            topic="mission",
            kind=str(notice["event_type"]),
            subject_type="mission",
            subject_id=str(notice["mission_id"]),
            mission_id=str(notice["mission_id"]),
            source="mission-runtime",
            payload={
                "from_status": notice.get("from_status", ""),
                "to_status": notice.get("to_status", ""),
                "reason_sha256": notice.get("reason_sha256", ""),
                "details": notice.get("details", {}),
            },
            hermes_root=_root(hermes_root),
        )
    except (ImportError, OSError, RuntimeError, TypeError, ValueError, sqlite3.Error):
        return

def _audit(tool: str, policy: op.OperatorPolicy, *, dry_run: bool, success: bool, changed: bool, mission_id: str = "", summary: str = "") -> None:
    try:
        op.audit_record(
            tool=tool,
            level=policy.level,
            apply_mode=policy.apply_mode,
            dry_run=dry_run,
            success=success,
            changed=changed,
            summary=summary,
            extra={"mission_id": mission_id},
        )
    except (OSError, TypeError, ValueError):
        return


def _error(exc: Exception, code: str, action: str) -> str:
    return json.dumps(op.error_from_exception(exc, layer="operator", code=code, suggested_action=action))


def hermes_mission_create(
    mission_json: str,
    confirm: bool = False,
    dry_run: bool = True,
    hermes_root: Path | None = None,
) -> str:
    policy = op.OperatorPolicy()
    try:
        policy.require_level("workspace")
        policy.require_mutation(dry_run)
        raw = json.loads(mission_json)
        if not isinstance(raw, dict):
            raise TypeError("mission_json must contain an object")
        spec = _normalize_spec(raw)
        if not spec["final_approval_required"]:
            policy.require_owner(dry_run)
        effective_dry = policy.effective_dry_run(dry_run)
        if not effective_dry and not confirm:
            raise PermissionError("direct mission creation requires confirm=true")
        plan = {
            "success": True,
            "schema_version": SCHEMA_VERSION,
            "tool": "hermes_mission_create",
            "mission_id": spec["mission_id"],
            "status": "draft",
            "changed": not effective_dry,
            "dry_run": effective_dry,
        }
        if effective_dry:
            _audit("hermes_mission_create", policy, dry_run=True, success=True, changed=False, mission_id=spec["mission_id"], summary="mission create planned")
            return json.dumps(plan)
        path = _db_path(hermes_root)
        with _connect(path, write=True) as db:
            _begin_write(db)
            if db.execute("SELECT 1 FROM missions WHERE mission_id=?", (spec["mission_id"],)).fetchone():
                raise ValueError("mission already exists")
            now = _now()
            db.execute(
                "INSERT INTO missions(mission_id,spec_json,status,version,approval_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                (spec["mission_id"], json.dumps(spec, sort_keys=True), "draft", 1, "{}", now, now),
            )
            live_notice = _event(db, spec["mission_id"], "mission.created", to_status="draft")
            db.commit()
        _publish_live_event(live_notice, hermes_root)
        _audit("hermes_mission_create", policy, dry_run=False, success=True, changed=True, mission_id=spec["mission_id"], summary="mission created")
        return json.dumps(plan)
    except (ValueError, TypeError, json.JSONDecodeError, PermissionError, OSError, sqlite3.Error) as exc:
        _audit("hermes_mission_create", policy, dry_run=dry_run, success=False, changed=False, summary="mission create rejected")
        return _error(exc, "MISSION_CREATE_REJECTED", "Check mission schema and Operator workspace/direct policy.")

def hermes_mission_get(mission_id: str, hermes_root: Path | None = None) -> str:
    policy = op.OperatorPolicy()
    try:
        policy.require_level("read_only")
        with _connect(_db_path(hermes_root), write=False) as db:
            value = _row_to_mission(db, _get_row(db, mission_id), include_events=True)
        _audit("hermes_mission_get", policy, dry_run=True, success=True, changed=False, mission_id=mission_id, summary="mission read")
        return json.dumps({"success": True, **value})
    except FileNotFoundError:
        return json.dumps({"success": True, "schema_version": SCHEMA_VERSION, "mission_id": mission_id, "found": False})
    except (ValueError, LookupError, PermissionError, OSError, sqlite3.Error) as exc:
        return _error(exc, "MISSION_READ_FAILED", "Check mission id and Operator read access.")


def hermes_mission_list(status: str = "", limit: int = 50, hermes_root: Path | None = None) -> str:
    policy = op.OperatorPolicy()
    try:
        policy.require_level("read_only")
        if status and status not in STATUSES:
            raise ValueError("status filter is invalid")
        limit = max(1, min(int(limit), MAX_LIST))
        path = _db_path(hermes_root)
        if not path.is_file():
            return json.dumps({"success": True, "schema_version": SCHEMA_VERSION, "missions": [], "count": 0})
        with _connect(path, write=False) as db:
            if status:
                rows = db.execute("SELECT * FROM missions WHERE status=? ORDER BY updated_at DESC LIMIT ?", (status, limit)).fetchall()
            else:
                rows = db.execute("SELECT * FROM missions ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
            missions = [_row_to_mission(db, row) for row in rows]
        return json.dumps({"success": True, "schema_version": SCHEMA_VERSION, "missions": missions, "count": len(missions)})
    except (ValueError, PermissionError, OSError, sqlite3.Error) as exc:
        return _error(exc, "MISSION_LIST_FAILED", "Check status/limit and Operator read access.")


def hermes_mission_update(
    mission_id: str,
    patch_json: str,
    confirm: bool = False,
    dry_run: bool = True,
    hermes_root: Path | None = None,
) -> str:
    policy = op.OperatorPolicy()
    try:
        policy.require_level("workspace")
        policy.require_mutation(dry_run)
        patch = json.loads(patch_json)
        if not isinstance(patch, dict):
            raise TypeError("patch_json must contain an object")
        _closed(patch, _ALLOWED_PATCH_KEYS, "mission patch")
        effective_dry = policy.effective_dry_run(dry_run)
        if not effective_dry and not confirm:
            raise PermissionError("direct mission update requires confirm=true")
        path = _db_path(hermes_root)

        def validate(row: sqlite3.Row, db: sqlite3.Connection) -> dict[str, Any]:
            if row["status"] in TERMINAL_STATUSES:
                raise ValueError("terminal missions cannot be edited")
            if any(key in patch for key in ("acceptance_criteria", "owner_profile")):
                attached = db.execute("SELECT 1 FROM attachments WHERE mission_id=? LIMIT 1", (mission_id,)).fetchone()
                if row["status"] != "draft" or attached:
                    raise ValueError("acceptance criteria and owner_profile freeze once mission work is attached or started")
            old_spec = json.loads(row["spec_json"])
            candidate = dict(old_spec)
            candidate.update(patch)
            candidate["mission_id"] = mission_id
            return _normalize_spec(candidate, mission_id=mission_id)

        if effective_dry:
            with _connect(path, write=False) as db:
                spec = validate(_get_row(db, mission_id), db)
            return json.dumps({"success": True, "schema_version": SCHEMA_VERSION, "tool": "hermes_mission_update", "mission_id": mission_id, "changed": False, "dry_run": True, "spec": spec})
        with _connect(path, write=True) as db:
            _begin_write(db)
            row = _get_row(db, mission_id)
            spec = validate(row, db)
            version = int(row["version"]) + 1
            now = _now()
            db.execute("UPDATE missions SET spec_json=?,version=?,updated_at=? WHERE mission_id=?", (json.dumps(spec, sort_keys=True), version, now, mission_id))
            live_notice = _event(db, mission_id, "mission.updated", details={"version": version, "fields": sorted(patch)})
            db.commit()
        _publish_live_event(live_notice, hermes_root)
        _audit("hermes_mission_update", policy, dry_run=False, success=True, changed=True, mission_id=mission_id, summary="mission updated")
        return json.dumps({"success": True, "schema_version": SCHEMA_VERSION, "tool": "hermes_mission_update", "mission_id": mission_id, "version": version, "changed": True})
    except (ValueError, LookupError, TypeError, json.JSONDecodeError, PermissionError, OSError, sqlite3.Error) as exc:
        return _error(exc, "MISSION_UPDATE_REJECTED", "Check patch schema and mission lifecycle state.")

def hermes_mission_attach(
    mission_id: str,
    kind: str,
    ref: str,
    relationship: str = "contains",
    state: str = "unknown",
    evidence_ref: str = "",
    confirm: bool = False,
    dry_run: bool = True,
    hermes_root: Path | None = None,
) -> str:
    policy = op.OperatorPolicy()
    try:
        policy.require_level("workspace")
        policy.require_mutation(dry_run)
        if kind not in ATTACHMENT_KINDS:
            raise ValueError("attachment kind is invalid")
        ref = _bounded_text(ref, "attachment ref", 256, required=True)
        if not REF_RE.fullmatch(ref):
            raise ValueError("attachment ref contains unsupported characters")
        if kind == "workflow" and not WORKFLOW_REF_RE.fullmatch(ref):
            raise ValueError("workflow attachment ref must be a canonical workflow id")
        relationship = _bounded_text(relationship, "relationship", 64, required=True)
        if relationship.startswith(SUPERSEDED_PREFIX):
            raise PermissionError("public mission attachment cannot assert a superseded relationship")
        if state not in ATTACHMENT_STATES:
            raise ValueError("attachment state is invalid")
        if state == "succeeded":
            raise PermissionError("public mission attachment cannot assert succeeded state")
        if state == "cancelled":
            raise PermissionError("public mission attachment cannot assert cancelled state")
        evidence_ref = _bounded_text(evidence_ref, "evidence_ref", 256)
        effective_dry = policy.effective_dry_run(dry_run)
        if not effective_dry and not confirm:
            raise PermissionError("direct mission attachment requires confirm=true")
        path = _db_path(hermes_root)

        def validate(db: sqlite3.Connection) -> None:
            mission_row = _get_row(db, mission_id)
            if mission_row["status"] in TERMINAL_STATUSES:
                raise ValueError("terminal missions cannot be modified")
            count = int(db.execute("SELECT COUNT(*) FROM attachments WHERE mission_id=?", (mission_id,)).fetchone()[0])
            exists = db.execute("SELECT 1 FROM attachments WHERE mission_id=? AND kind=? AND ref=?", (mission_id, kind, ref)).fetchone()
            if count >= MAX_ATTACHMENTS and not exists:
                raise ValueError("mission attachment cap reached")

        if effective_dry:
            with _connect(path, write=False) as db:
                validate(db)
            return json.dumps({"success": True, "schema_version": SCHEMA_VERSION, "tool": "hermes_mission_attach", "mission_id": mission_id, "kind": kind, "ref": ref, "changed": False, "dry_run": True})
        now = _now()
        with _connect(path, write=True) as db:
            _begin_write(db)
            validate(db)
            db.execute(
                "INSERT INTO attachments(mission_id,kind,ref,relationship,state,evidence_ref,verified,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(mission_id,kind,ref) DO UPDATE SET relationship=excluded.relationship,state=excluded.state,evidence_ref=excluded.evidence_ref,verified=0,updated_at=excluded.updated_at",
                (mission_id, kind, ref, relationship, state, evidence_ref, 0, now, now),
            )
            db.execute("UPDATE missions SET version=version+1,updated_at=? WHERE mission_id=?", (now, mission_id))
            live_notice = _event(db, mission_id, "mission.attachment", details={"kind": kind, "ref": ref, "relationship": relationship, "state": state})
            db.commit()
        _publish_live_event(live_notice, hermes_root)
        _audit("hermes_mission_attach", policy, dry_run=False, success=True, changed=True, mission_id=mission_id, summary="mission attachment updated")
        return json.dumps({"success": True, "schema_version": SCHEMA_VERSION, "tool": "hermes_mission_attach", "mission_id": mission_id, "kind": kind, "ref": ref, "changed": True})
    except (ValueError, LookupError, PermissionError, OSError, sqlite3.Error) as exc:
        return _error(exc, "MISSION_ATTACH_REJECTED", "Check attachment kind/ref, cap, and mutation policy.")

def record_attachment_state(
    mission_id: str,
    kind: str,
    ref: str,
    state: str,
    *,
    evidence_ref: str = "",
    verified: bool = False,
    hermes_root: Path | None = None,
) -> bool:
    """Internal lifecycle bridge; successful state requires verified evidence."""
    if kind not in ATTACHMENT_KINDS or state not in ATTACHMENT_STATES:
        return False
    if kind == "workflow" and not WORKFLOW_REF_RE.fullmatch(ref):
        return False
    evidence_ref = evidence_ref[:256]
    if state == "succeeded" and (not verified or not evidence_ref):
        return False
    path = _db_path(hermes_root)
    if not path.is_file():
        return False
    try:
        with _connect(path, write=True) as db:
            _begin_write(db)
            row = db.execute(
                "SELECT state,evidence_ref,verified FROM attachments WHERE mission_id=? AND kind=? AND ref=?",
                (mission_id, kind, ref),
            ).fetchone()
            if row is None:
                return False
            now = _now()
            verified_value = 1 if verified and state == "succeeded" else 0
            # Item 327: the delegation reconcile bridge re-drives this on every
            # ~1s poll. An unchanged (state, evidence_ref, verified) tuple is a
            # heartbeat, not a transition — skip the UPDATE, the missions.version
            # bump, the mission.attachment_state event row, and the live-event
            # publish. Live shape pre-fix: 392,134 of 395,581 event rows were
            # state-unchanged spam (~15-21k per 4h promote-verify mission).
            if (
                str(row["state"]) == state
                and str(row["evidence_ref"] or "") == evidence_ref
                and int(row["verified"] or 0) == verified_value
            ):
                db.rollback()
                return True
            db.execute("UPDATE attachments SET state=?,evidence_ref=?,verified=?,updated_at=? WHERE mission_id=? AND kind=? AND ref=?", (state, evidence_ref, verified_value, now, mission_id, kind, ref))
            db.execute("UPDATE missions SET version=version+1,updated_at=? WHERE mission_id=?", (now, mission_id))
            live_notice = _event(db, mission_id, "mission.attachment_state", details={"kind": kind, "ref": ref, "state": state, "verified": bool(verified_value)})
            db.commit()
        _publish_live_event(live_notice, hermes_root)
        return True
    except (OSError, sqlite3.Error):
        return False


def _resolve_successor(attachments: dict[str, dict[str, Any]], ref: str) -> str | None:
    """Follow ``superseded_by`` markers to the live end of a retry chain.

    Returns the ref of the first attachment that is not itself marked, or
    ``None`` when a marker dangles, leaves the mission, or loops.
    """
    seen: set[str] = set()
    current = ref
    for _ in range(MAX_SUPERSEDE_CHAIN):
        att = attachments.get(current)
        if att is None or current in seen:
            return None
        seen.add(current)
        relationship = str(att.get("relationship") or "")
        if not relationship.startswith(SUPERSEDED_PREFIX):
            return current
        current = relationship[len(SUPERSEDED_PREFIX):]
    return None


def supersede_delegation_attachment(
    mission_id: str,
    ref: str,
    successor_ref: str,
    *,
    hermes_root: Path | None = None,
) -> bool:
    """Mark a *failed or cancelled* delegation attempt as replaced by a successor.

    Internal bridge (not an MCP tool). Refuses unless, inside one write
    transaction: the Mission is not terminal; both refs are delegation
    attachments of this Mission; the old attempt is authoritatively
    ``failed``/``cancelled`` (re-observed from the delegation store, never from
    the attachment's cached state); and the successor is a different attempt
    whose chain does not lead back to the old one. A live, running or succeeded
    attempt can never be superseded, so this cannot hide unfinished or
    successful work. Repeating the same call is idempotent.
    """
    if not REF_RE.fullmatch(ref) or not REF_RE.fullmatch(successor_ref) or ref == successor_ref:
        return False
    path = _db_path(hermes_root)
    if not path.is_file():
        return False
    try:
        root = _root(hermes_root)
        with _connect(path, write=True) as db:
            _begin_write(db)
            mission = _row_to_mission(db, _get_row(db, mission_id))
            if mission["status"] in TERMINAL_STATUSES:
                db.rollback()
                return False
            by_ref = {a["ref"]: a for a in mission["attachments"] if a["kind"] == "delegation"}
            old, new = by_ref.get(ref), by_ref.get(successor_ref)
            if old is None or new is None:
                db.rollback()
                return False
            marker = f"{SUPERSEDED_PREFIX}{successor_ref}"
            if str(old.get("relationship") or "") == marker:
                db.commit()
                return True
            if str(old.get("relationship") or "").startswith(SUPERSEDED_PREFIX):
                db.rollback()
                return False  # already superseded by a different successor
            if _resolve_successor(by_ref, successor_ref) in (None, ref):
                db.rollback()
                return False
            state, _verified, _authority = _delegation_state(root, mission_id, old)
            if state not in ("failed", "cancelled"):
                db.rollback()
                return False
            now = _now()
            db.execute(
                "UPDATE attachments SET relationship=?,updated_at=? WHERE mission_id=? AND kind='delegation' AND ref=?",
                (marker, now, mission_id, ref),
            )
            db.execute("UPDATE missions SET version=version+1,updated_at=? WHERE mission_id=?", (now, mission_id))
            live_notice = _event(db, mission_id, "mission.attachment_superseded",
                                 details={"kind": "delegation", "ref": ref, "successor": successor_ref})
            db.commit()
        _publish_live_event(live_notice, hermes_root)
        return True
    except (LookupError, OSError, sqlite3.Error):
        return False


def reserve_delegation_attachment(
    mission_id: str,
    delegation_id: str,
    *,
    evidence_ref: str,
    hermes_root: Path | None = None,
) -> bool:
    """Private reservation bridge committed before any delegation backend call.

    Repeating the same reservation is idempotent.  Existing lifecycle state is
    never downgraded, and a terminal Mission cannot acquire new work.
    """
    if not REF_RE.fullmatch(delegation_id) or not evidence_ref:
        return False
    path = _db_path(hermes_root)
    if not path.is_file():
        return False
    try:
        with _connect(path, write=True) as db:
            _begin_write(db)
            mission = _get_row(db, mission_id)
            existing = db.execute(
                "SELECT state,evidence_ref FROM attachments WHERE mission_id=? AND kind='delegation' AND ref=?",
                (mission_id, delegation_id),
            ).fetchone()
            if mission["status"] in TERMINAL_STATUSES and existing is None:
                db.rollback()
                return False
            if existing is not None:
                existing_ref = str(existing["evidence_ref"] or "")
                if existing_ref not in {"", evidence_ref}:
                    # Item 252 (2026-10-11): a legacy-format reservation for
                    # the SAME delegation row ('delegation:<id>', written by
                    # pre-contract-bridge reconcile/cancel syncs) is the
                    # idempotent reservation this call repeats — rejecting it
                    # poisoned every re-drive of rows the old syncs touched
                    # (live: dlg-c51c61e4 refused 'Mission delegation
                    # reservation was rejected'). Upgrade it to the canonical
                    # contract: form instead of refusing.
                    if existing_ref == f"delegation:{delegation_id}":
                        db.execute(
                            "UPDATE attachments SET evidence_ref=?,updated_at=? WHERE mission_id=? AND kind='delegation' AND ref=?",
                            (evidence_ref, _now(), mission_id, delegation_id),
                        )
                        db.commit()
                        return True
                    db.rollback()
                    return False
                db.commit()
                return True
            count = int(db.execute("SELECT COUNT(*) FROM attachments WHERE mission_id=?", (mission_id,)).fetchone()[0])
            if count >= MAX_ATTACHMENTS:
                db.rollback()
                return False
            now = _now()
            db.execute(
                "INSERT INTO attachments(mission_id,kind,ref,relationship,state,evidence_ref,verified,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (mission_id, "delegation", delegation_id, "contains", "pending", evidence_ref[:256], 0, now, now),
            )
            db.execute("UPDATE missions SET version=version+1,updated_at=? WHERE mission_id=?", (now, mission_id))
            _event(db, mission_id, "mission.delegation_reserved", details={"kind": "delegation", "ref": delegation_id})
            db.commit()
        return True
    except (LookupError, OSError, sqlite3.Error):
        return False

def _workflow_state(root: Path, ref: str) -> str:
    if not WORKFLOW_REF_RE.fullmatch(ref):
        return "unknown"
    base = (root / "swarm-workflows").resolve()
    path = (base / f"{ref}.json").resolve()
    if path.parent != base or not path.is_file():
        return "unknown"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "unknown"
    status = raw.get("status")
    return {
        "running": "running",
        "blocked": "blocked",
        "awaiting_approval": "blocked",
        "done": "succeeded",
    }.get(status, "unknown")


def _delegation_state(root: Path, mission_id: str, attachment: dict[str, Any]) -> tuple[str, bool, int | None]:
    """Re-observe one delegation from its authoritative durable lifecycle."""
    try:
        import operator_delegations as delegations

        payload = json.loads(delegations.hermes_delegation_reconcile(str(attachment["ref"]), apply=False, hermes_root=root))
    except (ImportError, KeyError, TypeError, ValueError, json.JSONDecodeError, OSError, sqlite3.Error):
        return "blocked", False, None
    row = payload.get("delegation")
    if not payload.get("success") or not isinstance(row, dict):
        return "blocked", False, None
    if str(row.get("mission_id") or "") != mission_id:
        return "blocked", False, None
    authority_version = int(row.get("authority_version") or 0)
    if bool(row.get("cancellation_in_progress")) or (
        bool(row.get("cancel_requested")) and str(row.get("state") or "") != "cancelled"
    ):
        return "blocked", False, authority_version
    state = {
        "reserved": "pending",
        "queued": "pending",
        "running": "running",
        "reconciling": "blocked",
        "succeeded": "succeeded",
        "failed": "failed",
        "cancelled": "cancelled",
    }.get(str(row.get("state") or ""), "blocked")
    if state != "succeeded":
        return state, False, authority_version
    contract_sha = str(row.get("contract_sha256") or "")
    expected_evidence = f"contract:{contract_sha}" if contract_sha else ""
    verified = (
        bool(expected_evidence)
        and str(row.get("validation_verdict") or "") == "SATISFIED"
        and str(payload.get("evidence_ref") or "") == expected_evidence
    )
    return ("succeeded", True, authority_version) if verified else ("blocked", False, authority_version)


class MissionSupersedeError(Exception):
    """Raised by supersede_mission_node when the marker is refused."""


class OperatorCompletionError(Exception):
    """Raised by record_operator_completion when the receipt is refused."""


def _mission_objective_digest(spec: dict[str, Any]) -> str:
    """Stable SHA-256 of a mission's objective text (marker anchor)."""
    return hashlib.sha256(
        str(spec.get("objective") or "").encode()
    ).hexdigest()


def supersede_mission_node(
    mission_id: str,
    node_id: str,
    successor_mission_id: str,
    *,
    reason: str,
    evidence_ref: str = "",
    hermes_root: Path | None = None,
) -> dict[str, Any]:
    """Mark a *failed* routine plan node as discharged by a completed successor.

    Routine outcomes are attempt-level: a failed attempt whose objective later
    landed (via a completed successor mission, inside or outside the native
    rails) is bookkeeping residue in the routine_completion denominator, not
    unfinished work the rails still own. This marker records that discharge on
    the FAILED MISSION (not on the node row, which a caller could forge) with
    anti-gaming guards that fail closed:

    - predecessor mission must exist and carry a terminal-``failed`` plan node
      with exactly ``node_id``;
    - successor mission must exist and be ``completed``;
    - the marker embeds the predecessor objective's SHA-256 digest at write
      time; the probe re-verifies the digest before honouring the marker, so
      objective-text tampering voids the discharge (the marker is evidence
      -bound, never self-certifying);
    - ``reason`` is bounded text and ``evidence_ref`` must point at a real
      artifact path (``*/*`` shape at minimum) so every discharge is auditable;
    - repeating the same call is idempotent; a different successor for the same
      node is refused.

    The marker NEVER touches the successor (a completed mission is immutable
    history) and never flips the failed node's state — the probe reads the
    discharge separately, so a forged or stale marker just stops being
    honoured (fail closed) instead of corrupting attempt truth.
    """
    if not MISSION_ID_RE.fullmatch(mission_id) or not MISSION_ID_RE.fullmatch(successor_mission_id):
        raise MissionSupersedeError("mission_id is invalid")
    if not node_id or len(node_id) > 128:
        raise MissionSupersedeError("node_id is invalid")
    reason = _bounded_text(reason, "supersede reason", 256, required=True)
    evidence_ref = _bounded_text(evidence_ref, "evidence_ref", 256)
    if "/" not in evidence_ref:
        raise MissionSupersedeError("evidence_ref must point at a real artifact path")
    path = _db_path(hermes_root)
    if not path.is_file():
        raise MissionSupersedeError("missions store missing")
    now = _now()
    try:
        with _connect(path, write=True) as db:
            _begin_write(db)
            # plan_nodes is an additive table owned by the plan module; make
            # sure it exists in this store before reading it.
            import operator_mission_plan as _plan

            _plan._init_plan_tables(db)
            _begin_write(db)
            pred_row = _get_row(db, mission_id)
            succ_row = db.execute(
                "SELECT status FROM missions WHERE mission_id=?", (successor_mission_id,)
            ).fetchone()
            if succ_row is None:
                raise MissionSupersedeError("successor mission not found")
            if str(succ_row["status"]) != "completed":
                raise MissionSupersedeError("successor mission is not completed")
            node = db.execute(
                "SELECT state FROM plan_nodes WHERE mission_id=? AND node_id=?",
                (mission_id, node_id),
            ).fetchone()
            if node is None:
                raise MissionSupersedeError("plan node not found")
            if str(node["state"]) != "failed":
                raise MissionSupersedeError("plan node is not in failed state")
            spec = json.loads(pred_row["spec_json"])
            digest = _mission_objective_digest(spec)
            marker = json.dumps(
                {
                    "successor_mission_id": successor_mission_id,
                    "objective_sha256": digest,
                    "reason": reason,
                    "evidence_ref": evidence_ref,
                },
                sort_keys=True,
            )
            # scan this node's prior marker events for idempotency/conflict
            prior = db.execute(
                "SELECT details_json FROM mission_events WHERE mission_id=? "
                "AND event_type='mission.node_superseded' ORDER BY seq",
                (mission_id,),
            ).fetchall()
            for row in prior:
                try:
                    details = json.loads(row["details_json"] or "{}")
                except (TypeError, ValueError):
                    continue
                if str(details.get("node_id") or "") != node_id:
                    continue
                if str(details.get("successor_mission_id") or "") == successor_mission_id:
                    db.commit()
                    return {"superseded": True, "idempotent": True, "changed": False,
                            "mission_id": mission_id, "node_id": node_id,
                            "successor_mission_id": successor_mission_id}
                raise MissionSupersedeError(
                    "node already superseded by a different successor"
                )
            live_notice = _event(
                db,
                mission_id,
                "mission.node_superseded",
                details={
                    "node_id": node_id,
                    "marker": marker,
                    "reason": reason,
                    "evidence_ref": evidence_ref,
                    "successor_mission_id": successor_mission_id,
                    "objective_sha256": digest,
                },
            )
            db.execute(
                "UPDATE missions SET version=version+1,updated_at=? WHERE mission_id=?",
                (now, mission_id),
            )
            db.commit()
        _publish_live_event(live_notice, hermes_root)
        _audit(
            "supersede_mission_node", op.OperatorPolicy(), dry_run=False,
            success=True, changed=True, mission_id=mission_id,
            summary=f"node {node_id} discharged by {successor_mission_id}",
        )
        return {"superseded": True, "idempotent": False, "changed": True,
                "mission_id": mission_id, "node_id": node_id,
                "successor_mission_id": successor_mission_id}
    except MissionSupersedeError:
        raise
    except (LookupError, OSError, sqlite3.Error, ValueError) as exc:
        raise MissionSupersedeError(f"supersede failed: {exc}") from exc


def record_operator_completion(
    mission_id: str,
    node_id: str,
    *,
    reason: str,
    evidence_ref: str,
    anchor_url: str = "",
    hermes_root: Path | None = None,
) -> dict[str, Any]:
    """Record an operator-anchored completion receipt on a failed node.

    The sanctioned second discharge escape (backfill_routine_discharge census:
    "live debt until a native retry mission completes or the rails record an
    operator-anchored completion"): a failed routine attempt whose objective
    verifiably landed OUTSIDE the native rails — typically a merged upstream
    PR or an in-mission retry whose receipts exist as artifacts — is
    bookkeeping residue, not unfinished work the rails own.

    Anti-gaming guards, all fail-closed (the supersede shape, minus the
    successor-mission requirement, plus a network-verifiable anchor):

    - the node exists and is terminal-``failed``;
    - ``anchor_url`` MUST be an https URL naming an immutable, publicly
      verifiable receipt (a merged PR, commit, or release). The caller is
      expected to have verified the anchor; the probe re-checks the digest;
    - the receipt embeds the predecessor objective's SHA-256 digest at write
      time, so objective-text tampering voids it (evidence-bound, never
      self-certifying);
    - ``reason`` is bounded text; ``evidence_ref`` must point at a real
      artifact path (``*/*`` shape at minimum);
    - repeat calls are idempotent; a different anchor for the same node is
      refused;
    - the marker NEVER flips the failed node's state — the probe reads the
      receipt separately, so a forged or stale receipt just stops being
      honoured (fail closed) instead of corrupting attempt truth.
    """
    if not MISSION_ID_RE.fullmatch(mission_id):
        raise OperatorCompletionError("mission_id is invalid")
    if not node_id or len(node_id) > 128:
        raise OperatorCompletionError("node_id is invalid")
    reason = _bounded_text(reason, "operator completion reason", 256, required=True)
    evidence_ref = _bounded_text(evidence_ref, "evidence_ref", 256)
    anchor_url = _bounded_text(anchor_url, "anchor_url", 256)
    if "/" not in evidence_ref:
        raise OperatorCompletionError("evidence_ref must point at a real artifact path")
    if not anchor_url.startswith("https://"):
        raise OperatorCompletionError(
            "anchor_url is required and must be an https URL"
        )
    path = _db_path(hermes_root)
    if not path.is_file():
        raise OperatorCompletionError("missions store missing")
    now = _now()
    try:
        with _connect(path, write=True) as db:
            _begin_write(db)
            pred_row = _get_row(db, mission_id)
            node = db.execute(
                "SELECT state FROM plan_nodes WHERE mission_id=? AND node_id=?",
                (mission_id, node_id),
            ).fetchone()
            if node is None:
                raise OperatorCompletionError("plan node not found")
            if str(node["state"]) != "failed":
                raise OperatorCompletionError("plan node is not in failed state")
            spec = json.loads(pred_row["spec_json"])
            digest = _mission_objective_digest(spec)
            marker = json.dumps(
                {
                    "anchor_url": anchor_url,
                    "objective_sha256": digest,
                    "reason": reason,
                    "evidence_ref": evidence_ref,
                },
                sort_keys=True,
            )
            # scan this node's prior receipt events for idempotency/conflict
            prior = db.execute(
                "SELECT details_json FROM mission_events WHERE mission_id=? "
                "AND event_type='mission.node_operator_completed' ORDER BY seq",
                (mission_id,),
            ).fetchall()
            for row in prior:
                try:
                    details = json.loads(row["details_json"] or "{}")
                except (TypeError, ValueError):
                    continue
                if str(details.get("node_id") or "") != node_id:
                    continue
                if str(details.get("marker") or "") == marker:
                    db.commit()
                    return {"operator_completed": True, "idempotent": True,
                            "changed": False, "mission_id": mission_id,
                            "node_id": node_id, "anchor_url": anchor_url}
                raise OperatorCompletionError(
                    "node already operator-completed with a different receipt"
                )
            live_notice = _event(
                db,
                mission_id,
                "mission.node_operator_completed",
                details={
                    "node_id": node_id,
                    "marker": marker,
                    "reason": reason,
                    "evidence_ref": evidence_ref,
                    "anchor_url": anchor_url,
                    "objective_sha256": digest,
                },
            )
            db.execute(
                "UPDATE missions SET version=version+1,updated_at=? WHERE mission_id=?",
                (now, mission_id),
            )
            db.commit()
        _publish_live_event(live_notice, hermes_root)
        _audit(
            "record_operator_completion", op.OperatorPolicy(), dry_run=False,
            success=True, changed=True, mission_id=mission_id,
            summary=f"node {node_id} operator-completed (anchor {anchor_url})",
        )
        return {"operator_completed": True, "idempotent": False, "changed": True,
                "mission_id": mission_id, "node_id": node_id,
                "anchor_url": anchor_url}
    except OperatorCompletionError:
        raise
    except (LookupError, OSError, sqlite3.Error, ValueError) as exc:
        raise OperatorCompletionError(f"operator completion failed: {exc}") from exc


def _is_operator_completed_node(
    db: sqlite3.Connection,
    mission_id: str,
    node_id: str,
) -> str:
    """Verify an operator-anchored completion receipt end to end; returns the
    anchor URL when the receipt is real, else ``""``.

    Guards, all fail-closed: receipt present; predecessor objective digest
    matches the digest recorded at write time; the node is STILL
    terminal-failed; the receipt carries a non-empty https anchor URL.
    """
    rows = db.execute(
        "SELECT details_json FROM mission_events WHERE mission_id=? "
        "AND event_type='mission.node_operator_completed' ORDER BY seq",
        (mission_id,),
    ).fetchall()
    marker = None
    for r in rows:
        try:
            details = json.loads(r[0] or "{}")
        except (TypeError, ValueError):
            continue
        if str(details.get("node_id") or "") == node_id:
            marker = details
    if not isinstance(marker, dict):
        return ""
    pred_row = db.execute(
        "SELECT spec_json FROM missions WHERE mission_id=?", (mission_id,)
    ).fetchone()
    if pred_row is None:
        return ""
    try:
        spec = json.loads(pred_row[0])
    except (TypeError, ValueError):
        return ""
    if _mission_objective_digest(spec) != str(marker.get("objective_sha256") or ""):
        return ""
    has_plan_nodes = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='plan_nodes'"
    ).fetchone()
    if not has_plan_nodes:
        return ""
    node = db.execute(
        "SELECT state FROM plan_nodes WHERE mission_id=? AND node_id=?",
        (mission_id, node_id),
    ).fetchone()
    if node is None or str(node[0]) != "failed":
        return ""
    anchor = str(marker.get("anchor_url") or "")
    if not anchor.startswith("https://"):
        return ""
    return anchor


def list_operator_completion_receipts(
    mission_id: str,
    *,
    hermes_root: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Read raw operator-anchored completion receipts for a mission's nodes,
    keyed by node_id. Unfiltered by design — the probe re-verifies each one
    (digest + terminal-failed node + https anchor) before honouring it."""
    path = _db_path(hermes_root)
    if not path.is_file():
        return {}
    out: dict[str, dict[str, Any]] = {}
    try:
        with _connect(path, write=False) as db:
            rows = db.execute(
                "SELECT details_json FROM mission_events WHERE mission_id=? "
                "AND event_type='mission.node_operator_completed' ORDER BY seq",
                (mission_id,),
            ).fetchall()
        for row in rows:
            try:
                details = json.loads(row["details_json"] or "{}")
            except (TypeError, ValueError):
                continue
            node_id = str(details.get("node_id") or "")
            if node_id:
                out[node_id] = details
    except (OSError, sqlite3.Error):
        return {}
    return out


def list_node_discharge_markers(
    mission_id: str,
    *,
    hermes_root: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Read raw discharge markers for a mission's nodes, keyed by node_id.

    Returns whatever is recorded — the probe re-verifies every marker before
    honouring it (digest + terminal-failed node + completed successor), so the
    raw read is intentionally unfiltered.
    """
    path = _db_path(hermes_root)
    if not path.is_file():
        return {}
    out: dict[str, dict[str, Any]] = {}
    try:
        with _connect(path, write=False) as db:
            rows = db.execute(
                "SELECT details_json FROM mission_events WHERE mission_id=? "
                "AND event_type='mission.node_superseded' ORDER BY seq",
                (mission_id,),
            ).fetchall()
        for row in rows:
            try:
                details = json.loads(row["details_json"] or "{}")
            except (TypeError, ValueError):
                continue
            node_id = str(details.get("node_id") or "")
            if node_id:
                out[node_id] = details
    except (OSError, sqlite3.Error):
        return {}
    return out


def _is_discharged_node(
    db: sqlite3.Connection,
    mission_id: str,
    node_id: str,
) -> str:
    """Verify a discharge marker end to end; returns the discharger id (the
    completed successor mission) when the marker is real, else ``""``.

    Guards, all fail-closed: marker present; predecessor objective digest
    matches the digest recorded at write time (objective-text tampering voids
    the discharge); the node is STILL terminal-failed (a retried-then-failed
    node is live debt again); the successor exists, is completed, and is not
    the predecessor itself.
    """
    row = db.execute(
        "SELECT details_json FROM mission_events WHERE mission_id=? "
        "AND event_type='mission.node_superseded' ORDER BY seq",
        (mission_id,),
    ).fetchall()
    marker = None
    for r in row:
        try:
            details = json.loads(r[0] or "{}")
        except (TypeError, ValueError):
            continue
        if str(details.get("node_id") or "") == node_id:
            marker = details
    if not isinstance(marker, dict):
        return ""
    pred_row = db.execute(
        "SELECT spec_json FROM missions WHERE mission_id=?", (mission_id,)
    ).fetchone()
    if pred_row is None:
        return ""
    try:
        spec = json.loads(pred_row[0])
    except (TypeError, ValueError):
        return ""
    if _mission_objective_digest(spec) != str(marker.get("objective_sha256") or ""):
        return ""
    has_plan_nodes = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='plan_nodes'"
    ).fetchone()
    if not has_plan_nodes:
        return ""
    node = db.execute(
        "SELECT state FROM plan_nodes WHERE mission_id=? AND node_id=?",
        (mission_id, node_id),
    ).fetchone()
    if node is None or str(node[0]) != "failed":
        return ""
    successor = str(marker.get("successor_mission_id") or "")
    if not successor or successor == mission_id:
        return ""
    succ = db.execute(
        "SELECT status FROM missions WHERE mission_id=?", (successor,)
    ).fetchone()
    if succ is None or str(succ[0]) != "completed":
        return ""
    return successor


def _is_verified_superseded(root: Path, mission: dict[str, Any], by_ref: dict[str, dict[str, Any]], att: dict[str, Any]) -> bool:
    """True only for a marker that verifies end to end; anything else is ignored.

    The marker sits in a column a workspace-level caller can influence, so it is
    never trusted on its own: the attempt must be authoritatively
    failed/cancelled *now*, and its chain must end at a live delegation
    attachment of the same Mission. A forged, stale, dangling or looping marker
    has no effect and the attempt is observed normally (fail closed).
    """
    relationship = str(att.get("relationship") or "")
    if att["kind"] != "delegation" or not relationship.startswith(SUPERSEDED_PREFIX):
        return False
    end = _resolve_successor(by_ref, str(att["ref"]))
    if end is None or end == att["ref"]:
        return False
    state, _verified, _authority = _delegation_state(root, str(mission["mission_id"]), att)
    return state in ("failed", "cancelled")


def _observe_attachments(root: Path, mission: dict[str, Any]) -> list[dict[str, Any]]:
    observed: list[dict[str, Any]] = []
    by_ref = {str(a["ref"]): a for a in mission["attachments"] if a["kind"] == "delegation"}
    for att in mission["attachments"]:
        if _is_verified_superseded(root, mission, by_ref, att):
            continue
        state = str(att["state"])
        verified = bool(att.get("verified"))
        if att["kind"] == "workflow":
            state = _workflow_state(root, str(att["ref"]))
            verified = state == "succeeded"
        elif att["kind"] == "delegation":
            state, verified, authority_version = _delegation_state(root, str(mission["mission_id"]), att)
        elif state == "succeeded" and not verified:
            state = "blocked"
        item = {"kind": att["kind"], "ref": att["ref"], "state": state, "verified": verified}
        if att["kind"] == "delegation" and authority_version is not None:
            item["authority_version"] = authority_version
        observed.append(item)
    return observed


def _completion_guard(root: Path, mission_id: str, observed: list[dict[str, Any]]):
    import operator_delegations as delegations

    snapshots = {
        str(item["ref"]): int(item["authority_version"])
        for item in observed
        if item["kind"] == "delegation" and "authority_version" in item
    }
    delegation_count = sum(1 for item in observed if item["kind"] == "delegation")
    if len(snapshots) != delegation_count:
        raise ValueError("delegation authority snapshot is incomplete")
    return delegations.mission_completion_guard(mission_id, snapshots, hermes_root=root)


def _cancellation_guard(root: Path, mission_id: str, observed: list[dict[str, Any]]):
    import operator_delegations as delegations

    snapshots = {
        str(item["ref"]): int(item["authority_version"])
        for item in observed
        if item["kind"] == "delegation" and "authority_version" in item
    }
    delegation_count = sum(1 for item in observed if item["kind"] == "delegation")
    if len(snapshots) != delegation_count:
        raise ValueError("delegation cancellation authority snapshot is incomplete")
    return delegations.mission_cancellation_guard(mission_id, snapshots, hermes_root=root)


def _desired_mission_status(mission: dict[str, Any], observed: list[dict[str, Any]]) -> str:
    current = str(mission["status"])
    if current in TERMINAL_STATUSES:
        return current
    states = {str(item["state"]) for item in observed}
    if "failed" in states:
        return "failed"
    if "blocked" in states or "unknown" in states:
        return "blocked"
    if "running" in states or "pending" in states:
        return "running"
    if observed and states <= {"succeeded", "cancelled"} and "succeeded" in states:
        if mission["final_approval_required"] and not mission["approval"].get("approved"):
            return "awaiting_approval"
        return "completed"
    return current


def _pending_recovery(root: Path, mission_id: str, observed: list[dict[str, Any]]) -> list[str]:
    import operator_autopilot as autopilot

    failed = [item for item in observed if item["state"] == "failed"]
    if not failed:
        return []
    try:
        if all(item["kind"] == "delegation" and autopilot.recovery_pending(mission_id, str(item["ref"]), root)
               for item in failed):
            return [str(item["ref"]) for item in failed]
    except (LookupError, ValueError, TypeError, KeyError, OSError, sqlite3.Error, PermissionError):
        pass  # unreadable recovery state cannot delay a terminal failure
    return []

def hermes_mission_reconcile(
    mission_id: str,
    confirm: bool = False,
    dry_run: bool = True,
    hermes_root: Path | None = None,
) -> str:
    policy = op.OperatorPolicy()
    try:
        policy.require_level("workspace")
        policy.require_mutation(dry_run)
        effective_dry = policy.effective_dry_run(dry_run)
        if not effective_dry and not confirm:
            raise PermissionError("direct mission reconciliation requires confirm=true")
        path = _db_path(hermes_root)
        root = _root(hermes_root)
        if effective_dry:
            with _connect(path, write=False) as db:
                mission = _row_to_mission(db, _get_row(db, mission_id))
            observed = _observe_attachments(root, mission)
            desired = _desired_mission_status(mission, observed)
            recovery_pending = _pending_recovery(root, mission_id, observed) if desired == "failed" else []
            if recovery_pending:
                desired = mission["status"]
            return json.dumps({"success": True, "schema_version": SCHEMA_VERSION, "tool": "hermes_mission_reconcile", "mission_id": mission_id, "status": mission["status"], "desired_status": desired, "observed": observed, "changed": False, "dry_run": True, **({"recovery_pending": recovery_pending} if recovery_pending else {})})

        # Completion is linearized against delegation cancellation authority.
        # Observe without holding either write lock, then hold the short-lived
        # delegation guard while CAS-checking and committing the Mission row.
        with _connect(path, write=False) as db:
            completion_mission = _row_to_mission(db, _get_row(db, mission_id))
        completion_observed = _observe_attachments(root, completion_mission)
        if (
            completion_mission["status"] not in TERMINAL_STATUSES
            and _desired_mission_status(completion_mission, completion_observed) == "completed"
        ):
            live_notice: dict[str, Any] | None = None
            with _completion_guard(root, mission_id, completion_observed), _connect(path, write=True) as db:
                _begin_write(db)
                current_row = _get_row(db, mission_id)
                if int(current_row["version"]) != int(completion_mission["version"]):
                    raise ValueError("Mission authority changed after child observation")
                current = str(current_row["status"])
                now = _now()
                for item in completion_observed:
                    db.execute("UPDATE attachments SET state=?,verified=?,updated_at=? WHERE mission_id=? AND kind=? AND ref=?", (item["state"], 1 if item["verified"] else 0, now, mission_id, item["kind"], item["ref"]))
                db.execute("UPDATE missions SET status='completed',version=version+1,updated_at=? WHERE mission_id=?", (now, mission_id))
                live_notice = _event(db, mission_id, "mission.reconciled", from_status=current, to_status="completed", details={"observed": completion_observed})
                db.commit()
            _publish_live_event(live_notice, hermes_root)
            _audit("hermes_mission_reconcile", policy, dry_run=False, success=True, changed=True, mission_id=mission_id, summary=f"mission reconciled {completion_mission['status']}->completed")
            return json.dumps({"success": True, "schema_version": SCHEMA_VERSION, "tool": "hermes_mission_reconcile", "mission_id": mission_id, "status": "completed", "observed": completion_observed, "changed": True})

        # Observe potentially slow external attachment stores without holding
        # the Mission write lock, then commit through the Mission version CAS.
        mission = completion_mission
        observed = completion_observed
        current = str(mission["status"])
        desired = _desired_mission_status(mission, observed)
        live_notice: dict[str, Any] | None = None
        with _connect(path, write=True) as db:
            _begin_write(db)
            current_row = _get_row(db, mission_id)
            if int(current_row["version"]) != int(mission["version"]):
                raise ValueError("Mission authority changed after child observation")
            if desired == "completed":
                raise ValueError("Mission child observation changed during completion; retry reconciliation")
            recovery_pending = _pending_recovery(root, mission_id, observed) if desired == "failed" else []
            if recovery_pending:
                desired = current
            original = {(a["kind"], a["ref"]): (a["state"], bool(a.get("verified"))) for a in mission["attachments"]}
            attachment_changed = any(original.get((item["kind"], item["ref"])) != (item["state"], bool(item["verified"])) for item in observed)
            status_changed = desired != current
            changed = attachment_changed or status_changed
            if changed:
                now = _now()
                for item in observed:
                    db.execute("UPDATE attachments SET state=?,verified=?,updated_at=? WHERE mission_id=? AND kind=? AND ref=?", (item["state"], 1 if item["verified"] else 0, now, mission_id, item["kind"], item["ref"]))
                db.execute("UPDATE missions SET status=?,version=version+1,updated_at=? WHERE mission_id=?", (desired, now, mission_id))
                live_notice = _event(db, mission_id, "mission.reconciled", from_status=current, to_status=desired, details={"observed": observed})
            db.commit()
        _publish_live_event(live_notice, hermes_root)
        _audit("hermes_mission_reconcile", policy, dry_run=False, success=True, changed=changed, mission_id=mission_id, summary=f"mission reconciled {current}->{desired}")
        return json.dumps({"success": True, "schema_version": SCHEMA_VERSION, "tool": "hermes_mission_reconcile", "mission_id": mission_id, "status": desired, "observed": observed, "changed": changed, **({"recovery_pending": recovery_pending} if recovery_pending else {})})
    except (ValueError, LookupError, PermissionError, OSError, sqlite3.Error) as exc:
        return _error(exc, "MISSION_RECONCILE_FAILED", "Check mission attachments and lifecycle state.")

def hermes_mission_transition(
    mission_id: str,
    status: str,
    reason: str = "",
    confirm: bool = False,
    dry_run: bool = True,
    hermes_root: Path | None = None,
) -> str:
    policy = op.OperatorPolicy()
    try:
        if status not in STATUSES:
            raise ValueError("target mission status is invalid")
        policy.require_level("workspace")
        policy.require_mutation(dry_run)
        reason = _bounded_text(reason, "reason", 1000)
        effective_dry = policy.effective_dry_run(dry_run)
        if status == "completed":
            policy.require_owner(dry_run)
        if status == "awaiting_approval":
            raise ValueError("awaiting_approval is entered only by reconciliation")
        if not effective_dry and not confirm:
            raise PermissionError("direct mission transition requires confirm=true")
        path = _db_path(hermes_root)

        def validate(mission: dict[str, Any], observed: list[dict[str, Any]] | None = None) -> tuple[str, bool]:
            current = str(mission["status"])
            if current in TERMINAL_STATUSES:
                raise ValueError("terminal mission status cannot transition")
            if status == current:
                return current, False
            if status == "cancelled":
                if observed is None:
                    observed = _observe_attachments(_root(hermes_root), mission)
                active = [a for a in observed if a["kind"] == "delegation" and a["state"] in {"pending", "running", "blocked"}]
                if active:
                    raise ValueError("mission cancellation requires all delegation children to be terminal")
            allowed = MISSION_TRANSITIONS.get(current, set())
            if status != "completed" and status not in allowed:
                raise ValueError(f"mission transition {current}->{status} is not allowed")
            if status == "completed":
                if mission["final_approval_required"]:
                    raise PermissionError("approval-required missions complete only through hermes_mission_approve")
                observed = _observe_attachments(_root(hermes_root), mission)
                if _desired_mission_status(mission, observed) != "completed":
                    raise ValueError("mission children do not justify completion")
            return current, True

        if effective_dry:
            with _connect(path, write=False) as db:
                mission = _row_to_mission(db, _get_row(db, mission_id))
            if status == "cancelled":
                observed = _observe_attachments(_root(hermes_root), mission)
                would_contain = [str(a["ref"]) for a in observed if a["kind"] == "delegation" and a["state"] in {"pending", "running", "blocked"}]
                if would_contain:
                    # Mission cancellation is containment: unverifiable children
                    # are force-terminated rather than blocking the Owner.
                    return json.dumps({"success": True, "schema_version": SCHEMA_VERSION, "tool": "hermes_mission_transition", "mission_id": mission_id, "from_status": str(mission["status"]), "to_status": status, "changed": False, "would_change": True, "would_contain": would_contain, "dry_run": True})
            current, would_change = validate(mission)
            return json.dumps({"success": True, "schema_version": SCHEMA_VERSION, "tool": "hermes_mission_transition", "mission_id": mission_id, "from_status": current, "to_status": status, "changed": False, "would_change": would_change, "dry_run": True})
        if status == "completed":
            root = _root(hermes_root)
            with _connect(path, write=False) as db:
                mission = _row_to_mission(db, _get_row(db, mission_id))
            current, changed = validate(mission)
            observed = _observe_attachments(root, mission)
            if _desired_mission_status(mission, observed) != "completed":
                raise ValueError("mission children do not justify completion")
            live_notice: dict[str, Any] | None = None
            with _completion_guard(root, mission_id, observed), _connect(path, write=True) as db:
                _begin_write(db)
                current_row = _get_row(db, mission_id)
                if int(current_row["version"]) != int(mission["version"]):
                    raise ValueError("Mission authority changed after child observation")
                now = _now()
                db.execute("UPDATE missions SET status='completed',version=version+1,updated_at=? WHERE mission_id=?", (now, mission_id))
                live_notice = _event(db, mission_id, "mission.transition", from_status=current, to_status="completed", reason=reason)
                db.commit()
            _publish_live_event(live_notice, hermes_root)
            _audit("hermes_mission_transition", policy, dry_run=False, success=True, changed=changed, mission_id=mission_id, summary=f"mission {current}->completed")
            return json.dumps({"success": True, "schema_version": SCHEMA_VERSION, "tool": "hermes_mission_transition", "mission_id": mission_id, "from_status": current, "to_status": "completed", "changed": changed})
        if status == "cancelled":
            # Observe attachment stores without holding the Mission write lock,
            # then linearize against delegation cancellation authority and
            # commit through the Mission version CAS. Non-terminal delegation
            # children block cancellation (containment is an Owner-only path).
            root = _root(hermes_root)
            with _connect(path, write=False) as db:
                mission = _row_to_mission(db, _get_row(db, mission_id))
            observed = _observe_attachments(root, mission)
            current, changed = validate(mission, observed)
            live_notice: dict[str, Any] | None = None
            with _cancellation_guard(root, mission_id, observed), _connect(path, write=True) as db:
                _begin_write(db)
                current_row = _get_row(db, mission_id)
                if int(current_row["version"]) != int(mission["version"]):
                    raise ValueError("Mission authority changed after child cancellation observation")
                if changed:
                    now = _now()
                    db.execute("UPDATE missions SET status='cancelled',version=version+1,updated_at=? WHERE mission_id=?", (now, mission_id))
                    live_notice = _event(db, mission_id, "mission.transition", from_status=current, to_status="cancelled", reason=reason)
                db.commit()
            _publish_live_event(live_notice, hermes_root)
            _audit("hermes_mission_transition", policy, dry_run=False, success=True, changed=changed, mission_id=mission_id, summary=f"mission {current}->cancelled")
            return json.dumps({"success": True, "schema_version": SCHEMA_VERSION, "tool": "hermes_mission_transition", "mission_id": mission_id, "from_status": current, "to_status": "cancelled", "changed": changed})
        live_notice: dict[str, Any] | None = None
        with _connect(path, write=True) as db:
            _begin_write(db)
            mission = _row_to_mission(db, _get_row(db, mission_id))
            current, changed = validate(mission)
            if changed:
                now = _now()
                db.execute("UPDATE missions SET status=?,version=version+1,updated_at=? WHERE mission_id=?", (status, now, mission_id))
                live_notice = _event(db, mission_id, "mission.transition", from_status=current, to_status=status, reason=reason)
            db.commit()
        _publish_live_event(live_notice, hermes_root)
        _audit("hermes_mission_transition", policy, dry_run=False, success=True, changed=changed, mission_id=mission_id, summary=f"mission {current}->{status}")
        return json.dumps({"success": True, "schema_version": SCHEMA_VERSION, "tool": "hermes_mission_transition", "mission_id": mission_id, "from_status": current, "to_status": status, "changed": changed})
    except (ValueError, LookupError, PermissionError, OSError, sqlite3.Error) as exc:
        return _error(exc, "MISSION_TRANSITION_REJECTED", "Check mission lifecycle and Owner approval requirements.")

def hermes_mission_approve(
    mission_id: str,
    approval_reference: str,
    confirm: bool = False,
    dry_run: bool = True,
    hermes_root: Path | None = None,
) -> str:
    policy = op.OperatorPolicy()
    try:
        policy.require_owner(dry_run)
        approval_reference = _bounded_text(approval_reference, "approval_reference", 256, required=True)
        effective_dry = policy.effective_dry_run(dry_run)
        if not effective_dry and not confirm:
            raise PermissionError("direct mission approval requires confirm=true")
        path = _db_path(hermes_root)

        root = _root(hermes_root)

        def validate(mission: dict[str, Any]) -> list[dict[str, Any]]:
            if mission["status"] != "awaiting_approval":
                raise ValueError("mission must be awaiting_approval before Owner approval")
            observed = _observe_attachments(root, mission)
            succeeded = [a for a in observed if a["state"] == "succeeded" and bool(a.get("verified"))]
            invalid = [a for a in observed if a["state"] not in {"succeeded", "cancelled"} or (a["state"] == "succeeded" and not bool(a.get("verified")))]
            if invalid or not succeeded:
                raise ValueError("mission children are not currently terminal with at least one verified success")
            return observed

        approval = {"approved": True, "approved_by": "owner", "approval_reference": approval_reference, "approved_at": _now()}
        target = "completed"
        if effective_dry:
            with _connect(path, write=False) as db:
                mission = _row_to_mission(db, _get_row(db, mission_id))
            validate(mission)
            return json.dumps({"success": True, "schema_version": SCHEMA_VERSION, "tool": "hermes_mission_approve", "mission_id": mission_id, "status": target, "approval": approval, "changed": False, "dry_run": True})
        with _connect(path, write=False) as db:
            mission = _row_to_mission(db, _get_row(db, mission_id))
        observed = validate(mission)
        with _completion_guard(root, mission_id, observed), _connect(path, write=True) as db:
            _begin_write(db)
            current_row = _get_row(db, mission_id)
            if int(current_row["version"]) != int(mission["version"]):
                raise ValueError("Mission authority changed after child observation")
            current = str(current_row["status"])
            now = _now()
            db.execute("UPDATE missions SET status=?,approval_json=?,version=version+1,updated_at=? WHERE mission_id=?", (target, json.dumps(approval, sort_keys=True), now, mission_id))
            live_notice = _event(db, mission_id, "mission.approved", from_status=current, to_status=target, details={"approval_reference": approval_reference})
            db.commit()
        _publish_live_event(live_notice, hermes_root)
        _audit("hermes_mission_approve", policy, dry_run=False, success=True, changed=True, mission_id=mission_id, summary="mission Owner-approved")
        return json.dumps({"success": True, "schema_version": SCHEMA_VERSION, "tool": "hermes_mission_approve", "mission_id": mission_id, "status": target, "approval": approval, "changed": True})
    except (ValueError, LookupError, PermissionError, OSError, sqlite3.Error) as exc:
        return _error(exc, "MISSION_APPROVAL_REJECTED", "Reconcile verified child work and use Owner direct mode with confirm=true.")
