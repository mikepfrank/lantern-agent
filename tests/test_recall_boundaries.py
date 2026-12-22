from contextlib import closing
from decimal import Decimal
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from lantern.budget import Budget
from lantern.chat_store import ChatStore
from lantern.recall_boundaries import boundaries


class RecallBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.state / "usage.sqlite"
        self.thread = "our-room"
        room = ChatStore(self.state)
        for n in range(2):
            room.submit("A private question.")
            turn = room.claim().id
            if not n:
                room.bind_thread(turn, self.thread)
            room.complete(turn, "A private answer.")

    def request(self, key, *, turn=2, thread="our-room", trigger="operator", mode="max_fit",
                status="completed", outcome="usable", kind="tool_enabled", oldest="first/1",
                newest="second/2", at="2026-12-01T18:30:01Z", dispatched="2026-12-01T18:30:03Z"):
        if not self.path.exists():
            Budget(self.path, Decimal("0.1"))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO requests VALUES(?,?,1,1)", (key, "2026-12-01"))
            db.execute("INSERT INTO request_details(id,at,thread,batch_id,trigger,status) VALUES(?,?,?,?,?,?)",
                       (key, at, thread, turn, trigger, status))
            db.execute("""INSERT INTO request_context(request_id,mode,oldest_ref,newest_ref,request_kind,trial_mode)
                          VALUES(?,?,?,?,?,'parallel')""", (key, mode, oldest, newest, kind))
            db.execute("INSERT INTO request_metrics(request_id,dispatch_at,request_outcome) VALUES(?,?,?)",
                       (key, dispatched, outcome))

    def test_verified_oldest_actual_dispatch_and_conservative_cutoff(self):
        self.request("prior", turn=1, newest="first/5", at="2026-12-01T18:20:00Z", dispatched="2026-12-01T18:20:03Z")
        self.request("after-tool", mode="batched", oldest="second/1", trigger="heartbeat")
        self.request("opening", dispatched="2026-12-01T12:30:02.22-06:00")
        before = self.path.read_bytes()
        self.assertEqual(boundaries(self.state, self.thread, 2), [
            {"request_id": "opening", "admitted_at": "2026-12-01T18:30:01.000000+00:00",
             "at": "2026-12-01T18:30:02.220000+00:00", "mode": "max_fit", "oldest": 1},
            {"request_id": "after-tool", "admitted_at": "2026-12-01T18:30:01.000000+00:00",
             "at": "2026-12-01T18:30:03.000000+00:00", "mode": "batched", "oldest": 2}])
        self.assertEqual(before, self.path.read_bytes())

    def test_no_shadow_superseded_or_incomplete_dispatches(self):
        self.request("active", trigger="alarm")
        self.request("other-room", thread="another")
        self.request("wrong-turn", turn=1, newest="first/1")
        self.request("shadow", trigger="room_parallel")
        self.request("fixture", trigger="frozen_trial")
        self.request("earlier", outcome="superseded")
        self.request("empty", outcome="empty_output")
        self.request("local", outcome="local")
        self.request("failed", status="interrupted")
        self.request("not-sent", dispatched=None)
        self.request("clock-error", dispatched="2026-12-01T10:00:00Z")
        self.request("bad-time", at="not a timestamp")
        self.request("summary", kind="native_compaction")
        self.request("tool-free", kind="tool_free")
        self.assertEqual([r["request_id"] for r in boundaries(self.state, self.thread, 2)], ["active"])
        self.assertEqual(boundaries(self.state, "another", 2), [])

    def test_never_guess_when_window_is_ambiguous_or_inapplicable(self):
        self.request("early", turn=1, newest="conflict/1")
        self.request("late", turn=3, newest="future/3")
        self.request("conflict", newest="conflict/2", oldest="conflict/1")
        self.request("missing", oldest="absent/1")
        self.request("invalid", oldest="second/0")
        self.request("huge", oldest="second/" + "1" * 5000)
        self.request("future", oldest="future/1")
        self.request("checkpoint", mode="compaction", oldest="second/1")
        self.assertEqual([r["oldest"] for r in boundaries(self.state, self.thread, 2)], [None] * 6)

    def test_missing_or_legacy_ledger_is_not_upgraded(self):
        self.assertEqual(boundaries(self.state, self.thread, 2), [])
        self.assertFalse(self.path.exists())
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE requests(id)")
        before = self.path.read_bytes()
        self.assertEqual(boundaries(self.state, self.thread, 2), [])
        self.assertEqual(before, self.path.read_bytes())
