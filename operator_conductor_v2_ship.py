"""Ship a verified Conductor V2 candidate handoff into the source repository.

This is the consumption side of the authoritative handoff: the existing
delivery authority (legacy Conductor / Maestro) calls it after
``export_candidate`` produced a verified, content-addressed patch. The shipper

* revalidates the handoff manifest and patch against the REAL Git object
  database of the source repository (base commit, base tree, patch replay);
* applies the patch through plumbing only (temporary index, ``--cached``);
  the working tree, HEAD and index of the checkout are never touched;
* creates a FULLY DETERMINISTIC commit (fixed tree, parent, message, author
  and committer identity and dates derived from the base commit), so any
  replay of an ambiguous commit converges on the exact same commit id —
  a lost reply after ``update-ref`` is reconciled by re-deriving the expected
  commit and comparing the ref, never by re-committing;
* moves exactly one ref: ``refs/heads/conductor-v2/<mission_id>`` (created
  atomically with an expected-old-value of zero; a divergent existing ref is
  a hard conflict, never force-moved);
* refuses denied paths, symlinks, submodules and oversized candidates in the
  resulting tree before any ref is moved;
* never pushes, never opens a PR, and never claims delivery acceptance —
  publication and acceptance remain with the existing GitHub lifecycle and
  contract-validation authorities.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import tempfile

import operator_policy as policy_module
from operator_conductor_v2_prepare import _private_dir, _git_env, _git, _tree

_BRANCH_PREFIX = "refs/heads/conductor-v2/"
_ZERO = "0" * 40
_MAX_PATCH_BYTES = 256 * 1024 * 1024 * 2
_SHIP_IDENTITY = ("Conductor V2 Delivery", "conductor-v2@delivery.invalid")
_HEX64 = re.compile(r"[0-9a-f]{64}")


def _private_read(path: Path, limit: int = 1024 * 1024) -> bytes:
    import stat as _stat

    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if (
            not _stat.S_ISREG(st.st_mode)
            or st.st_uid != os.getuid()
            or st.st_nlink != 1
            or st.st_mode & 0o077
            or st.st_size > limit
        ):
            raise PermissionError("Untrusted ship record")
        data = f.read(limit + 1)
        if len(data) > limit:
            raise ValueError("Ship record exceeds bound")
        return data


def _mission_id(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}[A-Za-z0-9]", value
    ):
        raise ValueError("Invalid mission identity")
    return value


def _git_data(source: Path, *args: str, data: bytes | None = None, env=None) -> bytes:
    return subprocess.run(
        [
            "/usr/bin/git",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.hooksPath=/dev/null",
            "-C",
            str(source),
            *args,
        ],
        env=env or _git_env(),
        input=data,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
        timeout=120,
    ).stdout


def _ref_exists(source: Path, ref: str) -> str | None:
    result = subprocess.run(
        [
            "/usr/bin/git",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.hooksPath=/dev/null",
            "-C",
            str(source),
            "rev-parse",
            "--verify",
            "--quiet",
            ref,
        ],
        env=_git_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
    )
    if result.returncode != 0:
        return None
    return result.stdout.decode("ascii").strip() or None


def _load_handoff(
    state: Path, mission_id: str, contract_sha256: str
) -> tuple[dict, bytes, Path]:
    root = _private_dir(state / "handoff")
    destination = _private_dir(root / mission_id)
    manifest = json.loads(_private_read(destination / "manifest.json"))
    patch = _private_read(destination / "candidate.patch", _MAX_PATCH_BYTES)
    if (
        manifest.get("schema") != "conductor.candidate-handoff/v1"
        or manifest.get("id") != mission_id
        or manifest.get("contractSha256") != contract_sha256
        or not isinstance(manifest.get("taskId"), int)
        or not re.fullmatch(r"[0-9a-f]{40,64}", str(manifest.get("baseSha") or ""))
        or not re.fullmatch(r"[0-9a-f]{40,64}", str(manifest.get("baseTree") or ""))
        or not re.fullmatch(
            r"[0-9a-f]{40,64}", str(manifest.get("candidateTree") or "")
        )
        or not re.fullmatch(r"[0-9a-f]{64}", str(manifest.get("candidateDigest") or ""))
        or not re.fullmatch(r"[0-9a-f]{64}", str(manifest.get("patchSha256") or ""))
        or manifest.get("patchReplayVerified") is not True
        or manifest.get("deliveryAcceptance") is not False
    ):
        raise ValueError("Handoff manifest identity mismatch")
    if hashlib.sha256(patch).hexdigest() != manifest["patchSha256"]:
        raise ValueError("Handoff patch checksum mismatch")
    return manifest, patch, destination


_HEX64 = re.compile(r"[0-9a-f]{64}")
_SHIP_SCHEMA = "conductor.candidate-ship-receipt/v1"


def _ship_receipt(record: dict) -> dict:
    return {
        "schema": _SHIP_SCHEMA,
        "id": record["id"],
        "contractSha256": record["contractSha256"],
        "branch": record["branch"],
        "base": record["base"],
        "tree": record["tree"],
        "commit": record["commit"],
        "evidenceRef": record.get("evidenceRef"),
        "deliveryAcceptance": False,
    }


def _persist_ship_receipt(state: Path, record: dict) -> None:
    """Durably record the authoritative shipment (atomic create-only).

    The receipt is the durable acceptance-evidence anchor the contract
    validator consumes: an ambiguous lost-reply retry re-derives the same
    deterministic commit, so an existing receipt must match byte-for-byte —
    any divergence is a hard refusal, never an overwrite.
    """
    import stat as _stat

    root = _private_dir(state / "ship", create=True)
    destination = root / (record["id"] + ".json")
    encoded = json.dumps(
        _ship_receipt(record), sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    fd = None
    try:
        fd = os.open(destination, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        fd = None
    except OSError as exc:
        raise PermissionError("Untrusted ship-record path") from exc
    if fd is not None:
        with os.fdopen(fd, "rb") as existing:
            st = os.fstat(existing.fileno())
            if (
                not _stat.S_ISREG(st.st_mode)
                or st.st_uid != os.getuid()
                or st.st_nlink != 1
                or st.st_mode & 0o077
            ):
                raise PermissionError("Untrusted ship record")
            prior = existing.read(len(encoded) + 1)
        if prior != encoded:
            raise PermissionError(
                "Ship receipt diverged from this handoff; refusing to rewrite"
            )
        return
    fd, tmp = tempfile.mkstemp(prefix=".ship-", dir=root)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(encoded)
            f.flush()
            os.fsync(f.fileno())
        if destination.exists() or destination.is_symlink():
            # Lost race against a concurrent converge: re-read and compare.
            _persist_ship_receipt(state, record)
            return
        os.rename(tmp, destination)
        tmp = None
        dfd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        if tmp is not None and os.path.exists(tmp):
            os.unlink(tmp)


def _load_ship_receipt(state: Path, mission_id: str) -> dict | None:
    """Read and validate the durable shipment receipt, or None when absent."""
    import stat as _stat

    try:
        root = _private_dir(state / "ship")
        destination = root / (mission_id + ".json")
        fd = os.open(destination, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except (FileNotFoundError, OSError):
        return None
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if (
            not _stat.S_ISREG(st.st_mode)
            or st.st_uid != os.getuid()
            or st.st_nlink != 1
            or st.st_mode & 0o077
            or st.st_size > 64 * 1024
        ):
            raise PermissionError("Untrusted ship record")
        data = f.read(64 * 1024 + 1)
    if len(data) > 64 * 1024:
        raise ValueError("Ship record exceeds bound")
    try:
        receipt = json.loads(data)
    except ValueError as exc:
        raise ValueError("Ship record is not valid JSON") from exc
    if (
        receipt.get("schema") != _SHIP_SCHEMA
        or receipt.get("id") != mission_id
        or not isinstance(receipt.get("contractSha256"), str)
        or not _HEX64.fullmatch(receipt["contractSha256"])
        or not isinstance(receipt.get("branch"), str)
        or receipt["branch"] != _BRANCH_PREFIX + mission_id
        or not re.fullmatch(r"[0-9a-f]{40,64}", str(receipt.get("base") or ""))
        or not re.fullmatch(r"[0-9a-f]{40,64}", str(receipt.get("tree") or ""))
        or not re.fullmatch(r"[0-9a-f]{40,64}", str(receipt.get("commit") or ""))
        or receipt.get("deliveryAcceptance") is not False
        or (
            receipt.get("evidenceRef") is not None
            and not re.fullmatch(
                r"sha256:[0-9a-f]{64}", str(receipt.get("evidenceRef"))
            )
        )
    ):
        raise ValueError("Ship record identity is invalid")
    return receipt


def _deterministic_commit(
    source: Path, tree: str, parent: str, message: str, base_sha: str
) -> str:
    base_date = (
        _git(source, "show", "-s", "--format=%cI", base_sha).decode("ascii").strip()
    )
    if not base_date:
        raise ValueError("Base commit date unavailable")
    name, email = _SHIP_IDENTITY
    env = {
        **_git_env(),
        "GIT_AUTHOR_NAME": name,
        "GIT_AUTHOR_EMAIL": email,
        "GIT_AUTHOR_DATE": base_date,
        "GIT_COMMITTER_NAME": name,
        "GIT_COMMITTER_EMAIL": email,
        "GIT_COMMITTER_DATE": base_date,
    }
    return (
        _git_data(
            source,
            "commit-tree",
            tree,
            "-p",
            parent,
            data=message.encode("utf-8"),
            env=env,
        )
        .decode("ascii")
        .strip()
    )


def ship_candidate(
    *,
    state_directory: Path,
    mission_id: str,
    contract_sha256: str,
    confirm: bool = False,
    dry_run: bool = True,
    publication_guard=None,
):
    mission_id = _mission_id(mission_id)
    if not isinstance(contract_sha256, str) or not _HEX64.fullmatch(contract_sha256):
        raise ValueError("Invalid contract digest")
    policy = policy_module.OperatorPolicy()
    policy.require_level("workspace")
    policy.require_mutation(dry_run)
    if not policy.effective_dry_run(dry_run):
        policy_module.require_conductor_authority_not_transferred(state_directory=state_directory)
    state = _private_dir(state_directory)
    manifest, patch, _ = _load_handoff(state, mission_id, contract_sha256)

    record = json.loads(
        _private_read(_private_dir(state / "contracts") / (mission_id + ".json"))
    )
    if (
        record.get("id") != mission_id
        or record.get("contractSha256") != contract_sha256
        or record.get("baseSha") != manifest["baseSha"]
    ):
        raise ValueError("Handoff is not bound to the prepared contract")
    source = Path(record["source"]).resolve(strict=True)
    policy.require_workspace_path(source)
    if (
        Path(_git(source, "rev-parse", "--show-toplevel").decode().strip()).resolve()
        != source
    ):
        raise PermissionError("Allowed workspace must be the repository root")
    base_sha, base_tree, candidate_tree = (
        manifest["baseSha"],
        manifest["baseTree"],
        manifest["candidateTree"],
    )

    if _ref_exists(source, base_sha + "^{tree}") != base_tree:
        raise ValueError(
            "Base tree mismatch; handoff is not applicable to this repository"
        )
    if _git(source, "rev-parse", "HEAD").decode().strip() != base_sha:
        raise ValueError(
            "Source HEAD moved beyond the handoff base; re-export before shipping"
        )
    ref = _BRANCH_PREFIX + mission_id

    receipt = {
        "schema": "conductor.candidate-ship/v1",
        "id": mission_id,
        "contractSha256": contract_sha256,
        "branch": ref,
        "base": base_sha,
        "tree": candidate_tree,
        "evidenceRef": manifest.get("evidenceRef"),
        "deliveryAcceptance": False,
    }

    existing = _ref_exists(source, ref)
    if policy.effective_dry_run(dry_run):
        return {
            **receipt,
            "changed": False,
            "commit": existing,
            "dry_run": True,
            "conflict": existing is not None,
        }
    if confirm is not True:
        raise PermissionError("Candidate shipping requires confirm=true")

    # Revalidate the patch against the live object database in an isolated
    # index: base -> apply -> tree must reproduce the recorded candidate tree,
    # and the materialized blobs enter the source object database so the
    # commit below can be derived from real objects.
    with tempfile.TemporaryDirectory(prefix="cv2-ship-index-") as temp:
        index = Path(temp) / "index"
        env = {**_git_env(), "GIT_INDEX_FILE": str(index)}
        _git_data(source, "read-tree", base_sha, env=env)
        _git_data(source, "apply", "--cached", "--binary", data=patch, env=env)
        built = _git_data(source, "write-tree", env=env).decode("ascii").strip()
        if built != candidate_tree:
            raise ValueError("Patch replay produced a different tree")
    # Refuse denied or unsafe paths in the tree that would actually ship.
    _tree(source, candidate_tree)

    message = (
        f"conductor-v2: verified delivery {mission_id}\n\n"
        f"Contract: sha256:{contract_sha256}\n"
        f"Base: {base_sha}\n"
        f"Candidate tree: {candidate_tree}\n"
        f"Handoff patch: sha256:{manifest['patchSha256']}\n"
    )
    commit = _deterministic_commit(source, candidate_tree, base_sha, message, base_sha)
    from contextlib import nullcontext

    with publication_guard() if publication_guard is not None else nullcontext():
        # Re-read base and ref immediately before the authority-bound commit.
        if _git(source, "rev-parse", "HEAD").decode().strip() != base_sha:
            raise PermissionError("Source base changed before publication")
        existing = _ref_exists(source, ref)
        if existing is not None:
            # Ambiguous-window reconciliation (lost reply after the ref landed):
            # the commit is a pure function of the verified handoff, so a retry
            # re-derives the identical id. Converge when the ref already matches;
            # refuse only a genuinely divergent delivery ref.
            if existing == commit:
                delivered = {**receipt, "changed": False, "commit": commit}
                _persist_ship_receipt(state, delivered)
                return delivered
            raise PermissionError(
                "Delivery ref diverged from this handoff; refusing to force"
            )

        result = subprocess.run(
            [
                "/usr/bin/git",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.hooksPath=/dev/null",
                "-C",
                str(source),
                "update-ref",
                ref,
                commit,
                _ZERO,
            ],
            env=_git_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
        )
        if result.returncode != 0:
            # Lost-race or ref already moved: reconcile against the derived commit.
            current = _ref_exists(source, ref)
            if current == commit:
                delivered = {**receipt, "changed": False, "commit": commit}
                _persist_ship_receipt(state, delivered)
                return delivered
            raise PermissionError("Delivery ref conflict; refusing to force")
        delivered = {**receipt, "changed": True, "commit": commit}
        _persist_ship_receipt(state, delivered)
        return delivered
