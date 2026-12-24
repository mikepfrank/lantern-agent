"""Match the full hosted snapshot against incremental updates in a private test room."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

from lantern import recall_catalog, recall_index, recall_semantic
from lantern.history_records import history_records
from lantern.history_selection import mark_passage
from lantern.history_vectors import SemanticUnavailable
from test_history_calls import call
import test_recall_pilot as pilot


class CatalogTests(unittest.TestCase):
    ask = pilot.PilotTests.ask

    def setUp(self):
        pilot.PilotTests.setUp(self)
        self.enterContext(patch.object(recall_index, "now", return_value="2099-01-01T00:00:00.000000+00:00"))

    def check(self, turn, oldest=1, *, reconcile=False):
        expected = recall_semantic._snapshot(self.state, self.thread, turn, oldest)
        actual = recall_catalog.refresh(self.state, self.thread, turn, oldest, reconcile=reconcile)
        self.assertEqual(actual, expected)
        return actual

    def link(self, key, turn):
        with closing(sqlite3.connect(self.state / "review-costs.sqlite")) as db, db:
            db.execute("INSERT INTO calls VALUES(?,?,?)", (self.thread, key, turn))

    def test_append_split_only_changed_reports_and_restart_from_disk(self):
        original = self.check(2)
        self.assertEqual([r["ref"] for r in original], [self.first])
        with patch.object(recall_catalog, "_prose", wraps=recall_catalog._prose) as split:
            self.check(2)
            split.assert_not_called()
            second = self.ask("What else?", "A short report.\n\n" + "A comet appeared. " * 100)
            updated = self.check(3, oldest=2)
            self.assertEqual(split.call_count, 1)
            self.assertEqual(split.call_args.args[0]["ref"], second)
            self.assertGreater(len(updated), 2)
        self.assertEqual(self.check(3, reconcile=True), updated)
        self.assertEqual(self.check(3, reconcile=True), updated)

        # New process, same on-disk catalogue, one completed turn to catch up.
        self.ask("One more?", "The comet was seen at dusk.")
        script = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from lantern import recall_catalog, recall_index
recall_index.now = lambda: '2099-01-01T00:00:00.000000+00:00'
print(json.dumps(recall_catalog.refresh(Path(sys.argv[2]), sys.argv[3], 4, 2)))
"""
        fresh = subprocess.check_output([sys.executable, "-IB", "-c", script,
                                         str(Path(__file__).resolve().parents[1]), str(self.state), self.thread])
        self.assertEqual(json.loads(fresh), self.check(4, oldest=2))

    def test_damaged_offsets_are_rederived_without_persisting_report_text(self):
        initial = self.check(2)
        path = self.state / "recall" / recall_catalog._FILE
        with closing(sqlite3.connect(path)) as db, db:
            self.assertNotIn(initial[0]["text"], "\n".join(db.iterdump()))
            db.execute("UPDATE reports SET spans='invalid metadata' WHERE turn=1")
        with patch.object(recall_catalog, "_prose", wraps=recall_catalog._prose) as split:
            self.assertEqual(self.check(2), initial)
            self.assertEqual(self.check(2), initial)
            self.assertEqual(split.call_count, 1)

    def test_only_completed_final_reports_as_of_the_requested_turn(self):
        self.store.submit("Progress?")
        turn = self.store.claim().id
        self.store.notify(turn, "Work in progress.", "notice")
        self.store.complete(turn, "")
        self.store.submit("Anything else?")
        turn = self.store.claim().id
        self.store.append_reply_block(turn, "interim", "Still looking.")
        self.assertEqual([r["turn"] for r in self.check(4)], [1])
        self.store.append_reply_block(turn, "final", "Search finished.")
        self.store.complete(turn, "")
        self.assertEqual([r["turn"] for r in self.check(4)], [1, 3])
        self.assertEqual([r["turn"] for r in self.check(3)], [1])
        self.assertEqual(self.check(4)[-1]["text"], "Search finished.")

    def test_older_edits_exclusion_restoration_and_removed_outcome(self):
        self.ask("Newer?", "The new report.")
        self.check(3)
        for text, count in (("Revised report.", 2), ("Read the heritage diary.", 1), ("Restored.", 2)):
            with self.store._connect(write=True) as db:
                db.execute("UPDATE events SET text=? WHERE id=(SELECT outcome FROM batches WHERE id=1)", (text,))
            with patch.object(recall_catalog, "_prose", wraps=recall_catalog._prose) as split:
                rows = self.check(3)
                self.assertEqual(len(rows), count)
                self.assertLessEqual(split.call_count, 1)
        with self.store._connect(write=True) as db:
            db.execute("UPDATE batches SET outcome=NULL WHERE id=1")
            db.execute("DELETE FROM events WHERE id=?", (int(self.first[5:]),))
        self.assertEqual([r["turn"] for r in self.check(3, oldest=2)], [2])

    def test_mark_changes_and_stale_span_fingerprint(self):
        before = self.check(2)
        with history_records(self.state, self.thread, snapshot=True) as (history, _):
            for extra in ({}, {"offset": 4, "length": 5}):
                self.assertTrue(mark_passage(history, self.thread, {"ref": self.first, **extra}, "9999")["marked"])
        marked = self.check(2)
        self.assertTrue(marked[0]["is_report_chunk"])
        self.assertEqual(marked[1]["text"], "comet")
        with self.store._connect(write=True) as db:
            db.execute("UPDATE events SET text=replace(text,'comet','orbit') WHERE role='lantern'")
        self.assertEqual([r["kind"] for r in self.check(2)], ["report"])
        with self.store._connect(write=True) as db:
            db.execute("UPDATE events SET text=? WHERE role='lantern'", (before[0]["text"],))
        self.assertEqual(self.check(2), marked)
        with closing(sqlite3.connect(self.state / "history-selections" / "marks.sqlite")) as db, db:
            db.execute("DELETE FROM marks WHERE thread=?", (self.thread,))
        self.assertEqual(self.check(2), before)

    def test_late_archive_call_reassigned_by_review_link(self):
        self.ask("Later?", "Second report.")
        with self.store._connect(write=True) as db:
            db.execute("UPDATE batches SET finished_at=NULL")
        self.assertEqual(len(self.check(3)), 2)
        # Before a review link arrives the fallback timestamp places the call in turn 1.
        with self.log.open("ab") as log:
            log.write(call("late", "read_heritage", '{"filename":"book.pdf"}'))
        self.assertEqual([r["turn"] for r in self.check(3)], [2])
        self.link("late", 2)
        self.assertEqual([r["turn"] for r in self.check(3)], [1])

    def test_private_pdf_and_unknown_path_excluded_but_public_pdf_allowed(self):
        self.ask("Next?", "The next report.")
        self.ask("Finally?", "Last report.")
        self.assertEqual(len(self.check(4)), 3)
        for turn, args in enumerate(({"path": "/work/imports/paper.pdf"},
                                     {"path": "/private/Heritage/text.pdf"}, {}), 1):
            key = f"pdf-{turn}"
            self.link(key, turn)
            with self.log.open("ab") as log:
                log.write(call(key, "view_pdf_page", json.dumps(args)))
        self.assertEqual([r["turn"] for r in self.check(4)], [1])

    def test_missing_native_log_and_wrong_room_never_reuse_warm_data(self):
        initial = self.check(2)
        with self.assertRaisesRegex(ValueError, "bound private room"):
            recall_catalog.refresh(self.state, "other-room", 2, 1)
        with self.assertRaises(SemanticUnavailable):
            recall_catalog.refresh(self.state, self.thread, 2, 3)
        header = self.log.read_bytes()
        self.log.unlink()
        with self.assertRaisesRegex(SemanticUnavailable, "without tool history"):
            recall_catalog.refresh(self.state, self.thread, 2, 1)
        self.log.write_bytes(header)
        self.assertEqual(self.check(2), initial)
