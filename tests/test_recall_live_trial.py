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
SECOND = dict(ITEM, ref="room:2", fingerprint="b"*64)
LATER = dict(ITEM, ref="room:3", fingerprint="c"*64, phase="encounter")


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

    def test_only_fixed_diagnostic_codes_attached_to_each_check(self):
        self.run_cli("live-start", "--mid-turn")
        key = self.state, THREAD, self.advance(), 1
        live.record_opening(*key, "quiet", 20, diagnostics={"visible_work", "private query"})
        live.record_opening(*key, "quiet", 20, diagnostics={"stale"})
        live.record_encounter(*key, "quiet", 30, diagnostics={"unknown", "recent"})
        live.record_encounter(*key, "quiet", 32, diagnostics={"manual_lookup"})
        report = self.run_cli("live-status", "--results")
        self.assertEqual(report["diagnostics"], {"visible_work": 1, "recent": 1, "manual_lookup": 1})
        self.assertEqual(report["timings"][0]["diagnostics"], ["visible_work"])
        self.assertEqual([r["diagnostics"] for r in report["encounter_timings"]], [["recent"], ["manual_lookup"]])
        self.assertNotIn("private query", str(report))
        self.assertNotIn(b"private query", self.ledger.read_bytes())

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

    def test_existing_v1_window_remains_opening_only_and_read_only_until_start(self):
        self.ledger.parent.mkdir(mode=0o700)
        with closing(sqlite3.connect(self.ledger)) as db, db:
            db.executescript("""
                CREATE TABLE windows(id INTEGER PRIMARY KEY,thread,started_at,until_at,first_turn,turn_limit,
                                     notes,stopped_at);
                CREATE TABLE admissions(thread,turn,trial,at,items,estimated_tokens,PRIMARY KEY(thread,turn));
                CREATE TABLE attempts(request PRIMARY KEY,trial,turn,at,usable);
                CREATE TABLE openings(trial,turn,result,elapsed_ms,PRIMARY KEY(trial,turn));
            """)
            db.execute("INSERT INTO windows VALUES(1,?,?,?,2,5,'[]',NULL)",
                       (THREAD, self.clock.return_value, "2026-12-21T05:10:20.000000+00:00"))
        self.ledger.chmod(0o600)
        turn = self.advance()
        before = self.ledger.read_bytes()
        self.assertFalse(self.run_cli("live-status")["mid_turn"])
        self.assertFalse(live.active(self.state, THREAD, turn)["mid_turn"])
        self.assertIsNone(live.active(self.state, THREAD, turn, phase="encounter"))
        self.assertEqual(before, self.ledger.read_bytes())
        self.assertTrue(live.claim(self.state, THREAD, turn, 1, [ITEM], 95))
        self.assertTrue(live.outcome(self.state, THREAD, turn, 1, "a"*32, True))
        prior = self.run_cli("live-status", "--results")
        self.assertFalse(self.run_cli("live-start", "--mid-turn")["mid_turn"])
        self.assertFalse(live.claim(self.state, THREAD, turn, 1, [LATER], 90, phase="encounter"))
        self.assertEqual(self.run_cli("live-status", "--results"), prior)
        self.run_cli("live-stop")
        new = self.run_cli("live-start", "--mid-turn")
        self.assertEqual((new["id"], new["first_turn"], new["mid_turn"]), (2, 3, True))
        self.assertEqual(self.run_cli("live-status", "--trial", "1", "--results")["receipts"],
                         prior["receipts"])

    def test_both_phases_share_one_turn_and_framed_token_cap(self):
        self.run_cli("live-start", "--turns", "1", "--mid-turn")
        turn = self.advance()
        key = self.state, THREAD, turn
        self.assertTrue(live.active(*key)["mid_turn"])
        self.assertFalse(live.claim(*key, 1, [ITEM, SECOND, LATER], 190))
        self.assertFalse(live.claim(*key, 1, [ITEM, ITEM], 180))
        self.assertTrue(live.claim(*key, 1, [ITEM, SECOND], 160))
        self.assertIsNone(live.active(*key))
        window = live.active(*key, phase="encounter")
        self.assertEqual(window["seen_refs"], {"room:1", "room:2"})
        self.assertEqual(window["recent"], {"a"*64, "b"*64})
        self.assertEqual(window["remaining_tokens"], 90)
        self.assertFalse(live.enabled(*key, 1, phase="encounter"))
        self.assertFalse(live.outcome(*key, 1, "b"*32, True, phase="encounter"))
        for items, tokens in (([LATER], 91), ([LATER, SECOND], 90),
                              ([dict(LATER, ref=ITEM["ref"])], 90),
                              ([dict(LATER, fingerprint=SECOND["fingerprint"])], 90)):
            self.assertFalse(live.claim(*key, 1, items, tokens, phase="encounter"))
        self.assertTrue(live.claim(*key, 1, [LATER], 90, phase="encounter", position=9))
        self.assertTrue(live.enabled(*key, 1, phase="encounter"))
        self.assertFalse(live.claim(*key, 1, [LATER], 1, phase="encounter"))
        self.assertIsNone(live.active(*key, phase="encounter"))
        self.assertTrue(live.outcome(*key, 1, "a"*32, True))
        self.assertFalse(live.outcome(*key, 1, "a"*32, True, phase="encounter"))
        self.assertEqual(self.run_cli("live-status")["unsettled_turns"], 1)
        self.assertTrue(live.outcome(*key, 1, "b"*32, True, phase="encounter"))
        self.assertFalse(live.outcome(*key, 1, "b"*32, False))
        status = self.run_cli("live-status", "--results")
        self.assertEqual((status["status"], status["admitted"], status["usable_turns"],
                          status["usable_reminders"]), ("filled", 1, 1, 3))
        self.assertEqual([(r["phase"], r["position"], r["estimated_tokens"], r["attempts"][0]["request"])
                          for r in status["receipts"]],
                         [("opening", None, 160, "a"*32), ("encounter", 9, 90, "b"*32)])
        self.assertIsNone(live.active(self.state, THREAD, self.advance(), phase="encounter"))

    def test_encounter_alone_counts_one_turn_and_owns_one_request(self):
        self.run_cli("live-start", "--mid-turn", "--turns", "1")
        key = self.state, THREAD, self.advance()
        self.assertEqual(live.active(*key, phase="encounter")["remaining_tokens"], 250)
        barrier = Barrier(4)

        def claim(_):
            barrier.wait(timeout=5)
            return live.claim(*key, 1, [LATER], 125, phase="encounter")

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sum(pool.map(claim, range(4))), 1)
        self.assertFalse(live.claim(*key, 1, [ITEM], 100))
        self.assertFalse(live.enabled(*key, 1))
        self.assertFalse(live.outcome(*key, 1, "c"*32, True))
        self.run_cli("live-stop")
        self.assertFalse(live.enabled(*key, 1, phase="encounter"))
        self.assertTrue(live.outcome(*key, 1, "c"*32, True, phase="encounter"))
        status = self.run_cli("live-status", "--results")
        self.assertEqual((status["admitted"], status["usable_turns"], status["usable_reminders"]), (1, 1, 1))
        receipt, = status["receipts"]
        self.assertEqual(receipt["phase"], "encounter")
        self.assertEqual(receipt["attempts"][0]["request"], "c"*32)

    def test_cooldown_uses_only_successful_phases_across_three_distinct_turns(self):
        self.run_cli("live-start", "--mid-turn")
        for n in range(4):
            key = self.state, THREAD, self.advance()
            opened = dict(ITEM, fingerprint=f"{n * 2:064x}", ref=f"room:{10 + n*2}")
            later = dict(LATER, fingerprint=f"{n * 2 + 1:064x}", ref=f"room:{11 + n*2}")
            self.assertTrue(live.claim(*key, 1, [opened], 90))
            self.assertTrue(live.claim(*key, 1, [later], 100, phase="encounter"))
            self.assertTrue(live.outcome(*key, 1, f"{n * 2:032x}", n != 2))
            self.assertTrue(live.outcome(*key, 1, f"{n * 2 + 1:032x}", n != 3, phase="encounter"))
        check = live.active(self.state, THREAD, self.advance(), phase="encounter")
        self.assertEqual(check["recent"], {f"{x:064x}" for x in (2, 3, 5, 6)})
        self.assertEqual(check["recent_refs"], {f"room:{10+x}" for x in (2, 3, 5, 6)})
        totals = self.run_cli("live-status")
        self.assertEqual((totals["usable_turns"], totals["usable_reminders"], totals["failed_attempts"]), (4, 6, 2))

    def test_encounter_rechecks_steering_expiry_stop_and_limits(self):
        window = self.run_cli("live-start", "--mid-turn")
        for reason in ("capacity", "steering", "stop", "expiry"):
            key = self.state, THREAD, self.advance()
            self.assertTrue(live.claim(*key, window["id"], [ITEM], 250 if reason == "capacity" else 110))
            if reason != "capacity":
                self.assertIsNotNone(live.active(*key, phase="encounter"))
            if reason == "steering":
                with closing(sqlite3.connect(self.chat)) as db, db:
                    db.execute("INSERT INTO inbox VALUES(?,1)", (key[-1],))
            elif reason == "stop":
                self.run_cli("live-stop")
            elif reason == "expiry":
                self.clock.return_value = window["until_at"]
            self.assertIsNone(live.active(*key, phase="encounter"))
            self.assertFalse(live.claim(*key, window["id"], [LATER], 1, phase="encounter"))
            if reason == "stop":
                window = self.run_cli("live-start", "--mid-turn")

    def test_encounter_records_allow_only_bounded_metadata(self):
        self.run_cli("live-start", "--mid-turn")
        key = self.state, THREAD, self.advance()
        secret = "A private note."
        for position in (0, -1, 2**64, False, secret):
            self.assertFalse(live.claim(*key, 1, [LATER], 80, phase="encounter", position=position))
            live.record_encounter(*key, 1, "quiet", 10, position=position)
        live.record_encounter(*key, 1, "error", secret)
        live.record_encounter(*key, 1, secret, 1)
        live.record_encounter(*key, 1, "quiet", 7, position=3)
        live.record_encounter(*key, 1, "focus", 1, position=8)
        item = dict(LATER, after=secret, signal="thought", pointer_only=True)
        self.assertTrue(live.claim(*key, 1, [item], 100, phase="encounter", position=9))
        report = self.run_cli("live-status", "--results")
        saved = report["receipts"][0]["items"][0]
        self.assertEqual((saved["signal"], saved["pointer_only"]), ("thought", True))
        self.assertEqual(report["encounters"], {"quiet": 1, "focus": 1})
        self.assertEqual([r["position"] for r in report["encounter_timings"]], [3, 8])
        self.assertNotIn(secret, json.dumps(report))
        self.assertNotIn(secret.encode(), self.ledger.read_bytes())
