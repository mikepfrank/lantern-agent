"""No provider calls, room or native session needed to test ranking."""

import unittest

from lantern.recall_rank import rank, terms


def passage(n, text, kind="report", **extra):
    return {"ref": f"room:{n}", "turn": n, "at": f"2026-01-{n:02}T00:00:00.000000+00:00",
            "source": "lantern" if kind == "report" else "result", "kind": kind, "text": text, **extra}


class RecallRankTests(unittest.TestCase):
    def test_last_successful_account_over_prose_and_similarity(self):
        rows = [
            passage(1, "@azd0K", "account", key="azd0k", related_ref="call:old"),
            passage(2, "@AZD0k", "account", key="azd0k", related_ref="call:new"),
            passage(3, "AZD timeline and clips.", similarity=1),
            passage(4, "@clips", "account", key="clips", similarity=1),
        ]
        for query, reason in [("Next wake: check AZD timeline.", "account_prefix"),
                              ("@Azd0k", "account"), ("azd0k", "account")]:
            ranked = rank(query, iter(rows), encounter=True)
            self.assertEqual(ranked[0]["reason"], reason)
            self.assertEqual(ranked[0]["text"], "@AZD0k")
            self.assertEqual(ranked[0]["related_ref"], "call:new")
            self.assertEqual(sum(r["kind"] == "account" for r in ranked), 1)
        self.assertNotIn("score", rows[0])
        self.assertNotIn("reason", rows[1])

    def test_no_guessing_an_ambiguous_or_unverified_handle(self):
        rows = [passage(1, "@arc_25", "account", key="arc_25", similarity=1),
                passage(2, "@Arc5", "account", key="arc5", similarity=1)]
        for query in ["ARC", "arc", "@ARC", "@arc_26", "arc4", "unrelated sentence"]:
            self.assertEqual(rank(query, rows), [])
        self.assertFalse(rank("ARC", [passage(1, "@arch", "account", key="arch")]))
        self.assertFalse(rank("API", [passage(1, "@api_45", "account", key="api_45")]))
        for query in ("lab/ARC", "https://example.org/ARC", "https://example.org/?page=arc_25"):
            self.assertFalse(rank(query, rows[:1], encounter=True))
        self.assertFalse(rank("arc", rows[:1]))
        self.assertEqual(rank("@Arc5", rows)[0]["ref"], "room:2")
        self.assertFalse(rank("search a red giant", [passage(1, "@giant", "account", key="giant")]))

    def test_link_from_accented_page_to_repository_and_back(self):
        url = "https://survey.example.org/path/luger-glass-map/"
        page = passage(1, f"{url}\nLüger–Glass map", "page", key=url)
        repo = passage(2, "lab/luger-glass-map @ abcd", "repository", key="lab/luger-glass-map")
        fork = passage(3, "private/luger-glass-map @ abcd", "repository", key="private/luger-glass-map")
        self.assertEqual(terms("Lu\u0308ger-glass_map"), {"luger", "glass", "map"})
        for url_hint in ("lab/luger-glass-map", "https://github.com/Lab/Luger-Glass-Map.git"):
            matched = rank(url_hint, [fork, page, repo], encounter=True)
            self.assertEqual([(m["turn"], m["reason"]) for m in matched], [(2, "repository"), (1, "identifier")])
        self.assertEqual(rank("Lüger–Glass map", [repo], encounter=True)[0]["ref"], "room:2")
        self.assertEqual(rank("Lüger", [page], encounter=True)[0]["ref"], "room:1")
        self.assertEqual(rank("lab/luger_glass_map", [page], encounter=True)[0]["reason"], "identifier")

    def test_url_boundaries_dedup_and_scope(self):
        url = "https://archive.example.org/Case?version=1"
        pages = [passage(1, url, "page", key=url),
                 passage(2, url, "page", key=url + "#new"),
                 passage(3, url, "page", key=url.lower()),
                 passage(4, url, "page", key=url + "0")]
        hits = rank("See https://ARCHIVE.example.org/Case?version=1", pages, encounter=True)
        self.assertEqual([(p["ref"], p["reason"]) for p in hits], [("room:2", "url")])
        self.assertFalse(rank("https://archive.example.org/Other", pages, encounter=True))
        version = "https://archive.example.org/blue-paper-violet?version=2"
        self.assertFalse(rank(version[:-1] + "1", [passage(5, version, "page", key=version)]))

    def test_project_names_take_priority_over_a_shared_author_and_cosine(self):
        other = passage(1, "Ramsey checked the Comet project.", similarity=.983)
        wanted = passage(2, "Ramsey checked the Nebula project.", similarity=.62)
        for mid_turn in (True, False):
            hits = rank("Ramsey verification of Nebula", [other, wanted], encounter=mid_turn)
            self.assertEqual([p["turn"] for p in hits], [2])
            self.assertFalse(rank("Ramsey verification of Jupiter", [other], encounter=mid_turn))

    def test_version_mismatch_and_sentence_capitalization(self):
        row = passage(1, "Blue flower specimens from 2024.", similarity=.92)
        self.assertFalse(rank("Blue flower specimens", [row], encounter=True))
        self.assertFalse(rank("Blue flower specimens from 2025", [row]))
        self.assertTrue(rank("Blue flower specimens from 2024", [row]))

    def test_weak_or_generic_matches_are_silent(self):
        rows = [passage(1, "Earlier project status for a blue flower.", similarity=.34)]
        for query in ("", " ", "How are you?", "What is the latest project status?", "red flower", "absent"):
            self.assertEqual(rank(query, rows), [])
        self.assertEqual(rank("Blue flower", rows, limit=0), [])
        self.assertEqual(rank("Blue flower", []), [])

    def test_semantic_recall_is_opening_only(self):
        row = passage(1, "The broken telescope was repaired.", similarity=.81)
        query = "how did we fix the damaged instrument?"
        self.assertEqual(rank(query, [row])[0]["reason"], "semantic")
        self.assertFalse(rank(query, [row], encounter=True))
        self.assertFalse(rank("broken telescope", [row], encounter=True))
        self.assertTrue(rank("broken telescope", [row]))
        for bad in [None, False, -1, .1, "high", float("nan"), float("inf"), 3.]:
            self.assertFalse(rank(query, [dict(row, similarity=bad)]))

    def test_repeated_reference_and_output_budget(self):
        rows = [passage(2, "An earlier plan for the Amber car.", similarity=.6),
                passage(2, "Amber car update.", similarity=.8), passage(1, "Amber car summary.", similarity=.55)]
        hits = rank("Amber car", rows, limit=1)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["text"], "Amber car update.")
        self.assertEqual(rank("Amber car", rows), rank("Amber car", reversed(rows)))
        self.assertEqual(len(rank("Amber car", rows)), 2)
        tied = [dict(rows[0], offset=30), dict(rows[1], offset=10, similarity=.6)]
        self.assertEqual(rank("Amber car", tied)[0]["offset"], 10)
        self.assertEqual(rank("Amber car", tied), rank("Amber car", reversed(tied)))
