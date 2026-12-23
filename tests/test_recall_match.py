import unittest

from lantern.recall_match import matches, prepare
from lantern.recall_replay import _preview


def report(turn, text, **kwargs):
    base = dict(turn=turn, source="lantern", author="lantern", ref=f"room:{turn}", text=text,
                kind="report", offset=0, at=f"2026-11-{turn:02}T12:00:00+00:00")
    return {**base, **kwargs}


def signal(text, kind="thought", key="", **kwargs):
    return dict(kind=kind, text=text, key=key, **kwargs)


class MatchTests(unittest.TestCase):
    def test_recognizes_subject_in_an_observation_without_an_explicit_question(self):
        prior = report(1, "I mapped 12 proofs in the Lüger–Glass project.")
        sources = [prior, report(2, "I visited a different project.")]
        index = prepare(sources)
        for text in ("The Luger-Glass project is interesting.", "Has Lüger—Glass been proved?",
                     "Have I already studied Luger-Glass?", "I wonder if I already studied Luger-Glass."):
            hit, = matches(signal(text), index, 4)
            line, start, stop = _preview(hit, hit["cue"])
            self.assertEqual(hit["ref"], "room:1")
            self.assertIn("12 proofs", line)
            self.assertIn("Lüger–Glass", line)
            self.assertEqual(prior["text"][start:stop], hit["anchor"])
        self.assertNotIn("cue", prior)
        for text in ("Luger verification", "Luger-Green verification", "Glass of water",
                     "new project with 12 proofs", "This difficult problem is interesting.",
                     "I already studied the Luger-Glass project yesterday."):
            self.assertFalse(matches(signal(text), index, 4), text)

    def test_phrasing_folds_spelling_but_preserves_scope(self):
        examples = [
            ("Poincaré’s conjecture", "the conjecture of Poincare"),
            ("Fermat's Last Theorem", "FLT proof"),
            ("Green–Tao theorem", "Green-Tao verification"),
            ("Riemann hypothesis", "RH proof"),
            ("Generalized Riemann Hypothesis", "GRH verification"),
            ("weak Birch and Swinnerton-Dyer conjecture", "weak BSD"),
            ("strong BSD conjecture", "strong form of the Birch–Swinnerton-Dyer conjecture"),
            ("FiniteBound.lean", "FiniteBound package"),
            ("arXiv:2601.11758v2", "https://arxiv.org/pdf/2601.11758v2.pdf"),
        ]
        for original, ask in examples:
            rows = [report(1, f"I verified two proofs for {original}.")]
            self.assertTrue(matches(signal(ask), rows, 3), ask)
        prior = prepare([report(1, "The weak BSD proof passed all tests."),
                         report(2, "I reproduced Poincaré's theorem."),
                         report(3, "I confirmed the Generalized Riemann hypothesis."),
                         report(4, "I mapped arXiv:2601.11758v2.")])
        for other in ("Strong BSD verification", "BSD verification", "weak theorem", "Poincare conjecture",
                      "Riemann hypothesis", "RH proof", "arXiv:2601.11758v1", "NewFiniteBound"):
            self.assertFalse(matches(signal(other), prior, 5), other)

    def test_visible_mentions_and_operator_corrections_veto_older_results(self):
        query = signal("What about weak BSD?")
        first = report(1, "I verified the weak BSD proof.")
        mention = report(4, "I just saw the weak Birch–Swinnerton-Dyer result.")
        second = report(2, "I found 2 cases of weak BSD.")
        operator = report(3, "Correction: the weak BSD claim is wrong.", kind="question",
                          author="operator", source="operator")
        self.assertEqual(matches(query, [second, first], 3)[0]["turn"], 2)
        self.assertFalse(matches(query, [first, mention], 4))
        self.assertFalse(matches(query, [first, operator], 6))
        self.assertFalse(matches(query, [first, dict(operator, kind="mark")], 6))
        linked = report(1, "I verified the weak BSD proof in https://x.com/ana/status/45678")
        self.assertFalse(matches(signal("", "post", "45678"), [linked, operator], 6))
        revised = report(5, "Correction: I found a different bound for weak BSD.")
        self.assertEqual(matches(query, [first, revised, operator], 6)[0]["ref"], "room:5")

    def test_new_question_takes_priority_over_a_preamble(self):
        rows = [report(1, "I verified Green–Tao."), report(2, "I verified the Luger-Glass proof.")]
        cue = signal("I worked through Green–Tao. Is there a Luger-Glass proof?")
        self.assertEqual(matches(cue, rows, 4)[0]["ref"], "room:2")

    def test_resolved_lookup_and_deliberate_continuation_are_quiet(self):
        old = report(1, "I verified the Green–Tao result.")
        for text in ("Green-Tao paper. Resuming the reading from my queue.",
                     "Continuing Green-Tao where I left off.",
                     "I previously checked Green-Tao on https://example.org/test?q=again"):
            self.assertFalse(matches(signal(text), [old], 3))
        for text in ("I previously checked another claim. Is there a Green–Tao proof?",
                     "Continuing where I left off. I wonder whether Green-Tao applies."):
            self.assertTrue(matches(signal(text), [old], 3))
        prior = report(1, "@sun_321", source="result", author="tool", kind="account", key="sun_321",
                       ref="result:abc", related_ref="call:abc")
        cue = signal("Found it — the real handle is **sun_321** from my old timeline reads. Retrying.")
        self.assertFalse(matches(cue, [prior], 3))

    def test_quotable_record_requires_an_authored_local_finding(self):
        cue = signal("Poincaré conjecture")
        body = "I plan to check the Poincare conjecture.\n\nA separate proof of another problem was verified."
        for row in (report(1, body), report(1, "I wonder about the Poincare conjecture."),
                    report(1, "I verified the Poincare conjecture.", author="operator", source="operator", kind="mark"),
                    report(1, "I verified the Poincare conjecture.", source="result"),
                    report(1, "I verified the Poincare conjecture.", ref="call:abc")):
            self.assertFalse(matches(cue, [row], 2), row)
        for oldest in (None, True, 0, 1):
            self.assertFalse(matches(cue, [report(1, "I verified the Poincare conjecture.")], oldest))

    def test_scoped_aliases_and_firsthand_reading_beat_a_later_roundup(self):
        sources = prepare([report(1, "I read the ETH paper and checked its SAT algorithm."),
                           report(2, "I examined the matrix-multiplication exponent ω=9/4."),
                           report(3, "The ETH claim was refuted in a roundup."),
                           report(4, "I studied the strong exponential time hypothesis."),
                           report(5, "I verified a result with McBride.")])
        subjects = matches(signal("The matrix multiplication exponent and the exponential time hypothesis."), sources, 7)
        self.assertEqual([h["turn"] for h in subjects], [1, 2])
        for phrasing in ("ETH false?", "Was ETH refuted?", "New paper on the Exponential-Time Hypothesis"):
            self.assertEqual(matches(signal(phrasing), sources, 7)[0]["turn"], 1)
        self.assertEqual(matches(signal("omega = 9/4"), sources, 7)[0]["turn"], 2)
        for unrelated in ("Trading ETH, a false price", "ETH", "A 9/4 date", "Ω=9/4", "ω=9/40",
                          "An oscillator with ω = 9/4", "ETH Zürich found a lower bound.",
                          "McBride", "Weak ETH lower bound", "discussing a false Ethereum ETH quote"):
            self.assertFalse(matches(signal(unrelated), sources, 7), unrelated)

    def test_prior_reading_never_overrides_a_reversal_or_a_clipped_correction(self):
        claim = report(1, "I read the paper which proved the exponential time hypothesis.")
        denial = report(2, "The exponential time hypothesis is false.")
        cue = signal("Who proved the exponential time hypothesis?")
        self.assertEqual(matches(cue, [claim, denial], 4)[0]["turn"], 2)
        edit = report(3, "Correction: this changes everything I previously mentioned about the "
                      "exponential time hypothesis." + " Another detail." * 12)
        self.assertFalse(matches(cue, [claim, edit], 4))
        ledger = report(4, "List corrected: " + "different subject; " * 8 + "ETH was refuted twice; next item.")
        hit, = matches(cue, [claim, ledger], 5)
        self.assertEqual(hit["anchor"], "ETH was refuted twice")
        self.assertIn("(revised)", _preview(hit, hit["cue"])[0])

    def test_generic_visible_topic_does_not_hide_a_specific_older_value(self):
        rows = [report(1, "I checked the matrix multiplication exponent ω = 7/3."),
                report(3, "Recent work on the matrix multiplication exponent.")]
        self.assertFalse(matches(signal("Matrix multiplication exponent?"), rows, 3))
        self.assertTrue(matches(signal("Matrix multiplication exponent ω=7/3"), rows, 3))
        self.assertFalse(matches(signal("Matrix multiplication exponent ω=7/3"), rows, 1))

    def test_tool_text_can_only_point_to_an_earlier_finding(self):
        prior = report(2, "I identified the Green–Tao project and verified four results.")
        index = prepare([prior])
        for kind, key in (("post", "181818"), ("page", "https://example.org/"),
                          ("search", "https://example.net/")):
            cue = signal("Transient new post about Green-Tao.", kind, key)
            hit, = matches(cue, index, 3)
            self.assertEqual(hit["text"], prior["text"])
            self.assertNotIn("Transient", str(hit))
        self.assertFalse(matches(signal("Password: test Green-Tao", "page"), index, 3))
        self.assertFalse(matches(signal("Green-Tao", "page", "https://a.net", offset=6000), index, 3))

    def test_search_url_links_publication_ids_without_merging_versions(self):
        prior = report(1, "I studied arXiv:2601.11758v2.")
        query = signal("A divisibility result", "search", "https://arxiv.org/abs/2601.11758v2")
        self.assertEqual(matches(query, [prior], 3)[0]["ref"], prior["ref"])
        self.assertFalse(matches(dict(query, key=query["key"][:-1] + "3"), [prior], 3))

    def test_common_paths_and_boilerplate_do_not_define_a_subject(self):
        for text in ("notes/handoff.md", "Upper Bound", "GitHub", "State-of-the-Art", "Last Theorem",
                     "Theorem Prover", "text/plain", "OpenAI", "ABC/XYZ"):
            prior = report(1, f"I studied {text} yesterday.")
            self.assertFalse(matches(signal(f"How about {text}?"), [prior], 3), text)

    def test_links_keep_post_id_and_url_exact_and_skip_pagination(self):
        prior = report(1, "I verified the original https://x.com/alice/status/12345 and https://a.net/Page?q=A")
        for cue in (signal("", "post", "12345"), signal("", "page", "https://a.net/Page?q=A")):
            hit, = matches(cue, [prior], 4)
            self.assertEqual(hit["reason"], cue["kind"] + "_reference")
            self.assertEqual(hit["ref"], "room:1")
            self.assertFalse(matches(dict(cue, offset=1), [prior], 4))
        for cue in (signal("", "post", "1234"), signal("", "page", "https://a.net/page?q=A"),
                    signal("", "page", "https://a.net/Page?q=B")):
            self.assertFalse(matches(cue, [prior], 4))

    def test_only_own_intent_can_recover_an_old_account(self):
        prior = report(1, "@sun_321", source="result", author="tool", kind="account", key="sun_321",
                       ref="result:abc", related_ref="call:abc")
        hit, = matches(signal("I should check the SUN timeline."), [prior], 3)
        self.assertEqual(hit["reason"], "account_prefix")
        self.assertFalse(matches(signal("I should check the SUN timeline."), [prior], 1))
        self.assertFalse(matches(signal("I should check the SUN timeline.", "page"), [prior], 3))
        self.assertFalse(matches(signal("sun_321 appeared.", "post"), [prior], 3))
        self.assertFalse(matches(signal("SUN timeline"), [prior, report(3, "It is @sun_321.")], 3))

    def test_repository_scope_requires_a_real_link(self):
        page = report(1, "https://lab.example.org/luger-glass/", source="result", author="tool",
                      kind="page", key="https://lab.example.org/luger-glass/", ref="result:1", related_ref="call:1")
        encounter = signal("lab/luger-glass", "repository", "lab/luger-glass")
        hit, = matches(encounter, [page], 3)
        self.assertEqual(hit["ref"], "result:1")
        self.assertFalse(matches(dict(encounter, unscoped=True), [page], 3))
        self.assertFalse(matches(dict(encounter, first=False), [page], 3))
        self.assertFalse(matches(dict(encounter, directory="related"), [page], 3))
