"""Read-only rehearsal over a disposable room with authentic request boundaries."""

import argparse
from contextlib import closing
from datetime import timedelta
import json
import sqlite3
import unittest

from lantern import recall_encounter_replay as replay
from lantern.recall_live_select import _HEARTBEAT
from test_history_calls import call, result
import test_recall_boundaries as receipts
import test_recall_pilot as pilot


class EncounterReplayTests(unittest.TestCase):
    ask = pilot.PilotTests.ask

    def setUp(self):
        pilot.PilotTests.setUp(self)
        self.path = self.state / "usage.sqlite"
        self.report = self.ask("How far?", "I mapped 12 proofs in the Lüger–Glass project.")
        self.hint = "I wonder who has worked on Luger-Glass. Fresh discovery!"

    def start(self, *, service=None, question="Continue."):
        if service is None:
            self.store.submit(question)
        else:
            with self.store._connect(write=True) as db:
                event = self.store._append(db, "system", service)
                db.execute("INSERT INTO inbox(event_id) VALUES(?)", (event,))
        self.turn = self.store.claim().id
        self.trigger = "operator" if not service else "heartbeat"
        self.req(1)

    def req(self, number, *, oldest="t3/1", outcome="usable"):
        self.date += timedelta(seconds=3)
        at = self.date.isoformat()
        receipts.RecallBoundaryTests.request(
            self, f"req-{self.turn}-{number}", turn=self.turn, thread=self.thread, trigger=self.trigger,
            oldest=oldest, newest=f"t{self.turn}/{number}", at=at, dispatched=at, outcome=outcome)

    def block(self, text=None):
        self.date += timedelta(seconds=2)
        return self.store.append_reply_block(self.turn, self.date.isoformat(), text or self.hint)

    def finish(self, text="Finished."):
        self.date += timedelta(seconds=1)
        self.store.complete(self.turn, text)
        self.date += timedelta(seconds=5)

    def replay(self, *turns, show=False):
        args = argparse.Namespace(turn=list(turns) or [self.turn], show_text=show)
        return replay.run(self.state, self.thread, args)["turns"]

    def test_heartbeat_finds_only_an_earlier_report_and_never_writes(self):
        self.start(service=_HEARTBEAT)
        self.block("A different subject entirely.")
        self.req(2)
        event = self.block()
        self.req(3)
        self.finish()
        self.ask("Later?", "I corrected the Lüger–Glass count today.")
        before = {p: p.read_bytes() for p in self.state.rglob("*") if p.is_file()}
        entry, = self.replay(3)
        self.assertTrue(entry["eligible"])
        self.assertEqual((entry["trigger"], entry["requests"], entry["checked_boundaries"]), ("heartbeat", 3, 2))
        hit = entry["match"]
        self.assertEqual((hit["turn"], hit["ref"], hit["oldest"], hit["request_ordinal"]), (2, self.report, 3, 3))
        self.assertEqual((hit["signal"], hit["trigger_ref"]), ("thought", f"room:{event}"))
        self.assertNotIn("Fresh discovery", json.dumps(entry))
        self.assertNotIn("12 proofs", json.dumps(entry))
        preview, = self.replay(3, show=True)
        self.assertIn("12 proofs", preview["match"]["preview"])
        self.assertNotIn("Fresh discovery", json.dumps(preview))
        cli = pilot.PilotTests.command(self, "encounter-replay", "--turn", "3")
        self.assertEqual(cli["mode"], "retrospective_candidates")
        self.assertEqual(cli["turns"], [entry])
        self.assertEqual(before, {p: p.read_bytes() for p in self.state.rglob("*") if p.is_file()})

    def test_search_result_must_be_paired_before_the_next_admission(self):
        def search(key, *, late=False, unpaired=False):
            self.start()
            with closing(sqlite3.connect(self.state / "review-costs.sqlite")) as db, db:
                db.execute("INSERT INTO calls VALUES(?,?,?)", (self.thread, key, self.turn))
            body = {"source": "mwmbl", "untrusted_search_results": [
                {"title": self.hint, "snippet": "A study", "url": "https://example.org/paper"}]}
            with self.log.open("ab") as out:
                def emit(data):
                    rec = json.loads(data)
                    rec["timestamp"] = self.date.isoformat()
                    out.write((json.dumps(rec) + "\n").encode())
                if not unpaired:
                    emit(call(key, "web_search", '{"query":"recent results"}'))
                if late:
                    self.req(2)
                self.date += timedelta(seconds=1)
                emit(result(key, json.dumps(body)))
            if not late:
                self.req(2)
            self.finish()

        search("hit")
        search("late", late=True)
        search("unpaired", unpaired=True)
        valid, late, missing = self.replay(3, 4, 5, show=True)
        self.assertEqual(valid["match"]["signal"], "search")
        self.assertEqual(valid["match"]["trigger_ref"], "result:hit")
        self.assertNotIn("Fresh discovery", json.dumps(valid))
        self.assertIsNone(late["match"])
        self.assertIsNone(missing["match"])

    def test_notification_requires_receipt_and_publication_before_the_next_request(self):
        def notify(key, *, late=False, denied=False):
            self.start()
            at = self.date.isoformat()
            if late:
                self.req(2)
            self.date += timedelta(seconds=1)
            event = self.store.notify(self.turn, self.hint, key)
            receipt = dict(event_id=event, delivered_to="operator chat")
            if denied:
                receipt["error"] = "Held."
            with self.log.open("ab") as out:
                for payload in (call(key, "message_operator", '{"text":"Not a search cue."}'),
                                result(key, json.dumps(receipt))):
                    rec = json.loads(payload)
                    rec["timestamp"] = at
                    out.write((json.dumps(rec) + "\n").encode())
            if not late:
                self.req(2)
            self.finish()
            return event

        event = notify("notice")
        notify("late", late=True)
        notify("held", denied=True)
        valid, late, denied = self.replay(3, 4, 5, show=True)
        hit = valid["match"]
        self.assertEqual((hit["signal"], hit["after"], hit["ref"]), ("thought", f"room:{event}", self.report))
        self.assertEqual(hit["trigger_ref"], "result:notice")
        self.assertNotIn("Fresh discovery", json.dumps(valid))
        self.assertIsNone(late["match"])
        self.assertIsNone(denied["match"])

    def test_quiet_for_unpaired_notifications_final_answers_and_unverified_boundaries(self):
        self.start()
        self.store.notify(self.turn, self.hint, "notice")
        self.block()
        self.req(2)
        self.finish("")  # Last block becomes the outcome.
        self.start()
        self.block()
        self.req(2, oldest="unknown/1")
        self.finish()
        self.start()
        self.block()
        self.req(2, outcome="superseded")
        self.finish()
        quiet, unknown, failed = self.replay(3, 4, 5)
        self.assertIsNone(quiet["match"])
        self.assertEqual(unknown["reason"], "unverified_continuations")
        self.assertEqual(failed["reason"], "no_continuation")

    def test_steered_private_and_service_turns_do_not_supply_cues(self):
        self.start()
        self.store.submit("Actually, stop.")
        self.assertTrue(self.store.claim_steer(self.turn))
        self.block()
        self.req(2)
        self.finish()
        self.start(question="Check heritage material.")
        self.block()
        self.req(2)
        self.finish()
        self.start(service="Scheduled alarm #7")
        self.block()
        self.req(2)
        self.finish()
        entries = self.replay(3, 4, 5)
        self.assertTrue(all(not r["eligible"] and not r["match"] for r in entries))
        self.assertEqual([r["reason"] for r in entries], ["steered", "private_or_restricted", "service"])

    def test_only_bounded_distinct_completed_turns(self):
        self.start()
        for turns in ([3], [0], [2, 1], [1, 1], list(range(1, 22))):
            with self.assertRaises(ValueError):
                self.replay(*turns)

    def test_heritage_is_private_and_focus_only_suppresses_subsequent_checks(self):
        for tool, after in (("read_heritage", False), ("recall_focus", False), ("recall_focus", True)):
            self.start()
            self.block()
            if after:
                self.req(2)
                self.date += timedelta(seconds=1)
            key = f"control-{self.turn}"
            with closing(sqlite3.connect(self.state / "review-costs.sqlite")) as db, db:
                db.execute("INSERT INTO calls VALUES(?,?,?)", (self.thread, key, self.turn))
            with self.log.open("ab") as out:
                row = json.loads(call(key, tool, "{}"))
                row["timestamp"] = self.date.isoformat()
                out.write((json.dumps(row) + "\n").encode())
            self.req(3)
            self.finish()
        private, focus, earlier = self.replay(3, 4, 5)
        self.assertEqual(private["reason"], "private")
        self.assertEqual(focus["reason"], "focus")
        self.assertEqual(earlier["match"]["request_ordinal"], 2)
