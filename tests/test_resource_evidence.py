import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from lantern.clone_grants import CloneGrants, checkout_path
from lantern.file_grants import FileGrants
from lantern.resource_evidence import resource_evidence


class ResourceEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory()))
        self.clones = CloneGrants(self.state)
        self.files = FileGrants(self.state)
        self.repo = "lsernau/grh-lean"
        self.first, self.update = "a" * 40, "b" * 40
        self.grant = self.clones._request(self.repo, 321, "main", self.first, "Study the proof")["id"]
        self.clones.decide(self.grant, "allow_standing")
        with self.clones.connect(write=True) as db:
            for tip in (self.first, self.update):
                db.execute("""INSERT INTO deliveries(grant_id,tip,size_bytes,sha256,status,delivered_at)
                           VALUES(?,?,32,?,'delivered','2026-11-29')""", (self.grant, tip, "1" * 64))
        self.path = checkout_path(self.repo, self.update)
        self.filename = "table.csv"
        self.url = "https://example.com/dataset"
        self.file_grant = self.files.propose("study", "tables", [{"filename": self.filename, "url": self.url}])["id"]
        self.files.decide(self.file_grant, "allow_once")

    def evidence(self, *sources, tool=None):
        return resource_evidence(self.state, *sources, tool=tool)["lookups"]

    def test_read_and_status_find_actual_standing_update_receipt(self):
        [lookup] = self.evidence({"command": "cd " + self.path + "/src && sed -n '1,3p' Source.lean"}, tool="coding_run")
        self.assertEqual((lookup["selector"], lookup["status"]), (self.path, "matched"))
        [row] = lookup["records"]
        self.assertEqual((row["repository_id"], row["branch"], row["approved_commit"], row["status"], row["mode"]),
                         (321, "main", self.first, "approved", "standing"))
        self.assertEqual([r["commit"] for r in row["deliveries"]], [self.update])
        self.assertEqual(row["deliveries"][0]["path"], self.path)
        self.assertFalse(row["more_deliveries"])
        self.assertEqual(self.evidence({"request_id": 1}, tool="repository_clone_status")[0]["records"][0]["grant_id"], self.grant)

    def test_owner_and_repository_directories_need_a_pinned_checkout(self):
        for path in ("/work/repos/lsernau", "/work/repos/lsernau/", "/work/repos/" + self.repo,
                     "/work/repos/" + self.repo + "/"):
            with self.subTest(path=path):
                [lookup] = self.evidence({"command": f"find {path} -name Source.lean"}, tool="coding_run")
                self.assertEqual((lookup["kind"], lookup["status"], lookup["records"]),
                                 ("unresolved_path", "checkout_required", []))
                self.assertIn("checkout", lookup["guidance"].lower())
        broad, grant = self.evidence({"command": "find /work/repos/lsernau -name Source.lean"},
                                     f"Study under clone grant #{self.grant}.", tool="coding_run")
        self.assertEqual((broad["status"], broad["records"]), ("checkout_required", []))
        self.assertEqual((grant["status"], grant["records"][0]["grant_id"]), ("matched", self.grant))

    def test_wrong_pin_or_repo_and_path_traversal_never_match(self):
        for path in (checkout_path(self.repo, "e"*40), checkout_path("someone/grh-lean", self.update)):
            [lookup] = self.evidence("cat " + path + "/Main.lean")
            self.assertEqual((lookup["status"], lookup["records"]), ("no_record", []))
        for path in (self.path + "/../../../private", self.path + "x/Main.lean", "/work/imports/table.csv/../x", "/work/imports/table.csv."):
            [lookup] = self.evidence("read " + path)
            self.assertEqual((lookup["status"], lookup["records"]), ("unavailable", []))

    def test_revision_and_prose_status_have_host_values_only(self):
        fake = {"claims": "repository " + self.repo + " @ cccccccc", "status": "approved"}
        [unknown] = self.evidence(fake)
        self.assertEqual(unknown["status"], "no_record")
        result = self.evidence("I'd like to clarify the receipt for lsernau/grh-lean @ bbbbbbbb.")
        self.assertEqual(result[0]["records"][0]["deliveries"][0]["commit"], self.update)
        self.clones.revoke(self.grant)
        [lookup] = self.evidence("clone grant #1")
        self.assertEqual(lookup["records"][0]["status"], "revoked")
        self.assertTrue(lookup["records"][0]["revoked_at"])
        self.assertTrue(lookup["records"][0]["deliveries"])
        self.assertEqual(resource_evidence(self.state, "grant #1"), {})
        self.assertEqual(resource_evidence(self.state, "https://example.com/unrelated"), {})

    def test_file_provenance_distinguishes_approval_and_delivery(self):
        [lookup] = self.evidence("cat /work/imports/table.csv")
        [row] = lookup["records"]
        self.assertEqual((row["status"], row["deliveries"], row["approved_url"]), ("approved", [], self.url))
        with self.files.connect() as db:
            scope = self.files.scope(db, self.file_grant, self.filename)
        transfer = self.files.prepared(scope, self.url, 12, "2"*64, "call1")
        with self.files.connect(write=True) as db:
            self.files.confirm(db, transfer)
        for ref in ("file-grant:1", "cat /work/imports/table.csv", "the previously imported table.csv"):
            [lookup] = self.evidence(ref)
            [row] = lookup["records"]
            self.assertEqual((row["status"], row["mode"]), ("fulfilled", "once"))
            self.assertEqual(row["deliveries"][0]["path"], "/work/imports/table.csv")
            self.assertEqual(row["deliveries"][0]["sha256"], "2"*64)

    def test_prepared_checkout_and_file_do_not_look_delivered(self):
        third = "e" * 40
        grant = self.clones._request("science/new", 322, "main", third, "New reading")["id"]
        self.clones.decide(grant, "allow_once")
        with self.clones.connect(write=True) as db:
            db.execute("""INSERT INTO deliveries(grant_id,tip,size_bytes,sha256,status)
                          VALUES(?,?,32,?,'prepared')""", (grant, third, "b" * 64))
        [repo] = self.evidence(checkout_path("science/new", third))
        self.assertEqual(repo["records"][0]["deliveries"], [])
        with self.files.connect() as db:
            scope = self.files.scope(db, self.file_grant, self.filename)
        self.files.prepared(scope, self.url, 12, "2" * 64, "incomplete")
        [file] = self.evidence("/work/imports/table.csv")
        self.assertEqual(file["records"][0]["deliveries"], [])

    def test_ambiguous_file_and_repo_names_preserve_alternatives(self):
        self.files.propose("other study", "other tables", [{"filename": self.filename, "url": self.url}])
        self.clones._request(self.repo, 321, "alternate", self.update, "Read competing branch")
        [ambiguous] = self.evidence("the imported table.csv")
        self.assertEqual((ambiguous["status"], {r["status"] for r in ambiguous["records"]}),
                         ("ambiguous", {"approved", "pending"}))
        [ambiguous] = self.evidence("the repo " + self.repo)
        self.assertEqual((ambiguous["status"], {r["branch"] for r in ambiguous["records"]}),
                         ("ambiguous", {"main", "alternate"}))

    def test_missing_store_and_unapproved_selectors_have_no_side_effect(self):
        missing = self.state / "never-created"
        self.assertEqual(resource_evidence(missing, "clone grant #1")["lookups"][0]["status"], "unavailable")
        self.assertEqual(resource_evidence(missing, "cat " + self.path + "/Source.lean")["lookups"][0]["status"],
                         "unavailable")
        self.assertFalse(missing.exists())
        self.assertEqual(self.evidence("file import grant #83")[0]["status"], "no_record")
        self.assertEqual(self.evidence("/work/imports/other.csv")[0]["status"], "no_record")

    def test_limits_and_unrelated_text(self):
        self.assertEqual(resource_evidence(self.state, "status, budget; no relevant reference"), {})
        references = " ".join(f"clone grant #{i}" for i in range(1, 45))
        packet = resource_evidence(self.state, references)
        self.assertTrue(packet["truncated"])
        self.assertLessEqual(len(packet["lookups"]), 6)
