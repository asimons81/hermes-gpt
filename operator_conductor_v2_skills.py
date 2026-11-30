"""Native capability admission: require the actual release-pinned Systematic assets.

The profile remains subject to normal workspace/profile authorization.
This checks the native execution backend's skills, not the legacy Pi loader.
"""
from pathlib import Path
import hashlib
import json

ROOT = Path(__file__).resolve().parent / "runtime-v2" / "systematic-assets"
EXPECTED = {
    "planner": "ce-plan", "developer": "ce-work", "reviewer": "ce-review"
}


def validate_native_skills(skills):
    if not skills:
        return
    if not isinstance(skills, list) or len(set(skills)) != len(skills) or not set(skills) <= set(EXPECTED.values()):
        raise PermissionError("Required skill not supported by the native policy")
    try:
        manifest = json.loads((ROOT / "manifest.json").read_text())
        if manifest["schema"] != "conductor.systematic-assets/v1":
            raise ValueError("Unknown manifest")
        for role, skill in EXPECTED.items():
            entry = manifest["roles"][role]
            if entry["skill"] != skill:
                raise ValueError("Role mapping mismatch")
            for name in (f"skills/{skill}/SKILL.md", f"pi-agents/{entry['persona']}"):
                path = ROOT / name
                if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(ROOT.resolve()):
                    raise ValueError("Invalid asset")
                if hashlib.sha256(path.read_bytes()).hexdigest() != manifest["files"][name]:
                    raise ValueError("Asset hash mismatch")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise PermissionError("Required native skill assets unavailable") from exc
