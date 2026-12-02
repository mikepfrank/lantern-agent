from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from lantern.chat_store import ChatStore
from lantern.rolling_turn_numbers import room_turn_numbers
from test_history_calls import call, record


class RollingTurnNumberTests(unittest.TestCase):
    def test_exact_room_and_admission_anchors_survive_gaps_and_restarts(self):
        with TemporaryDirectory() as tmp:
            state = Path(tmp).resolve()
            room = ChatStore(state)
            room.submit("First turn")
            first = room.claim().id
            room.bind_thread(first, "our-room")
            room.append_reply_block(first, "reply-id", "A saved reply.")
            room.complete(first, "A saved reply.")
            room.submit("Second turn")
            second = room.claim().id
            room.notify(second, "A saved update.", "notify-id")
            room.complete(second, "Done.")
            codex = state / "codex"
            (codex / "sessions").mkdir(parents=True)
            rollout = codex / "sessions" / "rollout-our-room.jsonl"
            rollout.write_bytes(b"".join((
                record("session_meta", {"id": "our-room"}),
                record("event_msg", {"type": "task_started", "turn_id": "historical"}),
                record("response_item", {"type": "message", "role": "assistant", "id": "reply-id"}),
                record("event_msg", {"type": "task_complete", "turn_id": "historical"}),
                record("event_msg", {"type": "task_started", "turn_id": "tool-only"}),
                call("notify-id", "message_operator", "{}"),
                record("event_msg", {"type": "task_complete", "turn_id": "tool-only"}),
            )))
            with closing(sqlite3.connect(codex / "state_5.sqlite")) as db, db:
                db.execute("CREATE TABLE threads(id,rollout_path)")
                db.execute("INSERT INTO threads VALUES('our-room',?)", (str(rollout),))
            usage = state / "usage.sqlite"
            self.assertEqual(room_turn_numbers(state, usage, "our-room"), {"historical": first, "tool-only": second})
            with closing(sqlite3.connect(usage)) as db, db:
                db.execute("CREATE TABLE request_details(id,thread,batch_id)")
                db.execute("CREATE TABLE request_context(request_id,mode,oldest_ref,newest_ref)")
                rows = [("our-room", "batched", 22, "wake/1"), ("our-room", "batched", 22, "wake/5"),
                        ("other-room", "batched", 88, "wake/7"), ("our-room", "compaction", 51, "unrelated/1"),
                        ("our-room", "max_fit", 42, "tool-only/1")]
                for idx, (thread, mode, batch, newest) in enumerate(rows):
                    db.execute("INSERT INTO request_details VALUES(?,?,?)", (idx, thread, batch))
                    db.execute("INSERT INTO request_context VALUES(?,?,?,?)", (idx, mode, "historical/2", newest))
            expected = {"historical": first, "wake": 22}  # tool-only has conflicting anchors.
            self.assertEqual(room_turn_numbers(state, usage, "our-room"), expected)
            self.assertEqual(room_turn_numbers(state, usage, "our-room"), expected)
            self.assertEqual(room_turn_numbers(state, usage, "other-room"), {})
