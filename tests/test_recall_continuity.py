import unittest

from lantern.recall_continuity import milestones


def report(n, text, **fields):
    row = dict(kind="report", source="lantern", author="lantern", ref=f"room:{n}", offset=0,
               text=text, turn=n, at=f"2026-04-{n:02}T00:00:00.000000+00:00")
    return dict(row, **fields)


class ContinuityTests(unittest.TestCase):
    def setUp(self):
        self.first = report(1, "I mapped the 27 statements in the Lüger–Glass project.")
        self.second = report(2, "Luger-Glass: proof checks passed. The origin of the appendix remains open.")
        self.topic = "Revisit the Luger–Glass verification"

    def test_one_original_passage_per_turn_in_sequence(self):
        rows = [self.second, self.first, dict(self.first, offset=16, kind="mark")]
        hits = milestones(self.topic, reversed(rows), oldest=5)
        self.assertEqual([r["turn"] for r in hits], [1, 2])
        self.assertIn("27 statements", hits[0]["anchor"])
        self.assertIn("remains open", hits[1]["anchor"])
        for i, original in enumerate((self.first, self.second)):
            self.assertEqual(hits[i]["reason"], "milestone")
            self.assertIn(hits[i]["anchor"], original["text"])
            self.assertEqual(hits[i]["text"], original["text"])
            self.assertNotIn("reason", original)

    def test_named_theorem_symbol_filename_and_project_boundaries(self):
        text = "I confirmed the two cases of Béla’s theorem in the FiniteBound package."
        for query in ("What do we know of Bela's theorem?", "FiniteBound.lean", "Next step: FiniteBound"):
            self.assertTrue(milestones(query, [report(1, text)], oldest=3), query)
        self.assertFalse(milestones("Bela's conjecture", [report(1, text)], oldest=3))
        self.assertFalse(milestones("NewFiniteBound.lean", [report(1, text)], oldest=3))
        self.assertTrue(milestones("Be\u0301la’s theorem", [report(1, text)], oldest=3))
        strong = report(2, "Lüger's strong Branch conjecture was proved.")
        self.assertFalse(milestones("Luger weak Branch conjecture", [strong], oldest=3))
        for cue in ("Luger", "Luger verification", "Luger-Green checks",
                    "What are the latest updates?", "Luger–Glass 2027"):
            self.assertFalse(milestones(cue, [dict(self.first, similarity=.99)], oldest=2), cue)

    def test_project_cues_need_explicit_owner_and_research_focus(self):
        row = report(1, "Under /selections/lab/civic-trees/ I mapped the 21 statements and their proofs.")
        self.assertTrue(milestones("lab/civic-trees proof verification", [row], oldest=3))
        for cue in ("lab/civic-trees", "fork/civic-trees proof verification",
                    "lab/civic-trees proof verification of OtherBound"):
            self.assertFalse(milestones(cue, [row], oldest=3), cue)
        distant = report(1, "Next up: lab/civic-trees.\n\nIn lab/other, 21 statements were verified.")
        self.assertFalse(milestones("lab/civic-trees proof verification", [distant], oldest=3))
        for gap in (" ", " Text." * 45):
            other = report(1, "Visit lab/civic-trees." + gap + " In lab/other I verified 12 statements.")
            self.assertFalse(milestones("lab/civic-trees proof verification", [other], oldest=3))

    def test_unmarked_operator_correction_suppresses_old_study(self):
        from lantern.recall_policy import opening
        correction = report(3, "Correction: Luger-Glass has 26 cases.", kind="question",
                            source="operator", author="operator")
        for oldest in (3, 4):
            rows = [self.first, correction]
            self.assertFalse(milestones(self.topic, rows, oldest=oldest))
            self.assertFalse(list(opening(rows, None, "operator", self.topic, None, oldest, ())))

    def test_repository_result_as_last_resort_only_with_exact_corresponding_title(self):
        cue = "lab/civic-trees proof verification"
        row = report(2, "Civic Trees: I mapped the 27 statements.")
        op = report(2, "lab/civic-trees", key="lab/civic-trees", source="result", author="tool",
                    kind="repository", ref="result:op", related_ref="call:op",
                    at="2026-04-01T23:59:00.000000+00:00")
        item, = milestones(cue, [op, row], oldest=5)
        self.assertEqual((item["ref"], item["related_ref"]), ("room:2", "result:op"))
        self.assertNotIn("related_ref", row)
        for others in ([op, dict(row, text="Civic study: I mapped the 27 statements.")],
                       [row, op, dict(op, key="fork/civic-trees", turn=1)],
                       [row, op, dict(op, key="lab/cities")], [row, op, op],
                       [row, dict(op, turn=1)], [row, dict(op, related_ref=None)],
                       [row, dict(op, at=row["at"])], [row, op, report(2, "Also in lab/other.")]):
            self.assertFalse(milestones(cue, others, oldest=5))
        direct = report(1, "In lab/civic-trees I mapped the prior 20 statements.")
        self.assertEqual([r["turn"] for r in milestones(cue, [op, row, direct], oldest=5)], [1])

    def test_distinct_claims_survive_but_visible_or_repeated_ones_do_not(self):
        rows = [self.first, self.second, report(3, self.second["text"])]
        self.assertEqual([r["turn"] for r in milestones(self.topic, rows, oldest=4)], [1, 3])
        self.assertEqual([r["turn"] for r in milestones(self.topic, rows, oldest=3)], [1])
        self.assertFalse(milestones(self.topic, rows, oldest=1))
        self.assertFalse(milestones(self.topic, rows, oldest=None))
        rows.append(report(4, "Next wake: check Lüger–Glass again."))
        self.assertEqual([r["turn"] for r in milestones(self.topic, rows, oldest=4)], [1, 3])

    def test_latest_correction_cuts_off_older_claims(self):
        corrected = report(3, "Correction: Lüger–Glass has 26 cases.", kind="mark",
                           author="operator", source="operator")
        rows = [self.first, self.second, corrected]
        self.assertEqual([r["turn"] for r in milestones(self.topic, rows, oldest=4)], [3])
        self.assertFalse(milestones(self.topic, rows, oldest=3))

    def test_distinct_counts_and_bounded_excerpts(self):
        prefix = "More preliminaries. " * 38
        rows = [report(n, prefix + f"Luger–Glass: I found {n} cases.") for n in range(1, 4)]
        hits = milestones(self.topic, rows, oldest=4)
        self.assertEqual([r["turn"] for r in hits], [2, 3])
        self.assertIn("3 cases", hits[1]["anchor"])
        self.assertLessEqual(len(hits[1]["anchor"]), 140)

    def test_only_dated_authored_records_with_local_evidence(self):
        for changes in (dict(turn=None), dict(at=None), dict(source="operator"), dict(kind="page"),
                        dict(kind="mark", author="service", source="service"), dict(ref="call:123")):
            self.assertFalse(milestones(self.topic, [dict(self.first, **changes)], oldest=4))
        other = report(1, "Luger showed up again.\n\nGlass reports: 27 statements passed.")
        self.assertFalse(milestones(self.topic, [other], oldest=4))
