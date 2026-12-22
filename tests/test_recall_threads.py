"""Synthetic plans and cutoffs for the private recall pilot."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import sqlite3
import unittest

from lantern import recall_threads as threads


def hour(offset):
    return (datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(hours=offset)).isoformat(timespec="microseconds")


class RecallThreadsTests(unittest.TestCase):
    def setUp(self):
        self.db = self.enterContext(closing(sqlite3.connect(":memory:")))
        self.db.row_factory = sqlite3.Row
        threads.setup(self.db)

    def log(self, action="open", *, topic="Comet survey", when=0, revision=0, room="a", **options):
        if action in ("open", "wait", "reopen"):
            options.setdefault("next_step", "Inspect the catalog")
            options.setdefault("owner", "mike" if action == "wait" else "lantern")
        return threads.record(self.db, room, topic=topic, action=action,
                              ref=f"room:{revision+1}", at=hour(when), expected_revision=revision, **options)

    def choices(self, when=72, trigger="heartbeat", query="", room="a"):
        return threads.candidates(self.db, room, hour(when), trigger, query)

    def test_aging_survives_attempts_and_views_with_original_provenance(self):
        self.assertEqual(1, self.log())
        self.log("attempt", revision=1, when=18)
        self.log("seen", revision=2, when=23)
        self.assertEqual([], self.choices(23))
        candidate, = self.choices(24)
        self.assertEqual(("thread", "Comet survey", "room:1", hour(0), 3),
                         tuple(candidate[k] for k in ("kind", "key", "ref", "at", "revision")))
        self.assertIn("1d", candidate["text"])
        self.assertIn("Lantern", candidate["text"])
        self.assertEqual(candidate["last_attempted"], hour(18))
        self.assertIsNone(candidate["last_advanced"])
        self.log("advance", revision=3, when=25)
        self.assertEqual([], self.choices(48))
        self.assertEqual(hour(25), self.choices(49)[0]["last_advanced"])
        self.assertEqual(candidate, self.choices(24)[0])

    def test_waiting_is_relevant_only_for_mike_and_respects_timezone(self):
        self.log("wait", topic="Étoile-Atlas", next_step="Approve this proposal", review_at="2026-01-01T06:00:00-06:00")
        self.assertEqual([], self.choices())
        for query in ("", "Which proposal should I approve?", "What about the Atlantic?"):
            self.assertEqual([], self.choices(72, "operator", query))
        self.assertEqual([], self.choices(11, "operator", "ETOILE"))
        item, = self.choices(12, "operator", "Can you show me Etoile?")
        self.assertEqual(item["owner"], "mike")
        self.assertIn("Waiting on Mike 12h", item["text"])
        self.log("seen", topic="Étoile-Atlas", revision=1, when=13)
        self.assertEqual(hour(0), self.choices(72, "operator", "Atlas")[0]["waiting_since"])
        self.log("reopen", topic="Étoile-Atlas", revision=2, when=73, next_step="Read the proposal")
        self.assertEqual([], self.choices(74, "operator", "Atlas"))
        self.assertEqual("lantern", self.choices(99)[0]["owner"])

    def test_blockers_and_explicit_pauses_cannot_disappear_on_a_later_clock(self):
        self.log()
        self.log("block", revision=1, when=25, dependency="No source yet", review_at=hour(48))
        self.assertEqual([], self.choices(120))
        self.assertEqual(1, len(self.choices(24)))
        self.log("reopen", revision=2, when=121)
        self.log("pause", revision=3, when=122)
        self.assertEqual([], self.choices(168))
        self.log("reopen", revision=4, when=169)
        self.log("close", revision=5, when=170)
        self.assertEqual([], self.choices(200))
        with self.assertRaises(ValueError):
            self.log("advance", revision=6, when=201)
        self.log("reopen", revision=6, when=202)
        self.assertEqual(7, self.choices(230)[0]["revision"])

    def test_step_completion_and_whole_thread_closure_are_distinct(self):
        self.log(next_step="Get the data", due_at=hour(10))
        self.log("complete_step", revision=1, when=11)
        self.assertEqual([], self.choices())
        self.assertEqual("open", self.db.execute(
            "SELECT status FROM recall_thread_events WHERE revision=2").fetchone()[0])
        self.log("amend", revision=2, when=12, next_step="Tabulate the data")
        self.assertEqual([], self.choices(34))
        self.log("complete_step", revision=3, when=35, next_step="Check residuals")
        item, = self.choices(59)
        self.assertEqual(("Check residuals", hour(35), "room:4"),
                         (item["next_step"], item["last_advanced"], item["ref"]))

    def test_one_item_by_deadline_priority_then_age_and_no_alarm_or_continuation(self):
        self.log(topic="Older")
        self.log(topic="Recent", when=1)
        self.assertEqual("Older", self.choices()[0]["key"])
        self.log(topic="Priority", when=2, priority=4)
        self.assertEqual("Priority", self.choices()[0]["key"])
        self.log(topic="Deadline", when=71, due_at=hour(72))
        self.assertEqual("Priority", self.choices(71)[0]["key"])
        item, = self.choices()
        self.assertEqual("Deadline", item["key"])
        for trigger in ("alarm", "continuation", "import_approval", "other", "operator"):
            self.assertEqual([], self.choices(72, trigger, "Deadline"))

    def test_room_isolation_stale_updates_future_events_and_caller_rollback(self):
        self.log(when=4)
        self.log("wait", room="b")
        self.assertEqual([], self.choices(room="b"))
        self.assertEqual([], self.choices(80, "operator", "comet", "a"))
        self.assertEqual(1, len(self.choices(80, "operator", "comet", "b")))
        self.db.commit()
        self.log("close", when=90, revision=1)
        with self.assertRaisesRegex(ValueError, "Stale"):
            self.log("attempt", when=91, revision=1)
        self.assertEqual([], self.choices(90))
        self.assertEqual("room:1", self.choices(89)[0]["ref"])
        threads.setup(self.db)
        self.db.rollback()
        self.assertEqual("room:1", self.choices(90)[0]["ref"])
        with self.assertRaisesRegex(ValueError, "backdate"):
            self.log("attempt", when=2, revision=1)

    def test_reject_invalid_origin_state_or_implicit_mutation(self):
        plan = dict(topic="Comet", ref="room:1", at=hour(0), action="open",
                    next_step="Check records", owner="lantern")
        for bad in (dict(action="seen"), dict(topic=""), dict(next_step=""), dict(ref="room:0"),
                    dict(at="2026-01-02"), dict(ref="https://example.org"), dict(priority=True),
                    dict(priority=-1), dict(owner="mike"), dict(next_step="two\nlines"), dict(action="erase"),
                    dict(action="wait"), dict(expected_revision=True), dict(expected_revision=-1)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                threads.record(self.db, "a", **{**plan, **bad})
        self.log()
        for action, bad in (("seen", {"next_step": "Changed"}), ("attempt", {"owner": "mike"}),
                            ("block", {}), ("amend", {"owner": "mike"}), ("close", {"priority": 3})):
            with self.subTest(action=action), self.assertRaises(ValueError):
                self.log(action, when=10, revision=1, **bad)
        self.assertEqual(1, self.choices()[0]["revision"])
