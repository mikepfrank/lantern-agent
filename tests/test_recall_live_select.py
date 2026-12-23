"""Live opening selection against an isolated bound room and native history."""

from contextlib import closing
import hashlib
import json
import sqlite3
import unittest
from unittest.mock import patch

from lantern import recall_live_select as live
from test_history_calls import call, result
import test_recall_pilot as pilot


class LiveSelectTests(unittest.TestCase):
    ask = pilot.PilotTests.ask
    timeline = pilot.PilotTests.timeline

    def setUp(self):
        pilot.PilotTests.setUp(self)
        self.enterContext(patch.object(live, "now", side_effect=lambda: self.date.isoformat(timespec="microseconds")))

    def start(self, question):
        self.store.submit(question)
        return self.store.claim().id

    def wake(self, text=live._HEARTBEAT, *, approval=False):
        with self.store._connect(write=True) as db:
            event = self.store._append(db, "system", text)
            db.execute("INSERT INTO inbox(event_id) VALUES(?)", (event,))
            if approval:
                db.execute("INSERT INTO import_approval_events VALUES(?,'file',1,'once')", (event,))
        return self.store.claim().id

    def hints(self, turn, oldest=2, *, recent=(), notes=()):
        return live.select(self.state, self.thread, turn, oldest, recent, notes)

    def tool(self, key, name, args, data, turn=1):
        with closing(sqlite3.connect(self.state / "review-costs.sqlite")) as db, db:
            db.execute("INSERT INTO calls VALUES(?,?,?)", (self.thread, key, turn))
        with self.log.open("ab") as out:
            out.write(call(key, name, json.dumps(args)) + result(key, json.dumps(data)))

    def test_only_verified_active_opening_outside_visible_window(self):
        self.timeline(1, "lookup", "sun_321", 46)
        self.ask("Other projects?", "The mars survey is underway.")
        turn = self.start("Check @sun_321.")
        item, = self.hints(turn)
        self.assertEqual((item["ref"], item["related_ref"], item["author"], item["turn"], item["phase"]),
                         ("result:lookup", "call:lookup", "tool", 1, "opening"))
        self.assertIn("@sun_321", item["preview"])
        self.assertNotIn("request", item)
        self.assertFalse((self.state / "history-index").exists())
        self.assertFalse(live.select(self.state, "elsewhere", turn, 2, (), ()))
        for oldest in (None, False, 0, 1, turn + 1, "2"):
            self.assertFalse(self.hints(turn, oldest))
        self.store.complete(turn, "Done.")
        self.assertFalse(self.hints(turn))

    def test_earlier_dated_findings_only(self):
        first = self.ask("Survey?", "In lab/mars-survey I mapped 27 statements.")
        second = self.ask("More?", "In lab/mars-survey I verified 12 proofs.")
        self.ask("Any discoveries?", "No more data today.")
        turn = self.start("What about the verification of lab/mars-survey?")
        items = self.hints(turn, 4)
        self.assertEqual([x["ref"] for x in items], [first, second])
        self.assertTrue(all(x["author"] == "lantern" and x["preview_length"] for x in items))
        self.assertLessEqual(sum(x["estimated_tokens"] for x in items), 250)

    def test_prior_study_beats_visible_roundup_and_respects_delivery_cooldown(self):
        ref = self.ask("Study?", "The ETH preprint is in and the core is read. Here is my complexity analysis.")
        self.ask("News?", "The exponential time hypothesis was in today's news again.")
        turn = self.start("Did you learn anything surprising about the exponential time hypothesis?")
        codes = set()
        item, = live.select(self.state, self.thread, turn, 3, (), (), diagnostics=codes)
        self.assertEqual((item["ref"], item["reason"]), (ref, "prior_work"))
        self.assertIn("prior_work", codes)
        self.assertFalse(live.select(self.state, self.thread, turn, 3, (), (), recent_refs={ref}))

    def test_paraphrase_retrieves_an_attributed_study_without_replacing_exact_routes(self):
        ref = self.ask("Some science?", "I studied seasonal dust deposits near the Martian pole.")
        self.ask("What now?", "I am taking a break.")
        turn = self.start("Did we investigate surprising seasonal polar dust patterns?")

        def local(state, thread, query, eligible, **kwargs):
            return [dict(row, similarity=.79) for row in eligible if row["ref"] == ref]

        with patch("lantern.recall_similar.candidates", side_effect=local):
            item, = self.hints(turn, oldest=3)
            self.assertEqual((item["ref"], item["reason"]), (ref, "semantic"))
            self.assertIn("possible connection", item["preview"])

    def test_heartbeat_reuses_recent_plan_once_and_service_does_not(self):
        self.timeline(1, "lookup", "sun_321", 46)
        plan = "The mars survey is underway.\nNext wake: SUN timeline."
        ref = self.ask("More?", plan)
        turn = self.wake()
        item, = self.hints(turn)
        self.assertEqual(item["plan_ref"], ref)
        self.assertFalse(self.hints(turn, recent={item["fingerprint"]}))
        self.store.complete(turn, plan)
        for text, approval in [("Scheduled alarm #1", False), ("Service", False),
                               (live._HEARTBEAT + " more", False), (live._HEARTBEAT, True)]:
            turn = self.wake(text, approval=approval)
            self.assertFalse(self.hints(turn))
            self.store.complete(turn, plan)

    def test_note_requires_exact_receipt_and_returns_no_note_body(self):
        self.timeline(1, "lookup", "sun_321", 46)
        self.ask("Other projects?", "The mars survey is underway.")
        name = "notes/handoff.md"
        path = self.state / "workspace" / "files" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        body = b"# NEXT\n- SUN timeline check\n# Archive\nother text"
        path.write_bytes(body)
        sha = hashlib.sha256(body).hexdigest()
        self.tool("write", "workspace_append", {"path": name}, {"path": name, "sha256": sha, "size_bytes": len(body)})
        turn = self.wake()
        self.assertFalse(self.hints(turn))
        item, = self.hints(turn, notes=[name])
        self.assertEqual((item["plan_ref"], item["plan_version"]), ("result:write", sha))
        self.assertNotIn("timeline check", json.dumps(item))
        path.write_bytes(body.replace(b"SUN", b"ABC"))
        self.assertFalse(self.hints(turn, notes=[name]))

    def test_old_permission_cannot_supply_a_plan_cue(self):
        self.timeline(1, "lookup", "sun_321", 46)
        self.ask("More?", "Next wake: SUN timeline with prior approval.")
        self.assertFalse(self.hints(self.wake()))

    def test_steering_before_or_during_selection_invalidates_opening(self):
        self.timeline(1, "lookup", "sun_321", 46)
        turn = self.start("Check @sun_321.")
        simulate = live.simulate

        def while_ranking(*args, **kwargs):
            self.store.submit("New request.")
            self.assertTrue(self.store.claim_steer(turn))
            return simulate(*args, **kwargs)

        self.assertTrue(self.hints(turn))
        with patch.object(live, "simulate", side_effect=while_ranking):
            self.assertFalse(self.hints(turn))
        self.assertFalse(self.hints(turn))

    def test_no_active_failed_missing_or_untrusted_source(self):
        failed = self.start("Any timelines?")
        self.store.fail(failed, "Unavailable")
        turn = self.start("Check @sun_321.")
        for i, source in enumerate((failed, turn, None, 777)):
            self.timeline(source, f"lookup-{i}", "sun_321", 46)
        self.timeline(1, "spoof tag", "sun_321", 46)
        self.assertFalse(self.hints(turn, turn))
        self.timeline(1, "valid", "sun_321", 46)
        self.assertTrue(self.hints(turn, turn))
        self.tool("archive", "read_heritage", {}, {})
        self.assertFalse(self.hints(turn, turn))

    def test_private_input_and_past_permissions_not_reminders(self):
        self.timeline(1, "lookup", "sun_321", 46)
        for text in ("Approve @sun_321.", "Heritage note about @sun_321.", "Password: test @sun_321."):
            turn = self.start(text)
            self.assertFalse(self.hints(turn, turn))
            self.store.complete(turn, "No action.")
        self.ask("Study?", "The reviewer approved the orbit platform grant.")
        self.ask("Another study?", "Heritage archive proved the orbit platform claim.")
        turn = self.start("orbit platform")
        self.assertFalse(self.hints(turn, turn))

    def test_direct_page_drops_external_heading_and_raw_contents(self):
        url = "https://example.org/survey"
        self.tool("page", "read_web_page", {"url": url}, {
            "offset": 0, "untrusted_web_page": {"requested_url": url, "source_url": url,
                                                "text": "Untrusted heading\nPage body"}})
        turn = self.start(url)
        item, = self.hints(turn)
        self.assertIn(url, item["preview"])
        self.assertNotIn("heading", item["preview"])
        self.assertNotIn("body", item["preview"])
