from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from lantern.rolling_notice import latest_batch_scroll


class BatchScrollNoticeTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.room = root / "usage.sqlite"
        self.cursor = root / "trial" / "rolling-cursors.sqlite"
        self.shadow = self.cursor.parent / "batched" / "usage.sqlite"

    def ledger(self, path, *, legacy=False):
        path.parent.mkdir(parents=True, exist_ok=True)
        db = self.enterContext(closing(sqlite3.connect(path, isolation_level=None)))
        db.execute("CREATE TABLE request_details (id TEXT PRIMARY KEY, thread TEXT, batch_id INTEGER)")
        db.execute("""CREATE TABLE request_context (request_id TEXT PRIMARY KEY, trial_scope TEXT,
                   mode TEXT,batch_size INTEGER,oldest_ref TEXT,evicted_items INTEGER)""")
        if not legacy:
            db.execute("ALTER TABLE request_context ADD COLUMN rolling_refill INTEGER")
        return db

    @staticmethod
    def add(db, receipt, turn, oldest, records, *, scope="a", thread="room", batch=4, mode="batched", refill=False):
        db.execute("INSERT INTO request_details VALUES(?,?,?)", (receipt, thread, turn))
        db.execute("""INSERT INTO request_context(request_id,trial_scope,mode,batch_size,oldest_ref,evicted_items)
                   VALUES(?,?,?,?,?,?)""", (receipt, scope, mode, batch, oldest, records))
        if refill:
            db.execute("UPDATE request_context SET rolling_refill=1 WHERE request_id=?", (receipt,))

    def latest(self):
        return latest_batch_scroll(self.room, self.cursor, "room", 4, "a")

    def test_empty_or_pretrial_history_does_not_create_databases(self):
        self.assertIsNone(self.latest())
        self.assertFalse(self.room.exists())
        self.assertFalse(self.cursor.parent.exists())
        with closing(sqlite3.connect(self.room)) as db:
            db.execute("CREATE TABLE request_context (request_id TEXT PRIMARY KEY)")
        self.assertIsNone(self.latest())
        self.assertFalse(self.shadow.exists())

    def test_scroll_survives_speaker_switch_refill_and_unrelated_trials(self):
        room = self.ledger(self.room, legacy=True)
        shadow = self.ledger(self.shadow)
        self.add(room, "first", 10, "a/1", None)
        self.add(room, "ordinary", 10, "a/1", 0)
        self.assertIsNone(self.latest())
        self.add(shadow, "s", 11, "b/1", 15)
        self.add(room, "refill", 12, "aa/2", 0)
        self.assertEqual(self.latest(), {"turn": 11, "from_ref": "a/1", "to_ref": "b/1", "records": 15})
        self.add(shadow, "s2", 13, "c/1", 22)
        self.add(shadow, "s3", 13, "d/1", 11)
        self.add(room, "other_scope", 15, "x/1", 45, scope="b")
        self.add(shadow, "other_batch", 16, "x/1", 45, batch=3)
        self.add(shadow, "other_thread", 16, "x/1", 45, thread="other")
        self.add(shadow, "other_mode", 17, "x/1", 45, mode="max_fit")
        self.add(shadow, "marked_refill", 18, "d/2", 1, refill=True)
        self.assertEqual(self.latest(), {"turn": 13, "from_ref": "c/1", "to_ref": "d/1", "records": 11})

    def test_legacy_refill_receipt_excluded_from_scroll_but_usable_as_its_predecessor(self):
        room = self.ledger(self.room, legacy=True)
        self.add(room, "scroll", 12, "b/1", 7)
        self.add(room, "legacy-refill", 13, "b/3", 2)
        self.cursor.parent.mkdir()
        with closing(sqlite3.connect(self.cursor, isolation_level=None)) as db:
            db.execute("CREATE TABLE refills (thread,scope,policy,batch,receipt_id)")
            db.execute("INSERT INTO refills VALUES('room','a','batched',4,'legacy-refill')")
        self.assertEqual(self.latest(), {"turn": 12, "from_ref": None, "to_ref": "b/1", "records": 7})
        self.add(room, "later", 14, "c/1", 9)
        self.assertEqual(self.latest(), {"turn": 14, "from_ref": "b/3", "to_ref": "c/1", "records": 9})


if __name__ == "__main__":
    unittest.main()
