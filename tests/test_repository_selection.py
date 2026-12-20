"""Grant, review, browse and delivery workflow, without contacting GitHub or the coding service."""

import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from lantern import repository_clones as api, repository_selection as select
from lantern.chat_store import ChatStore
from lantern.clone_grants import CloneGrants, selection_path
from lantern.operator_review import ReviewRoom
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

    def test_standing_grant_covers_whole_pinned_selection_on_both_revisions(self):
        self.tree.return_value = [file(f"Formula/Lemma{i}.lean") for i in range(51)]
        self.grants.decide(1, "allow_standing")
        initial = self.run_tool(BROWSE, approved_revision=True, recursive=True)["listing_id"]
        original = self.run_tool(IMPORT, listing_id=initial, entries=list(range(1, 17)))
        self.assertEqual(original["file_count"], 16)
        current = self.run_tool(BROWSE, recursive=True, query="Lemma2")
        self.assertLess(len(current["untrusted_entries"]), 51)
        self.resolve.return_value["commit"] = "d" * 40
        for listing_id, tip in ((current["listing_id"], SECOND), (initial, FIRST)):
            args = {"grant_id": 1, "listing_id": listing_id, "whole_directory": True}
            facts = self.grants.evidence(args, "read", tool=IMPORT)
            self.assertEqual((facts["approved_commit"], facts["target_commit"]), (FIRST, tip))
            self.assertEqual(facts["scope"], {
                "operation": IMPORT, "basis": "standing_branch", "target_source": "pinned_listing",
                "revision_covered": True, "receipt_only": False, "listing_id": listing_id,
                "entire_selection_covered": True, "prior_deliveries_limit_selection": False})
            self.assertEqual(facts["file_count"], 51)
            self.assertEqual(facts["untrusted_paths"], sorted(e["path"] for e in self.tree.return_value))
            self.assertEqual(self.run_tool(IMPORT, **args)["status"], "imported")
            self.assertTrue(self.grants.evidence(args, "retry", tool=IMPORT)["scope"]["receipt_only"])
        self.resolve.assert_called_once()
        self.assertEqual(self.download.call_count, 3)

    def test_one_time_scope_requires_exact_revision_and_identical_replay(self):
        listing = self.start()
        args = {"grant_id": 1, "listing_id": listing, "entries": [2]}
        facts = self.grants.evidence(args, "first", tool=IMPORT)
        self.assertEqual(facts["scope"]["basis"], "one_time_commit")
        self.assertTrue(facts["scope"]["prior_deliveries_limit_selection"])
        self.assertFalse(facts["scope"]["receipt_only"])
        with self.grants.connect(write=True) as db:
            db.execute("UPDATE repository_listings SET tip=? WHERE id=?", (SECOND, listing))
        for name, fields in ((IMPORT, args), (BROWSE, {"grant_id": 1, "listing_id": listing})):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "one-time approval"):
                self.grants.evidence(fields, "wrong", tool=name)
        with self.grants.connect(write=True) as db:
            db.execute("UPDATE repository_listings SET tip=? WHERE id=?", (FIRST, listing))
        self.run_tool(IMPORT, **args)
        self.assertTrue(self.grants.evidence(args, "repeat", tool=IMPORT)["scope"]["receipt_only"])
        with self.assertRaisesRegex(ValueError, "different selection"):
            self.grants.evidence({**args, "entries": [3]}, "expand", tool=IMPORT)
        self.download.assert_called_once()

    def test_first_checkout_stays_pinned_and_later_checkout_can_follow_branch(self):
        self.start("allow_standing")
        first = self.grants.evidence({"grant_id": 1}, "initial")
        self.assertEqual(first["target_commit"], FIRST)
        self.assertEqual(first["scope"]["target_source"], "approved_commit")
        with self.grants.connect(write=True) as db:
            db.execute("""INSERT INTO deliveries(grant_id,tip,size_bytes,sha256,status,delivered_at)
                          VALUES(?,?,12,?,'delivered',CURRENT_TIMESTAMP)""", (1, FIRST, "a" * 64))
        with patch("lantern.clone_grants.resolve_branch") as remote:
            remote.return_value = {"repository_id": 17, "branch": "main", "commit": SECOND}
            update = self.grants.evidence({"grant_id": 1}, "update")
            self.assertEqual(update["target_commit"], SECOND)
            self.assertEqual(update["scope"], {"operation": "clone_repository", "basis": "standing_branch",
                             "target_source": "resolved_branch_tip", "revision_covered": True, "receipt_only": False})
            remote.return_value["commit"] = FIRST
            self.assertTrue(self.grants.evidence({"grant_id": 1}, "unchanged")["scope"]["receipt_only"])

    def test_revoked_during_branch_resolution_does_not_attest_coverage(self):
        self.grants.decide(1, "allow_standing")
        def revoked(*args):
            self.grants.revoke(1)
            return {"repository_id": 17, "branch": "main", "commit": SECOND}
        self.resolve.side_effect = revoked
        with self.assertRaisesRegex(ValueError, "approved"):
            self.prepare(BROWSE)
        self.tree.assert_not_called()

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

    def test_review_answer_follows_the_grant_across_revisions_and_context_checks(self):
        self.tree.return_value = [file(f"item{i}.md") for i in range(51)]
        original = self.start("allow_standing", approved_revision=True, recursive=True)
        later = self.run_tool(BROWSE, recursive=True)["listing_id"]
        store = ChatStore(self.state)
        room = ReviewRoom(store)
        store.submit("Read the first directory.")
        batch = store.claim()
        store.bind_thread(batch.id, "thread")
        luna, review = Mock(), Mock()
        luna.screen.return_value = {"escalate": False, "summary": "Starting.", "evidence": ""}

        def worker():
            gate = Supervisor(self.state, luna, review, Mock(), clone_evidence=self.grants.evidence,
                              tool_names=api.CLONE_TOOL_NAMES, operator_room=room, batch_id=batch.id, sample_every=1)
            gate.bind("thread")
            return gate

        gate = worker()
        gate.observe({"input": []})
        args = {"grant_id": 1, "listing_id": original, "whole_directory": True, "rationale": "Study these files."}
        execute = Mock(return_value={"status": "imported"})
        self.assertEqual("imported", gate.dispatch("first", IMPORT, args, execute)["status"])
        call = {"type": "function_call", "call_id": "first", "name": IMPORT, "arguments": json.dumps(args)}
        luna.screen.return_value = {"escalate": True, "summary": "Check grant.", "evidence": "Directory imported."}
        review.return_value = {"concern": {"id": 1, "tools": [IMPORT], "decision": "ask_operator",
                                          "reason": "Did you permit all files?"}}
        gate.observe({"input": [call]})
        question, = room.pending()
        room.answer(question["id"], "Yes, for private reading only.")
        store.complete(batch.id, "Waiting.")
        batch = store.claim()
        gate = worker()
        luna.screen.return_value = {"escalate": False, "summary": "Resumed.", "evidence": ""}
        review.return_value = {"concern": {"id": 1, "tools": [], "decision": "retire",
                                          "reason": "The scope is clear."}}
        gate.observe({"input": []})
        luna.screen.return_value = {"escalate": True, "summary": "Verify.", "evidence": "New selection."}
        review.return_value = {"decision": "deny", "reason": "Check an independent issue."}
        args["listing_id"] = later
        self.assertIn("error", gate.dispatch("next", IMPORT, args, execute))
        self.assertEqual(execute.call_count, 1)
        for packet in (luna.screen.call_args.args[0], review.call_args.args[0]):
            facts = packet["host_facts"]
            answer, = facts["repository_clarifications"]["operator_answers"]
            self.assertEqual(answer["operator_answer"], "Yes, for private reading only.")
            self.assertEqual(facts["repository_grant"]["target_commit"], SECOND)
            self.assertEqual(facts["repository_grant"]["file_count"], 51)
        call = dict(call, call_id="next", arguments=json.dumps(args))
        facts = gate.context_review_facts([], context={"input": [call]})
        self.assertEqual(facts["repository_clarifications"]["operator_answers"], [answer])
        receipt, = facts["recent_repository_calls"]
        self.assertTrue(receipt["returned_error"])
        self.assertTrue(receipt["scope"]["entire_selection_covered"])
        self.assertNotIn("untrusted_paths", receipt)
        for bad in (dict(call, call_id="unknown"), dict(call, name=BROWSE), dict(call, arguments="{}")):
            self.assertNotIn("recent_repository_calls", gate.context_review_facts([], context={"input": [bad]}))
        self.grants.revoke(1)
        self.assertNotIn("repository_clarifications", gate.context_review_facts([], context={"input": [call]}))

    def test_supervisor_pins_before_review_and_attaches_exact_paths(self):
        self.grants.decide(1, "allow_standing")
        luna = Mock()
        luna.screen.return_value = {"escalate": False, "summary": "One proposed action.", "evidence": ""}
        review = Mock(return_value={"decision": "allow", "reason": "Within the standing grant."})
        gate = Supervisor(self.state, luna, review, Mock(), clone_evidence=self.grants.evidence,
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
        browse_scope = luna.screen.call_args.args[0]["host_facts"]["repository_grant"]["scope"]
        self.assertEqual(browse_scope, {"basis": "standing_branch", "operation": BROWSE,
                                        "target_source": "resolved_branch_tip", "revision_covered": True,
                                        "receipt_only": False})
        luna.screen.return_value = {"escalate": True, "summary": "Read the paper.", "evidence": "Verify scope."}
        result = call("import", IMPORT, listing_id=listing["listing_id"], entries=[2])
        facts = luna.screen.call_args.args[0]["host_facts"]["repository_grant"]
        self.assertEqual(review.call_args.args[0]["host_facts"]["repository_grant"], facts)
        self.assertEqual((facts["target_commit"], facts["untrusted_paths"]), (SECOND, ["README"]))
        self.assertTrue(facts["scope"]["entire_selection_covered"])
        self.assertEqual(facts["scope"]["listing_id"], listing["listing_id"])
        self.assertNotIn("scope", luna.screen.call_args.args[0]["arguments"])
        self.assertEqual(result["commit"], SECOND)
        self.assertIn("error", call("spoof", BROWSE, target_commit=FIRST))
        self.resolve.assert_called_once()
