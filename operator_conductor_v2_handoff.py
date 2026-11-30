"""Produce a content-addressed Git patch from a verified native candidate.

No branch mutation, network, commit, or publication occurs in the source
repository. The existing delivery authority must consume and revalidate the
handoff against the exact base SHA before shipping.
"""

from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile

import operator_policy as op
from operator_conductor_v2_client import NativeRuntimeClient
from operator_conductor_v2_prepare import (
    _private_dir,
    _git_env,
    _git,
    _tree,
    MAX_BYTES,
    MAX_FILES,
)


def _digest(value):
    return hashlib.sha256(value).hexdigest()


def _private_read(path, limit=1024 * 1024):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != os.getuid()
            or st.st_nlink != 1
            or st.st_mode & 0o077
            or st.st_size > limit
        ):
            raise PermissionError("Untrusted handoff record")
        data = f.read(limit + 1)
        if len(data) > limit:
            raise ValueError("Handoff record exceeds bound")
        return data


def _candidate(workspace, source):
    result = []
    total = 0
    for root, dirs, files in os.walk(workspace, followlinks=False):
        dirs.sort()
        files.sort()
        for name in dirs + files:
            path = Path(root) / name
            rel = path.relative_to(workspace).as_posix()
            st = path.lstat()
            if ".git" in Path(rel).parts or op.is_denied_path(source / rel):
                raise PermissionError("Denied candidate path")
            if stat.S_ISDIR(st.st_mode):
                continue
            if (
                not stat.S_ISREG(st.st_mode)
                or st.st_nlink != 1
                or st.st_uid != os.getuid()
            ):
                raise PermissionError("Unsafe candidate entry")
            total += st.st_size
            if total > MAX_BYTES or len(result) >= MAX_FILES:
                raise ValueError("Candidate exceeds export budget")
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as f:
                before = os.fstat(f.fileno())
                if (
                    before.st_ino != st.st_ino
                    or before.st_size != st.st_size
                    or before.st_nlink != 1
                ):
                    raise ValueError("Candidate changed")
                data = f.read(st.st_size + 1)
                after = os.fstat(f.fileno())
                if len(data) != st.st_size or (
                    before.st_mtime_ns,
                    before.st_ctime_ns,
                ) != (after.st_mtime_ns, after.st_ctime_ns):
                    raise ValueError("Candidate changed")
            mode = 100755 if st.st_mode & 0o111 else 100644
            result.append((rel, data, mode))
    # Match JS string ordering (UTF-16 code units) and object property order.
    result.sort(key=lambda x: x[0].encode("utf-16-be"))
    inventory = [
        [name, {"sha256": _digest(data), "bytes": len(data), "mode": mode}]
        for name, data, mode in result
    ]
    return result, _digest(
        json.dumps(inventory, ensure_ascii=False, separators=(",", ":")).encode()
    )


def _make_patch(source, base_sha, candidate):
    with tempfile.TemporaryDirectory(prefix="cv2-handoff-git-") as temp:
        repo = Path(temp)
        fmt = _git(source, "rev-parse", "--show-object-format").decode().strip()
        env = _git_env()

        def git(*args, data=None):
            return subprocess.run(
                [
                    "/usr/bin/git",
                    "-c",
                    "core.hooksPath=/dev/null",
                    "-c",
                    "core.fsmonitor=false",
                    "-C",
                    str(repo),
                    *args,
                ],
                input=data,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                check=True,
                timeout=60,
            ).stdout

        git("init", "-q", "--object-format=" + fmt)

        def tree(entries):
            git("read-tree", "--empty")
            lines = []
            for name, data, mode in entries:
                oid = git(
                    "hash-object", "-w", "--stdin", "--no-filters", data=data
                ).strip()
                lines.append(
                    str(mode).encode() + b" " + oid + b"\t" + name.encode() + b"\0"
                )
            git("update-index", "-z", "--index-info", data=b"".join(lines))
            return git("write-tree").decode().strip()

        base = []
        for name, oid, length, mode in _tree(source, base_sha):
            data = _git(source, "cat-file", "blob", oid)
            if len(data) != length:
                raise ValueError("Base blob changed")
            base.append((name, data, int(mode)))
        old = tree(base)
        if old != _git(source, "rev-parse", base_sha + "^{tree}").decode().strip():
            raise ValueError("Reconstructed base tree mismatch")
        new = tree(candidate)
        patch = git(
            "diff",
            "--binary",
            "--full-index",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            old,
            new,
        )
        if not patch:
            raise ValueError("Verified candidate contains no source changes")
        git("read-tree", old)
        git("apply", "--cached", "--binary", data=patch)
        if git("write-tree").decode().strip() != new:
            raise ValueError("Patch replay produced a different tree")
        return old, new, patch


def export_candidate(
    *,
    state_directory: Path,
    mission_id: str,
    contract_sha256: str,
    confirm=False,
    dry_run=True,
):
    import re

    if not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}[A-Za-z0-9]", mission_id
    ) or not re.fullmatch(r"[0-9a-f]{64}", contract_sha256):
        raise ValueError("Invalid candidate identity")
    policy = op.OperatorPolicy()
    policy.require_level("workspace")
    policy.require_mutation(dry_run)
    if not policy.effective_dry_run(dry_run):
        op.require_conductor_authority_not_transferred(state_directory=state_directory)
    state = _private_dir(state_directory)
    record = json.loads(
        _private_read(_private_dir(state / "contracts") / (mission_id + ".json"))
    )
    if (
        record["id"] != mission_id
        or record["contractSha256"] != contract_sha256
        or _digest(record["canonicalContract"].encode()) != contract_sha256
    ):
        raise ValueError("Contract binding mismatch")
    source = Path(record["source"]).resolve(strict=True)
    policy.require_workspace_path(source)
    if _git(source, "rev-parse", "HEAD").decode().strip() != record["baseSha"] or _git(
        source, "status", "--porcelain", "--untracked-files=normal"
    ):
        raise ValueError("Source base changed; reconcile before handoff")
    receipt = NativeRuntimeClient(state / "runtime.sock").observe_delivery(
        mission_id, contract_sha256
    )
    if (
        not receipt
        or receipt["verification"] != "verified"
        or receipt["deliveryAcceptance"] is not False
    ):
        raise PermissionError("No independently verified native candidate")
    ref = receipt["evidence"][0].split(":", 1)[1]
    data = _private_read(_private_dir(state / "evidence") / (ref + ".json"))
    if _digest(data) != ref:
        raise ValueError("Evidence checksum mismatch")
    evidence = json.loads(data)
    if (
        evidence["schema"] != "conductor.candidate-evidence/v1"
        or evidence["id"] != mission_id
        or evidence["contractSha256"] != contract_sha256
        or evidence["baseSha"] != record["baseSha"]
        or evidence["accepted"] is not True
        or evidence["deliveryAcceptance"] is not False
        or not evidence["checks"]
        or not all(x["ok"] is True for x in evidence["checks"])
    ):
        raise ValueError("Candidate evidence mismatch")
    candidate, digest = _candidate(
        _private_dir(state / "workspace" / mission_id), source
    )
    if digest != evidence["candidateDigest"]:
        raise ValueError("Candidate changed after verification")
    old, new, patch = _make_patch(source, record["baseSha"], candidate)
    handoff = {
        "schema": "conductor.candidate-handoff/v1",
        "id": mission_id,
        "contractSha256": contract_sha256,
        "taskId": receipt["taskId"],
        "baseSha": record["baseSha"],
        "baseTree": old,
        "candidateTree": new,
        "candidateDigest": digest,
        "evidenceRef": "sha256:" + ref,
        "patchSha256": _digest(patch),
        "patchReplayVerified": True,
        "deliveryAcceptance": False,
    }
    if policy.effective_dry_run(dry_run):
        return {**handoff, "changed": False}
    if confirm is not True:
        raise PermissionError("Handoff export requires confirm=true")
    root = _private_dir(state / "handoff", create=True)
    destination = root / mission_id
    if destination.exists():
        prior = json.loads(_private_read(_private_dir(destination) / "manifest.json"))
        if (
            prior != handoff
            or _digest(_private_read(destination / "candidate.patch", MAX_BYTES * 2))
            != handoff["patchSha256"]
        ):
            raise ValueError("Existing handoff conflict")
        return {**handoff, "changed": False}
    with tempfile.TemporaryDirectory(prefix=".handoff-", dir=root) as temp:
        tmp = Path(temp)
        for filename, payload in [
            ("candidate.patch", patch),
            (
                "manifest.json",
                json.dumps(handoff, sort_keys=True, separators=(",", ":")).encode(),
            ),
        ]:
            fd = os.open(tmp / filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
        os.rename(tmp, destination)
    return {**handoff, "changed": True}
