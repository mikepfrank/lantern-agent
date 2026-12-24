"""Manual retrieval during the opt-in OpenAI Large reminder trial."""

from contextlib import closing
import sqlite3
import unittest
from unittest.mock import patch

from lantern.file_grants import FileGrants
from lantern.history import history_tool
from lantern.history_records import history_records
from lantern.history_selection import hosted_private_turns
from lantern.history_vectors import SemanticUnavailable
from lantern.recall_large import LargeEncoder
from test_history_calls import call, result
import test_history_file_grants as grants


class HostedHistoryTests(unittest.TestCase):
    def setUp(self):
        grants.FileGrantHistoryTests.setUp(self)
        self.live = self.enterContext(patch("lantern.recall_meter.enabled", return_value=True))
        self.sent = []

        def encode(encoder, texts):
            self.assertEqual((encoder.state, encoder.thread, encoder.purpose),
                             (self.state, self.thread, "manual"))
            self.assertIsNotNone(encoder.deadline)
            self.sent.extend(texts)
            return [[1, 0] for text in texts]

        self.encoder = self.enterContext(patch.object(LargeEncoder, "encode", autospec=True, side_effect=encode))

    def mark(self, ref, **args):
        return history_tool(self.state, self.thread, "history_mark", {"ref": ref, **args})

    def search(self, query="which subject?", *, call_id=None, **args):
        return history_tool(self.state, self.thread, "history_semantic_search",
                            {"query": query, **args}, call_id=call_id)

    def test_trial_reuses_only_large_vectors_and_does_not_start_legacy_comparison(self):
        self.assertTrue(self.mark("room:1")["marked"])
        self.assertFalse(self.sent)  # Marks are still just local coordinates until retrieval.
        self.live.return_value = False
        local = self.search()["semantic"]
        self.assertEqual(local["new_vectors"], 1)
        self.shadow.assert_called_once()
        self.shadow.reset_mock()
        self.live.return_value = True
        with patch("lantern.history_vectors._local_model") as local_model:
            first = self.search()
            second = self.search()
            self.assertEqual(first["semantic"]["model"], LargeEncoder.identity)
            self.assertEqual(first["semantic"]["new_vectors"], 1)
            self.assertEqual(second["semantic"]["new_vectors"], 0)
            self.assertEqual(second["matches"], first["matches"])
            self.assertEqual(self.sent, ["which subject?", "Does the approval cover future downloads?",
                                         "which subject?"])
            self.encoder.side_effect = SemanticUnavailable("The trial is closed.")
            self.assertIn("error", self.search())
            local_model.assert_not_called()
            self.shadow.assert_not_called()
        self.live.return_value = False
        restored = self.search()["semantic"]
        self.assertEqual((restored["model"], restored["new_vectors"]), (local["model"], 0))

    def test_screen_original_sources_and_old_marks_before_embedding(self):
        self.live.return_value = False
        with self.rollout.open("ab") as stream:
            stream.write(call("arch", "read_heritage", '{"filename":"private log"}'))
            stream.write(result("arch", '{"error":"private archive error"}'))
            stream.write(call("pdf", "view_pdf_page", '{"path":"private book"}'))
            stream.write(result("pdf", '{"error":"private page error"}'))
        grants.FileGrantHistoryTests.receipt(
            self, "public", "coding_run", {"exit_code": 2, "output": "private output"})
        grants.FileGrantHistoryTests.receipt(
            self, "unlinked", "coding_run", {"exit_code": 2, "output": "unlinked private output"})
        secret = self.room.submit("innocent words outside an API_KEY=private-value")
        batch = self.room.claim()
        final = self.room.complete(batch.id, "Another eligible report.")
        with closing(sqlite3.connect(self.state / "review-costs.sqlite")) as db, db:
            db.execute("CREATE TABLE calls(thread_id,tool_call_id,batch_id)")
            db.executemany("INSERT INTO calls VALUES(?,?,?)",
                           [(self.thread, "arch", 1), (self.thread, "later", 1), (self.thread, "public", batch.id)])
        private = [("call:arch", {}), ("call:pdf", {}), ("room:2", {}),
                   (f"room:{secret}", {"length": 8})]
        for ref, extra in private:
            self.assertTrue(self.mark(ref, **extra)["marked"])
        self.live.return_value = True
        for ref, extra in private:
            self.assertIn("error", self.mark(ref, **extra))
        self.assertTrue(self.mark(f"room:{final}")["marked"])
        self.assertIn("error", self.search(call_id="later"))
        for query in ("read_heritage", "show view_pdf_page", "API_KEY=private-value", "Bearer test"):
            self.assertIn("error", self.search(query))
            self.assertIn("error", self.search(query, filter=grants.FILTER))
        self.assertFalse(self.sent)
        matches = self.search()["matches"]
        self.assertCountEqual([m["ref"] for m in matches], [f"room:{final}", "result:public"])
        self.assertNotIn("private", repr(self.sent))
        self.shadow.assert_not_called()

    def test_heritage_pdf_turn_is_private_even_when_user_visible_prose_omits_its_path(self):
        self.room.submit("Let's read another page.")
        batch = self.room.claim()
        with closing(sqlite3.connect(self.state / "review-costs.sqlite")) as db, db:
            db.execute("CREATE TABLE calls(thread_id,tool_call_id,batch_id)")
            db.executemany("INSERT INTO calls VALUES(?,?,?)",
                           [(self.thread, "old", 1), (self.thread, "current", batch.id)])
        with self.rollout.open("ab") as stream:
            stream.write(call("old", "view_pdf_page", '{"path":"data/notes.pdf"}'))
            stream.write(call("current", "view_pdf_page", r'{"path":"\u0068eritage/lmstudio-chat.pdf"}'))
        with history_records(self.state, self.thread) as (db, _):
            self.assertEqual(hosted_private_turns(db), {batch.id})
            self.assertFalse(hosted_private_turns(db, "2001"))
        self.assertIn("error", self.search())
        final = self.room.complete(batch.id, "Excerpt from my reading.")
        self.assertIn("error", self.mark(f"room:{final}"))
        self.assertTrue(self.mark("room:1")["marked"])
        self.assertFalse(self.sent)

    def test_filtered_search_sends_only_approved_summary(self):
        grant = grants.FileGrantHistoryTests.grant
        ledger = FileGrants(self.state)
        granted = grant(self, ledger, "Research", "notes.pdf", "allow_once")
        grant(self, ledger, "Heritage", "protected.pdf", "allow_once")
        grant(self, ledger, "Unapproved", "rejected.pdf", "deny")
        result = self.search(filter=grants.FILTER)
        self.assertEqual(result["semantic"]["comparison"], "hosted_only")
        self.assertEqual(result["matches"][0]["ref"], f"file-grant:{granted}")
        self.assertEqual(self.sent, ["which subject?", "Research (notes.pdf), for Study"])
        self.shadow.assert_not_called()

    def test_incomplete_source_history_or_empty_candidates_send_nothing(self):
        self.assertEqual(self.search()["matches"], [])
        self.rollout.unlink()
        self.assertIn("error", self.search())
        self.assertIn("error", self.mark("room:1"))
        exact = history_tool(self.state, self.thread, "history_open", {"ref": "room:1"})
        self.assertEqual(exact["item"]["ref"], "room:1")
        self.assertFalse(self.sent)
        self.shadow.assert_not_called()
