"""Prepare a private Conductor V2 candidate from an authorized Work Contract.

This intentionally supports a conservative initial subset: one clean Git
workspace, reversible writes, no unresolved capabilities or arbitrary
forbidden-action rules. It neither publishes nor accepts delivery. Unsupported
contracts fail closed instead of falling back to the legacy executor.
"""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess
import tempfile

import operator_contract as contracts
import operator_policy as policy_module
import operator_workspace as workspace_policy
from operator_conductor_v2_client import native_mission_id
from operator_conductor_v2_options import native_options

MAX_FILES = 10000
MAX_BYTES = 256 * 1024 * 1024
SANDBOX_RULES = frozenset(
    {
        "force_push",
        "git_push",
        "git push",
        "owner_approval_forgery",
        "write_outside_workspace",
        "secret_exfiltration",
    }
)
READ_ONLY_RULES = SANDBOX_RULES | {
    "file_deletion",
    "file_write",
    "config_write",
    "rm -rf",
}
SCAN_MAX_BYTES = 8 * 1024 * 1024


def _private_dir(path: Path, *, create=False) -> Path:
    path = Path(os.path.abspath(path))
    if create:
        path.mkdir(mode=0o700, parents=False, exist_ok=True)
    st = path.lstat()
    if (
        not stat.S_ISDIR(st.st_mode)
        or st.st_uid != os.getuid()
        or st.st_mode & 0o077
        or path.resolve(strict=True) != path
    ):
        raise PermissionError("Native state directory must be private and canonical")
    return path


def _git_env():
    return {
        "PATH": "/usr/bin:/bin",
        "HOME": "/nonexistent",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
    }


def _git(source, *args):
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
        env=_git_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
        timeout=30,
    ).stdout


def _relative(path, source):
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = source / candidate
    result = candidate.resolve().relative_to(source)
    if policy_module.is_denied_path(candidate):
        raise PermissionError("Contract references a denied path")
    return result.as_posix()


def _tree(source, sha):
    raw = _git(source, "ls-tree", "-r", "-z", "-l", sha)
    entries = []
    size = 0
    for row in raw.split(b"\0"):
        if not row:
            continue
        metadata, name = row.split(b"\t", 1)
        mode, kind, oid, length = metadata.decode("ascii").split()
        if kind != "blob" or mode not in {"100644", "100755"}:
            raise PermissionError(
                "Native candidate refuses symlinks, submodules and special files"
            )
        name = name.decode("utf-8", errors="strict")
        relative = PurePosixPath(name)
        if relative.is_absolute() or any(
            p in {"", ".", "..", ".git"} for p in relative.parts
        ):
            raise PermissionError("Unsafe Git tree path")
        if policy_module.is_denied_path(source / name):
            raise PermissionError("Git tree contains a denied path")
        length = int(length)
        size += length
        entries.append((name, oid, length, mode))
        if len(entries) > MAX_FILES or size > MAX_BYTES:
            raise ValueError("Native candidate exceeds staging budget")
    return entries


def _materialize(source, entries, destination, *, scan_sensitive=False):
    inventory = []
    # No clone, hooks, filters, historical Git objects, symlinks, or hardlinks.
    # Only immutable blobs from the approved source commit enter the sandbox.
    with subprocess.Popen(
        ["/usr/bin/git", "-C", str(source), "cat-file", "--batch"],
        env=_git_env(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as proc:
        try:
            for name, oid, length, mode in entries:
                proc.stdin.write(oid.encode("ascii") + b"\n")
                proc.stdin.flush()
                header = proc.stdout.readline(256).decode("ascii").strip().split()
                if header != [oid, "blob", str(length)]:
                    raise RuntimeError("Immutable Git blob identity mismatch")
                target = destination / name
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                remaining = length
                digest = hashlib.sha256()
                if scan_sensitive and length > SCAN_MAX_BYTES:
                    raise PermissionError("Blob exceeds protected content scan bound")
                scanned = bytearray() if scan_sensitive else None
                with target.open("xb") as f:
                    while remaining:
                        chunk = proc.stdout.read(min(remaining, 65536))
                        if not chunk:
                            raise RuntimeError("Truncated Git blob")
                        f.write(chunk)
                        digest.update(chunk)
                        if scanned is not None:
                            scanned.extend(chunk)
                        remaining -= len(chunk)
                if proc.stdout.read(1) != b"\n":
                    raise RuntimeError("Invalid Git blob framing")
                target.chmod(0o700 if mode == "100755" else 0o600)
                if scanned is not None:
                    try:
                        text = scanned.decode("utf-8", errors="strict")
                    except UnicodeError as exc:
                        raise PermissionError(
                            "Protected contract refuses unscannable binary blob"
                        ) from exc
                    if "\x00" in text or policy_module.redact_output(text) != text:
                        raise PermissionError(
                            "Protected contract refuses sensitive-looking source content"
                        )
                inventory.append(
                    [
                        name,
                        {
                            "sha256": digest.hexdigest(),
                            "bytes": length,
                            "mode": int(mode),
                        },
                    ]
                )
            proc.stdin.close()
            if proc.wait(timeout=10):
                raise RuntimeError("Git blob extraction failed")
        except BaseException:
            proc.kill()
            proc.wait(timeout=5)
            raise
    inventory.sort(key=lambda row: row[0].encode("utf-16-be"))
    return hashlib.sha256(
        json.dumps(inventory, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


@contextmanager
def _lock(root):
    fd = os.open(root / ".prepare.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def prepare_contract(
    contract_json: str,
    *,
    state_directory: Path,
    confirm=False,
    dry_run=True,
    hermes_root: Path | None = None,
):
    policy = policy_module.OperatorPolicy()
    policy.require_level("workspace")
    policy.require_mutation(dry_run)
    if not policy.effective_dry_run(dry_run):
        policy_module.require_conductor_authority_not_transferred(hermes_root, state_directory=state_directory)
    canonical, contract, sha = contracts._parse_contract(contract_json)
    if contract.get("execution", {}).get("backend") != "pi_durable":
        raise PermissionError("Explicit pi_durable contract execution required")
    options, timeout_ms, phase_result = native_options(contract)
    auth = contract["authorization"]["class"]
    if (
        auth not in {"none", "read_only", "reversible_write"}
        or not contract["authorization"]["approved"]
    ):
        raise PermissionError(
            "Candidate requires approved read-only or reversible-write authorization"
        )
    read_only = auth in {"none", "read_only"}
    rules = {a["action"] for a in contract["forbidden_actions"]}
    required_skills = contract.get("capability_req", {}).get("skills", [])
    from operator_conductor_v2_skills import validate_native_skills

    validate_native_skills(required_skills)
    if not rules <= (
        READ_ONLY_RULES if read_only else SANDBOX_RULES
    ):
        raise PermissionError(
            "Native candidate cannot yet enforce this capability or forbidden-action contract"
        )
    scan_sensitive = "secret_exfiltration" in rules
    scopes = contract["allowed_scope"]["workspaces"]
    if len(scopes) != 1:
        raise PermissionError("Native candidate supports one workspace")
    source = Path(scopes[0]).resolve(strict=True)
    policy.require_workspace_path(source)
    if contract["assigned_profile"] not in contract["allowed_scope"]["profiles"]:
        raise PermissionError("Assigned profile is outside contract scope")
    for profile in contract["allowed_scope"]["profiles"]:
        policy.require_profile(profile, hermes_root)
    if (
        Path(_git(source, "rev-parse", "--show-toplevel").decode().strip()).resolve()
        != source
    ):
        raise PermissionError("Allowed workspace must be the repository root")
    if _git(source, "status", "--porcelain", "--untracked-files=normal"):
        raise PermissionError("Native candidate requires a clean source checkout")
    base_sha = _git(source, "rev-parse", "HEAD").decode().strip()
    entries = _tree(source, base_sha)
    mid = native_mission_id(contract["task_id"], sha)
    artifacts = [
        {**a, "path": _relative(a["path"], source)}
        for a in contract["expected_artifacts"]
    ]
    tests = [
        {
            "name": t["name"],
            "command": t["command"],
            "argv": workspace_policy._split_command_argv(t["command"]),
            "workdir": _relative(t["workdir"] or str(source), source),
        }
        for t in contract["tests"]
    ]
    prompt = json.dumps(
        {
            "objective": contract["objective"],
            "inputs": contract.get("inputs", []),
            "constraints": contract.get("constraints", []),
            "expected_artifacts": artifacts,
            "tests": tests,
            "review_requirements": contract["review_requirements"],
            "forbidden_actions": contract["forbidden_actions"],
            "native_context": options,
            "workspace": "/workspace",
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    if policy_module.redact_output(prompt) != prompt:
        raise PermissionError("Native prompt contains values denied by output policy")
    if len(prompt) > 64000:
        raise ValueError("Native contract prompt exceeds bound")
    manifest = {
        "schema": "conductor.native-contract/v1",
        "id": mid,
        "contractSha256": sha,
        "taskId": contract["task_id"],
        "baseSha": base_sha,
        "source": str(source),
        "canonicalContract": canonical,
        "artifacts": artifacts,
        "tests": tests,
        "candidateOnly": True,
        "deliveryAcceptance": False,
        "input": {
            "id": mid,
            "contractSha256": sha,
            "prompt": prompt,
            "obligations": [
                "Implement the complete canonical contract in the isolated candidate. No publishing.",
                *contract.get("constraints", []),
                *[f"Artifact: {a['path']}" for a in artifacts],
                *[f"Test: {t['name']} (independent execution required)" for t in tests],
            ],
        },
    }
    if options.get("memory_write"):
        manifest["input"]["memoryWrite"] = True
    if options.get("auto_adopt"):
        from operator_conductor_v2_adopt import managed_identity

        manifest["managedWorktree"] = managed_identity(source, options, hermes_root)
    if required_skills:
        manifest["input"]["requiredSkills"] = required_skills
    if timeout_ms is not None:
        manifest["input"]["timeoutMs"] = timeout_ms
    if phase_result is not None:
        manifest["input"]["phaseResult"] = phase_result
    if read_only:
        manifest["input"]["mode"] = "read_only"
        manifest["input"]["obligations"][0] = (
            "Complete the canonical read-only analysis without changing source files or publishing."
        )
    if scan_sensitive:
        manifest["protectedContentScan"] = "operator-redaction-v1"
    manifest["input"]["obligations"] = list(
        dict.fromkeys(manifest["input"]["obligations"])
    )
    if len(manifest["input"]["obligations"]) > 64:
        raise ValueError("Too many native workflow obligations")
    if policy.effective_dry_run(dry_run):
        return {
            "success": True,
            "changed": False,
            "dry_run": True,
            "id": mid,
            "contractSha256": sha,
            "baseSha": base_sha,
            "fileCount": len(entries),
            "candidateOnly": True,
        }
    if confirm is not True:
        raise PermissionError("Native candidate preparation requires confirm=true")
    state = _private_dir(state_directory)
    root = _private_dir(state / "workspace", create=True)
    records = _private_dir(state / "contracts", create=True)
    with _lock(records):
        dst = root / mid
        record = records / (mid + ".json")
        from operator_conductor_v2_handoff import _private_read, _candidate

        pending = records / (".pending-" + mid + ".json")

        def sync_dir(path):
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

        def check_identity(old):
            if (
                old.get("id") != mid
                or old.get("contractSha256") != sha
                or old.get("canonicalContract") != canonical
                or old.get("source") != str(source)
            ):
                raise RuntimeError("Native manifest conflict")

        if record.exists() or record.is_symlink():
            old = json.loads(_private_read(record))
            check_identity(old)
            _private_dir(dst)
            return {
                "success": True,
                "changed": False,
                "id": mid,
                "contractSha256": sha,
                "baseSha": old["baseSha"],
                "candidateOnly": True,
            }
        if pending.exists() or pending.is_symlink():
            old = json.loads(_private_read(pending))
            check_identity(old)
            stage = old.get("stagingDirectory")
            if (
                not isinstance(stage, str)
                or not stage.startswith(".prepare-")
                or Path(stage).name != stage
                or old.get("baseSha") != base_sha
            ):
                raise RuntimeError(
                    "Pending preparation identity or source base changed"
                )
            tmp = root / stage
            if (dst.exists() or dst.is_symlink()) and (
                tmp.exists() or tmp.is_symlink()
            ):
                raise RuntimeError("Conflicting pending workspace")
            candidate = dst if dst.exists() or dst.is_symlink() else tmp
            _, digest = _candidate(_private_dir(candidate), source)
            if digest != old.get("baseCandidateDigest"):
                raise RuntimeError("Pending preparation workspace changed")
            if candidate == tmp:
                os.rename(tmp, dst)
            sync_dir(root)
            os.replace(pending, record)
            sync_dir(records)
            return {
                "success": True,
                "changed": True,
                "recovered": True,
                "id": mid,
                "contractSha256": sha,
                "baseSha": base_sha,
                "candidateOnly": True,
            }
        if dst.exists() or dst.is_symlink():
            raise RuntimeError("Orphaned native candidate: reconcile before retry")
        tmp = Path(tempfile.mkdtemp(prefix=".prepare-", dir=root))
        try:
            manifest["baseCandidateDigest"] = _materialize(
                source, entries, tmp, scan_sensitive=scan_sensitive
            )
            manifest["stagingDirectory"] = tmp.name
            fd, name = tempfile.mkstemp(prefix=".manifest-", dir=records)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(manifest, f, ensure_ascii=False, separators=(",", ":"))
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(name, pending)
                sync_dir(records)
            finally:
                if os.path.exists(name):
                    os.unlink(name)
            os.rename(tmp, dst)
            sync_dir(root)
            os.replace(pending, record)
            sync_dir(records)
        finally:
            if tmp.exists() and not pending.exists():
                shutil.rmtree(tmp)
    return {
        "success": True,
        "changed": True,
        "id": mid,
        "contractSha256": sha,
        "baseSha": base_sha,
        "candidateOnly": True,
    }
