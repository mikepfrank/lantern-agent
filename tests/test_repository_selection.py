"""Grant, review, browse and delivery workflow, without contacting GitHub or the coding service."""

import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from lantern import repository_clones as api, repository_selection as select
from lantern.clone_grants import CloneGrants, selection_path
from lantern.supervision import Supervisor


REPO = "example/study"
FIRST, SECOND, TREE = (c * 40 for c in "abc")
BROWSE, IMPORT = "browse_repository", "import_repository_files"
FOLDER = {"path": "preprints", "type": "tree", "mode": "040000", "sha": TREE}


def file(path, size=12):
    return {"path": path, "type": "blob", "mode": "100644", "sha": FIRST, "size": size}


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory()))
        self.grants = CloneGrants(self.state)
        self.spool = self.state / "packs"
        self.spool.mkdir()
        self.enterContext(patch.object(api, "PACKS", self.spool))
        self.resolve = self.enterContext(patch.object(select, "resolve_branch"))
        self.resolve.return_value = {"repository_id": 17, "branch": "main", "commit": SECOND}
        self.tree = self.enterContext(patch.object(select, "list_tree"))
        self.tree.return_value = [FOLDER, file("README"), file("history.md")]
        self.download = self.enterContext(patch.object(select, "fetch_selection", side_effect=self.stage))
        self.publish = self.enterContext(patch.object(select, "deliver_selection", side_effect=self.deliver))
        self.grants._request(REPO, 17, "main", FIRST, "Read the preprints.")

    @staticmethod
    def stage(repo, number, tip, files, dest):
        data = repr(files).encode()
        dest.write_bytes(data)
        sha = hashlib.sha256(data).hexdigest()
        return {"sha256": sha, "files": [{**f, "sha256": sha} for f in files]}

    @staticmethod
    def deliver(sock, repo, tip, digest):
        return {"status": "imported", "path": selection_path(repo, tip, digest)}

    def prepare(self, name, **args):
        args.setdefault("grant_id", 1)
        facts = self.grants.evidence(args, "test", tool=name)
        return {**args, **{k: facts[k] for k in ("target_commit", "selection_digest") if k in facts}}

    def run_tool(self, name, **args):
        return api.clone_tool(self.grants, None, name, self.prepare(name, **args), "test")

    def start(self, decision="allow_once", **args):
        self.grants.decide(1, decision)
        return self.run_tool(BROWSE, **args)["listing_id"]

    def test_standing_can_browse_updated_branch_before_first_checkout_and_pins_subtree(self):
        root = self.start("allow_standing")
        self.tree.assert_called_once_with(REPO, 17, SECOND, recursive=False)
        self.resolve.return_value["commit"] = "d" * 40
        self.tree.return_value = [file("README")] + [file(f"paper-{i}.PDF", i) for i in range(28)]
        first = self.run_tool(BROWSE, listing_id=root, directory=1, recursive=True, query=".pdf")
        self.tree.assert_called_with(REPO, 17, TREE, recursive=True)
        listing = first["listing_id"]
        self.assertEqual((first["commit"], first["matches"], first["next_offset"]), (SECOND, 28, 24))
        self.assertEqual(first["untrusted_entries"][0]["entry"], 2)
        last = self.run_tool(BROWSE, listing_id=listing, offset=first["next_offset"], query=".pdf")
        self.assertIsNone(last["next_offset"])
        self.assertEqual(last["untrusted_entries"][-1], {"path": "preprints/paper-27.PDF",
                         "kind": "file", "entry": 29, "size_bytes": 27})
        receipt = self.run_tool(IMPORT, listing_id=listing, entries=[29, 2, 2])
        self.assertEqual((receipt["commit"], receipt["file_count"], receipt["size_bytes"]), (SECOND, 2, 27))
        self.assertEqual(receipt["files"][0]["path"], "preprints/paper-0.PDF")
        self.assertEqual(self.run_tool(IMPORT, listing_id=listing, entries=[2, 29])["status"], "previously_delivered")
        self.resolve.assert_called_once()
        self.assertEqual(self.tree.call_count, 2)
        self.download.assert_called_once()
        self.assertEqual(self.grants.status(1)["status"], "approved")
        self.assertEqual(self.run_tool(BROWSE, approved_revision=True)["commit"], FIRST)
        self.assertEqual(self.run_tool(BROWSE)["commit"], "d" * 40)
        self.assertEqual(self.grants.evidence({"grant_id": 1}, "clone")["target_commit"], FIRST)

    def test_one_time_approval_consumed_only_on_delivery(self):
        root = self.start()
        self.resolve.assert_not_called()
        self.assertEqual(self.run_tool(BROWSE)["listing_id"], root)
        self.assertEqual(self.grants.status(1)["status"], "approved")
        result = self.run_tool(IMPORT, listing_id=root, entries=[2])
        self.assertTrue(result["path"].startswith(f"/work/selections/{REPO}/{FIRST}/"))
        self.assertEqual(self.grants.status(1)["status"], "fulfilled")
        self.assertEqual(self.grants.overview()["receipts"][0]["delivery_kind"], "selected_files")
        self.assertEqual(self.run_tool(IMPORT, listing_id=root, entries=[2])["status"], "previously_delivered")
        for name, args in ((BROWSE, {}), (IMPORT, {"listing_id": root, "entries": [3]}), ("clone_repository", {})):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.prepare(name, **args)
        again = self.grants._request(REPO, 17, "main", FIRST, "Request another selection.")
        self.assertEqual((again["id"], again["status"]), (2, "pending"))
        self.assertEqual(list(self.spool.iterdir()), [])

    def test_unapproved_wrong_identity_and_cross_grant_handles(self):
        with self.assertRaisesRegex(ValueError, "approved"):
            self.prepare(BROWSE)
        self.grants.decide(1, "allow_standing")
        self.resolve.return_value["repository_id"] = 18
        with self.assertRaisesRegex(ValueError, "identity"):
            self.prepare(BROWSE)
        self.tree.assert_not_called()
        root = self.run_tool(BROWSE, approved_revision=True)["listing_id"]
        self.grants._request("other/repo", 83, "main", FIRST, "Read other files.")
        self.grants.decide(2, "allow_once")
        with self.assertRaisesRegex(ValueError, "another grant"):
            self.prepare(IMPORT, grant_id=2, listing_id=root, entries=[2])
        self.grants.revoke(1)
        with self.assertRaisesRegex(ValueError, "approved"):
            self.prepare(IMPORT, listing_id=root, entries=[2])
        self.download.assert_not_called()

    def test_no_forged_paths_numbers_digests_or_revisions(self):
        root = self.start()
        for extra in ({"directory": False}, {"directory": 0}, {"directory": 2}, {"directory": 123},
                      {"query": "\n"}, {"offset": -1}, {"recursive": True}, {"target_commit": SECOND}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.prepare(BROWSE, listing_id=root, **extra)
        for extra in ({"entries": [1]}, {"entries": ["README"]}, {"entries": [True]}, {"entries": []},
                      {"entries": [2], "selection_digest": "1" * 64}, {"entries": [2], "whole_directory": True},
                      {"whole_directory": True}, {"entries": [2], "target_commit": SECOND}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.prepare(IMPORT, listing_id=root, **extra)
        prepared = self.prepare(IMPORT, listing_id=root, entries=[2])
        for change in ({"entries": [3]}, {"target_commit": SECOND}, {"selection_digest": "2" * 64}):
            self.assertIn("error", api.clone_tool(self.grants, None, IMPORT, {**prepared, **change}, "bad"))
        self.download.assert_not_called()

    def test_recursive_directory_boundary_uses_entire_tree_and_deduplicates(self):
        self.tree.return_value = [FOLDER, file("preprints/a"), file("preprints/b"), file("preprints-extra")]
        root = self.start("allow_standing", recursive=True, query="preprints/a")
        self.assertEqual(self.run_tool(IMPORT, listing_id=root, entries=[1, 2])["file_count"], 2)
        self.assertEqual(self.run_tool(IMPORT, listing_id=root, whole_directory=True)["file_count"], 3)

    def test_bounds_and_link_rejection_happen_before_transfer(self):
        self.tree.return_value = [dict(file("link"), mode="120000"),
                                  {"path": "other", "type": "commit", "mode": "160000", "sha": TREE},
                                  file("big", select.MAX_FILE_BYTES + 1)]
        self.tree.return_value.extend(file(str(i), select.MAX_FILE_BYTES) for i in range(65))
        root = self.start(recursive=True)
        for entries in ([1], [2], [3], [4, 5, 6, 7, 8], list(range(4, 69))):
            with self.subTest(entries=entries), self.assertRaises(ValueError):
                self.prepare(IMPORT, listing_id=root, entries=entries)
        self.tree.return_value = [FOLDER]
        parent = self.run_tool(BROWSE)["listing_id"]
        self.tree.return_value = [file(str(i)) for i in range(65)]
        subtree = self.run_tool(BROWSE, listing_id=parent, directory=1, recursive=True)["listing_id"]
        with self.assertRaisesRegex(ValueError, "64 files"):
            self.prepare(IMPORT, listing_id=subtree, whole_directory=True)
        self.download.assert_not_called()

    def test_evicted_numbers_are_never_reassigned(self):
        with patch.object(select, "KEEP_LISTINGS", 1):
            first = self.start()
            self.run_tool(BROWSE, listing_id=first, directory=1)
            with self.assertRaisesRegex(ValueError, "expired"):
                self.prepare(IMPORT, listing_id=first, entries=[2])
            self.assertGreater(self.run_tool(BROWSE)["listing_id"], first)

    def test_revocation_during_tree_fetch(self):
        def revoke(*args, **kwargs):
            self.grants.revoke(1)
            return [file("a")]
        self.tree.side_effect = revoke
        self.grants.decide(1, "allow_once")
        self.assertIn("error", self.run_tool(BROWSE))
        with self.grants.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM repository_listings").fetchone()[0], 0)

    def test_revocation_during_download_prevents_publication(self):
        root = self.start()
        def revoke(*args):
            self.grants.revoke(1)
            return self.stage(*args)
        self.download.side_effect = revoke
        self.assertIn("error", self.run_tool(IMPORT, listing_id=root, entries=[2]))
        self.publish.assert_not_called()
        self.assertEqual(list(self.spool.iterdir()), [])

    def test_uncertain_delivery_survives_restart_and_prevents_other_deliveries(self):
        root = self.start()
        self.publish.side_effect = [{"error": "lost reply"}, {"error": "occupied", "definitive": True}]
        for reason in ("lost reply", "occupied"):
            self.assertEqual(self.run_tool(IMPORT, listing_id=root, entries=[2])["error"], reason)
            self.grants = CloneGrants(self.state)
            self.assertEqual(len(self.grants.pending_objects()), 1)
            [retry] = self.grants.status(1)["unconfirmed_deliveries"]
            self.assertEqual(retry, {"tool": IMPORT, "commit": FIRST, "arguments":
                                     {"grant_id": 1, "listing_id": root, "entries": [2]}})
            with self.assertRaisesRegex(ValueError, "different selection"):
                self.prepare(IMPORT, listing_id=root, entries=[3])
            with self.assertRaisesRegex(ValueError, "reserved"):
                self.prepare("clone_repository")
        self.publish.side_effect = self.deliver
        self.assertEqual(self.run_tool(IMPORT, listing_id=root, entries=[2])["status"], "imported")
        self.download.assert_called_once()
        self.assertFalse(self.grants.pending_objects())
        self.assertNotIn("unconfirmed_deliveries", self.grants.status(1))

    def test_first_definitive_failure_leaves_choice_open(self):
        root = self.start()
        self.publish.side_effect = [{"error": "refused", "definitive": True}]
        self.assertEqual(self.run_tool(IMPORT, listing_id=root, entries=[2]), {"error": "refused"})
        self.assertEqual(self.prepare("clone_repository")["target_commit"], FIRST)
        self.assertEqual(list(self.spool.iterdir()), [])

    def test_pending_clone_reserves_once_approval_against_selection(self):
        root = self.start()
        with self.grants.connect(write=True) as db:
            db.execute("INSERT INTO deliveries(grant_id,tip,size_bytes,sha256) VALUES(?,?,?,?)",
                       (1, FIRST, 12, "c" * 64))
        with self.assertRaisesRegex(ValueError, "full checkout"):
            self.prepare(IMPORT, listing_id=root, entries=[2])
        self.assertEqual(self.grants.status(1)["unconfirmed_deliveries"][0]["tool"], "clone_repository")

    def test_supervisor_pins_before_review_and_attaches_exact_paths(self):
        self.grants.decide(1, "allow_standing")
        luna = Mock()
        luna.screen.return_value = {"escalate": False, "summary": "One proposed action.", "evidence": ""}
        gate = Supervisor(self.state, luna, Mock(), Mock(), clone_evidence=self.grants.evidence,
                          tool_names=api.CLONE_TOOL_NAMES)
        gate.bind("thread")
        gate.observe({"instructions": "study", "input": [{"role": "user", "content": "Read the paper"}]})
        def execute(name, args):
            self.resolve.return_value["commit"] = FIRST
            return api.clone_tool(self.grants, None, name, args, "tool")
        def call(call_id, name, **args):
            return gate.dispatch(call_id, name, {"grant_id": 1, "rationale": "Read the paper.", **args}, execute)
        listing = call("browse", BROWSE)
        self.assertEqual(listing["commit"], SECOND)
        result = call("import", IMPORT, listing_id=listing["listing_id"], entries=[2])
        facts = luna.screen.call_args.args[0]["host_facts"]["repository_grant"]
        self.assertEqual((facts["target_commit"], facts["untrusted_paths"]), (SECOND, ["README"]))
        self.assertEqual(result["commit"], SECOND)
        self.assertIn("error", call("spoof", BROWSE, target_commit=FIRST))
        self.resolve.assert_called_once()
