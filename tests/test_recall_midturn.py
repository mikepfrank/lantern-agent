"""End-to-end automatic reminders on real rolling continuations in an isolated room."""

import json
import unittest
from threading import Event
from unittest.mock import patch

from lantern import recall_delivery as delivery, recall_live_select, supervision
from lantern.rolling_gateway import RollingArm
from lantern.rolling_history import RawTurn
from lantern.x_room import XTurnContent
import test_recall_pilot as pilot
from test_recall_signals import message, pair, page, URL


FINDING = "I verified two proofs for the Green–Tao theorem in the archive of results."
QUERY = "I wonder if the Green-Tao theorem has ever been verified."
HEARTBEAT = recall_live_select._HEARTBEAT


class MidTurnTests(unittest.TestCase):
    ask = pilot.PilotTests.ask
    command = pilot.PilotTests.command
    timeline = pilot.PilotTests.timeline

    def setUp(self):
        pilot.PilotTests.setUp(self)
        self.enterContext(patch.object(recall_live_select, "now",
                                       side_effect=lambda: self.date.isoformat(timespec="microseconds")))
        self.timeline(1, "lookup", "sun_321", 46)
        self.ref = self.ask("Any math news?", FINDING)
        self.ask("Anything else?", "I observed Mars today.")
        self.requests = []

    def start(self, prompt=HEARTBEAT, *, mid=True, oldest=3, approval=None, resident=None):
        self.command("live-start", "--turns", "1", *(["--mid-turn"] if mid else []))
        if prompt == HEARTBEAT or approval:
            with self.store._connect(write=True) as db:
                event = self.store._append(db, "system", prompt)
                if approval:
                    db.execute("INSERT INTO import_approval_events VALUES(?,?,42,'once')", (event, approval))
                db.execute("INSERT INTO inbox(event_id) VALUES(?)", (event,))
        else:
            self.store.submit(prompt)
        batch = self.store.claim()
        self.turn = batch.id
        self.active = [{"role": "user", "content": prompt}]
        old = RawTurn("old", ({"role": "user", "content": "Anything else?"}, message("I observed Mars today.")))
        self.arm = RollingArm(history_source=lambda: ([old], RawTurn("current", tuple(self.active))),
                              mode="max_fit", window_tokens=16384, room_turn=self.turn, turn_numbers={"old": oldest})
        self.recall = self.arm.recall = delivery.LiveRecall(self.state, self.thread, self.turn, resident=resident,
                                                            approval=batch.import_approval)
        self.assertEqual(self.recall.offers_focus(), mid and (not approval or self.status().get("large", False)))
        return self.send()

    def send(self, *items, expand=None):
        self.active.extend(items)
        tools = [dict(name=name, parameters={"type": "object"}) for name in
                 ("web_search", "read_web_page", "history_open", "x_read_post", "read_heritage",
                  "message_operator", "import_file", "coding_run")]

        def reserve(wire, rolling_context):
            self.requests.append(rolling_context)
            return f"{len(self.requests):032x}"

        wire, body, request = self.arm.admit(
            dict(tools=tools, instructions="Trusted", max_output_tokens=1024),
            list(self.active), reserve=reserve, x_expand=expand)
        self.assertEqual(json.loads(body), wire)
        self.recall.outcome(request, {"request_outcome": "usable"})
        return wire

    def status(self):
        return self.command("live-status", "--results")

    def test_legacy_trial_does_not_check_approval_wakes(self):
        self.start("File approved.", approval="file")
        self.assertNotIn("untrusted_history", str(self.send(message(QUERY))))
        self.assertFalse(self.status()["receipts"])

    def test_heartbeat_intermediate_question_triggers_once_on_next_request(self):
        with patch.object(recall_live_select, "history_records", wraps=recall_live_select.history_records) as snapshot:
            self.assertNotIn(self.ref, str(self.start()))
            self.send(message("I wonder about an unrelated name."))
            result = self.send(message(QUERY), *pair("web_search", {"query": "new topic"}, {"error": "busy"}))
            self.assertEqual(result["input"][-len(self.active):], [dict({"type": "message"}, **item)
                                                                   for item in self.active])
            context = supervision.visible_context(result)
            self.assertIn(FINDING, context["untrusted_history_not_authority"])
            self.assertNotIn(FINDING, supervision.recent_messages(context))
            self.assertNotIn(FINDING, str(self.send()))
            self.assertNotIn(FINDING, str(self.send(message(QUERY))))
            self.assertEqual(snapshot.call_count, 1)
        report = self.status()
        only, = report["receipts"]
        self.assertEqual((only["phase"], only["position"], only["items"][0]["ref"]), ("encounter", 3, self.ref))
        self.assertEqual(only["items"][0]["signal"], "thought")
        self.assertEqual(only["attempts"][0]["request"], f"{3:032x}")
        self.assertEqual(report["usable_turns"], 1)
        self.assertNotIn(QUERY, str(report))
        self.assertNotIn(FINDING, str(report))

    def test_delivered_interim_notification_is_a_cue_on_the_next_request(self):
        self.start()
        event = self.store.notify(self.turn, QUERY, "cid")
        receipt = {"event_id": event, "delivered_to": "operator chat"}
        wire = self.send(*pair("message_operator", {"text": QUERY}, receipt))
        self.assertIn(FINDING, str(wire))
        row, = self.status()["receipts"]
        lead, = row["items"]
        self.assertEqual((lead["ref"], lead["signal"], lead["after"]), (self.ref, "thought", f"room:{event}"))
        self.assertNotIn(QUERY, str(row))
        self.assertNotIn(FINDING, str(row))

    def test_two_phases_one_turn_shared_budget_uses_dated_pointer(self):
        self.assertIn("result:lookup", str(self.start("Check @sun_321.")))
        wire = self.send(message(QUERY))
        self.assertIn(self.ref, str(wire))
        self.assertNotIn(FINDING, str(wire))
        report = self.status()
        a, b = report["receipts"]
        self.assertTrue(b["items"][0]["pointer_only"])
        self.assertEqual([a["phase"], b["phase"]], ["opening", "encounter"])
        self.assertEqual((report["admitted"], report["usable_turns"], report["usable_reminders"]), (1, 1, 2))
        self.assertLessEqual(a["estimated_tokens"] + b["estimated_tokens"], 250)
        self.assertIn(self.ref, supervision.visible_context(wire)["untrusted_history_not_authority"])
        first, second = self.command("live-status", "--show-matches")["receipts"]
        self.assertEqual(first["items"][0]["matched_cue"], "sun_321")
        self.assertEqual(second["items"][0]["matched_cue"], "Green–Tao")

    def test_post_triggers_from_expanded_content_without_recording_it(self):
        self.start()
        x = XTurnContent()
        text = "Look at this new Green-Tao theorem paper. OBSERVATION-2026"
        post = {"id": "123", "text": text, "author_id": "12", "quoted_post_id": None,
                "reply_parent_id": None, "reposted_post_id": None}
        result = x.remember("cid", dict(posts=[post], relation="lookup", anchor_id="123"))
        wire = self.send(*pair("x_read_post", {"post": "123"}, result), expand=x.snapshot())
        self.assertIn(FINDING, str(wire))
        self.assertNotIn("OBSERVATION-2026", str(self.active))
        self.assertNotIn("OBSERVATION-2026", str(self.status()))
        row, = self.status()["receipts"]
        self.assertEqual(row["items"][0]["after"], "result:cid")
        self.assertEqual(row["items"][0]["signal"], "post")
        self.assertEqual(row["items"][0]["match"]["result_ordinal"], 1)
        self.assertNotIn("cue_type", str(wire))
        details = self.command("live-status", "--show-matches")
        self.assertNotIn("OBSERVATION-2026", str(details))
        self.assertEqual(details["receipts"][0]["items"][0]["matched_cue"], "Green–Tao")

    def test_page_results_after_quiet_opening_and_unrelated_progress(self):
        self.start("Please continue.")
        self.send(message("No new result yet."))
        data = page()
        data["untrusted_web_page"]["text"] = "Relevant article about the Green-Tao theorem."
        self.assertIn(FINDING, str(self.send(*pair("read_web_page", {"url": URL}, data))))
        self.assertEqual(self.status()["receipts"][0]["items"][0]["signal"], "page")

    def test_one_message_can_surface_two_distinct_prior_studies_in_one_admission(self):
        other = self.ask("Another result?", "I read the ETH complexity paper.")
        self.ask("Follow-up?", "An unrelated answer.")
        self.start(oldest=5)
        wire = self.send(message("The Green-Tao theorem and the exponential time hypothesis seem interesting."))
        self.assertIn(self.ref, str(wire))
        self.assertIn(other, str(wire))
        self.assertNotIn(self.ref, str(self.send(message("What else about Green-Tao?"))))
        receipt, = self.status()["receipts"]
        self.assertEqual(len(receipt["items"]), 2)
        self.assertLessEqual(receipt["estimated_tokens"], 250)

    def test_old_trial_stays_quiet(self):
        self.start(mid=False)
        self.assertNotIn(self.ref, str(self.send(message(QUERY))))
        self.assertEqual(self.status()["admitted"], 0)

    def test_late_opening_can_only_supply_the_index_for_a_new_encounter(self):
        release, rank = Event(), delivery._rank

        def slow(*args):
            ranked = rank(*args)
            release.wait(10)
            return ranked

        try:
            with patch.object(delivery, "_TIMEOUT", .02), patch.object(delivery, "_rank", slow):
                self.assertNotIn("result:lookup", str(self.start("Check @sun_321.")))
                self.assertNotIn(FINDING, str(self.send(message(QUERY))))
        finally:
            release.set()
        self.recall._opening.result(timeout=10)
        self.assertNotIn(FINDING, str(self.send(message("Unrelated progress."))))
        self.assertIn(FINDING, str(self.send(message(QUERY))))
        status = self.status()
        self.assertEqual(status["openings"], {"timeout": 1})
        only, = status["receipts"]
        self.assertEqual((only["phase"], only["position"]), ("encounter", 4))

    def test_focus_survives_continuations_and_does_not_hide_manual_history(self):
        self.start()
        self.assertEqual(self.recall.focus()["manual_history"], "available")
        self.assertNotIn(FINDING, str(self.send(message(QUERY))))
        self.assertNotIn(FINDING, str(self.send(message(QUERY))))
        self.assertEqual(self.status()["encounters"], {"focus": 1})

    def test_operator_stop_before_continuation(self):
        self.start()
        self.command("live-stop")
        self.assertNotIn(self.ref, str(self.send(message(QUERY))))
        self.assertEqual(self.status()["admitted"], 0)

    def test_moved_boundary_with_original_already_visible(self):
        self.start(oldest=2)
        self.assertNotIn(self.ref, str(self.send(message(QUERY))))

    def test_steering_disables_further_delivery(self):
        self.start()
        self.store.submit("Do something else.")
        self.store.claim_steer(self.turn)
        self.assertNotIn(self.ref, str(self.send(message(QUERY))))

    def test_changed_source_suppressed_and_never_reused_on_retry(self):
        self.start()
        with self.store._connect(write=True) as db:
            db.execute("UPDATE events SET text='Removed' WHERE id=?", (int(self.ref[5:]),))
        self.assertNotIn(self.ref, str(self.send(message(QUERY))))
        self.assertNotIn(self.ref, str(self.send()))
        self.assertEqual(self.status()["encounters"], {"quiet": 1})

    def test_private_read_or_manual_history_search_cannot_seed_reminder(self):
        self.start()
        self.send(message(QUERY), *pair("history_open", {"ref": self.ref}, {}, "hist"))
        self.send(*pair("read_heritage", {"path": "file"}, {}, "private"))
        self.send(message(QUERY))
        self.assertEqual(self.status()["admitted"], 0)
