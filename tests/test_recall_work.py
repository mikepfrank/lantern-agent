"""An old reading can still matter after a newer, superficial mention."""

import unittest
from unittest.mock import patch

from lantern import recall_hybrid, recall_policy
from lantern.recall_encounter import EncounterIndex
from lantern.recall_replay import lead
from test_recall_match import report, signal


QUESTION = "Did we learn something unexpected about the exponential time hypothesis?"
STUDY = "The ETH preprint is in and the core is read."


def operator(turn, text):
    return report(turn, text, author="operator", source="operator", kind="question")


def opening(rows, query=QUESTION, *, oldest=6, codes=None):
    return list(recall_policy.opening(rows, None, "operator", query, "2026-12-21", oldest, (),
                                      diagnostics=codes))


def encounter(rows, query=QUESTION, *, oldest=6, codes=None, **flags):
    window = dict(seen_refs=set(), recent=set(), diagnostics=codes if codes is not None else set(), **flags)
    index = EncounterIndex(rows)
    return index.choose([signal(query, index=1)], oldest, window, verify=lambda _: True)[0]


class WorkTests(unittest.TestCase):
    def setUp(self):
        self.paper = report(2, STUDY + " Here is my complexity analysis.", import_names=("eth-sample.pdf",))
        self.rows = [
            report(1, "The complexity paper on ETH failed to download."),
            self.paper,
            report(4, "Ledger corrected: ETH was refuted twice, independently."),
            report(6, "I saw an announcement that the exponential time hypothesis is false."),
            report(7, "The roundup mentioned the ETH refutation again."),
        ]

    def test_first_encounter_and_recovery_after_a_missed_opportunity(self):
        for rows in (self.rows[:3], self.rows):
            for choose in (opening, encounter):
                codes = set()
                item, = choose(rows, codes=codes)
                self.assertEqual((item["ref"], item["reason"]), ("room:2", "prior_work"))
                self.assertTrue({"prior_work", "receipt"} <= codes)
                if "preview" not in item:
                    item = lead(item, QUESTION, 6)
                self.assertEqual(item["preview_length"], len(STUDY))
                self.assertIn(STUDY, item["preview"])
                self.assertNotIn("eth-sample.pdf", str(item))
                self.assertNotIn("refuted", item["preview"])

    def test_subsequent_reading_or_explicit_operator_reminder_suppresses_the_same_work(self):
        for recent in (report(8, "I read the exponential time hypothesis preprint."),
                       operator(8, "You previously read the exponential time hypothesis paper."),
                       operator(8, "On turn 2 you already imported the paper and read its core."),
                       report(8, "I read this before (room:2)."),
                       report(8, "I verified /work/imports/eth-sample.pdf today.")):
            for choose in (opening, encounter):
                codes = set()
                self.assertFalse(choose(self.rows + [recent], codes=codes), recent)
                self.assertIn("visible_work", codes, recent)
        self.assertFalse(encounter(self.rows, recent_refs={"room:2"}))
        self.assertFalse(opening(self.rows, oldest=2))

    def test_completed_reading_beats_import_and_weak_report(self):
        rows = self.rows + [report(3, "I downloaded the exponential time hypothesis paper."),
                            report(5, "I read the exponential time hypothesis paper.")]
        self.assertEqual(encounter(rows)[0]["turn"], 2)
        rows[1] = dict(self.paper, import_names=("unrelated.pdf",))
        self.assertEqual(encounter(rows)[0]["turn"], 5)
        self.assertEqual(encounter([rows[-2]])[0]["turn"], 3)

    def test_corrections_negation_and_unrelated_actions_do_not_qualify(self):
        for choose in (opening, encounter):
            self.assertFalse(choose([self.paper, operator(3, "You never read the ETH paper about SAT.")],
                                    "ETH paper about SAT?"))
            self.assertEqual(choose([*self.rows, operator(8, "I read the ETH paper about SAT.")])[0]["turn"], 2)
            uncertain = report(8, "I wonder whether I read the ETH paper about SAT.")
            self.assertEqual(choose([*self.rows, uncertain])[0]["turn"], 2)
            mixed = report(1, "I read the ETH paper about SAT, it was invalid.")
            revised = report(3, "Correction: the exponential time hypothesis proof is valid.")
            self.assertNotIn("room:1", [h["ref"] for h in choose([mixed, revised])])
        for text in ("Correction: I read the wrong paper on the exponential time hypothesis.",
                     "I never read the exponential time hypothesis paper.",
                     "Correction: I was mistaken about the exponential time hypothesis."):
            for choose in (opening, encounter):
                self.assertFalse(choose(self.rows + [report(5, text)]), text)
        for early in ("I wonder whether I read the exponential time hypothesis paper.",
                      "I read an article. The exponential time hypothesis was in another list.",
                      "If I read the exponential time hypothesis paper I could compare them.",
                      "I tried to download the exponential time hypothesis report and failed.",
                      "I read an exponential time hypothesis article which proved the old claim."):
            self.assertFalse(encounter([report(2, early), *self.rows[2:]]), early)
        self.assertFalse(encounter([self.paper], "Was strong ETH refuted?"))
        self.assertFalse(encounter([self.paper], "Is the ETH wallet price false?"))

    def test_two_subjects_keep_their_own_records(self):
        rows = [*self.rows[:3], report(3, "I studied the matrix multiplication exponent.")]
        hits = encounter(rows, "The matrix multiplication exponent and the exponential time hypothesis.")
        self.assertEqual([hit["turn"] for hit in hits], [2, 3])
        self.assertFalse(encounter(rows, "I previously read the exponential time hypothesis paper."))

    def test_opening_recognizes_full_names_and_symbols(self):
        for topic, cue in [("the prime number theorem", "PNT proof?"),
                           ("Fermat's last theorem", "What was the FLT proof?"),
                           ("CatalanNumbers", "What is CatalanNumbers?")]:
            for choose in (opening, encounter):
                hit, = choose([report(1, f"I studied {topic}.")], cue)
                self.assertEqual(hit["reason"], "prior_work", topic)


class HybridTests(unittest.TestCase):
    def setUp(self):
        self.query = "Did we ever investigate the seasonal polar dust patterns?"
        self.study = report(1, "I studied seasonal dust deposits near the Martian pole.")

    def related(self, score, *extra, query=None):
        codes = set()
        with patch.object(recall_hybrid.recall_similar, "candidates",
                          return_value=[dict(self.study, similarity=score)]) as encoder:
            hit = recall_hybrid.related(None, "t", query or self.query, [self.study, *extra], 4, codes, None)
            return hit, codes, encoder.called

    def test_local_similarity_with_shared_terms_and_direct_evidence(self):
        hit, codes, called = self.related(.59)
        self.assertTrue(called and hit["tentative"])
        self.assertEqual(hit["ref"], "room:1")
        self.assertIn("semantic", codes)
        self.assertFalse(self.related(.2)[0])
        self.assertFalse(self.related(.99, report(4, "I read the seasonal dust study."))[0])
        self.assertTrue(self.related(.8, report(4, "I read an unrelated paper. I saw the dust topic."))[0])
        self.assertFalse(self.related(.99, operator(3, "Correction: wrong dust observations."))[0])
        self.assertFalse(self.related(.99, query="A different seasonal dust experiment in 2018?")[0])
        self.assertFalse(self.related(.99, query="Did we measure extinction in the galaxy?")[0])
        self.study["text"] = "I plan to look for seasonal dust deposits."
        self.assertFalse(self.related(.99)[0])

    def test_never_relax_exact_scope_or_embed_private_and_external_cues(self):
        for question in ("Compare arXiv:2201.11222v2", "Who owns lab/dust?",
                         "I read a heritage file on dust deposits", "May I have approval for the dust project?"):
            self.assertFalse(self.related(.99, query=question)[2])
        index = EncounterIndex([self.study])
        window = dict(seen_refs=set(), recent=set())
        with patch.object(recall_hybrid.recall_similar, "candidates", return_value=[]) as search:
            index.choose([signal(self.query, kind="page", index=1)], 3, window,
                         local=(None, "t"), verify=lambda _: True)
            search.assert_not_called()
            index.choose([signal(self.query, index=1), signal(self.query, index=2)], 3, window,
                         local=(None, "t"), verify=lambda _: True)
            search.assert_called_once()

    def test_distinctive_section_in_a_confirmed_import_report_can_locate_it(self):
        self.study.update(text="**The map of seasonal polar dust.**\n\nBody text.", offset=640)
        self.assertFalse(self.related(.6)[0])
        self.study.update(import_names=("dataset.pdf",))
        hit, _, _ = self.related(.6)
        self.assertEqual(hit["anchor"], "**The map of seasonal polar dust.**")
        self.assertFalse(self.related(.52)[0])
        self.assertFalse(self.related(.9, operator(5, "You already read /work/imports/dataset.pdf."))[0])
        self.assertTrue(self.related(.9, operator(5, "See /work/imports/dataset.pdf.gz"))[0])
        self.study.update(text="**The map of seasonal polar dust.** More on this topic.\n\nCorrection: cloud height.")
        self.assertTrue(self.related(.7)[0])
        self.study["text"] = "**The map of seasonal polar dust.** " + "More details. " * 20 + "Error correction."
        self.assertTrue(self.related(.7)[0])
        self.assertFalse(self.related(.7, operator(3, "Correction: wrong polar dust paper."))[0])
        self.study.update(text="**The seasonal polar dust.** The reviewer approved this.")
        self.assertFalse(self.related(.9)[0])
