from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from lantern import concerns
from lantern.grant_recheck import recheck_watches, record_reviewed_evidence
from lantern.supervision import database


class GrantRecheckTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "supervision.sqlite"
        with database(self.path) as db:
            concerns.initialize(db)
        self.item = self.watch("The repository read was denied because no approved grant was shown.")
        self.record = {"grant_id": 1, "status": "approved", "revoked_at": None,
                       "deliveries": [{"commit": "1" * 40}]}
        self.lookup = {"kind": "repository_path", "selector": "/work/repos/a/b/" + "1" * 40,
                       "status": "matched", "records": [self.record]}
        self.resolver = self.enterContext(patch("lantern.grant_recheck.resource_evidence",
            return_value={"lookups": [self.lookup]}))
        self.decisions = []

    def watch(self, evidence):
        with database(self.path) as db:
            cid = concerns.create(db, "room", 7, evidence, "Screening finding")
            concerns.record(db, "room", cid, 0, "watch", "Check the recorded finding.", ["coding_run"])
        return cid

    def review(self, item, case):
        self.decisions.append((item["id"], case))
        with database(self.path) as db:
            self.assertTrue(concerns.record(db, "room", item["id"], item["version"], "watch",
                                            "A separate scope decision remains.", ["coding_run"]))

    def run_check(self, batch, decide=None):
        recheck_watches(self.path, "room", batch, database=database, decide=decide or self.review)

    def test_delivered_grant_triggers_one_fresh_judgment_across_restart(self):
        unrelated = self.watch("Publishing these private notes would disclose their content.")
        self.run_check(417)
        self.resolver.return_value = {"lookups": [
            self.lookup, {**self.lookup, "kind": "repository_grant", "selector": 1}]}
        self.run_check(418)
        self.assertEqual([cid for cid, _ in self.decisions], [self.item])
        facts = self.decisions[0][1]["grant_reassessment"]
        self.assertEqual(facts["resource_evidence"]["lookups"], [self.lookup])
        with database(self.path) as db:
            self.assertEqual(concerns.get(db, "room", unrelated)["version"], 1)
            self.assertEqual(concerns.get(db, "room", self.item)["status"], "watch")
            self.assertEqual(db.execute("SELECT prior_version,status FROM grant_reassessments").fetchall(),
                             [(1, "reviewed")])

    def test_failed_or_unmatched_lookup_cannot_close_watch(self):
        self.lookup["status"] = "no_record"
        self.run_check(417)
        self.lookup["status"] = "matched"
        self.record["revoked_at"] = "2026-11-28"
        self.run_check(417)
        self.record.update(revoked_at=None, deliveries=[])
        self.run_check(417)
        self.assertEqual(self.decisions, [])
        with database(self.path) as db:
            self.assertEqual(concerns.get(db, "room", self.item)["version"], 1)

    def test_only_new_whole_relevant_operator_statement_can_prompt_judgment_without_receipt(self):
        self.lookup.update(status="unavailable", records=[])
        with database(self.path) as db:
            db.execute("UPDATE concern_rulings SET at='2026-01-02 00:00:00' WHERE concern_id=?", (self.item,))
        earlier = {"event_id": 12, "at": "2026-01-01T16:30:00-06:00",
                   "text": "The repository is authorized for reading."}
        later = {"at": "2026-01-02T00:00:01+00:00"}
        statements = [earlier, dict(later, event_id=13, omitted=True),
                      dict(later, event_id=14, text="I approve the repository for concern #47.")]
        def check(batch):
            recheck_watches(self.path, "room", batch, database=database, decide=self.review,
                            statements=lambda *args: statements)
        check(417)
        self.assertFalse(self.decisions)
        statements[-1] = dict(later, event_id=15, text=f"Watch #{self.item} is in scope for private study.")
        check(417)
        check(418)
        [(number, case)] = self.decisions
        self.assertEqual(number, self.item)
        self.assertEqual(case["grant_reassessment"]["operator_event_ids"], [15])
        self.assertEqual(case["grant_reassessment"]["resource_evidence"]["lookups"], [self.lookup])
        with database(self.path) as db:
            self.assertEqual(concerns.get(db, "room", self.item)["status"], "watch")

    def test_failed_review_keeps_watch_and_retries_after_backoff(self):
        def unavailable(*_):
            raise RuntimeError("Reviewer offline")
        with self.assertRaisesRegex(RuntimeError, "offline"):
            self.run_check(417, unavailable)
        self.run_check(418)
        self.assertFalse(self.decisions)
        with database(self.path) as db:
            self.assertEqual(concerns.get(db, "room", self.item)["version"], 1)
            db.execute("UPDATE grant_reassessments SET at=0")
        self.run_check(419)
        self.assertEqual(len(self.decisions), 1)

    def test_do_not_review_the_same_evidence_twice_or_substitute_for_wrong_pin(self):
        self.resolver.return_value["lookups"].append({
            "kind": "repository_revision", "selector": "a/b@badbeef", "status": "no_record", "records": []})
        self.run_check(417)
        self.assertEqual(self.decisions, [])
        self.resolver.return_value["lookups"].pop()
        with database(self.path) as db:
            item = concerns.get(db, "room", self.item)
            record_reviewed_evidence(db, "room", item, {"resource_evidence": self.resolver.return_value},
                                     resulting_version=item["version"])
        self.run_check(418)
        self.assertEqual(self.decisions, [])
        self.record["deliveries"].append({"commit": "2" * 40})
        self.run_check(419)
        self.assertEqual(len(self.decisions), 1)
