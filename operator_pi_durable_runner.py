"""Opt-in native Work Contract runner transport.

The native harness owns execution. The private task index binds existing
controller task IDs to immutable native identities; it is not a status DB.
A verified candidate remains nonterminal until a separate authoritative
shipment receipt is integrated. No fallback to fleet/Pi/OpenCode.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

import operator_policy as op
from operator_conductor_v2_client import (
    NativeRuntimeClient,
    NativeRuntimeError,
    native_mission_id,
)

STATE_DIRECTORY_ENV = "HERMES_GPT_CONDUCTOR_V2_STATE_DIRECTORY"
_DIGEST = re.compile(r"[0-9a-f]{64}")
_TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")


def _time(ms):
    return (
        datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()
        if type(ms) is int
        else None
    )


class PiDurableBackend:
    name = "pi_durable"

    def __init__(self, state_directory=None):
        self.state_directory = state_directory

    def _state(self):
        from operator_conductor_v2_prepare import _private_dir

        value = self.state_directory or os.environ.get(STATE_DIRECTORY_ENV)
        if not value or not Path(value).is_absolute():
            raise NativeRuntimeError("NATIVE_RUNTIME_NOT_CONFIGURED")
        return _private_dir(Path(value))

    def _client(self, state):
        return NativeRuntimeClient(state / "runtime.sock")

    def availability(self, *, hermes_root=None):
        try:
            state = self._state()
            client = self._client(state)
            status, health = client._request("GET", "/health")
            return {
                "available": status == 200
                and health.get("ready") is True
                and health.get("apiVersion") == 1
                and health.get("deliveryMode") is True
                and health.get("deliveryAcceptance") is False,
                "candidate_only": True,
            }
        except (OSError, ValueError, PermissionError, NativeRuntimeError):
            return {
                "available": False,
                "reason": "NATIVE_RUNTIME_UNAVAILABLE",
                "candidate_only": True,
            }

    @staticmethod
    def _key(task_id):
        if not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id):
            raise ValueError("Invalid native runner task identity")
        return hashlib.sha256(task_id.encode()).hexdigest() + ".json"

    def _record(self, state, task_id):
        from operator_conductor_v2_prepare import _private_dir
        from operator_conductor_v2_handoff import _private_read

        try:
            root = _private_dir(state / "runner-index")
            r = json.loads(_private_read(root / self._key(task_id)))
        except FileNotFoundError:
            return None
        digest = r.get("contractSha256")
        if (
            r.get("schema") != "conductor.native-task-index/v1"
            or r.get("taskId") != task_id
            or not isinstance(digest, str)
            or not _DIGEST.fullmatch(digest)
            or r.get("id") != native_mission_id(task_id, digest)
            or not isinstance(r.get("source"), str)
            or not Path(r["source"]).is_absolute()
        ):
            raise NativeRuntimeError("NATIVE_INDEX_INVALID")
        # Verify the canonical staged manifest is bound to the same identity.
        m = json.loads(
            _private_read(_private_dir(state / "contracts") / (r["id"] + ".json"))
        )
        if (
            m.get("id") != r["id"]
            or m.get("taskId") != task_id
            or m.get("source") != r["source"]
            or m.get("contractSha256") != digest
            or hashlib.sha256(m["canonicalContract"].encode()).hexdigest() != digest
        ):
            raise NativeRuntimeError("NATIVE_INDEX_INVALID")
        return r

    def _bind(self, state, task_id, record):
        from operator_conductor_v2_prepare import _private_dir

        root = _private_dir(state / "runner-index", create=True)
        path = root / self._key(task_id)
        fd, tmp = tempfile.mkstemp(prefix=".index-", dir=root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(record, f, separators=(",", ":"))
                f.flush()
                os.fsync(f.fileno())
            # Atomic create, never overwrite a different binding.
            if path.exists() or path.is_symlink():
                raise FileExistsError("Native task binding exists")
            os.rename(tmp, path)
            dfd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def _surface(self, record, receipt, phase=None):
        state = "reconciling"
        if receipt["execution"] == "pending":
            state = "queued"
        elif receipt["execution"] in {"running", "sleeping", "waiting", "completing"}:
            state = "running"
        elif receipt["execution"] == "terminal":
            outcome = receipt.get("outcome")
            if outcome == "aborted":
                state = "cancelled"
            elif outcome in {"failed", "faulted", "orphaned"}:
                state = "failed"
            elif outcome == "completed" and receipt.get("verification") == "verified":
                state = (
                    "completed"
                    if phase
                    else "succeeded"
                    if self._shipped(record)
                    else "running"
                )
        shipped = state == "succeeded"
        return {
            "task_id": record["taskId"],
            "scope": "runner:pi_durable",
            "contract_sha256": record["contractSha256"],
            "native_mission_id": record["id"],
            "native_task_id": receipt["taskId"],
            "status": state,
            "outcome": state,
            "native_execution": receipt["execution"],
            "native_outcome": receipt.get("outcome"),
            "candidate_verified": receipt.get("verification") == "verified",
            "delivery_acceptance": False,
            "read_only_phase": phase,
            "shipped": shipped,
            "started_at": _time(receipt.get("startedAt")),
            "ended_at": _time(receipt.get("endedAt"))
            if state in {"failed", "cancelled", "completed", "succeeded"}
            else None,
            "native_ended_at": _time(receipt.get("endedAt")),
            "abort_requested": receipt.get("abortRequested") is True,
        }

    def dispatch(
        self, contract, *, confirm, dry_run, timeout, hermes_root=None, **kwargs
    ):
        import operator_contract as contracts
        from operator_conductor_v2_prepare import prepare_contract, _lock

        policy = op.OperatorPolicy()
        invoked = False
        possible_prior = False
        try:
            policy.require_level("workspace")
            policy.require_mutation(dry_run)
            if not policy.effective_dry_run(dry_run):
                op.require_conductor_authority_not_transferred(hermes_root, state_directory=self._state())
            canonical, c, digest = contracts._parse_contract(json.dumps(contract))
            task_id = c["task_id"]
            self._key(task_id)
            state = self._state()
            if not self.availability(hermes_root=hermes_root)["available"]:
                raise NativeRuntimeError("RUNNER_UNAVAILABLE")
            if policy.effective_dry_run(dry_run):
                plan = prepare_contract(
                    canonical,
                    state_directory=state,
                    dry_run=True,
                    hermes_root=hermes_root,
                )
                return {
                    "success": True,
                    "changed": False,
                    "dry_run": True,
                    "backend": self.name,
                    "plan": plan,
                }
            if confirm is not True:
                return {
                    "success": False,
                    "changed": False,
                    "backend": self.name,
                    "code": "CONFIRMATION_REQUIRED",
                }
            with _lock(state):
                old = self._record(state, task_id)
                if old:
                    possible_prior = True
                    if old["contractSha256"] != digest:
                        return {
                            "success": False,
                            "changed": False,
                            "backend": self.name,
                            "code": "NATIVE_TASK_ID_CONFLICT",
                        }
                    policy.require_workspace_path(old["source"])
                    for profile in c["allowed_scope"]["profiles"]:
                        policy.require_profile(profile, hermes_root)
                    record = old
                else:
                    prepared = prepare_contract(
                        canonical,
                        state_directory=state,
                        dry_run=False,
                        confirm=True,
                        hermes_root=hermes_root,
                    )
                    record = {
                        "schema": "conductor.native-task-index/v1",
                        "taskId": task_id,
                        "id": prepared["id"],
                        "contractSha256": digest,
                        "source": c["allowed_scope"]["workspaces"][0],
                    }
                    self._bind(state, task_id, record)
                client = self._client(state)
                prior = client.observe_delivery(record["id"], digest)
                if prior is None:
                    invoked = True
                    prior = client.admit_delivery(record["id"], digest)
                    changed = True
                else:
                    changed = False
                result = self._surface(record, prior)
                return {
                    "success": True,
                    "changed": changed,
                    "dry_run": False,
                    "backend": self.name,
                    "task_id": task_id,
                    "job_id": record["id"],
                    "state": result["status"],
                    "native_task_id": prior["taskId"],
                    "candidate_only": True,
                    "delivery_acceptance": False,
                }
        except NativeRuntimeError as exc:
            ambiguous = (invoked and exc.ambiguous) or (
                possible_prior
                and exc.code
                in {
                    "TRANSPORT_FAILURE",
                    "UNTRUSTED_DELIVERY_RECEIPT",
                    "DELIVERY_OBSERVATION_FAILED",
                    "UNHEALTHY_RUNTIME",
                }
            )
            return {
                "success": False,
                "changed": None if ambiguous else False,
                "backend": self.name,
                "code": exc.code,
                "submission_may_have_succeeded": ambiguous,
            }
        except (OSError, ValueError, PermissionError, RuntimeError):
            return {
                "success": False,
                "changed": None if invoked else False,
                "backend": self.name,
                "code": "NATIVE_DISPATCH_REFUSED",
                "submission_may_have_succeeded": invoked,
            }

    def read_only_phase(self, task_id, contract_sha256, *, hermes_root=None):
        from operator_conductor_v2_phase import verify_read_only_phase

        try:
            state = self._state()
            record = self._record(state, task_id)
            if record is None or record["contractSha256"] != contract_sha256:
                return None
            receipt = self._client(state).observe_delivery(
                record["id"], contract_sha256
            )
            return verify_read_only_phase(state, record, receipt) if receipt else None
        except (
            OSError,
            ValueError,
            PermissionError,
            RuntimeError,
            KeyError,
            TypeError,
        ):
            return None

    def finalize_local_delivery(
        self, task_id, contract_sha256, *, publication_guard, hermes_root=None
    ):
        """Advance an explicitly authorized local Git ref; never push or deploy."""
        from operator_conductor_v2_prepare import _private_dir
        from operator_conductor_v2_handoff import _private_read, export_candidate
        from operator_conductor_v2_ship import ship_candidate, _load_ship_receipt
        from operator_conductor_v2_options import native_options
        import operator_contract as contracts

        state = self._state()
        op.require_conductor_authority_not_transferred(hermes_root, state_directory=state)
        record = self._record(state, task_id)
        if record is None or record["contractSha256"] != contract_sha256:
            return None
        manifest = json.loads(
            _private_read(_private_dir(state / "contracts") / (record["id"] + ".json"))
        )
        _, contract, digest = contracts._parse_contract(manifest["canonicalContract"])
        options, _, _ = native_options(contract)
        if not options.get("auto_ship"):
            return None
        if (
            digest != contract_sha256
            or contract["authorization"]["class"] != "reversible_write"
            or contract["authorization"]["approved"] is not True
        ):
            raise PermissionError("Local shipment authority mismatch")
        receipt = self._client(state).observe_delivery(record["id"], digest)
        if (
            not receipt
            or receipt["execution"] != "terminal"
            or receipt.get("outcome") != "completed"
            or receipt.get("verification") != "verified"
            or receipt.get("abortRequested") is True
        ):
            return None
        shipped = (
            _load_ship_receipt(state, record["id"])
            if options.get("auto_adopt")
            else None
        )
        if shipped is None:
            export_candidate(
                state_directory=state,
                mission_id=record["id"],
                contract_sha256=digest,
                confirm=True,
                dry_run=False,
            )
            shipped = ship_candidate(
                state_directory=state,
                mission_id=record["id"],
                contract_sha256=digest,
                confirm=True,
                dry_run=False,
                publication_guard=publication_guard,
            )
        if options.get("auto_adopt"):
            from operator_conductor_v2_phase import verify_shipped_phase
            from operator_conductor_v2_adopt import adopt_managed_candidate

            if not verify_shipped_phase(state, record, receipt, require_adoption=False):
                raise PermissionError("Managed adoption requires verified shipment")
            adopt_managed_candidate(
                state, record["id"], shipped, publication_guard=publication_guard
            )
        return shipped

    def phase_result(self, task_id, contract_sha256, *, hermes_root=None):
        from operator_conductor_v2_phase import (
            verify_read_only_phase,
            verify_shipped_phase,
        )

        try:
            state = self._state()
            record = self._record(state, task_id)
            if record is None or record["contractSha256"] != contract_sha256:
                return None
            receipt = self._client(state).observe_delivery(
                record["id"], contract_sha256
            )
            if not receipt:
                return None
            return verify_read_only_phase(
                state, record, receipt
            ) or verify_shipped_phase(state, record, receipt)
        except (
            OSError,
            ValueError,
            PermissionError,
            RuntimeError,
            KeyError,
            TypeError,
        ):
            return None

    def observed_runs(self, task_id, *, hermes_root=None):
        try:
            state = self._state()
        except NativeRuntimeError:
            return []
        try:
            record = self._record(state, task_id)
            if record is None:
                return []
            receipt = self._client(state).observe_delivery(
                record["id"], record["contractSha256"]
            )
            if receipt is None:
                return []
            phase = None
            if receipt.get("verification") == "verified":
                from operator_conductor_v2_phase import verify_read_only_phase

                phase = verify_read_only_phase(state, record, receipt)
            return [self._surface(record, receipt, phase)]
        except (
            OSError,
            ValueError,
            PermissionError,
            RuntimeError,
            KeyError,
            TypeError,
        ):
            # Outage/corruption is not proof of absent native work.
            return [
                {
                    "task_id": task_id,
                    "scope": "runner:pi_durable",
                    "status": "unknown",
                    "outcome": "unknown",
                    "delivery_acceptance": False,
                }
            ]

    def proven_absent(self, task_id, contract_sha256, *, hermes_root=None):
        from operator_conductor_v2_prepare import _lock

        try:
            state = self._state()
            with _lock(state):
                if not self.availability(hermes_root=hermes_root)["available"]:
                    return False
                record = self._record(state, task_id)
                if record is not None and record["contractSha256"] != contract_sha256:
                    return False
                return (
                    self._client(state).observe_delivery(
                        native_mission_id(task_id, contract_sha256), contract_sha256
                    )
                    is None
                )
        except (OSError, ValueError, PermissionError, NativeRuntimeError):
            return False

    def _shipped(self, record):
        """Authoritative publication check: durable receipt + live delivery ref.

        Candidate verification alone never counts (publication fence). Any
        unreadable/divergent condition returns False — never an exception
        through observation, and never a guessed acceptance.
        """
        try:
            from operator_conductor_v2_ship import _load_ship_receipt

            state = self._state()
            receipt = _load_ship_receipt(state, record["id"])
            if receipt is None or receipt["contractSha256"] != record["contractSha256"]:
                return False
            from operator_conductor_v2_ship import _ref_exists

            current = _ref_exists(Path(record["source"]), receipt["branch"])
            if current != receipt["commit"]:
                return False
            from operator_conductor_v2_prepare import _private_dir
            from operator_conductor_v2_handoff import _private_read
            from operator_conductor_v2_options import native_options

            manifest = json.loads(
                _private_read(
                    _private_dir(state / "contracts") / (record["id"] + ".json")
                )
            )
            import hashlib

            if (
                hashlib.sha256(manifest["canonicalContract"].encode()).hexdigest()
                != record["contractSha256"]
            ):
                return False
            options, _, _ = native_options(json.loads(manifest["canonicalContract"]))
            if options.get("auto_adopt"):
                from operator_conductor_v2_adopt import verified_adoption

                return verified_adoption(state, manifest, receipt)
            return True
        except (OSError, ValueError, PermissionError, NativeRuntimeError):
            return False

    def shipment_receipt(self, task_id, contract_sha256, *, hermes_root=None):
        """Read-only authoritative shipment receipt, or None when absent.

        Raises NativeRuntimeError NATIVE_SHIPMENT_DIVERGED when a receipt
        exists but the delivery ref does not resolve to its commit — that is
        a hard divergence, never silently unverified.
        """
        from operator_conductor_v2_ship import _load_ship_receipt, _ref_exists

        state = self._state()
        record = self._record(state, task_id)
        if record is None or record["contractSha256"] != contract_sha256:
            return None
        receipt = _load_ship_receipt(state, record["id"])
        if receipt is None:
            return None
        current = _ref_exists(Path(record["source"]), receipt["branch"])
        if current is None:
            raise NativeRuntimeError("NATIVE_SHIPMENT_DIVERGED")
        if current != receipt["commit"]:
            raise NativeRuntimeError("NATIVE_SHIPMENT_DIVERGED")
        return receipt

    def verification_evidence(self, task_id, contract_sha256, *, hermes_root=None):
        """Evidence documents cited by the authoritative delivery receipt.

        Documents are content-addressed by the native service; each is
        re-digested and identity-bound to this exact task+contract before it
        may inform contract validation.
        """
        from operator_conductor_v2_handoff import _private_read
        from operator_conductor_v2_prepare import _private_dir

        state = self._state()
        record = self._record(state, task_id)
        if record is None or record["contractSha256"] != contract_sha256:
            return []
        receipt = self._client(state).observe_delivery(record["id"], contract_sha256)
        if receipt is None or receipt.get("verification") != "verified":
            return []
        docs = []
        for ref in receipt.get("evidence") or []:
            digest = str(ref).split("sha256:", 1)[1]
            data = _private_read(_private_dir(state / "evidence") / (digest + ".json"))
            if hashlib.sha256(data).hexdigest() != digest:
                raise NativeRuntimeError("NATIVE_EVIDENCE_DIGEST_MISMATCH")
            doc = json.loads(data)
            if (
                doc.get("schema") != "conductor.candidate-evidence/v1"
                or doc.get("id") != record["id"]
                or doc.get("contractSha256") != contract_sha256
            ):
                raise NativeRuntimeError("NATIVE_EVIDENCE_IDENTITY_INVALID")
            docs.append(doc)
        return docs

    def cancel(self, task_id, *, hermes_root=None):
        from operator_conductor_v2_prepare import _lock

        invoked = False
        try:
            policy = op.OperatorPolicy()
            policy.require_level("workspace")
            if policy.effective_dry_run(False):
                return {
                    "success": False,
                    "changed": False,
                    "code": "NATIVE_CANCEL_DIRECT_REQUIRED",
                }
            state = self._state()
            op.require_conductor_authority_not_transferred(hermes_root, state_directory=state)
            with _lock(state):
                record = self._record(state, task_id)
                if record is None:
                    return {
                        "success": False,
                        "changed": False,
                        "code": "RUNNER_JOB_NOT_FOUND",
                    }
                policy.require_workspace_path(record["source"])
                client = self._client(state)
                prior = client.observe_delivery(record["id"], record["contractSha256"])
                if prior is None:
                    return {
                        "success": False,
                        "changed": False,
                        "code": "NATIVE_ADMISSION_NOT_OBSERVED",
                    }
                if prior["execution"] == "terminal":
                    if prior["outcome"] == "completed":
                        return {
                            "success": False,
                            "changed": False,
                            "code": "NATIVE_PUBLICATION_FENCE_REQUIRED",
                        }
                    return {
                        "success": True,
                        "changed": False,
                        "state": self._surface(record, prior)["status"],
                    }
                invoked = True
                receipt = client.cancel_delivery(record["id"], record["contractSha256"])
                if receipt is None:
                    return {
                        "success": False,
                        "changed": None,
                        "code": "NATIVE_CANCEL_UNCERTAIN",
                    }
                if (
                    receipt["execution"] == "terminal"
                    and receipt["outcome"] == "completed"
                ):
                    return {
                        "success": False,
                        "changed": None,
                        "code": "NATIVE_PUBLICATION_FENCE_REQUIRED",
                    }
                return {
                    "success": True,
                    "changed": True,
                    "state": self._surface(record, receipt)["status"],
                    "native_task_id": receipt["taskId"],
                }
        except (OSError, ValueError, PermissionError, NativeRuntimeError):
            return {
                "success": False,
                "changed": None if invoked else False,
                "code": "NATIVE_CANCEL_UNCERTAIN"
                if invoked
                else "NATIVE_CANCEL_REFUSED",
            }
