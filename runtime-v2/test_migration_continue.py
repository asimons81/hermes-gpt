#!/usr/bin/env python3
"""Regression tests for migration_continue.py completion detection.

Doctrine (owner directive 2026-11-29, evening session): a validating
acceptance marker must NOT terminate the continuation loop while its
status is not "final" - the first marker was minted while merge, deploy
and production-verification obligations were still outstanding, so a
bare pin check produced a premature migration_complete. These tests pin
the three-state contract: final completes, provisional never does (and
emits marker_provisional), invalid never does.
"""

import hashlib
import importlib.util
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path

MOD_PATH = Path(__file__).resolve().parent / "migration_continue.py"

# The resume loop imports cron.jobs from the host hermes-agent install; the
# marker logic under test never uses it. Stub the dependency when the real
# package is unavailable (CI clean checkouts) so the module loads anywhere.
try:
    import cron.jobs  # noqa: F401,E402
except Exception:
    _cron_pkg = types.ModuleType("cron")
    _jobs_mod = types.ModuleType("cron.jobs")
    _jobs_mod.list_jobs = lambda *a, **k: []  # type: ignore[attr-defined]
    _cron_pkg.jobs = _jobs_mod  # type: ignore[attr-defined]
    sys.modules.setdefault("cron", _cron_pkg)
    sys.modules.setdefault("cron.jobs", _jobs_mod)

SPEC = importlib.util.spec_from_file_location("migration_continue", str(MOD_PATH))
assert SPEC is not None and SPEC.loader is not None
mc = importlib.util.module_from_spec(SPEC)
sys.modules["migration_continue"] = mc
SPEC.loader.exec_module(mc)


def _wired(marker: Path, pin: Path):
    mc.ACCEPTANCE = marker  # type: ignore[attr-defined]
    mc.ACCEPTANCE_PIN = pin  # type: ignore[attr-defined]
    return mc


def _write(tmp: Path, marker_obj, corrupt_pin: str = ""):
    raw = json.dumps(marker_obj, indent=1).encode() if not isinstance(
        marker_obj, (bytes, bytearray)
    ) else bytes(marker_obj)
    marker = tmp / "migration-acceptance.json"
    pin = tmp / "migration-acceptance.sha256"
    marker.write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    pin.write_text((corrupt_pin or digest) + "  migration-acceptance.json\n")
    return marker, pin


VALID_BASE = {
    "schema": "conductor.v2.migration-acceptance/v1",
    "migration": "Conductor V2 Pi Durable full production migration",
    "gates": {},
}


class MarkerStateContract(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.mc = _wired(
            self.root / "migration-acceptance.json",
            self.root / "migration-acceptance.sha256",
        )

    def test_absent_marker_is_invalid(self) -> None:
        state, _ = self.mc.marker_state()
        self.assertEqual(state, "invalid")
        self.assertFalse(self.mc.migration_complete())

    def test_corrupt_marker_is_invalid(self) -> None:
        _write(self.root, b"{not json at all")
        state, detail = self.mc.marker_state()
        self.assertEqual(state, "invalid")
        self.assertIn("unreadable", detail)

    def test_pin_mismatch_is_invalid(self) -> None:
        _write(self.root, dict(VALID_BASE, status="final"), corrupt_pin="0" * 64)
        state, detail = self.mc.marker_state()
        self.assertEqual(state, "invalid")
        self.assertIn("pin mismatch", detail)

    def test_schema_mismatch_is_invalid(self) -> None:
        _write(self.root, dict(VALID_BASE, schema="other/v9", status="final"))
        state, detail = self.mc.marker_state()
        self.assertEqual(state, "invalid")
        self.assertIn("schema mismatch", detail)

    def test_provisional_marker_never_completes(self) -> None:
        pending = ["repin register", "promote release", "verify production"]
        _write(self.root, dict(VALID_BASE, status="provisional", pending=pending))
        state, detail = self.mc.marker_state()
        self.assertEqual(state, "provisional")
        self.assertIn("provisional", detail)
        self.assertFalse(self.mc.migration_complete())

    def test_missing_status_field_never_completes(self) -> None:
        # A legacy marker without a status key predates the doctrine and
        # must NOT be read as final (absence != completion).
        _write(self.root, dict(VALID_BASE))
        state, _ = self.mc.marker_state()
        self.assertEqual(state, "provisional")
        self.assertFalse(self.mc.migration_complete())

    def test_final_marker_completes(self) -> None:
        _write(self.root, dict(VALID_BASE, status="final"))
        state, detail = self.mc.marker_state()
        self.assertEqual(state, "final")
        self.assertIn("final", detail)
        self.assertTrue(self.mc.migration_complete())


if __name__ == "__main__":
    unittest.main()
