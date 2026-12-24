"""Temporary room and ledger only. Simulate paid calls by settling test receipts."""

import unittest
from unittest.mock import patch

from lantern import recall_live_trial as live, recall_meter as meter
from lantern.history_vectors import SemanticUnavailable
import test_recall_live_trial as fixture


THREAD = fixture.THREAD
PICKS = [dict(item, judge_reason="prior_work") for item in (fixture.ITEM, fixture.SECOND, fixture.LATER)]


class HostedTrialTests(unittest.TestCase):
    setUp = fixture.LiveTrialTests.setUp
    run_cli = fixture.LiveTrialTests.run_cli
    advance = fixture.LiveTrialTests.advance

    def embedding(self, size=100, **kwargs):
        return meter.spend(self.state, THREAD, "manual", "embedding", input_bytes=size, max_output=0, **kwargs)

    def denied(self, payment):
        with self.assertRaises(SemanticUnavailable), payment:
            self.fail("Blocked request dispatched")

    def days(self):
        return self.run_cli("live-status")["hosted"]["days"]

    def test_no_implicit_upgrade_or_extension_of_local_window(self):
        self.assertFalse(meter.enabled(self.state, THREAD))
        self.denied(self.embedding())
        self.assertFalse(self.ledger.exists())
        local = self.run_cli("live-start")
        self.assertEqual((local["turn_limit"], local["until_at"]), (20, "2026-12-22T05:10:20.000000+00:00"))
        self.assertNotIn("hosted", local)
        for args in (("--large",), ("--hours", "49"), ("--turns", "21")):
            with self.assertRaises(ValueError):
                self.run_cli("live-start", *args)
        self.assertFalse(meter.enabled(self.state, THREAD))
        self.denied(self.embedding())
        key = self.state, THREAD, self.advance()
        self.assertIsNone(live.active(*key, phase="encounter"))
        self.assertFalse(live.claim(*key, local["id"], PICKS, 200))
        self.assertFalse(live.claim(*key, local["id"], PICKS[:2], 251))
        self.assertTrue(live.claim(*key, local["id"], PICKS[:2], 250))
        self.run_cli("live-stop")
        hosted = self.run_cli("live-start", "--large")
        self.assertNotEqual(hosted["id"], local["id"])
        with self.assertRaises(ValueError):
            self.run_cli("live-start")
        self.assertNotIn("hosted", self.run_cli("live-status", "--trial", str(local["id"])))

    def test_large_defaults_bounds_expiration_and_foreign_room(self):
        for args in (("--turns", "0"), ("--turns", "10001"), ("--hours", "0"), ("--hours", "169"),
                     ("--plan-note", "notes/queue.md")):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.run_cli("live-start", "--large", *args)
        self.assertFalse(self.ledger.exists())
        cfg = self.run_cli("live-start", "--large")
        self.assertTrue(cfg["large"] and cfg["mid_turn"])
        self.assertEqual(cfg["turn_limit"], 10000)
        self.assertEqual(cfg["until_at"], "2026-12-27T05:10:20.000000+00:00")
        self.assertEqual(cfg["hosted"], {"daily_limit_usd": 1., "days": []})
        self.assertTrue(meter.enabled(self.state, THREAD))
        self.denied(meter.spend(self.state, "other", "index", "embedding", input_bytes=10, max_output=0))
        self.clock.return_value = "2026-12-27T05:10:19.999999+00:00"
        self.assertEqual(cfg, self.run_cli("live-start", "--large"))
        with self.embedding() as receipt:
            self.clock.return_value = cfg["until_at"]
            self.assertFalse(meter.enabled(self.state, THREAD))
            self.denied(self.embedding())
            receipt.usage(7, 0)
        self.assertEqual(self.run_cli("live-status")["status"], "expired")
        self.assertEqual(self.days()[0]["input_tokens"], 7)
        self.assertTrue(meter.idle())

    def test_three_judged_picks_share_token_and_turn_caps(self):
        cfg = self.run_cli("live-start", "--large", "--hours", "1", "--turns", "2")
        self.assertEqual(cfg["until_at"], "2026-12-20T06:10:20.000000+00:00")
        self.assertIsNone(live.active(self.state, THREAD, 1))
        key = self.state, THREAD, self.advance()
        trial_id = cfg["id"]
        self.assertFalse(live.claim(*key, trial_id, [fixture.ITEM], 100))
        self.assertFalse(live.claim(*key, trial_id, PICKS, 421))
        self.assertTrue(live.claim(*key, trial_id, PICKS[:2], 300))
        rest = live.active(*key, phase="encounter")
        self.assertEqual((rest["remaining_items"], rest["remaining_tokens"]), (1, 120))
        extra = dict(PICKS[-1], ref="room:4", fingerprint="d"*64)
        for items, tokens in ((PICKS[2:] + [extra], 120), (PICKS[2:], 121), (PICKS[:1], 120)):
            self.assertFalse(live.claim(*key, trial_id, items, tokens, phase="encounter"))
        self.assertTrue(live.claim(*key, trial_id, PICKS[2:], 120, phase="encounter"))
        self.assertEqual(self.run_cli("live-status")["admitted"], 1)
        self.assertTrue(meter.enabled(self.state, THREAD))
        key = self.state, THREAD, self.advance()
        self.assertTrue(live.claim(*key, trial_id, PICKS, 300))
        self.assertIsNone(live.active(*key, phase="encounter"))
        self.assertTrue(live.enabled(*key, trial_id))
        self.assertEqual(self.run_cli("live-start", "--large")["status"], "filled")
        self.assertFalse(meter.enabled(self.state, THREAD))
        self.denied(self.embedding())
        self.assertIsNone(live.active(self.state, THREAD, self.advance()))
        report = self.run_cli("live-status", "--results")
        self.assertEqual(report["receipts"][0]["items"][0]["judge_reason"], "prior_work")
        self.assertNotIn(fixture.ITEM["preview"], str(report))

    def test_utc_budget_includes_pending_calls_settles_and_survives_restarts(self):
        # Exactly enough for 100 UTF-8 bytes. A response bills just 25 tokens.
        with patch.object(meter, "_DAILY", 100 * 130):
            self.run_cli("live-start", "--large")
            with self.embedding(100) as receipt:
                self.assertFalse(meter.idle())
                self.denied(self.embedding(1))
                self.assertFalse(meter.idle())
                self.assertEqual(self.days()[0]["unpriced"], 1)
                receipt.usage(25, 0)
            self.assertTrue(meter.idle())
            self.assertEqual(self.days()[0]["charged_or_reserved_usd"], 25 * 130 / 1e9)
            self.run_cli("live-stop")
            self.denied(self.embedding(1))
            self.run_cli("live-start", "--large")
            self.denied(self.embedding(76))
            with self.embedding(75) as receipt:
                receipt.usage(75, 0)
            self.denied(self.embedding(1))
            self.clock.return_value = "2026-12-21T00:00:00.000000+00:00"
            with self.embedding(100) as receipt:
                receipt.usage(100, 0)
            self.assertEqual([(r["utc"], r["input_tokens"]) for r in self.days()],
                             [("2026-12-20", 75), ("2026-12-21", 100)])

    def test_unknown_failure_retains_full_allowance_known_failure_charges_observed_tokens(self):
        self.run_cli("live-start", "--large")
        with self.assertRaises(TimeoutError), self.embedding(100):
            raise TimeoutError("private error")
        with self.assertRaises(SemanticUnavailable), self.embedding(20) as receipt:
            receipt.usage(True, 0)
        with self.assertRaisesRegex(ValueError, "bad quote"):
            with meter.spend(self.state, THREAD, "automatic", "judge", input_bytes=700, max_output=768) as receipt:
                reserved = next(r for r in self.days() if r["kind"] == "judge")
                self.assertEqual(reserved["charged_or_reserved_usd"], ((700 + 4096)*125 + 768*500) / 1e9)
                receipt.usage(310, 42, reads=100, writes=10)
                raise ValueError("bad quote")
        days = {r["kind"]: r for r in self.days()}
        embedding, judge = days["embedding"], days["judge"]
        self.assertEqual((embedding["calls"], embedding["failed"], embedding["unpriced"]), (2, 2, 2))
        self.assertEqual(embedding["charged_or_reserved_usd"], 120 * 130 / 1e9)
        self.assertEqual((judge["calls"], judge["failed"], judge["unpriced"]), (1, 1, 0))
        self.assertEqual(judge["charged_or_reserved_usd"], (200*100 + 100*10 + 10*125 + 42*500) / 1e9)
        self.assertNotIn(b"private error", self.ledger.read_bytes())
        self.assertTrue(meter.idle())

    def test_reject_bad_request_parameters_and_expired_deadline_before_reservation(self):
        self.run_cli("live-start", "--large")
        self.denied(self.embedding(deadline=0.))
        for size in (0, True, 300001):
            self.denied(self.embedding(size))
        for purpose, kind, limit in (("private", "embedding", 0), ("index", "unknown", 0),
                                     ("automatic", "judge", -1), ("benchmark", "judge", 2049)):
            self.denied(meter.spend(self.state, THREAD, purpose, kind, input_bytes=50, max_output=limit))
        self.assertEqual(self.days(), [])
        self.assertTrue(meter.idle())
