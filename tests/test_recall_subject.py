"""Subject matches use already eligible evidence in a single room."""

import unittest

from lantern.recall_subject import repository_leads


REPO = "lab/mars-survey"
PATH = "projects/07-red-dunes/src/SeasonalAlbedo"


def record(n, kind, **extra):
    source = "lantern" if kind == "report" else "result"
    return dict(kind=kind, ref=f"{source}:{n}", turn=n, at=f"2026-10-{n:02d}", source=source, **extra)


def operation(n, directory="", key=REPO, **extra):
    return record(n, "repository", key=key, text=f"{key} @ revision", directory=directory, **extra)


def page(n, url):
    return record(n, "page", key=url, text=url, related_ref=f"call:{n}")


class RepositorySubjectTests(unittest.TestCase):
    def test_first_root_visit_can_find_a_landing_page_but_not_a_subpage(self):
        home = page(1, "https://science.example.org/~alice/mars_survey/")
        newer = [page(2, "https://science.example.org/~alice/mars-survey/further/index.html"),
                 page(3, "https://github.com/lab/mars-survey/blob/main/statements/Craters.lean"),
                 page(4, "https://github.com/fork/mars-survey/"),
                 page(5, "https://fork.github.io/mars-survey/")]
        hit, = repository_leads(operation(9), iter([home, *newer]))
        self.assertEqual((hit["ref"], hit["reason"]), (home["ref"], "identifier"))
        self.assertFalse(repository_leads(operation(9), newer))
        self.assertFalse(repository_leads(operation(9), [home], first=False))
        self.assertFalse(repository_leads(operation(9), [home, operation(2)]))
        self.assertFalse(repository_leads(operation(9), [home, operation(2, key="other/mars-survey")]))
        self.assertNotIn("reason", home)

    def test_same_project_does_not_establish_the_same_topic(self):
        rows = [page(1, "https://example.org/mars-survey/"),
                page(2, "https://github.com/lab/mars-survey/blob/main/statements/OtherProblem.lean"),
                page(3, "https://example.org/mars-survey/further/index.html")]
        for path in ["projects/07-red-dunes", PATH, PATH + "/src/P"]:
            for previously_seen in [[], [operation(4)]]:
                self.assertFalse(repository_leads(operation(9, path), rows + previously_seen))

    def test_a_report_requires_both_a_subject_mention_and_a_prior_operation(self):
        old = operation(3, PATH)
        text = "We studied seasonal albedo and determined it varies with the dust cover."
        passage = record(3, "report", text=text, offset=831)
        op = operation(9, PATH)
        hit, = repository_leads(op, [old, passage])
        self.assertEqual((hit["reason"], hit["ref"], hit["related_ref"], hit["offset"], hit["text"]),
                         ("subject", passage["ref"], old["ref"], 831, text))
        self.assertIn("seasonal albedo", hit["cue"])
        self.assertNotIn("related_ref", passage)
        for rows in ([old], [passage], [old, dict(passage, turn=4)],
                     [old, dict(passage, text="We saw seasonal dust and albedo changes.")],
                     [dict(old, directory=PATH.lower()), passage],
                     [dict(old, key="fork/mars-survey"), passage],
                     [old, operation(3, PATH, key="other/mars-survey"), passage],
                     [old, operation(3, PATH.replace("07-red", "06-blue")), passage],
                     [dict(old, directory=PATH.replace("07-red", "06-blue")), passage]):
            self.assertFalse(repository_leads(op, rows))

    def test_support_numbered_directories_and_marked_reports_without_promoting_a_question(self):
        d = "projects/07-red-dunes"
        old = operation(2, d)
        report = record(2, "report", text="The red–dunes survey found 70 active sites.")
        mark = dict(report, kind="mark", is_report_chunk=True)
        self.assertEqual(repository_leads(operation(8, d), [old, mark])[0]["ref"], report["ref"])
        for kind in ["question", "mark", "thread"]:
            self.assertFalse(repository_leads(operation(8, d), [old, dict(report, kind=kind)]))

    def test_only_exact_owner_and_specific_path_can_match_a_previous_page(self):
        filename = PATH + "/SeasonalBounds.lean"
        url = "https://github.com/Lab/Mars-Survey/blob/main/" + filename
        op = operation(9, paths=[filename])
        hit, = repository_leads(op, [page(1, url)])
        self.assertEqual((hit["reason"], hit["related_ref"]), ("subject", "call:1"))
        for bad in (url.lower(), url.replace("Lab/", "fork/"), url + ".old",
                    url + "?ref=test", url.replace("07-red", "06-blue")):
            self.assertFalse(repository_leads(op, [page(1, bad)]))
        for generic in ("Main.lean", "README.md", "Statements.lean", "test.py", "a12345.txt"):
            path = PATH + "/" + generic
            self.assertFalse(repository_leads(operation(9, paths=[path]),
                             [page(1, url.replace(filename, path))]))

    def test_choose_one_latest_matching_finding_for_the_selected_files(self):
        files = [PATH + "/DustFluxBound.lean", PATH + "/ThermalCurve.lean"]
        entry = operation(2, paths=files)
        earlier = record(2, "report", text="We now have DustFluxBound.")
        later = record(4, "report", text="ThermalCurve gives the strongest result.")
        hits = repository_leads(operation(9, paths=files),
                                [entry, earlier, operation(4, paths=files[1:]), later])
        self.assertEqual([h["ref"] for h in hits], [later["ref"]])
