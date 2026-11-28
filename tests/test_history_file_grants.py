from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from lantern.chat_store import ChatStore
from lantern.file_grants import FileGrants
from lantern.history import history_tool
from test_history_calls import call, record, result


DECIDED = "2026-11-26T19:56:01+00:00"
BEFORE = "2026-11-26T19:55:59+00:00"
AFTER = "2026-11-26T19:56:02+00:00"
CHANGED = "2026-11-28T12:00:00+00:00"
FILTER = "approved_file_imports"


class FixtureEncoder:
    identity = "fixture-file-grant-v1"

    def encode(self, texts):
        return [[1, 0] if "proof" in text.casefold() else [0, 1] for text in texts]


class FileGrantHistoryTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory()))
        self.room = ChatStore(self.state)
        self.thread = "room"
        self.room.submit("Does the approval cover future downloads?")
        batch = self.room.claim()
        self.room.bind_thread(batch.id, self.thread)
        self.room.complete(batch.id, "Checking the original decision.")

        sessions = self.state / "codex" / "sessions"
        sessions.mkdir(parents=True)
        self.rollout = sessions / "rollout-room.jsonl"
        self.rollout.write_bytes(record("session_meta", {"id": self.thread}))
        with closing(sqlite3.connect(sessions.parent / "state_5.sqlite")) as db, db:
            db.execute("CREATE TABLE threads(id, rollout_path)")
            db.execute("INSERT INTO threads VALUES(?,?)", (self.thread, str(self.rollout)))
        self.enterContext(patch.dict(os.environ, {"LANTERN_HISTORY_EMBEDDING_SOCKET": ""}))
        self.enterContext(patch("lantern.history_vectors._local_model", return_value=FixtureEncoder()))
        self.shadow = self.enterContext(patch("lantern.history.history_shadow.start_comparison", return_value=None))

    def grant(self, ledger, collection, filename, decision=None):
        with patch("lantern.file_grants._now", return_value=BEFORE):
            request = ledger.propose("Study", collection, [
                {"filename": filename, "url": "https://example.org/" + filename}])
        if decision:
            with patch("lantern.file_grants._now", return_value=DECIDED):
                ledger.decide(request["id"], decision)
        return request["id"]

    def receipt(self, cid, name, payload):
        with self.rollout.open("ab") as stream:
            stream.write(call(cid, name, json.dumps({"request_id": payload.get("id")})))
            stream.write(result(cid, json.dumps(payload)))

    def search(self, *, cutoff=None, **options):
        args = {"query": "permission to import the human-readable proof", "filter": FILTER, **options}
        return history_tool(self.state, self.thread, "history_semantic_search", args, cutoff=cutoff)

    def open(self, ref, **options):
        return history_tool(self.state, self.thread, "history_open", {"ref": ref}, **options)

    def test_permission_query_groups_receipts_and_cites_the_signed_in_decision(self):
        ledger = FileGrants(self.state)
        spectrum = self.grant(ledger, "Sky survey", "spectrum.csv", "allow_once")
        handout = self.grant(ledger, "Human-readable proof writeup", "handout.pdf", "allow_standing")
        self.grant(ledger, "Pending proof", "draft.pdf")
        denied = self.grant(ledger, "Rejected proof", "private.pdf", "deny")
        original = ledger.status(handout)
        self.receipt("clone", "repository_clone_status", {**original, "repository": "example/proof"})
        self.receipt("delivery", "import_file", {"grant_id": handout, "filename": "handout.pdf", "status": "imported"})
        self.receipt("refusal", "workspace_write", {"error": "Denied", "judgment": "Proof scope denied"})
        self.receipt("wrong-mode", "file_import_status", {**original, "mode": "once"})
        self.receipt("first", "file_import_status", original)
        self.receipt("repeated", "file_import_status", original)

        filtered = self.search()
        target, other = filtered["matches"]
        self.assertEqual((filtered["semantic"]["candidate_passages"], filtered["semantic"]["comparison"]),
                         (2, "local_only"))
        self.assertEqual(filtered["semantic"]["filter"], FILTER)
        for field, expected in {
            "ref": f"file-grant:{handout}", "source": "file_grant", "author": "operator",
            "provenance": "file_import_grant_ledger", "grant_id": handout, "filenames": ["handout.pdf"],
            "status": "approved", "mode": "standing", "decided_at": DECIDED,
            "revoked_at": None, "receipt_ref": "result:first",
        }.items():
            with self.subTest(field=field):
                self.assertEqual(target[field], expected)
        self.assertEqual((other["grant_id"], other["mode"]), (spectrum, "once"))
        self.assertFalse(other.get("receipt_ref"))
        item = self.open(target["ref"])["item"]
        self.assertEqual((item["grant_id"], item["mode"], item["receipt_ref"]),
                         (handout, "standing", "result:first"))
        self.assertIn("https://example.org/handout.pdf", item["text"])
        self.assertEqual(json.loads(self.open(item["receipt_ref"])["item"]["text"]), original)
        self.assertIn("error", self.open(f"file-grant:{denied}"))
        self.shadow.assert_not_called()

        ordinary = history_tool(self.state, self.thread, "history_semantic_search", {"query": "proof"})
        ordinary_refs = {hit["ref"] for hit in ordinary["matches"]}
        self.assertIn("result:refusal", ordinary_refs)
        self.assertIn("result:delivery", ordinary_refs)
        self.assertNotIn(target["ref"], ordinary_refs)
        self.shadow.assert_called_once()

    def test_replay_respects_approval_receipt_and_revocation_times(self):
        ledger = FileGrants(self.state)
        number = self.grant(ledger, "Paper", "handout.pdf", "allow_standing")
        self.receipt("paper", "file_import_status", ledger.status(number))
        with patch("lantern.file_grants._now", return_value=CHANGED):
            ledger.revoke(number)
        ref = f"file-grant:{number}"
        self.assertEqual(self.search(cutoff=BEFORE)["matches"], [])
        self.assertIn("error", self.open(ref, cutoff=BEFORE))
        for bound in ({"cutoff": AFTER}, {"until": AFTER}):
            with self.subTest(bound=bound):
                past, = self.search(**bound)["matches"]
                self.assertEqual((past["status"], past["revoked_at"]), ("approved", None))
                self.assertFalse(past.get("receipt_ref"))
        self.assertEqual(self.search(since=AFTER)["matches"], [])
        self.assertFalse(self.open(ref, cutoff=AFTER)["item"].get("receipt_ref"))
        current, = self.search()["matches"]
        self.assertEqual((current["mode"], current["status"], current["revoked_at"], current["receipt_ref"]),
                         ("standing", "revoked", CHANGED, "result:paper"))

    def test_consumed_one_time_grant_remains_a_historical_approval(self):
        ledger = FileGrants(self.state)
        number = self.grant(ledger, "Measurements", "data.csv", "allow_once")
        with ledger.connect() as db:
            scope = ledger.scope(db, number, "data.csv")
        with patch("lantern.file_grants._now", return_value=CHANGED):
            transfer = ledger.prepared(scope, scope["file"]["url"], 5, "a" * 64, "delivery")
            with ledger.connect(write=True) as db:
                ledger.confirm(db, transfer)
        at_approval, = self.search(cutoff=AFTER)["matches"]
        self.assertEqual((at_approval["mode"], at_approval["status"]), ("once", "approved"))
        current, = self.search()["matches"]
        self.assertEqual((current["grant_id"], current["mode"], current["status"]), (number, "once", "fulfilled"))

    def test_same_filename_in_separate_grants_preserves_both_scopes(self):
        ledger = FileGrants(self.state)
        original = self.grant(ledger, "Original observations", "data.csv", "allow_once")
        mirror = ledger.propose("Alternate project", "Mirror with metadata", [
            {"filename": "data.csv", "url": "https://example.org/mirror/data.csv"},
            {"filename": "readme.txt", "url": "https://example.org/mirror/readme.txt"}])["id"]
        ledger.decide(mirror, "allow_standing")
        hits = {m["grant_id"]: m for m in self.search()["matches"]}
        self.assertEqual(set(hits), {original, mirror})
        self.assertEqual((hits[original]["mode"], hits[original]["filenames"]), ("once", ["data.csv"]))
        self.assertEqual((hits[mirror]["mode"], hits[mirror]["filenames"]), ("standing", ["data.csv", "readme.txt"]))

    def test_old_room_and_invalid_filter_do_not_create_a_grant_database(self):
        self.assertEqual(self.search()["matches"], [])
        self.assertIn("error", self.open("file-grant:1"))
        self.assertIn("error", self.search(filter="approvals"))
        self.assertFalse((self.state / "file-imports.sqlite").exists())
        self.shadow.assert_not_called()
