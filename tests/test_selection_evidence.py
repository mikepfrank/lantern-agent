import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from lantern import concerns
from lantern.clone_grants import CloneGrants, checkout_path, selection_path
from lantern.grant_recheck import recheck_watches, record_reviewed_evidence
from lantern.resource_evidence import resource_evidence
from lantern.supervision import database


class SelectionEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory()))
        self.clones = CloneGrants(self.state)
        self.repo = "openai/math"
        self.first, self.update = "a" * 40, "b" * 40
        self.grant = self.clones._request(self.repo, 321, "main", self.first, "Read preprints")["id"]
        self.clones.decide(self.grant, "allow_standing")
        self.files = [
            {"path": "preprints/paper.pdf", "sha": "c" * 40, "sha256": "3" * 64, "size_bytes": 101},
            {"path": "aux_1%/proof notes.txt", "sha": "d" * 40, "sha256": "4" * 64, "size_bytes": 20},
        ]
        self.root = selection_path(self.repo, self.update, "1" * 64)
        self.paper = self.root + "/" + self.files[0]["path"]
        with self.clones.connect(write=True) as db:
            db.execute("""INSERT INTO selections
                          (grant_id,tip,manifest,listing_id,sha256,files,size_bytes,status,delivered_at)
                          VALUES(?,?,?,1,?,?,121,'delivered','2026-12-15')""",
                       (self.grant, self.update, "2" * 64, "1" * 64, json.dumps(self.files)))

    def lookup(self, source, tool="coding_run"):
        [lookup] = resource_evidence(self.state, source, tool=tool)["lookups"]
        return lookup

    def test_file_provenance_survives_restart_without_revealing_unrelated_paths(self):
        lookup = self.lookup({"command": "pdfinfo " + self.paper})
        self.assertEqual((lookup["selector"], lookup["status"]), (self.paper, "matched"))
        [record] = lookup["records"]
        self.assertEqual((record["grant_id"], record["approved_commit"]), (self.grant, self.first))
        [delivery] = record["deliveries"]
        self.assertEqual(delivery, {"path": self.root, "commit": self.update, "sha256": "1" * 64,
                                    "delivered_at": "2026-12-15", "delivery_kind": "selected_files",
                                    "file_count": 2, "selected_file": self.files[0]})
        self.assertNotIn(self.files[1]["path"], json.dumps(lookup))
        path = self.root + "/" + self.files[1]["path"]
        for source in ({"command": f"cat '{path}'"}, {"path": path}):
            self.assertEqual(self.lookup(source)["records"][0]["deliveries"][0]["selected_file"], self.files[1])
        self.clones.revoke(self.grant)
        self.assertTrue(self.lookup(self.paper)["records"][0]["revoked_at"])

    def test_paths_match_only_the_selected_tree_and_exact_bundle(self):
        self.assertEqual(self.lookup("ls " + self.root)["status"], "matched")
        for directory in ("preprints", "preprints/", "aux_1%"):
            lookup = self.lookup("ls " + self.root + "/" + directory)
            self.assertEqual(lookup["records"][0]["deliveries"][0]["selected_directory"], directory.rstrip("/"))
        for path in (self.root + "/preprint", self.root + "/aux_1", self.root + "/preprints/other.pdf",
                     self.paper + "/sub", self.paper.replace(self.update, self.first),
                     self.paper.replace(self.repo, "other/math"), self.paper.replace("1" * 64, "2" * 64)):
            with self.subTest(path=path):
                lookup = self.lookup("cat " + path)
                self.assertEqual((lookup["status"], lookup["records"]), ("no_record", []))
        for path in (self.root + "/../other", self.root + "//preprints", self.root[:-1]):
            self.assertEqual(self.lookup(path)["status"], "unavailable")

    def test_grant_and_revision_lookups_distinguish_partial_delivery_from_clone(self):
        for tool in ("browse_repository", "import_repository_files"):
            lookup = self.lookup({"grant_id": self.grant}, tool)
            self.assertEqual(lookup["kind"], "repository_grant")
            self.assertEqual(lookup["records"][0]["deliveries"][0]["path"], self.root)
        revision = self.lookup(self.repo + " @ " + self.update[:8])
        self.assertEqual(revision["records"][0]["deliveries"][0]["delivery_kind"], "selected_files")
        full = checkout_path(self.repo, self.update)
        self.assertEqual(self.lookup(full)["status"], "no_record")
        with self.clones.connect(write=True) as db:
            db.execute("""INSERT INTO deliveries(grant_id,tip,size_bytes,sha256,status,delivered_at)
                          VALUES(?,?,1234,?,'delivered','2026-12-14')""", (self.grant, self.update, "5" * 64))
        [receipt] = self.lookup(full)["records"][0]["deliveries"]
        self.assertEqual(receipt["path"], full)
        self.assertEqual(self.lookup(self.root + "/not-selected.pdf")["status"], "no_record")
        with self.clones.connect(write=True) as db:
            db.execute("UPDATE selections SET status='prepared', delivered_at=NULL")
        self.assertEqual(self.lookup(self.paper)["status"], "no_record")
        with self.clones.connect(write=True) as db:
            db.execute("DROP TABLE selections")
        self.assertEqual(self.lookup(self.paper)["status"], "no_record")
        self.assertEqual(self.lookup(self.repo)["records"][0]["deliveries"], [receipt])

    def test_missing_receipt_watch_rechecks_only_an_actual_selection(self):
        supervisor = self.state / "supervision.sqlite"
        with database(supervisor) as db:
            concerns.initialize(db)
            for path in (self.paper, self.root + "/other.pdf"):
                cid = concerns.create(db, "room", 7, "No grant for " + path, "Missing evidence")
                concerns.record(db, "room", cid, 0, "watch", "Check the receipt.", ["coding_run"])
        checked = []
        recheck_watches(supervisor, "room", 77, database=database,
                        decide=lambda item, case: checked.append(item["evidence"]))
        self.assertEqual(checked, ["No grant for " + self.paper])

    def test_recheck_uses_exact_original_path_after_missing_receipt_becomes_available(self):
        supervisor = self.state / "supervision.sqlite"
        path = self.root + "/" + self.files[1]["path"]
        with self.clones.connect(write=True) as db:
            db.execute("UPDATE selections SET status='prepared', delivered_at=NULL")
        facts = resource_evidence(self.state, {"command": f'cat "{path}" "{self.paper}"'})
        self.assertEqual([q["status"] for q in facts["lookups"]], ["no_record", "no_record"])
        with database(supervisor) as db:
            concerns.initialize(db)
            cid = concerns.create(db, "room", 1, "The host could not verify permission.",
                                  "Missing delivery receipt for proof notes.txt.")
            concerns.record(db, "room", cid, 0, "watch", "Reconfirm the selected delivery.", ["coding_run"])
            record_reviewed_evidence(db, "room", concerns.get(db, "room", cid),
                                     {"resource_evidence": facts}, resulting_version=1)
        calls = []
        def check(batch):
            recheck_watches(supervisor, "room", batch, database=database,
                            decide=lambda _, case: calls.append(case["grant_reassessment"]["resource_evidence"]))
        check(1)
        self.assertFalse(calls)
        with self.clones.connect(write=True) as db:
            db.execute("UPDATE selections SET status='delivered', delivered_at=CURRENT_TIMESTAMP")
        check(2)
        check(3)
        [case] = calls
        [lookup] = case["lookups"]
        self.assertEqual(lookup["selector"], path)
        self.assertEqual(lookup["records"][0]["deliveries"][0]["selected_file"], self.files[1])

    def test_shortened_path_requires_one_unambiguous_original_selector(self):
        supervisor = self.state / "supervision.sqlite"
        with database(supervisor) as db:
            concerns.initialize(db)
            for n, other in enumerate((self.root + "/other/paper.pdf", self.root + "/other.txt"), 1):
                cid = concerns.create(db, "room", n, "Unverified delivery.",
                                      "Resolve /work/selections/…/paper.pdf")
                concerns.record(db, "room", cid, 0, "watch", "Check the repository.", ["coding_run"])
                unknown = [{"kind": "repository_path", "selector": p, "status": "unavailable",
                            "records": []} for p in (self.paper, other)]
                record_reviewed_evidence(db, "room", concerns.get(db, "room", cid),
                                         {"resource_evidence": {"lookups": unknown}}, resulting_version=1)
        calls = []
        recheck_watches(supervisor, "room", 1, database=database,
                        decide=lambda item, case: calls.append((item["sequence"], case["grant_reassessment"])))
        [(sequence, case)] = calls
        self.assertEqual(sequence, 2)
        exact, shortened = case["resource_evidence"]["lookups"]
        self.assertEqual((exact["selector"], exact["status"]), (self.paper, "matched"))
        self.assertEqual(shortened["status"], "unavailable")
