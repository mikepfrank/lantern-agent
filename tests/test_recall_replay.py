import json
import unittest

from lantern.recall_replay import simulate


OPENING = "2026-11-30T12:00:00.000000+00:00"
EARLIER = "2026-11-30T08:00:00.000000+00:00"


def request(n, oldest=4):
    return {"request_id": str(n), "admitted_at": OPENING.replace("12:00", f"12:0{n}"), "oldest": oldest}


def report(n, text):
    return dict(kind="report", ref=f"room:{n}", author="lantern", source="lantern", text=text, offset=0,
                at=EARLIER, turn=n)


def observed(n, kind, key, at=EARLIER):
    return dict(kind=kind, ref=f"result:c{n}", related_ref=f"call:c{n}", source="result", author="tool",
                key=key, at=at, turn=n, text=key)


def play(rows, **kwargs):
    options = dict(trigger="operator", query="spots on mars", previous=None, cutoff=OPENING,
                   requests=[request(0), request(2)], encounters=[], tasks=[])
    return simulate(rows, **dict(options, **kwargs))


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.page = observed(1, "page", "https://example.org/mars-archive/")
        self.repo = observed(6, "repository", "owner/mars-archive", OPENING.replace("12:00", "12:01"))

    def test_three_leads_total_one_after_result_and_anchored_to_real_next_request(self):
        rows = [report(i, f"Mars spots {i}") for i in range(1, 4)] + [self.page]
        result = play(rows, encounters=[self.repo, self.repo])
        self.assertEqual([p["phase"] for p in result["selected"]], ["opening", "opening", "encounter"])
        lead = result["selected"][-1]
        self.assertEqual((lead["after"], lead["request"], lead["reason"]), ("result:c6", "2", "identifier"))
        self.assertTrue(lead["verified_boundary"])
        self.assertNotIn("mars", json.dumps(result))
        self.assertLessEqual(result["estimated_tokens"], 250)
        self.assertEqual(len(play(rows, focus=True, encounters=[self.repo])["selected"]), 2)
        self.assertEqual(len(play(rows, requests=[request(0)], encounters=[self.repo])["selected"]), 2)
        for trigger in ("service", "alarm"):
            self.assertFalse(play(rows, trigger=trigger, encounters=[self.repo])["selected"])

    def test_turn_visibility_follows_each_request_and_unlinked_hits_are_skipped(self):
        self.assertFalse(play([self.page], requests=[request(0, 1), request(2, 1)],
                              encounters=[self.repo])["selected"])
        result = play([self.page], requests=[request(0, 1), request(2, 4)], encounters=[self.repo])
        self.assertEqual(result["selected"][0]["ref"], "result:c1")
        result = play([dict(self.page, turn=None)], encounters=[self.repo])
        self.assertEqual(result["suppressed"], {"unlinked": 1})
        result = play([report(4, "Mars spots")])
        self.assertFalse(result["selected"])
        self.assertEqual(result["suppressed"], {"visible": 1})

    def test_no_repeat_of_identical_or_already_observed_information(self):
        result = play([report(1, "Mars spots"), report(2, "mars  spots")])
        self.assertEqual(len(result["selected"]), 1)
        self.assertEqual(result["suppressed"], {"duplicate": 1})
        result = play([self.page], encounters=[dict(self.page, at=self.repo["at"])] * 2)
        self.assertFalse(result["selected"])
        self.assertEqual(result["suppressed"], {"already_found": 1, "repeat_encounter": 1})

    def test_prior_visible_report_with_handle_suppresses_old_timeline(self):
        rows = [observed(1, "account", "sun_412"), report(5, "The account was @sun_412.")]
        result = play(rows, query="@sun_412")
        self.assertFalse(result["selected"])
        self.assertEqual(result["suppressed"], {"visible": 1})

    def test_report_preview_covers_the_matching_passage_and_retains_coordinates(self):
        body = "Background. " * 45 + "Detecting spots on Mars was important."
        result = play([dict(report(1, body), offset=100)], show_text=True)
        item, = result["selected"]
        self.assertIn("spots on Mars", item["preview"])
        start = item["preview_offset"]-100
        self.assertIn("spots on Mars", body[start:start+item["preview_length"]])

    def test_stale_unrelated_or_ambiguous_plans_cannot_choose_a_handle(self):
        prior = report(5, "Mars spots\nNext wake: try SUN again.")
        handle = observed(1, "account", "sun_321")
        options = dict(previous="room:5", query="Mars?")
        self.assertTrue(play([handle, prior], **options)["selected"])
        marked = dict(prior, kind="mark", is_report_chunk=True)
        self.assertTrue(play([handle, marked], **options)["selected"])
        self.assertFalse(play([handle, prior], previous="room:5", query="Venus?")["selected"])
        self.assertFalse(play([handle, dict(prior, at=EARLIER.replace("30T", "22T"))], **options)["selected"])
        self.assertFalse(play([handle, prior, observed(5, "account", "sun_777")], **options)["selected"])

    def test_repeated_wakes_keep_an_unchanged_step_quiet_even_after_an_attempt(self):
        task = dict(kind="thread", key="Orbit", owner="lantern", next_step="Read data", source="thread",
                    ref="room:2", at=EARLIER, created_at=EARLIER, last_advanced=None, text="Orbit 2d")
        first = play([], trigger="heartbeat", tasks=[task])["selected"][0]
        options = dict(trigger="heartbeat", recent=[first["fingerprint"]])
        same = dict(task, text="Orbit 3d", last_attempted=OPENING)
        self.assertEqual(play([], tasks=[same], **options)["suppressed"], {"unchanged": 1})
        self.assertTrue(play([], tasks=[dict(task, last_advanced=OPENING)], **options)["selected"])

    def test_budget_drops_overlong_identifier_without_truncating_it(self):
        page = dict(self.page, key=self.page["key"] + "a"*810, text=self.page["key"] + "a"*810)
        result = play([page], query=page["key"], show_text=True)
        self.assertFalse(result["selected"])
        self.assertEqual(result["suppressed"], {"budget": 1})
