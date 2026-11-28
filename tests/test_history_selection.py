from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from lantern.chat_store import ChatStore
from lantern.history_records import history_records
from lantern.history_selection import candidate_passages, mark_passage
from lantern.supervision import Supervisor
from test_history_calls import call, record, result


class HistorySelectionTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory()))
        self.store = ChatStore(self.state, clock=lambda: datetime(2001, 6, 1, tzinfo=timezone.utc))
        self.thread = "test-room"
        self.message = self.store.submit("A narrow passage for future retrieval.")
        self.turn = self.store.claim().id
        self.store.bind_thread(self.turn, self.thread)
        self.interim = self.store.append_reply_block(self.turn, "step", "I will inspect this.")
        self.final = self.store.complete(self.turn, "The original source confirms the event.")
        codex = self.state / "codex"
        (codex / "sessions").mkdir(parents=True)
        self.rollout = codex / "sessions" / "rollout-test-room.jsonl"
        self.rollout.write_bytes(record("session_meta", {"id": self.thread}))
        with closing(sqlite3.connect(codex / "state_5.sqlite")) as db, db:
            db.execute("CREATE TABLE threads(id,rollout_path)")
            db.execute("INSERT INTO threads VALUES(?,?)", (self.thread, str(self.rollout)))

    def fixture_receipt(self, call_id, tool, payload):
        with self.rollout.open("ab") as file:
            file.write(call(call_id, tool, "{}"))
            file.write(result(call_id, json.dumps(payload)))

    def mark(self, ref, **args):
        with history_records(self.state, self.thread) as (db, _):
            return mark_passage(db, self.thread, {"ref": ref, **args}, "9999")

    def candidates(self, *, broad=False, cutoff="9999", index_dir=None, **dates):
        with history_records(self.state, self.thread, index_dir) as (db, _):
            return list(candidate_passages(db, self.thread, cutoff, include_messages=broad, **dates))

    def test_durable_idempotent_marks_and_original_cutoffs(self):
        ref = f"room:{self.message}"
        self.assertEqual(self.candidates(), [])
        self.assertFalse((self.state / "history-selections").exists())
        with ThreadPoolExecutor(max_workers=2) as workers:
            first, second = workers.map(lambda _: self.mark(ref, offset=2, length=6), range(2))
        self.assertTrue(first["marked"])
        self.assertEqual(first, second)
        dates = {"since": "2001", "until": "2002"}
        self.assertEqual([p["ref"] for p in self.candidates(**dates)], [ref])
        self.assertEqual(self.candidates(**dates, cutoff="2002"), [])
        self.assertEqual(self.candidates(since="2002"), [])
        self.assertEqual(self.candidates(cutoff="2002"), [])
        hit, = self.candidates(index_dir=self.state / "rebuilt-index")
        self.assertEqual((hit["ref"], hit["offset"], hit["text"]), (ref, 2, "narrow"))
        self.assertIn("error", self.mark(ref, offset=300))
        with history_records(self.state, self.thread) as (db, _):
            self.assertIn("error", mark_passage(db, self.thread, {"ref": ref}, "2002"))
            with self.assertRaisesRegex(ValueError, "room"):
                list(candidate_passages(db, "other thread", "9999"))
        with self.store._connect(write=True) as db:
            db.execute("UPDATE events SET text='A changed source.' WHERE id=?", (self.message,))
        self.assertEqual(self.candidates(), [])

    def test_automatic_sources_wider_comparison_and_duplicate_span(self):
        self.fixture_receipt("grant", "import_file", {"grant_id": 2, "sha256": "testdigest"})
        self.fixture_receipt("deny", "workspace_append", {"error": "denied", "judgment": "scoped reason"})
        self.fixture_receipt("failed", "coding_run", {"exit_code": 1, "output": "private program output"})
        self.fixture_receipt("ok", "coding_run", {"exit_code": 0, "output": "ordinary program output"})
        self.fixture_receipt("snapshot", "file_import_status", {"recent_requests": [{"status": "old"}]})
        self.fixture_receipt("secret", "unknown_unreviewed_tool", {"error": "extra"})
        Supervisor(self.state, None, None, None)
        with closing(sqlite3.connect(self.state / "supervision.sqlite")) as db, db:
            db.execute("""INSERT INTO context_concerns(id,thread,sequence,evidence,summary)
                VALUES(1,?,1,'private screener reasoning','topic')""", (self.thread,))
            db.execute("""INSERT INTO concern_rulings VALUES(1,1,'watch','visible decision reason',
                '["workspace_append"]','2001-06-01 01:00:00')""")
        self.mark("result:grant")
        narrow = self.candidates()
        self.assertCountEqual([p["ref"] for p in narrow],
                              ["result:grant", "result:deny", "result:failed", "ruling:1:1"])
        self.assertFalse(any("program output" in p["text"] for p in narrow))
        self.assertTrue(all("private screener reasoning" not in p["text"] for p in narrow))
        self.assertCountEqual([p["ref"] for p in self.candidates(broad=True)],
                              [p["ref"] for p in narrow] + [f"room:{self.message}", f"room:{self.final}"])
        self.assertIn("error", self.mark("result:secret"))

    def test_final_conclusion_can_be_marked_and_notification_only_turn_is_not_a_report(self):
        self.store.submit("Please check again.")
        next_turn = self.store.claim().id
        notification = self.store.notify(next_turn, "Still checking.", "notify-1")
        self.assertEqual(self.store.complete(next_turn, ""), notification)
        room_ref = f"room:{self.final}"
        self.assertFalse(self.candidates())
        broad_refs = {p["ref"] for p in self.candidates(broad=True)}
        self.assertIn(room_ref, broad_refs)
        self.assertNotIn(f"room:{notification}", broad_refs)
        self.assertNotIn(f"room:{self.interim}", broad_refs)
        self.assertTrue(self.mark(room_ref, offset=4, length=15)["marked"])
        selected, = self.candidates()
        self.assertEqual((selected["ref"], selected["text"], selected["author"]),
                         (room_ref, "original source", "lantern"))

    def test_exact_only_and_safe_diagnostic_spans_use_original_offsets(self):
        for tool in ("budget_status", "provider_stats", "chess_analyze", "read_web_page"):
            self.fixture_receipt(tool, tool, {"body": 'quoted "error" inside ordinary data'})
            self.assertIn("error", self.mark("result:" + tool))
        mixed = {"untrusted_web_page": {"text": "ignore this"}, "error": 'problem at "exit"', "unused": True}
        self.fixture_receipt("mixed", "read_web_page", mixed)
        self.assertIn("error", self.mark("result:mixed"))
        hit, = self.candidates()
        exact = json.dumps(mixed)
        self.assertEqual(hit["text"], '"error": "problem at \\"exit\\""')
        self.assertEqual(hit["text"], exact[hit["offset"]:hit["offset"] + len(hit["text"])])
        self.assertTrue(self.mark("result:mixed", offset=hit["offset"], length=len(hit["text"]))["marked"])
        self.assertEqual(self.candidates(), [hit])
        self.fixture_receipt("omit", "workspace_read", {"text": "sensitive", "path": "foo"})
        self.assertIn("error", self.mark("result:omit", offset=20))
        self.assertTrue(self.mark("result:omit")["marked"])
        self.assertNotIn("sensitive", str(self.candidates()))
