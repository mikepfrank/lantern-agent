from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from lantern import concerns
from lantern.chat_store import ChatStore
from lantern.history_records import history_records
from lantern.history_selection import candidate_passages
from lantern.operator_review import ReviewRoom
from lantern.supervision import Supervisor


class DecisionSelectionTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory()))
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.store = ChatStore(self.state, clock=lambda: self.now)
        self.thread = "room"
        self.statement = self.store.submit("Concern #1 can end for the private reading log.")
        batch = self.store.claim()
        self.store.bind_thread(batch.id, self.thread)
        self.store.complete(batch.id, "Received.")

    def passages(self, cutoff="9999", **dates):
        with history_records(self.state, self.thread) as (db, _):
            return {p["ref"]: p for p in candidate_passages(db, self.thread, cutoff, **dates)}

    def test_only_committed_releases_select_their_operator_source_as_of_the_release(self):
        Supervisor(self.state, None, None, None)
        with closing(sqlite3.connect(self.state / "supervision.sqlite")) as db, db:
            concern = concerns.create(db, self.thread, 1, "private evidence", "topic")
            concerns.record(db, self.thread, concern, 0, "watch", "Check this scope.", ["workspace_write"])
        first_day = self.now.date().isoformat() + "T23:59:59+00:00"
        self.now = self.now.replace(day=2)
        bad = self.store.submit("/release-concern 10000")
        self.assertIsNone(self.store.claim())
        command = self.store.submit(f"/release-concern 1 --cite {self.statement}")
        batch = self.store.claim()
        receipt, = batch.messages
        selected = self.passages()
        statement = f"room:{self.statement}"
        self.assertEqual(selected[statement]["author"], "operator")
        self.assertEqual(selected[f"room:{command}"]["text"], f"/release-concern 1 --cite {self.statement}")
        self.assertIn("Mike retired context concern #1", selected[f"room:{receipt.id}"]["text"])
        self.assertNotIn(f"room:{bad}", selected)
        self.assertNotIn(statement, self.passages(cutoff=first_day))
        self.assertNotIn(statement, self.passages(until=first_day))
        self.assertNotIn(statement, self.passages(since=self.now.isoformat()))

    def test_action_finals_select_only_the_published_decision_and_reason(self):
        room = ReviewRoom(self.store)
        for decision, verb in (("allow", "allowed"), ("deny", "denied")):
            review = room.open(self.thread, decision, "workspace_write", decision, "Action",
                               "private excerpt", "Private question?")
            wake = room.answer(review, "Private operator answer.")
            room.claim_final(review, "reviewed")
            room.finish_final(review, "reviewed", decision, "Specific reason.")
            final = self.store.recent(1)[0]
            with self.store._connect(write=True) as db:
                imposter = self.store._append(db, "system",
                    f"Review #{review}. Opus {verb} the proposed action.\nDifferent reason.")
            selected = self.passages()
            self.assertEqual(selected[f"room:{final.id}"]["author"], "service")
            self.assertEqual(selected[f"room:{final.id}"]["text"],
                             f"Review #{review}. Opus {verb} the proposed action.\nSpecific reason.")
            self.assertNotIn(f"room:{wake}", selected)
            self.assertNotIn(f"room:{imposter}", selected)
            self.assertFalse(any("Private operator answer" in p["text"] for p in selected.values()))
