"""Exercise the reconciliation ledger against a minimal legacy state fixture."""
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from migration_reconcile import reconcile
from migration_snapshot import SOURCES, sha256


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(prefix="conductor-v2-reconcile-")
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        schemas={
            "missions": """
                CREATE TABLE missions(mission_id,status,version);
                INSERT INTO missions VALUES('draft','draft',1),('finished','completed',1),('open','running',1);
                CREATE TABLE mission_plans(mission_id,version,status,plan_sha256);
                INSERT INTO mission_plans VALUES('draft',1,'draft','a'),('finished',1,'approved','b'),('open',1,'approved','c');
                CREATE TABLE plan_nodes(mission_id,node_id,contract_sha256,state,lease_lock,lease_expires,epoch);
                INSERT INTO plan_nodes VALUES('draft','d','a','pending',NULL,NULL,1),('finished','f','b','running','owner',123,2),('open','o','c','dispatched',NULL,NULL,3),('open','done','c','completed',NULL,NULL,3);
                CREATE TABLE attachments(mission_id,kind,ref,state,verified,evidence_ref);
                INSERT INTO attachments VALUES('finished','file','one','running',0,NULL),('open','file','two','completed',1,'proof');
            """,
            "delegations": """
                CREATE TABLE delegations(delegation_id,mission_id,task_id,contract_sha256,state,dispatch_phase,authority_version,backend);
                INSERT INTO delegations VALUES('a','open','t','c','running','invoking',1,'fleet'),('b','open','t2','c','completed','submitted',1,'fleet');
            """,
            "maestro": """
                CREATE TABLE mission_plan_bindings(run_id,action_id,mission_id,plan_version,plan_sha256,plan_status);
                INSERT INTO mission_plan_bindings VALUES('r','act','open',1,'c','approved');
                CREATE TABLE runs(id,status,current_phase_id,next_action_id,workspace_base_sha);
                INSERT INTO runs VALUES('r','running','p','act','base'),('done','completed','p',NULL,'base');
                CREATE TABLE run_leases(run_id,owner_id,epoch,expires_at,state);
                INSERT INTO run_leases VALUES('r','owner',1,123,'active'),('done','owner',2,100,'released');
                CREATE TABLE attempts(id,run_id,action_id,seq,status);
                INSERT INTO attempts VALUES('a1','r','act',1,'failed');
            """,
            "events": "CREATE TABLE event_processed_ids(id);",
        }
        for label in SOURCES:
            with sqlite3.connect(self.root/(label+".sqlite")) as c:
                c.executescript(schemas[label])
        self.manifest={"sources":{label:{"file":label+".sqlite","sha256":sha256(self.root/(label+".sqlite"))} for label in SOURCES}}
        (self.root/"manifest.json").write_text(json.dumps(self.manifest))

    def _repin(self):
        """Re-pin manifest digests after deliberately mutating fixture DBs."""
        for label in SOURCES:
            self.manifest["sources"][label]["sha256"] = sha256(self.root/(label+".sqlite"))
        (self.root/"manifest.json").write_text(json.dumps(self.manifest))

    def test_quarantine_and_repeatability(self):
        first=reconcile(self.root)
        self.assertEqual(first,reconcile(self.root))
        self.assertFalse(first["activation_authorized"])
        self.assertFalse(first["cross_database_consistent"])
        self.assertEqual(first["history_preserved_in_verified_snapshots"]["dormant_draft_nodes"],1)
        self.assertEqual(first["quarantined_counts"]["plan_node"],2)
        self.assertEqual(first["quarantined_counts"]["delegation"],1)
        self.assertEqual(first["quarantined_counts"]["maestro_run"],1)
        self.assertEqual(first["quarantined_counts"]["maestro_lease"],1)
        self.assertTrue(all(not row["executionAuthorized"] for row in first["obligations"]))
        self.assertIn("terminal_parent_with_nonterminal_node",first["quarantine_reasons"])
        self.assertFalse(first["fence_census"]["maestro_attempts_open"])

    def test_v2_native_delegations_never_legacy_obligations(self):
        with sqlite3.connect(self.root/"delegations.sqlite") as c:
            c.execute("INSERT INTO delegations VALUES('v2a','open','t3','c','reserved','invoking',2,'pi_durable')")
            c.execute("INSERT INTO delegations VALUES('v2b','open','t4','c','running','invoking',2,'pi_durable')")
        self._repin()
        second=reconcile(self.root)
        self.assertEqual(second["quarantined_counts"]["delegation"],1)  # the legacy 'fleet' row only
        self.assertEqual(second["v2_native_delegations"],{"delegation_reserved":1,"delegation_running":1})
        ids=[o["identity"] for o in second["obligations"] if o["kind"]=="delegation"]
        self.assertEqual(ids,["a"])

    def test_closed_fence_sets_cross_database_consistent(self):
        # terminalize every legacy writer class in the fixture
        with sqlite3.connect(self.root/"missions.sqlite") as c:
            c.execute("UPDATE plan_nodes SET state='completed'")
            c.execute("UPDATE attachments SET state='succeeded'")
            c.execute("UPDATE missions SET status='completed'")
        with sqlite3.connect(self.root/"delegations.sqlite") as c:
            c.execute("UPDATE delegations SET state='cancelled'")
        with sqlite3.connect(self.root/"maestro.sqlite") as c:
            c.execute("UPDATE runs SET status='superseded'")
            c.execute("UPDATE run_leases SET state='expired'")
            c.execute("UPDATE attempts SET status='failed'")
        self._repin()
        closed=reconcile(self.root)
        self.assertEqual(closed["fence_census"],{
            "maestro_runs_running":0,"maestro_leases_active":0,
            "legacy_delegations_nonterminal":0,"maestro_attempts_open":0})
        self.assertTrue(closed["cross_database_consistent"])
        self.assertFalse(closed["activation_authorized"])  # closure never authorizes replay

    def test_digest_mismatch_refuses_activation(self):
        with sqlite3.connect(self.root/"missions.sqlite") as c:
            c.execute("INSERT INTO missions VALUES('tampered','running',1)")
        with self.assertRaisesRegex(ValueError,"digest mismatch"):
            reconcile(self.root)

    def test_missing_source_refused(self):
        del self.manifest["sources"]["events"]
        (self.root/"manifest.json").write_text(json.dumps(self.manifest))
        with self.assertRaisesRegex(ValueError,"Incomplete snapshot"):
            reconcile(self.root)


if __name__=="__main__":
    unittest.main()
