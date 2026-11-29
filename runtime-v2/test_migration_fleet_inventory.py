import sqlite3
import tempfile
import unittest
from pathlib import Path

from migration_fleet_inventory import discover, snapshot_active
from migration_snapshot import sha256


class FleetInventoryTests(unittest.TestCase):
    def test_active_only_snapshot_and_history_retention(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/"legacy"
            root.mkdir()
            dest=Path(tmp)/"snapshot"
            dest.mkdir()
            for name,status in (("old.db","complete"),("live.db","running"),("retry.db","recoverable")):
                with sqlite3.connect(root/name) as db:
                    db.executescript("CREATE TABLE runs(id,status); CREATE TABLE attempts(run_id); CREATE TABLE run_leases(run_id);")
                    db.execute("INSERT INTO runs VALUES(?,?)",(name,status))
                    db.execute("INSERT INTO attempts VALUES(?)",(name,))
            with sqlite3.connect(root/"events.sqlite") as db:
                db.executescript("CREATE TABLE event_processed_ids(id); INSERT INTO event_processed_ids VALUES(1);")
            (root/"ignored.db").touch()
            rows=discover([root])
            self.assertEqual(len(rows),4)
            active=snapshot_active(rows,dest,5)
            self.assertEqual(len(active),2)
            self.assertEqual(len(list(dest.glob("*.sqlite"))),2)
            for row in active:
                self.assertEqual(row["snapshot"]["sha256"],sha256(dest/row["snapshot"]["file"]))
                self.assertTrue(all(not o["executionAuthorized"] for o in row["quarantined_obligations"]))
            self.assertEqual(discover([root])[0]["kind"],"event_store")

    def test_live_identity_change_refuses_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/"legacy"
            root.mkdir()
            dest=Path(tmp)/"snapshot"
            dest.mkdir()
            with sqlite3.connect(root/"live.db") as db:
                db.executescript("CREATE TABLE runs(id,status); CREATE TABLE attempts(run_id); INSERT INTO runs VALUES('r','running');")
            rows=discover([root])
            with sqlite3.connect(root/"live.db") as db:
                db.execute("UPDATE runs SET status='complete'")
            with self.assertRaisesRegex(RuntimeError,"obligations changed"):
                snapshot_active(rows,dest,5)


if __name__=="__main__":
    unittest.main()
