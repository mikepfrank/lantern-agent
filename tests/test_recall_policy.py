"""Both policies run on the same inputs. No real room content needed."""

import json
import unittest

from lantern.recall_sources import _post, _repository
from test_recall_replay import EARLIER, OPENING, observed, play, report, request


class CandidateTests(unittest.TestCase):
    def setUp(self):
        self.user = observed(4, "account", "sun_321")
        self.prior = report(9, "The mars survey is underway.\nNext wake: SUN timeline.")
        self.rows = [observed(2, "account", "sun_321"), self.user, self.prior]
        self.options = dict(previous="room:9", query="Mars survey?", revised=True)

    def test_only_a_repeated_success_at_the_oldest_verified_edge(self):
        base = play(self.rows, **dict(self.options, revised=False))
        self.assertFalse(any(p["ref"] == self.user["ref"] for p in base["selected"]))
        revised = play(self.rows, **self.options)
        item, = revised["selected"]
        self.assertEqual((item["plan_ref"], item["ref"], item["phase"], item["request"]),
                         (self.prior["ref"], self.user["ref"], "opening", "0"))
        self.assertTrue(item["edge_lookup"])
        self.assertNotIn("sun_321", json.dumps(revised))
        for rows in (self.rows[1:], self.rows + [observed(6, "account", "sun_321")],
                     self.rows + [report(5, "Use @Sun_321.")],
                     self.rows + [observed(1, "account", "sun_44")]):
            self.assertFalse(play(rows, **self.options)["selected"])
        for boundaries in ([], [request(0, 3)], [request(0, None)], [dict(request(0), request_id=None)]):
            self.assertFalse(play(self.rows, requests=boundaries, **self.options)["selected"])
        self.assertFalse(play(self.rows, **dict(self.options, query="Mars survey @sun_321"))["selected"])
        nearby = report(6, self.prior["text"])
        self.assertFalse(play(self.rows[:2] + [nearby], **dict(self.options, previous=nearby["ref"]))["selected"])

    def test_old_discovery_is_a_dated_lead_at_the_opening(self):
        prior = report(7, "The repository was lab/mars-survey. The verification route is open: "
                          "re-open the announcement.")
        rows = [report(1, "In lab/mars-survey I mapped 27 statements."),
                report(2, "In lab/mars-survey I verified 12 proofs."), prior]
        result = play(rows, trigger="heartbeat", query="", revised=True,
                      previous=prior["ref"], show_text=True)
        self.assertEqual([p["ref"] for p in result["selected"]], ["room:1", "room:2"])
        for item in result["selected"]:
            self.assertTrue(item["tentative"])
            self.assertIn("possible connection", item["preview"])
            self.assertEqual(item["phase"], "opening")
            self.assertEqual(item["plan_ref"], prior["ref"])
            self.assertIn(EARLIER[:10], item["preview"])
        self.assertLessEqual(result["estimated_tokens"], 250)

    def test_eligible_note_is_a_pointer_not_an_embedded_note(self):
        note = dict(ref="result:plan", offset=120, length=18, text="SUN timeline check",
                    source_version="f"*64, at=EARLIER)
        opts = dict(trigger="heartbeat", query="", notes=[note], revised=True)
        result = play(self.rows[:1], **opts)
        item, = result["selected"]
        self.assertEqual((item["plan_ref"], item["plan_version"], item["plan_offset"]),
                         ("result:plan", "f"*64, 120))
        self.assertNotIn("timeline check", json.dumps(result))
        self.assertFalse(play(self.rows[:1], recent={item["fingerprint"]}, **opts)["selected"])
        for trigger in ("alarm", "service"):
            self.assertFalse(play(self.rows, **dict(opts, trigger=trigger))["selected"])

    def test_different_pages_in_one_repository_do_not_imply_a_useful_reminder(self):
        first = observed(2, "page", "https://github.com/lab/mars-survey/blob/main/Cap.lean")
        second = observed(1, "page", "https://example.org/mars-survey/further/index.html")
        op = dict(observed(7, "repository", "lab/mars-survey", OPENING.replace("12:00", "12:01")),
                  directory="projects/07-red-dunes")
        opts = dict(trigger="heartbeat", query="", encounters=[op])
        for recent in ([], [play([first, second], **opts)["selected"][0]["fingerprint"]]):
            self.assertTrue(play([first, second], recent=recent, **opts)["selected"])
            self.assertFalse(play([first, second], recent=recent, revised=True, **opts)["selected"])
        rows = [dict(op, at=EARLIER, turn=1), report(1, "Red dunes were mapped.")]
        self.assertTrue(play(rows, revised=True, **opts)["selected"])
        self.assertFalse(play(rows + [report(5, "Continuing Red–Dunes.")], revised=True, **opts)["selected"])

    def test_successful_import_supplies_paths_only(self):
        args = {"grant_id": 5}
        data = dict(args, repository="Lab/Sample", commit="a"*40, status="imported", file_count=1,
                    files=[{"path": "proofs/SummerWind.lean", "text": "untrusted contents"}])
        item = _repository("import_repository_files", args, data)
        self.assertEqual(item["paths"], ["proofs/SummerWind.lean"])
        self.assertNotIn("untrusted", json.dumps(item))
        for path in ("../b", "/notes", "heritage/x", "a\\b", "a\nb", None):
            row = _repository("import_repository_files", args, dict(data, files=[{"path": path}]))
            self.assertTrue(row["unscoped"])
            self.assertNotIn("paths", row)

    def test_post_only_by_exact_reference_after_a_read(self):
        result = dict(relation="lookup", anchor_id="123", posts=[{"id": "123", "text": "untrusted"}])
        self.assertIsNone(_post({"post": "124"}, result))
        self.assertIsNone(_post({"post": "123"}, dict(result, posts=[])))
        post = _post({"post": "123"}, result)
        self.assertNotIn("untrusted", json.dumps(post))
        event = dict(observed(7, "post", "123", OPENING.replace("12:00", "12:01")), **post)
        opts = dict(trigger="heartbeat", query="", encounters=[event], revised=True)
        r = report(1, "Earlier finding https://x.com/user/status/123")
        hit, = play([r], **opts)["selected"]
        self.assertEqual((hit["request"], hit["phase"], hit["after"]), ("2", "encounter", event["ref"]))
        self.assertFalse(play([dict(r, text=r["text"]+"4")], **opts)["selected"])
        self.assertFalse(play([r], requests=[request(0)], **opts)["selected"])
        self.assertFalse(play([r], focus=True, **opts)["selected"])
