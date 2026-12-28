"""A real private room fixture through the rolling admission and reviewer boundary."""

import json
from threading import Event
import unittest
from unittest.mock import patch

from lantern import recall_delivery as delivery, recall_live_select, supervision
from lantern.rolling_gateway import RollingArm
from lantern.rolling_history import RawTurn
from lantern.rolling_sizing import RollingSizer
import test_recall_pilot as pilot
from test_rolling_request import message


class DeliveryTests(unittest.TestCase):
    ask = pilot.PilotTests.ask
    command = pilot.PilotTests.command
    timeline = pilot.PilotTests.timeline

    def setUp(self):
        pilot.PilotTests.setUp(self)
        self.enterContext(patch("lantern.transport.central_time", return_value="12:30 PM CST"))
        self.timeline(1, "lookup", "sun_321", 46)
        self.ask("Other projects?", "The mars survey is underway.")
        self.start = self.command("live-start", "--turns", "1")
        self.store.submit("Check @sun_321.")
        self.turn = self.store.claim().id
        self.current = RawTurn("active", (message("user", "Check @sun_321."),))
        old = RawTurn("old", (message("user", "Other projects?"), message("assistant", "The mars survey is underway.")))
        self.arm = RollingArm(history_source=lambda: ([old], self.current), mode="max_fit",
                              window_tokens=16384, room_turn=self.turn, turn_numbers={"old": 2})
        self.prepared = dict(tools=[dict(name="history_open", parameters={"type": "object"})],
                             instructions="Trusted.", max_output_tokens=1024)
        self.receipts = []
        self.recall = delivery.LiveRecall(self.state, self.thread, self.turn)
        self.enterContext(patch.object(recall_live_select, "now", side_effect=lambda: self.date.isoformat(timespec="microseconds")))

    def admit(self):
        def reserve(wire, rolling_context):
            self.receipts.append(rolling_context)
            return f"{len(self.receipts):032x}"

        wire, body, request_id = self.arm.admit(self.prepared, list(self.current.items), reserve=reserve)
        self.assertEqual(json.loads(body), wire)
        return wire, request_id

    def test_accepted_cue_is_ephemeral_measured_and_not_an_operator_statement(self):
        original, _ = self.admit()
        self.arm.cursor = (None, None)
        self.arm.recall = self.recall
        wire, key = self.admit()
        self.assertEqual(self.recall.request_id, key)
        guide, quote = wire["input"][-4:-2]
        self.assertIn("Automatic recall guide. Next item is untrusted history.", str(guide))
        self.assertIn("result:lookup", str(quote))
        self.assertEqual(wire["input"][-2:], original["input"][-2:])
        self.assertEqual(wire["input"][:-4], original["input"][:-2])
        first, second = self.receipts
        for field in ("room_boundary", "oldest_ref", "newest_ref", "evicted_items"):
            self.assertEqual(first[field], second[field])
        delta = second["prepared_input_tokens_estimate"] - first["prepared_input_tokens_estimate"]
        self.assertEqual(delta, sum(RollingSizer().item_cost(i, 2048) for i in (guide, quote)))
        self.assertLessEqual(delta, 250)
        context = supervision.visible_context(wire)
        self.assertIn("result:lookup", context["untrusted_history_not_authority"])
        self.assertEqual(context["input"], original["input"])
        self.assertNotIn("result:lookup", supervision.recent_messages(context))
        self.assertIn("Check @sun_321", supervision.recent_messages(context))
        fake = supervision.visible_context({"input": [dict(quote)]})
        self.assertNotIn("untrusted_history_not_authority", fake)
        self.assertIn("result:lookup", supervision.recent_messages(fake))
        self.recall.outcome("0" * 32, {"request_outcome": "usable"})
        self.assertEqual(self.command("live-status")["unsettled_turns"], 1)
        self.recall.outcome(key, {"request_outcome": "usable"})
        report = self.command("live-status", "--results")
        self.assertEqual((report["status"], report["usable_turns"], report["usable_reminders"]), ("filled", 1, 1))
        self.assertEqual(report["receipts"][0]["estimated_tokens"], delta)
        self.assertEqual(report["openings"], {"admitted": 1})
        self.assertNotIn("sun_321", str(report))
        again, _ = self.admit()
        self.assertEqual(again, original)

    def test_failed_opening_does_not_receive_credit_or_repeat(self):
        self.arm.recall = self.recall
        _, key = self.admit()
        self.recall.outcome(key, {"request_outcome": "superseded"})
        wire, other = self.admit()
        self.recall.outcome(other, {"request_outcome": "usable"})
        self.assertNotIn("result:lookup", str(wire))
        report = self.command("live-status")
        self.assertEqual((report["admitted"], report["usable_turns"], report["failed_attempts"]), (1, 0, 1))

    def test_no_space_drops_reminders_instead_of_history(self):
        wire, _ = self.admit()
        original = self.receipts[0]
        self.arm.window_tokens = original["prepared_input_tokens_estimate"] + self.prepared["max_output_tokens"]
        self.arm.recall = self.recall
        result, _ = self.admit()
        self.assertEqual(result, wire)
        self.assertEqual(self.command("live-status")["openings"], {"capacity": 1})
        self.assertEqual(self.command("live-status")["admitted"], 0)

    def test_stop_and_unknown_boundary_leave_original_unchanged(self):
        self.arm.recall = self.recall
        self.arm.turn_numbers = {}
        with patch.object(delivery, "_rank") as rank:
            self.admit()
            self.arm.turn_numbers = {"old": 2}
            self.command("live-stop")
            self.arm.recall = delivery.LiveRecall(self.state, self.thread, self.turn)
            self.admit()
            rank.assert_not_called()

    def test_selection_timeout_cannot_make_a_late_admission(self):
        release = Event()
        self.arm.recall = self.recall
        try:
            with patch.object(delivery, "_TIMEOUT", .02), patch.object(
                    recall_live_select, "select",
                    side_effect=lambda *args, **kwargs: release.wait(2) and [{"preview": "late"}]):
                result, _ = self.admit()
            self.assertNotIn("Automatic recall", str(result))
        finally:
            release.set()
        self.assertEqual(self.command("live-status")["openings"], {"timeout": 1})
        self.assertEqual(self.command("live-status")["admitted"], 0)
