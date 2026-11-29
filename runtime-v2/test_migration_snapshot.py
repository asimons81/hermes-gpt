"""Regression tests for the read-only migration snapshot utility."""
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from migration_snapshot import SOURCES, snapshot

class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="conductor-v2-snapshot-")
        self.addCleanup(self.tmp.cleanup)
        self.parent = Path(self.tmp.name)
        self.root = self.parent / "production"
        self.root.mkdir()
        self.dest = self.parent / "rehearsal"
        for rel, tables in SOURCES.values():
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            with sqlite3.connect(p) as conn:
                for table in tables:
                    conn.execute(f'CREATE TABLE "{table}" (id INTEGER PRIMARY KEY)')
                    conn.execute(f'INSERT INTO "{table}" (id) VALUES (1)')

    def test_copies_reopen_and_match_manifest(self):
        manifest = snapshot(self.root, self.dest)
        self.assertFalse(manifest["cross_database_consistent"])
        self.assertFalse(manifest["cutover_authorized"])
        self.assertEqual(json.loads((self.dest / "manifest.json").read_text()), manifest)
        self.assertEqual(self.dest.stat().st_mode & 0o777, 0o700)
        for label, result in manifest["sources"].items():
            p = self.dest / result["file"]
            self.assertEqual(p.stat().st_mode & 0o077, 0)
            self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(), result["sha256"])
            self.assertEqual(set(result["counts"]), set(SOURCES[label][1]))
            self.assertTrue(all(n == 1 for n in result["counts"].values()))
            with sqlite3.connect(p.as_uri() + "?mode=ro", uri=True) as conn:
                self.assertEqual(conn.execute("PRAGMA quick_check").fetchall(), [("ok",)])
        # A subsequent source change cannot alter the rehearsal copy.
        rel, tables = SOURCES["missions"]
        with sqlite3.connect(self.root / rel) as conn:
            conn.execute(f'INSERT INTO "{tables[0]}" (id) VALUES (2)')
        with sqlite3.connect(self.dest / "missions.sqlite") as conn:
            self.assertEqual(conn.execute(f'SELECT count(*) FROM "{tables[0]}"').fetchone()[0], 1)

    def test_never_overwrites_existing_destination(self):
        self.dest.mkdir()
        marker = self.dest / "marker"
        marker.write_text("unchanged")
        with self.assertRaises(FileExistsError):
            snapshot(self.root, self.dest)
        self.assertEqual(marker.read_text(), "unchanged")

    def test_missing_required_store_fails_before_writing(self):
        (self.root / SOURCES["events"][0]).unlink()
        with self.assertRaises(FileNotFoundError):
            snapshot(self.root, self.dest)
        self.assertFalse(self.dest.exists())

    def test_refuses_destination_inside_production(self):
        with self.assertRaises(ValueError):
            snapshot(self.root, self.root / "rehearsal")

if __name__ == "__main__":
    unittest.main()
