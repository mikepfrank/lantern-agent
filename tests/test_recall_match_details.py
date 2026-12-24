"""Private match explanations for reminders admitted by the live selector."""

import json
import unittest
from unittest.mock import patch

from lantern import recall_live_select, recall_live_trial as trial
from lantern.recall_diagnostics import validated
from lantern.recall_rank import word_match
import test_recall_live_select as selectors
import test_recall_pilot as pilot


class MatchDetailsTests(unittest.TestCase):
    setUp = selectors.LiveSelectTests.setUp
    ask = pilot.PilotTests.ask
    command = pilot.PilotTests.command
    start = selectors.LiveSelectTests.start
    hints = selectors.LiveSelectTests.hints

    def admit(self, question, *, legacy=False):
        window = self.command("live-start")
        turn = self.start(question)
        with patch("lantern.recall_similar.candidates", return_value=[]):
            item, = self.hints(turn, oldest=3)
        if legacy:
            item.pop("match", None)
        self.assertTrue(trial.claim(self.state, self.thread, turn, window["id"],
                                    [item], item["estimated_tokens"]))
        return item

    def receipt(self, flag="--show-matches"):
        result = self.command("live-status", flag)
        receipt, = result["receipts"]
        item, = receipt["items"]
        return item

    def test_lexical_evidence_covers_the_scored_passage_beyond_the_preview(self):
        report = ("Thanks. The only move was to take the bishop, but the game was even. "
                  "To save Astra some digging, I kept the logs. " + "The rook moved. " * 10
                  + "The two position strings came from a parser failure.")
        ref = self.ask("Chess?", report)
        item = self.admit("Thanks, Astra. But could two similar strings explain the failure?")
        self.assertEqual((item["ref"], item["reason"]), (ref, "lexical"))
        self.assertNotIn("failure", item["preview"])
        normal = self.receipt("--results")
        trace = normal["match"]
        self.assertEqual((trace["query_terms"], trace["shared_terms"]), (8, 6))
        self.assertAlmostEqual(trace["score"], .5 + .15 * 6 / 8)
        self.assertNotIn("matched_terms", normal)
        ledger = (self.state / "recall" / "live-v1.sqlite").read_bytes().lower()
        for word in ("thanks", "astra", "failure", "bishop", "explain"):
            self.assertNotIn(word, json.dumps(normal).lower())
            self.assertNotIn(word.encode(), ledger)

        details = self.receipt()
        self.assertCountEqual(details["matched_terms"], ["thanks", "but", "astra", "two", "strings", "failure"])
        self.assertCountEqual(details["required_terms"], ["thanks", "but", "astra"])
        self.assertNotIn("bishop", json.dumps(details))
        self.assertEqual(self.receipt("--results"), normal)

    def test_alias_explains_the_original_spelling_and_refuses_changed_evidence(self):
        ref = self.ask("Study?", "The ETH preprint is in and the core is read. Here is my complexity analysis.")
        item = self.admit("Did you learn anything surprising about the exponential time hypothesis?")
        self.assertEqual((item["ref"], item["reason"]), (ref, "prior_work"))
        self.assertNotIn("matched_cue", self.receipt("--results"))
        self.assertEqual(self.receipt()["matched_cue"], "ETH")
        # Preserve the original length so offsets alone cannot detect the edit.
        with self.store._connect(write=True) as db:
            db.execute("UPDATE events SET text=replace(text,'ETH','XYZ') WHERE id=?", (int(ref[5:]),))
        changed = self.receipt()
        self.assertEqual(changed["match_status"], "unavailable")
        self.assertNotIn("matched_cue", changed)
        self.assertNotIn("XYZ", json.dumps(changed))

    def test_legacy_receipts_do_not_guess_the_match(self):
        self.ask("Analysis?", "A spectrum includes sodium and calcium.")
        self.admit("sodium calcium", legacy=True)
        item = self.receipt()
        self.assertEqual(item["match_status"], "unrecorded")
        self.assertNotIn("matched_terms", item)

    def test_receipt_whitelist_and_long_matches(self):
        self.assertEqual(validated({"score": float("nan"), "indices": [0, "words"],
                                    "required": [False], "cue_type": ["subject"], "query": "private",
                                    "cosine": float("inf"), "offset": -1, "direct_key": 1}), {})
        words = [f"term{i}" for i in range(90)]
        trace = validated(word_match(" ".join(words * 2), set(words), {words[7]}))
        self.assertEqual(trace["shared_terms"], 90)
        self.assertEqual(len(trace["indices"]), 64)
        self.assertEqual(trace["required"], [7])

    def test_exclusion_precedes_ranking_and_does_not_store_the_question(self):
        self.command("live-start")
        turn = self.start("A puzzle which you can answer by looking it up.")
        codes = set()
        with patch.object(recall_live_select, "simulate") as rank:
            self.assertFalse(recall_live_select.select(self.state, self.thread, turn, 1, (), (),
                                                       diagnostics=codes))
            rank.assert_not_called()
        trial.record_opening(self.state, self.thread, turn, 1, "quiet", 4, diagnostics=codes)
        report = self.command("live-status", "--show-matches")
        self.assertEqual(report["diagnostics"], {"authority_language": 1, "opening_excluded": 1})
        self.assertNotIn("puzzle", json.dumps(report))

    def test_semantic_support_uses_scored_sentence_and_labels_cosine_separately(self):
        ref = self.ask("Science?", "A longer introduction. I studied seven variants of AI systems before 5 pm.")
        self.ask("Ready?", "Yes.")
        self.command("live-start")
        turn = self.start("Did we evaluate seven AI variants before 5 pm?")

        def local(state, thread, query, eligible, **kwargs):
            return [dict(row, similarity=.79) for row in eligible if row["ref"] == ref]

        with patch("lantern.recall_similar.candidates", side_effect=local):
            item, = self.hints(turn, oldest=3)
        self.assertTrue(trial.claim(self.state, self.thread, turn, 1, [item], item["estimated_tokens"]))
        details = self.receipt()
        self.assertEqual(details["reason"], "semantic")
        self.assertEqual(details["match"]["cosine"], .79)
        self.assertNotIn("score", details["match"])
        self.assertCountEqual(details["matched_terms"], ["seven", "variants"])
        self.assertCountEqual(details["required_terms"], ["ai", "5"])

    def test_repository_scope_explains_a_milestone_without_query_words(self):
        self.ask("Survey?", "In lab/civic-trees I mapped the prior 20 statements.")
        self.admit("lab/civic-trees proof verification")
        details = self.receipt()
        self.assertEqual(details["reason"], "milestone")
        self.assertEqual(details["matched_cue"], "lab/civic-trees")

    def test_url_parameters_are_hidden_even_in_private_output(self):
        self.ask("Birds?", "Please see https://example.org/path?project=pelican&contact=astrid for a note.")
        self.admit("pelican note")
        details = self.receipt()
        self.assertNotIn("pelican", json.dumps(details))
        self.assertCountEqual(details["matched_terms"], ["[redacted]", "note"])
