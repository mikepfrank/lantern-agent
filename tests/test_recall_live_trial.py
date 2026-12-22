"""The live pilot has an independent stop switch and a conservative admission cap."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch

from lantern import recall_live_trial as live


THREAD = "private-room"
ITEM = {"ref": "room:1", "fingerprint": "a"*64, "reason": "milestone",
        "kind": "report", "preview": "A private note.", "turn": 1, "phase": "opening"}


class LiveTrialTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory()))
        self.chat = self.state / "chat.sqlite"
        self.ledger = self.state / "recall" / "live-v1.sqlite"
        with closing(sqlite3.connect(self.chat)) as db, db:
            db.execute("CREATE TABLE room(id INTEGER PRIMARY KEY,thread_id TEXT)")
            db.execute("INSERT INTO room VALUES(1,?)", (THREAD,))
            db.execute("CREATE TABLE batches(id INTEGER PRIMARY KEY, status TEXT)")
            db.execute("CREATE TABLE inbox(batch_id INTEGER, steered INTEGER NOT NULL)")
            db.execute("INSERT INTO batches VALUES(1,'active')")
        self.parser = argparse.ArgumentParser()
        live.add_commands(self.parser.add_subparsers(dest="operation", required=True))
        self.clock = self.enterContext(patch.object(live, "now", return_value="2026-12-20T05:10:20.000000+00:00"))

    def run_cli(self, *args):
        return live.run(self.state, THREAD, self.parser.parse_args(args))

    def advance(self):
        with closing(sqlite3.connect(self.chat)) as db, db:
            db.execute("UPDATE batches SET status='complete'")
            return db.execute("INSERT INTO batches(status) VALUES('active')").lastrowid

    def test_disabled_paths_leave_no_files(self):
        self.assertIsNone(live.active(self.state, THREAD, 1))
        self.assertFalse(live.claim(self.state, THREAD, 1, 1, [ITEM], 50))
        self.assertFalse(live.outcome(self.state, THREAD, 1, 1, "1"*32, True))
        self.assertEqual(self.run_cli("live-stop"), {"status": "inactive"})
        self.assertEqual(self.run_cli("live-status"), {"status": "inactive"})
        self.assertFalse(self.ledger.parent.exists())

    def test_limits_start_on_next_active_turn_repeat_does_not_extend(self):
        cfg = self.run_cli("live-start", "--hours", "1", "--turns", "2", "--plan-note", "notes/queue.md")
        self.assertEqual(cfg["until_at"], "2026-12-20T06:10:20.000000+00:00")
        self.assertEqual(cfg["first_turn"], 2)
        self.assertIsNone(live.active(self.state, THREAD, 1))
        self.assertIsNone(live.active(self.state, THREAD, 2))
        self.advance()
        self.clock.return_value = "2026-12-20T06:09:00.000000+00:00"
        self.assertEqual(cfg, self.run_cli("live-start"))
        active = live.active(self.state, THREAD, 2)
        self.assertEqual(active["plan_notes"], ["notes/queue.md"])
        self.assertEqual(active["recent"], set())
        self.assertIsNone(live.active(self.state, "other", 2))
        self.assertFalse(live.claim(self.state, "other", 2, 1, [ITEM], 20))
        self.assertFalse(live.claim(self.state, THREAD, 2, 2, [ITEM], 20))
        self.clock.return_value = cfg["until_at"]
        self.assertIsNone(live.active(self.state, THREAD, 2))
        self.assertFalse(live.claim(self.state, THREAD, 2, 1, [ITEM], 20))
        self.assertEqual(self.run_cli("live-status")["status"], "expired")
        self.assertEqual(self.run_cli("live-start")["id"], 2)
        self.assertEqual(self.run_cli("live-status", "--trial", "1")["admitted"], 0)
        with self.assertRaises(ValueError):
            self.run_cli("live-status", "--trial", "3")

    def test_racing_admissions_only_one_wins_and_filled_trial_preserves_retry(self):
        self.run_cli("live-start", "--turns", "1")
        self.advance()
        barrier = Barrier(4)

        def claim(_):
            barrier.wait(timeout=5)
            return live.claim(self.state, THREAD, 2, 1, [ITEM], 50)

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sum(pool.map(claim, range(4))), 1)
        self.assertIsNone(live.active(self.state, THREAD, 2))
        self.assertTrue(live.enabled(self.state, THREAD, 2, 1))
        self.assertFalse(live.claim(self.state, THREAD, 2, 1, [ITEM], 50))
        self.assertEqual(self.run_cli("live-start")["status"], "filled")
        self.assertEqual(self.run_cli("live-status")["unsettled_turns"], 1)
        self.advance()
        self.assertFalse(live.enabled(self.state, THREAD, 2, 1))
        self.assertIsNone(live.active(self.state, THREAD, 3))
        self.assertFalse(live.claim(self.state, THREAD, 3, 1, [ITEM], 50))

    def test_stop_blocks_new_claims_and_retries_but_permits_final_settlement(self):
        self.run_cli("live-start")
        self.advance()
        self.assertTrue(live.claim(self.state, THREAD, 2, 1, [ITEM], 50))
        self.assertTrue(live.outcome(self.state, THREAD, 2, 1, "a"*32, False))
        self.assertFalse(live.outcome(self.state, THREAD, 2, 1, "a"*32, True))
        self.assertFalse(live.outcome(self.state, THREAD, 2, 2, "b"*32, True))
        self.assertEqual(self.run_cli("live-status")["usable_turns"], 0)
        self.assertTrue(live.enabled(self.state, THREAD, 2, 1))
        self.assertEqual(self.run_cli("live-stop")["status"], "stopped")
        self.assertFalse(live.enabled(self.state, THREAD, 2, 1))
        self.assertTrue(live.outcome(self.state, THREAD, 2, 1, "b"*32, True))
        self.advance()
        self.assertFalse(live.claim(self.state, THREAD, 3, 1, [ITEM], 50))
        totals = self.run_cli("live-status", "--results")
        self.assertEqual((totals["usable_turns"], totals["usable_reminders"], totals["failed_attempts"]), (1, 1, 1))
        self.assertEqual(len(totals["receipts"][0]["attempts"]), 2)
        self.assertEqual(self.run_cli("live-start")["first_turn"], 4)

    def test_steering_between_selection_and_admission_or_retry_vetoes_delivery(self):
        self.run_cli("live-start")
        self.advance()
        self.assertIsNotNone(live.active(self.state, THREAD, 2))
        with closing(sqlite3.connect(self.chat)) as db, db:
            db.execute("INSERT INTO inbox VALUES(2,1)")
        self.assertIsNone(live.active(self.state, THREAD, 2))
        self.assertFalse(live.claim(self.state, THREAD, 2, 1, [ITEM], 50))
        self.advance()
        with closing(sqlite3.connect(self.chat)) as db, db:
            db.execute("INSERT INTO inbox VALUES(3,0)")
        self.assertTrue(live.claim(self.state, THREAD, 3, 1, [ITEM], 50))
        with closing(sqlite3.connect(self.chat)) as db, db:
            db.execute("INSERT INTO inbox VALUES(3,1)")
        self.assertFalse(live.enabled(self.state, THREAD, 3, 1))

    def test_last_three_usable_turns_skip_failed_and_unsettled(self):
        self.run_cli("live-start")
        for i, name in enumerate("abcdef"):
            turn = self.advance()
            self.assertTrue(live.claim(self.state, THREAD, turn, 1, [dict(ITEM, fingerprint=name*64)], 100))
            if name != "e":
                self.assertTrue(live.outcome(self.state, THREAD, turn, 1, name*32, name != "c"))
        self.advance()
        self.assertEqual(live.active(self.state, THREAD, 8)["recent"], {x*64 for x in "bdf"})

    def test_bound_before_ledger_access_and_receipts_are_metadata_only(self):
        self.ledger.parent.mkdir(mode=0o700)
        silent = self.ledger.parent / "pilot-v1.sqlite"
        silent.write_bytes(b"untouched")
        self.run_cli("live-start")
        self.advance()
        before = self.chat.read_bytes()
        item = dict(ITEM, secret="A private note.", related_ref="A private note.",
                    reason="A private note.", phase="A private note.", turn="A private note.")
        self.assertTrue(live.claim(self.state, THREAD, 2, 1, [item], 100))
        self.assertFalse(live.outcome(self.state, THREAD, 2, 1, "A private note.", True))
        report = self.run_cli("live-status", "--results")
        self.assertNotIn("private note", json.dumps(report))
        self.assertNotIn(b"private note", self.ledger.read_bytes())
        self.assertEqual(before, self.chat.read_bytes())
        self.assertEqual(silent.read_bytes(), b"untouched")
        with closing(sqlite3.connect(self.chat)) as db, db:
            db.execute("UPDATE room SET thread_id='new-room'")
        self.assertFalse(live.enabled(self.state, THREAD, 2, 1))
        self.assertFalse(live.outcome(self.state, THREAD, 2, 1, "c"*32, True))
        with self.assertRaises(ValueError):
            self.run_cli("live-status", "--results")

    def test_invalid_bounds_and_notes(self):
        for param, value in [("--hours", "0"), ("--turns", "21"), ("--hours", "49"), ("--turns", "0"),
                             ("--plan-note", "notes/../a.md"), ("--plan-note", "notes/heritage-log.md")]:
            with self.assertRaises(ValueError):
                self.run_cli("live-start", param, value)
        self.assertFalse(self.ledger.exists())
        self.run_cli("live-start")
        self.advance()
        for count, tokens in [(0, 1), (4, 1), (1, 251), (1, 0), (1, True)]:
            self.assertFalse(live.claim(self.state, THREAD, 2, 1, [ITEM]*count, tokens))
        for key in ("ref", "fingerprint"):
            self.assertFalse(live.claim(self.state, THREAD, 2, 1, [dict(ITEM, **{key: "bad"})], 100))
        self.assertEqual(self.run_cli("live-status")["admitted"], 0)
