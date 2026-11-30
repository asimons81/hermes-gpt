"""Old authority must never mutate transferred production records."""
import json
import pytest

import operator_policy as op
import operator_mission_runtime as missions
import operator_mission_plan as plans
import operator_delegations as delegations
import operator_review as review
from operator_pi_durable_runner import PiDurableBackend


def test_transferred_authority_fences_all_old_database_writers(tmp_path, monkeypatch):
    root = tmp_path / "authority"
    root.mkdir()
    monkeypatch.setenv(op.OPERATOR_ENABLED_ENV, "1")
    monkeypatch.setenv(op.OPERATOR_LEVEL_ENV, "workspace")
    monkeypatch.setenv(op.OPERATOR_APPLY_MODE_ENV, "direct")
    op.set_audit_log_override(tmp_path / "audit.jsonl")
    spec = {"schema": "hermes.mission-spec/v1", "mission_id": "msn-transfer",
            "title": "Transfer fixture", "objective": "Preserve historic rows",
            "owner_profile": "default", "acceptance_criteria": ["evidence"],
            "context_refs": [], "skills": [], "final_approval_required": True}
    try:
        assert json.loads(missions.hermes_mission_create(json.dumps(spec), confirm=True,
            dry_run=False, hermes_root=root))["success"]
        marker = root / op.CONDUCTOR_AUTHORITY_TRANSFER_MARKER
        marker.write_text("even malformed markers fail closed")
        assert json.loads(missions.hermes_mission_get("msn-transfer", hermes_root=root))["success"]
        for connect, path in ((missions._connect, missions._db_path(root)),
                              (plans._connect, plans._db_path(root)),
                              (delegations._connect, delegations._db_path(root))):
            with pytest.raises(PermissionError, match="CONDUCTOR_AUTHORITY_TRANSFERRED"):
                connect(path, write=True)
        with pytest.raises(PermissionError, match="CONDUCTOR_AUTHORITY_TRANSFERRED"):
            review._write_acceptance(root, {"fixture": True})
        state = root / "native-state"
        state.mkdir(mode=0o700)
        runner = PiDurableBackend(state)
        assert not runner.dispatch({}, confirm=True, dry_run=False, timeout=10, hermes_root=root)["success"]
        assert not runner.cancel("fixture", hermes_root=root)["success"]
        with pytest.raises(PermissionError, match="CONDUCTOR_AUTHORITY_TRANSFERRED"):
            runner.finalize_local_delivery("fixture", "a"*64, publication_guard=lambda: True, hermes_root=root)
        with pytest.raises(PermissionError, match="CONDUCTOR_AUTHORITY_TRANSFERRED"):
            op.require_conductor_authority_not_transferred(state_directory=state)
        from operator_conductor_v2_prepare import prepare_contract
        from operator_conductor_v2_handoff import export_candidate
        from operator_conductor_v2_ship import ship_candidate
        with pytest.raises(PermissionError, match="CONDUCTOR_AUTHORITY_TRANSFERRED"):
            prepare_contract("{}", state_directory=state, confirm=True, dry_run=False, hermes_root=root)
        for action in (export_candidate, ship_candidate):
            with pytest.raises(PermissionError, match="CONDUCTOR_AUTHORITY_TRANSFERRED"):
                action(state_directory=state, mission_id="fixture-transfer", contract_sha256="a"*64, confirm=True, dry_run=False)
        assert not list(state.iterdir())
        assert not delegations._db_path(root).exists()
        assert not review.review_evidence_path(root).exists()
    finally:
        op.set_audit_log_override(None)
