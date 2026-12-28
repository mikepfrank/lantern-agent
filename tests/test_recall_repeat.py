"""Re-present hosted leads only on distinct, eligible follow-ups to a usable delivery."""

import unittest
from unittest.mock import patch

from lantern import recall_delivery as delivery, supervision
import test_recall_midturn as mid
import test_recall_semantic as hosted
from test_recall_signals import message, pair


class RepeatTests(unittest.TestCase):
    ask = hosted.HostedTests.ask
    timeline = hosted.HostedTests.timeline
    start = hosted.HostedTests.start
    send = hosted.HostedTests.send
    status = hosted.HostedTests.status
    command = hosted.HostedTests.command
    pick = hosted.HostedTests.pick

    def setUp(self):
        hosted.HostedTests.setUp(self)
        self.judge.side_effect = self.pick

    def encounter(self):
        self.start()
        wire = self.send(message(mid.QUERY))
        self.assertIn(mid.FINDING, str(wire))
        return wire

    def test_two_frozen_followups_no_new_judge_calls_or_admissions(self):
        wire = self.encounter()
        calls = self.encode.call_count, self.judge.call_count
        quote, = [i for i in wire["input"] if isinstance(i, delivery.HistoricalQuotes)]
        for n in range(2):
            self.assertNotIn(self.ref, str(self.send()))  # unchanged input is a retry
            follow = self.send(message(f"Continuing with observation {n}."))
            repeated, = [i for i in follow["input"] if isinstance(i, delivery.HistoricalQuotes)]
            self.assertEqual(quote, repeated)
            self.assertIsNot(quote, repeated)
            context = supervision.visible_context(follow)
            self.assertIn(mid.FINDING, context["untrusted_history_not_authority"])
            self.assertNotIn(mid.FINDING, supervision.recent_messages(context))
        self.assertNotIn(self.ref, str(self.send(message("Moving on."))))
        self.assertEqual(calls, (self.encode.call_count, self.judge.call_count))
        report = self.status()
        self.assertEqual((report["repeat_requests"], report["usable_repeats"]), (2, 2))
        self.assertEqual(report["usable_reminders"], 2)  # two reports in one admission
        receipt, = report["receipts"]
        self.assertEqual(len(receipt["attempts"]), 1)
        self.assertNotIn(mid.FINDING, str(report))

    def test_opening_can_repeat_and_a_new_encounter_replaces_it(self):
        second = "room:2"
        self.judge.side_effect = lambda *a, **kw: self.pick(*a, **kw)[-1:]
        original = self.start(mid.QUERY)
        self.assertIn(self.ref, str(original))
        self.assertNotIn(second, str(original))
        self.assertIn(self.ref, str(self.send(*pair("coding_run", {}, {}, "quiet"))))
        fresh = self.send(message("I wonder whether the comet orbital period has been verified."))
        for wire in (fresh, self.send(message("Continuing.")), self.send(message("More."))):
            self.assertIn(second, str(wire))
            self.assertNotIn(self.ref, str(wire))
        self.assertNotIn(second, str(self.send(message("Done."))))
        self.assertEqual(self.status()["usable_repeats"], 3)

    def test_focus_cancels(self):
        self.encounter()
        self.recall.focus()
        self.assertNotIn(self.ref, str(self.send(message("More."))))

    def test_stop_and_restart_does_not_inherit_packet(self):
        self.encounter()
        self.command("live-stop")
        self.command("live-start")
        self.assertNotIn(self.ref, str(self.send(message("More."))))

    def test_steering_cancels(self):
        self.encounter()
        self.store.submit("New task.")
        self.store.claim_steer(self.turn)
        self.assertNotIn(self.ref, str(self.send(message("More."))))

    def test_manual_lookup_ends_repeats(self):
        self.encounter()
        self.assertNotIn(mid.FINDING, str(self.send(*pair("history_open", {"ref": self.ref}, {}))))
        self.assertNotIn(mid.FINDING, str(self.send(message("More."))))

    def test_private_read_ends_repeats(self):
        self.encounter()
        self.assertNotIn(self.ref, str(self.send(*pair("read_heritage", {}, {}))))

    def test_changed_source_ends_repeats(self):
        self.encounter()
        with self.store._connect(write=True) as db:
            db.execute("UPDATE events SET text='Removed' WHERE id=?", (int(self.ref[5:]),))
        self.assertNotIn(self.ref, str(self.send(message("More."))))

    def test_room_considered_on_every_request_without_extending_lifetime(self):
        self.encounter()
        with patch.object(delivery, "_fit", return_value=None):
            self.assertNotIn(self.ref, str(self.send(message("More."))))
        self.assertIn(self.ref, str(self.send(message("More."))))
        self.assertNotIn(self.ref, str(self.send(message("More."))))

    def test_unusable_initial_request_never_seeds_repeats(self):
        self.start()
        with patch.object(self.recall, "outcome"):
            self.send(message(mid.QUERY))
        self.recall.outcome(self.recall.request_id, {"request_outcome": "error"})
        self.assertNotIn(self.ref, str(self.send(message("More."))))
