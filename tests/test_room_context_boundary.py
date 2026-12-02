from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from lantern.chat_store import ChatStore
from lantern.room_context_boundary import read_boundary, record_boundary, restore_boundary
from lantern.rolling_turn_numbers import room_turn_numbers


class RoomContextBoundaryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.room = ChatStore(self.state)
        self.first_input = self.room.submit("Opening input.")
        self.room.submit("Additional input for the same turn.")
        self.first = self.room.claim().id
        self.room.bind_thread(self.first, "our-room")
        self.room.submit("Steering input.")
        self.room.claim_steer(self.first)
        self.room.complete(self.first, "Reply.")
        self.room.initialize_heartbeat(60)
        heartbeat = self.room.claim()
        self.second = heartbeat.id
        self.wake_input = heartbeat.messages[0].id
        self.assertEqual(heartbeat.messages[0].role, "system")

    def test_tracks_committed_admission_for_the_speaker_without_adding_events(self):
        events = self.room.events()
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("ATTACH DATABASE ? AS room_chat", (str(self.room.path),))
            self.assertIsNone(read_boundary(self.room.path))
            with db:
                record_boundary(db, thread="our-room", turn=self.first, record=3)
            initial = {"turn": self.first, "record": 3, "event_id": self.first_input}
            self.assertEqual(read_boundary(self.room.path), initial)
            with db:
                record_boundary(db, thread="another-room", turn=self.second, record=1)
            self.assertEqual(read_boundary(self.room.path), initial)
            record_boundary(db, thread="our-room", turn=self.second, record=1)
            db.rollback()
            self.assertEqual(read_boundary(self.room.path), initial)
            with db:
                record_boundary(db, thread="our-room", turn=self.second, record=1)
            self.assertEqual(read_boundary(self.room.path),
                             {"turn": self.second, "record": 1, "event_id": self.wake_input})
            with db:
                record_boundary(db, thread="our-room", turn=None, record=None)
            self.assertIsNone(read_boundary(self.room.path))
        self.assertEqual(self.room.events(), events)

    def test_upgrade_backfills_latest_visible_receipt_once_and_clears_on_other_context(self):
        with closing(sqlite3.connect(self.state / "usage.sqlite")) as ledger:
            ledger.executescript("""
                CREATE TABLE request_details(id,thread,batch_id);
                CREATE TABLE request_context(request_id,mode,oldest_ref,newest_ref);
                INSERT INTO request_details VALUES('old','our-room',1),('latest','our-room',2),
                    ('irrelevant','another-room',3),('no-room-turn','our-room',NULL);
                INSERT INTO request_context VALUES('old','batched','first/1','first/2'),
                    ('latest','max_fit','first/3','second/2');
            """)
            with patch("lantern.rolling_turn_numbers.room_turn_numbers", wraps=room_turn_numbers) as lookup:
                restore_boundary(self.state)
                self.assertEqual(read_boundary(self.room.path),
                                 {"turn": self.first, "record": 3, "event_id": self.first_input})
                restore_boundary(self.state)
                self.assertEqual(lookup.call_count, 1)
                with ledger:
                    ledger.execute("INSERT INTO request_details VALUES('ordinary','our-room',3)")
                restore_boundary(self.state)
                self.assertIsNone(read_boundary(self.room.path))
                with ledger:
                    ledger.execute("INSERT INTO request_details VALUES('unknown','our-room',4)")
                    ledger.execute("INSERT INTO request_context VALUES('unknown','batched','missing/2','latest/1')")
                restore_boundary(self.state)
                self.assertIsNone(read_boundary(self.room.path))
                self.assertEqual(lookup.call_count, 2)
