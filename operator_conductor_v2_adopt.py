"""Adopt verified local delivery into its exact Conductor-managed worktree.

No canonical checkout mutation, force/reset, push, merge-to-main or external
publication. A clean fast-forward is the sole supported mutation. An
interrupted dirty checkout is held for repair rather than overwritten.
"""

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from operator_conductor_v2_prepare import _git, _git_env, _private_dir
from operator_conductor_v2_handoff import _private_read


def managed_identity(source, options, hermes_root):
    source = Path(source).resolve(strict=True)
    root = (
        Path(hermes_root or Path.home() / ".hermes") / "conductor-worktrees"
    ).resolve(strict=True)
    if (
        not source.is_relative_to(root)
        or (source / ".git").is_symlink()
        or not (source / ".git").is_file()
    ):
        raise PermissionError("Native adoption requires linked managed worktree")
    common = Path(
        _git(source, "rev-parse", "--path-format=absolute", "--git-common-dir")
        .decode()
        .strip()
    ).resolve(strict=True)
    if common.name != ".git" or common.parent == source:
        raise PermissionError("Native adoption refuses canonical checkout")
    canonical = common.parent
    run = options["run_id"]
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", run):
        raise ValueError("Invalid managed run identity")
    base = f"run-{run[:12]}"
    repo_dir = (
        canonical.name + "-" + hashlib.sha256(str(canonical).encode()).hexdigest()[:10]
    )
    choices = {root / repo_dir / (base + "-" + run[:8]): "refs/heads/conductor/" + base}
    unit = (options.get("action_payload") or {}).get("unit_key")
    if unit:
        if not re.fullmatch(r"[A-Za-z0-9._-]+", unit):
            raise ValueError("Invalid managed unit identity")
        key = base + "-" + unit
        choices[root / repo_dir / (key + "-" + run[:8])] = "refs/heads/conductor-" + key
    branch = choices.get(source)
    if not branch or _git(source, "symbolic-ref", "HEAD").decode().strip() != branch:
        raise PermissionError("Native adoption worktree/branch identity mismatch")
    return {"root": str(root), "branch": branch, "canonicalRepo": str(canonical)}


def _record(state, mid):
    return json.loads(
        _private_read(_private_dir(state / "contracts") / (mid + ".json"))
    )


def _read_receipt(state, mid):
    try:
        return json.loads(
            _private_read(_private_dir(state / "adoption") / (mid + ".json"))
        )
    except FileNotFoundError:
        return None


def _expected(manifest, ship):
    return {
        "schema": "conductor.managed-adoption/v1",
        "id": manifest["id"],
        "contractSha256": manifest["contractSha256"],
        "source": manifest["source"],
        "branch": manifest["managedWorktree"]["branch"],
        "base": ship["base"],
        "commit": ship["commit"],
        "tree": ship["tree"],
        "evidenceRef": ship["evidenceRef"],
        "deliveryAcceptance": False,
    }


def _validate(state, manifest, ship):
    from operator_conductor_v2_ship import _ref_exists
    from operator_conductor_v2_options import native_options

    canonical = manifest["canonicalContract"]
    if hashlib.sha256(canonical.encode()).hexdigest() != manifest["contractSha256"]:
        raise PermissionError("Managed contract digest mismatch")
    contract = json.loads(canonical)
    options, _, _ = native_options(contract)
    if not options.get("auto_adopt") or manifest.get("managedWorktree") is None:
        raise PermissionError("Managed adoption not authorized")
    source = Path(manifest["source"])
    if (
        managed_identity(
            source, options, Path(manifest["managedWorktree"]["root"]).parent
        )
        != manifest["managedWorktree"]
    ):
        raise PermissionError("Managed identity changed")
    if (
        ship["id"] != manifest["id"]
        or ship["contractSha256"] != manifest["contractSha256"]
        or ship["base"] != manifest["baseSha"]
        or _ref_exists(source, ship["branch"]) != ship["commit"]
        or _ref_exists(source, ship["commit"] + "^") != ship["base"]
        or _ref_exists(source, ship["commit"] + "^{tree}") != ship["tree"]
    ):
        raise PermissionError("Managed adoption shipment mismatch")
    return source


def verified_adoption(state, manifest, ship):
    try:
        source = _validate(state, manifest, ship)
        receipt = _read_receipt(state, manifest["id"])
        if receipt != _expected(manifest, ship):
            return False
        result = subprocess.run(
            [
                "/usr/bin/git",
                "-C",
                str(source),
                "merge-base",
                "--is-ancestor",
                ship["commit"],
                manifest["managedWorktree"]["branch"],
            ],
            env=_git_env(),
            capture_output=True,
            timeout=10,
        )
        return result.returncode == 0
    except (
        OSError,
        ValueError,
        RuntimeError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
    ):
        return False


def adopt_managed_candidate(state, mid, ship, *, publication_guard):
    import operator_policy as op

    policy = op.OperatorPolicy()
    policy.require_level("workspace")
    policy.require_mutation(False)
    op.require_conductor_authority_not_transferred(state_directory=state)
    if policy.effective_dry_run(False):
        raise PermissionError("Managed adoption requires direct authority")
    manifest = _record(state, mid)
    source = _validate(state, manifest, ship)
    policy.require_workspace_path(source)
    expected = _expected(manifest, ship)
    prior = _read_receipt(state, mid)
    if prior is not None:
        if prior != expected or not verified_adoption(state, manifest, ship):
            raise PermissionError("Managed adoption receipt diverged")
        return prior
    # Do not run repository-configured filters during a host checkout.
    filters = subprocess.run(
        ["/usr/bin/git", "-C", str(source), "config", "--get-regexp", r"^filter\."],
        env=_git_env(),
        capture_output=True,
        timeout=10,
    )
    if filters.returncode != 1:
        raise PermissionError("Configured checkout filters require separate review")
    with publication_guard():
        source = _validate(state, manifest, ship)
        head = _git(source, "rev-parse", "HEAD").decode().strip()
        if _git(source, "status", "--porcelain", "--untracked-files=normal"):
            raise PermissionError("Managed worktree dirty; preserve for reconciliation")
        if head == ship["base"]:
            result = subprocess.run(
                [
                    "/usr/bin/git",
                    "-c",
                    "core.hooksPath=/dev/null",
                    "-c",
                    "core.fsmonitor=false",
                    "-C",
                    str(source),
                    "merge",
                    "--ff-only",
                    "--no-edit",
                    ship["commit"],
                ],
                env=_git_env(),
                capture_output=True,
                timeout=30,
            )
            if result.returncode:
                raise RuntimeError("Managed fast-forward failed")
        elif head != ship["commit"]:
            raise PermissionError("Managed base diverged; refusing overwrite")
        if _git(source, "rev-parse", "HEAD").decode().strip() != ship["commit"] or _git(
            source, "status", "--porcelain", "--untracked-files=normal"
        ):
            raise RuntimeError("Managed adoption incomplete")
        root = _private_dir(state / "adoption", create=True)
        target = root / (mid + ".json")
        fd, tmp = tempfile.mkstemp(prefix=".adopt-", dir=root)
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(expected, f, sort_keys=True, separators=(",", ":"))
                f.flush()
                os.fsync(f.fileno())
            try:
                os.link(tmp, target)
            except FileExistsError:
                if _read_receipt(state, mid) != expected:
                    raise PermissionError("Conflicting adoption receipt")
            dfd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        finally:
            os.unlink(tmp)
        return expected
