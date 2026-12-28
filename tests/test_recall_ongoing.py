"""Exercise the operator switch and repeat receipts without any hosted calls."""

import unittest
from unittest.mock import patch

from lantern import recall_live_trial as live, recall_meter as meter
from lantern.history_vectors import SemanticUnavailable
import test_recall_live_trial as fixture


THREAD = fixture.THREAD
ITEM = dict(fixture.ITEM, judge_reason="finding")
SECOND = dict(fixture.SECOND, judge_reason="prior_work")
START = ("live-start", "--large", "--ongoing")


class OngoingTests(unittest.TestCase):
    setUp = fixture.LiveTrialTests.setUp
    run_cli = fixture.LiveTrialTests.run_cli
    advance = fixture.LiveTrialTests.advance

    def test_explicit_hosted_mode_only(self):
        for args in ((), ("--large", "--hours", "1"), ("--large", "--turns", "2"),
                     ("--large", "--plan-note", "notes/queue.md")):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.run_cli("live-start", "--ongoing", *args)
        self.assertFalse(self.ledger.exists())
        local = self.run_cli("live-start")
        with self.assertRaises(ValueError):
            self.run_cli(*START)
        self.assertEqual(self.run_cli("live-status"), local)
        self.assertFalse(meter.enabled(self.state, THREAD))

    def test_continue_existing_large_window_keeps_id_ledger_and_exclusions(self):
        bounded = self.run_cli("live-start", "--large", "--hours", "1", "--turns", "2")
        turn = self.advance()
        key = self.state, THREAD, turn, bounded["id"]
        self.assertTrue(live.claim(*key, [ITEM], 150))
        self.assertTrue(live.outcome(*key, "a"*32, True))
        with meter.spend(self.state, THREAD, "manual", "embedding", input_bytes=100, max_output=0) as cost:
            cost.usage(25, 0)
        self.clock.return_value = "2026-12-20T05:11:00.000000+00:00"
        before = self.run_cli("live-status", "--results")
        self.assertFalse(before["ongoing"])
        self.assertFalse(self.run_cli("live-start", "--large")["ongoing"])
        started = self.run_cli(*START)
        self.assertTrue(started["ongoing"])
        self.assertEqual(started["ongoing_since"], self.clock.return_value)
        self.assertIsNone(started["turn_limit"])
        self.assertIsNone(started["until_at"])
        with live._ledger(self.state, THREAD) as db:
            row = db.execute("SELECT until_at,turn_limit FROM windows").fetchone()
            self.assertEqual(tuple(row), (bounded["until_at"], 2))
        self.clock.return_value = "2027-02-01T00:00:00.000000+00:00"
        self.assertEqual(started, self.run_cli(*START))
        old = self.run_cli("live-status", "--results")
        for key in ("id", "started_at", "first_turn", "receipts", "hosted", "admitted"):
            self.assertEqual(old[key], before[key])
        self.assertTrue(meter.enabled(self.state, THREAD))
        with self.assertRaises(ValueError):
            self.run_cli("live-start", "--large")
        turn = self.advance()
        with patch.object(live, "_receipts", side_effect=AssertionError("full scan")):
            self.assertEqual(live.active(self.state, THREAD, turn)["recent_refs"], {"room:1"})
        self.assertTrue(live.claim(self.state, THREAD, turn, started["id"], [SECOND], 150))
        self.assertIsNotNone(live.active(self.state, THREAD, self.advance()))
        self.assertEqual(self.run_cli("live-stop")["status"], "stopped")
        self.assertIsNone(live.active(self.state, THREAD, self.advance()))
        self.assertFalse(meter.enabled(self.state, THREAD))
        self.assertFalse(self.run_cli("live-start", "--large")["ongoing"])

    def test_no_resurrection_of_expired_trials_and_no_cap_reset_on_restart(self):
        prior = self.run_cli("live-start", "--large")
        self.clock.return_value = prior["until_at"]
        self.assertFalse(meter.enabled(self.state, THREAD))
        self.assertEqual(self.run_cli(*START)["id"], prior["id"] + 1)
        self.assertEqual(self.run_cli("live-status", "--trial", str(prior["id"]))["status"], "expired")
        with live._ledger(self.state, THREAD) as db:
            # An old worker on rollback cannot honor an unbounded window.
            row = db.execute("SELECT until_at,turn_limit FROM windows ORDER BY id DESC LIMIT 1").fetchone()
            self.assertEqual(tuple(row), (self.clock.return_value, 0))
        with patch.object(meter, "_DAILY", 1300):
            with meter.spend(self.state, THREAD, "manual", "embedding", input_bytes=10, max_output=0) as cost:
                cost.usage(10, 0)
            self.run_cli("live-stop")
            self.run_cli(*START)
            with self.assertRaises(SemanticUnavailable):
                with meter.spend(self.state, THREAD, "index", "embedding", input_bytes=1, max_output=0):
                    self.fail("Daily cap bypassed")
            self.clock.return_value = "2027-01-01T00:00:00.000000+00:00"
            with meter.spend(self.state, THREAD, "index", "embedding", input_bytes=1, max_output=0) as cost:
                cost.usage(1, 0)

    def test_repeat_receipts_are_phase_specific_and_separate(self):
        started = self.run_cli(*START)
        key = self.state, THREAD, self.advance(), started["id"]
        self.assertTrue(live.claim(*key, [ITEM], 150, phase="encounter"))
        self.assertTrue(live.outcome(*key, "0"*32, True, phase="encounter"))
        before = self.run_cli("live-status", "--results")
        self.assertNotIn("repeat_requests", before)
        self.assertFalse(live.outcome(*key, "1"*32, True, repeat=True))
        self.assertTrue(live.outcome(*key, "1"*32, True, phase="encounter", repeat=True))
        self.assertFalse(live.outcome(*key, "1"*32, False, phase="encounter", repeat=True))
        self.assertTrue(live.outcome(*key, "2"*32, False, phase="encounter", repeat=True))
        after = self.run_cli("live-status", "--results")
        self.assertEqual((after.pop("repeat_requests"), after.pop("usable_repeats")), (2, 1))
        self.assertEqual(after, before)
        self.run_cli("live-stop")
        other = self.run_cli(*START)
        self.assertEqual((other["repeat_requests"], other["usable_repeats"]), (0, 0))
