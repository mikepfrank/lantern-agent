from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from lantern import turn_threads
from lantern.chat_store import ChatStore
from lantern.history import history_tool
from lantern.history_calls import call_event_stream
from lantern.history_records import history_records
from lantern.history_selection import hosted_private_turns
from lantern.history_vectors import SemanticUnavailable
from lantern.rolling_turn_numbers import room_turn_numbers
from test_history_calls import call, record, result


def start(turn):
    return (record("event_msg", {"type": "task_started", "turn_id": turn})
            + record("turn_context", {"turn_id": turn}))


def end(turn):
    return record("event_msg", {"type": "task_complete", "turn_id": turn})


REPLY = record("response_item", {"type": "message", "role": "assistant", "id": "repeat"})


class SegmentHistoryTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.store = ChatStore(self.state)
        self.room = str(uuid4())
        self.home = self.state / "codex"
        (self.home / "sessions").mkdir(parents=True)
        self.store.submit("original")
        self.first = self.store.claim().id
        self.store.bind_thread(self.first, self.room)
        self.store.append_reply_block(self.first, "repeat", "first")
        self.store.complete(self.first, "")
        self.log(self.room, start("old") + call("original", "web_search", "{}")
                 + result("original", "{}") + REPLY + end("old"))

    def log(self, thread, body):
        path = self.home / "sessions" / f"rollout-{thread}.jsonl"
        path.write_bytes(record("session_meta", {"id": thread}) + body)
        with closing(sqlite3.connect(self.home / "state_5.sqlite")) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS threads(id,rollout_path)")
            db.execute("INSERT INTO threads VALUES (?,?)", (thread, str(path)))
        return path

    def bind(self, *, started=True):
        self.store.submit("another")
        batch = self.store.claim().id
        child, turn = str(uuid4()), str(uuid4())
        turn_threads.register(self.store, self.room, batch, child)
        if started:
            turn_threads.started(self.store, self.room, batch, child, turn)
        return batch, child, turn

    def records(self, **kwargs):
        with history_records(self.state, self.room, **kwargs) as (db, warnings):
            self.assertFalse(any("Native" in w for w in warnings), warnings)
            return [tuple(r) for r in db.execute(
                "SELECT ref,turn,author FROM history WHERE source IN ('call','result') ORDER BY at,seq")]

    def unavailable(self):
        with history_records(self.state, self.room) as (db, warnings):
            self.assertTrue(any("Native" in w for w in warnings), warnings)
            self.assertFalse(db.execute("SELECT 1 FROM history WHERE source IN ('call','result')").fetchone())
            self.assertTrue(db.execute("SELECT 1 FROM history WHERE author='operator'").fetchone())
            with self.assertRaises(SemanticUnavailable):
                hosted_private_turns(db)

    def test_legacy_incremental_tail_rebuild_and_exact_batch_attribution(self):
        expected = [("call:original", self.first, "lantern"), ("result:original", self.first, "tool")]
        self.assertEqual(self.records(), expected)
        self.log(str(uuid4()), start("other") + call("stray", "web_search", "{}") + end("other"))
        batch, child, turn = self.bind()
        self.unavailable()  # Registration may precede the durable start.
        answer = result("private", '{"filename":"book","quote":"private content"}')
        path = self.log(child, start(turn) + call("private", "read_heritage", "{}") + answer[:18])
        expected.append(("call:private", batch, "lantern"))
        self.assertEqual(self.records(), expected)
        self.store.append_reply_block(batch, "repeat", "separate reply")
        self.store.complete(batch, "")
        with path.open("ab") as file:
            file.write(answer[18:] + REPLY + end(turn))
        expected.append(("result:private", batch, "tool"))
        self.assertEqual(self.records(snapshot=True), expected)
        self.assertEqual(self.records(), expected)
        last, another, native = self.bind()
        self.log(another, start(native) + call("last", "web_search", "{}") + result("last", "{}") + end(native))
        expected += [("call:last", last, "lantern"), ("result:last", last, "tool")]
        self.assertEqual(self.records(), expected)
        with patch("lantern.history_records.call_event_stream", wraps=call_event_stream) as opened:
            self.assertEqual(self.records(), expected)
            self.assertEqual([c.args[1] for c in opened.call_args_list], [self.room, another])
        self.assertEqual(self.records(index_dir=self.state / "rebuild"), expected)
        with history_records(self.state, self.room) as (db, _):
            self.assertEqual(hosted_private_turns(db), {batch})
            self.assertEqual(room_turn_numbers(self.state, self.state / "unused", self.room, history=db),
                             {"old": self.first, turn: batch, native: last})
        response = history_tool(self.state, self.room, "history_open", {"ref": "result:private"})
        self.assertEqual(response["item"]["turn"], batch)
        self.assertNotIn("private content", str(response))
        self.assertIn("book", str(response))

    def test_unstarted_and_requeued_segments_never_supply_evidence(self):
        before = self.records()
        unstarted, child, turn = self.bind(started=False)
        self.log(child, start(turn) + call("unbound", "web_search", "{}") + end(turn))
        self.store.fail(unstarted, "never started")
        batch, child, turn = self.bind()
        self.log(child, start(turn) + call("unused", "web_search", "{}") + result("unused", "{}") + end(turn))
        self.assertEqual(len(self.records()), len(before) + 2)
        with self.store._connect(write=True) as db:
            db.execute("UPDATE room_native_turns SET excluded=1 WHERE batch_id=?", (batch,))
        self.assertEqual(self.records(), before)
        self.assertEqual(self.records(snapshot=True), before)

    def test_older_registration_cannot_be_reassigned_behind_cached_tail(self):
        batch, child, turn = self.bind()
        self.log(child, start(turn) + call("first", "web_search", "{}") + result("first", "{}") + end(turn))
        self.store.complete(batch, "done")
        _, another, later = self.bind()
        self.log(another, start(later) + end(later))
        self.assertEqual(len(self.records()), 4)
        with self.store._connect(write=True) as db:
            db.execute("UPDATE room_native_turns SET native_turn=? WHERE batch_id=?", (str(uuid4()), batch))
        self.unavailable()
        with self.assertRaisesRegex(ValueError, "registrations changed"):
            self.records(snapshot=True)

    def test_mismatched_turn_foreign_results_and_duplicate_ids_fail_closed(self):
        self.records()
        _, child, turn = self.bind()
        path = self.log(child, b"")
        header = path.read_bytes()
        for name, body in (
            ("unstarted", b""),
            ("foreign start", start("other")),
            ("foreign context", start(turn) + record("turn_context", {"turn_id": "other"})),
            ("before start", call("x", "web_search", "{}") + start(turn)),
            ("after end", start(turn) + end(turn) + result("x", "{}")),
            ("duplicate", start(turn) + end(turn) + start(turn)),
            ("call alias", start(turn) + call("original", "web_search", "{}")),
            ("result alias", start(turn) + result("original", "{}")),
        ):
            with self.subTest(name=name):
                path.write_bytes(header + body)
                self.unavailable()

    def test_open_previous_turn_cannot_be_sealed_by_an_unrelated_end(self):
        batch, child, turn = self.bind()
        path = self.log(child, start(turn))
        self.records()
        self.store.fail(batch, "interrupted")
        _, later, following = self.bind()
        self.log(later, start(following) + end(following))
        self.unavailable()
        with path.open("ab") as file:
            file.write(record("event_msg", {"type": "turn_aborted", "turn_id": turn}))
        self.assertEqual(len(self.records()), 2)
