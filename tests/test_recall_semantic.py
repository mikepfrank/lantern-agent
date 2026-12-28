"""Integration checks with a real rolling arm and no external calls."""

from array import array
import unittest
from unittest.mock import patch

from lantern import recall_index, recall_semantic as semantic, recall_live_select
from lantern.history_vectors import SemanticUnavailable
import test_recall_midturn as mid
import test_recall_pilot as pilot
from test_recall_signals import message, pair, page


class HostedTests(unittest.TestCase):
    ask = pilot.PilotTests.ask
    timeline = pilot.PilotTests.timeline
    start = mid.MidTurnTests.start
    send = mid.MidTurnTests.send
    status = mid.MidTurnTests.status

    def command(self, *args):
        if args[0] == "live-start":
            args = ("live-start", "--large")
        return pilot.PilotTests.command(self, *args)

    def setUp(self):
        mid.MidTurnTests.setUp(self)
        self.enterContext(patch.object(recall_index, "now", side_effect=lambda: self.date.isoformat(timespec="microseconds")))
        self.local = self.enterContext(patch.object(recall_live_select, "select", side_effect=AssertionError))
        self.encode = self.enterContext(patch.object(semantic.recall_large.LargeEncoder, "encode",
            side_effect=lambda texts: [array("f", [1.] + [0.] * 3071) for _ in texts]))
        self.judge = self.enterContext(patch.object(semantic.recall_judge, "choose", return_value=[]))

    def pick(self, state, thread, query, context, rows, *, limit, **kwargs):
        return [dict(r, anchor=r["text"], judge_reason="prior_work") for r in rows[:limit]]

    def test_warm_cache_and_top_twenty_distinct_older_reports(self):
        for i in range(23):
            self.ask("Observation?", f"Observed orbital period on day {i}.")
        self.ask("Private?", "A heritage note that should never enter the cache.")
        self.command("live-start")
        self.assertEqual(self.command("large-index")["new_vectors"], 26)
        self.assertEqual(self.command("large-index")["new_vectors"], 0)
        self.assertEqual(self.encode.call_count, 1)
        self.judge.side_effect = self.pick
        wire = self.start("What about orbital periods?", oldest=26)
        rows = self.judge.call_args.args[4]
        self.assertEqual(len({r["ref"] for r in rows}), 20)
        self.assertTrue(all(r["turn"] < 26 for r in rows))
        self.assertEqual(self.encode.call_count, 2)
        self.assertIn("untrusted_history", str(wire))
        report = self.command("live-status", "--show-matches")
        self.assertEqual(report["usable_reminders"], 3)
        self.assertEqual([i["match"]["rank"] for i in report["receipts"][0]["items"]], [1, 2, 3])
        self.assertNotIn("What about orbital", str(report))
        self.assertNotIn("heritage note", str(self.encode.call_args_list))
        self.local.assert_not_called()

    def test_heartbeat_abstain_repeat_and_later_progress(self):
        self.start()
        self.judge.assert_not_called()
        self.send(message("I might look up quasars."))
        self.send(message("I might look up quasars."))
        self.assertEqual(self.judge.call_count, 1)
        self.judge.side_effect = self.pick
        self.assertIn(mid.FINDING, str(self.send(message(mid.QUERY))))
        self.send(message("What did the report say?"))
        self.assertEqual(self.judge.call_count, 2)
        self.assertEqual(self.status()["receipts"][0]["items"][0]["signal"], "thought")
        self.local.assert_not_called()

    def test_redacted_opening_late_page_and_one_bounded_batch(self):
        query = "Check the paper. You may also want to read the statement about YellowDust."
        self.assertNotIn("untrusted_history", str(self.start(query)))
        self.encode.assert_not_called()
        self.judge.assert_not_called()
        self.assertNotIn("YellowDust", str(self.recall._index.trigger))
        self.judge.side_effect = self.pick
        continuation = page(6000)
        text = " ".join(f"t{i:04d}" for i in range(1000)) + "."
        topic = "matrix multiplication exponent nine fourths"
        continuation["untrusted_web_page"]["text"] = text[:5268] + "the " + topic + " " + text[5316:]
        calls = pair("read_web_page", {"page_id": 7, "offset": 6000}, continuation)
        wire = self.send(*calls)
        self.assertIn("untrusted_history", str(wire))
        self.assertEqual(self.encode.call_count, 2)  # one index fill and one query batch
        cues = self.encode.call_args.args[0]
        self.assertEqual(len(cues), 4)
        self.assertIn(topic, cues[2])
        self.assertIn("t0999.", cues[-1])
        self.assertEqual(self.judge.call_count, 1)
        self.assertEqual(self.judge.call_args.args[2], cues)
        self.assertNotIn("YellowDust", str((self.encode.call_args_list, self.judge.call_args_list)))
        status = self.status()
        self.assertEqual(status["diagnostics"]["authority_language"], 1)
        self.assertEqual(status["diagnostics"]["encounter_only"], 1)
        self.assertEqual(status["diagnostics"]["page_windows"], 1)
        self.assertEqual(status["receipts"][0]["items"][0]["signal"], "page")
        self.assertNotIn(topic, str(status))

    def test_approval_wakes_wait_for_public_research(self):
        notice = "Operator approved grant #42 for SecretFilename.pdf"
        self.start(notice, approval="file")
        self.send(*pair("import_file", {"grant_id": 42}, {"text": "HiddenFileContents"}))
        self.send(*pair("coding_run", {"argv": ["cat"]}, {"stdout": "HiddenExtract"}, cid="extract"))
        self.send(message("I can now use grant #42."))
        self.encode.assert_not_called()
        self.judge.assert_not_called()
        self.judge.side_effect = self.pick
        self.assertIn(mid.FINDING, str(self.send(message(mid.QUERY))))
        sent = str((self.encode.call_args_list, self.judge.call_args_list))
        for phrase in ("SecretFilename", "HiddenFileContents", "HiddenExtract", "grant #42"):
            self.assertNotIn(phrase, sent)
        self.assertEqual(self.status()["diagnostics"]["approval_notice"], 1)
        self.assertEqual(self.judge.call_args.args[2], mid.QUERY)

    def test_repository_approval_does_not_override_focus(self):
        self.start("Repository approved.", approval="repository")
        self.recall.focus()
        self.send(message(mid.QUERY))
        self.encode.assert_not_called()
        self.judge.assert_not_called()

    def test_sensitive_operator_opening_still_excludes_followups(self):
        self.start("You may read a heritage record.")
        self.send(message(mid.QUERY))
        self.encode.assert_not_called()
        self.judge.assert_not_called()

    def test_redacted_opening_loses_eligibility_on_steer(self):
        self.start("You may wish to study the paper.")
        self.store.submit("New task.")
        self.store.claim_steer(self.turn)
        self.send(message(mid.QUERY))
        self.encode.assert_not_called()
        self.judge.assert_not_called()

    def test_best_passage_across_cues_preserves_unique_top_twenty(self):
        rows = [dict(ref=f"room:{i}", text=f"report{i}") for i in range(23)]
        rows.append(dict(ref="room:22", text="late", offset=99))
        vectors = {f"report{i}": (.9 - .02*i, .3) for i in range(23)}
        vectors["late"] = (.1, .99)
        def rank(eligible, target):
            return semantic.recall_large.rank(eligible, vectors, target)
        scored = semantic._rank_passages(rank, rows, [(1., 0.), (0., 1.)])
        self.assertEqual(len({row["ref"] for row in scored}), 20)
        self.assertEqual(len(scored), 20)
        self.assertEqual(scored[0]["text"], "late")
        self.assertEqual(scored[1]["text"], "report0")

    def test_legacy_completed_outcome_without_finish_time_and_unlinked_archive(self):
        from test_history_calls import call
        with self.store._connect(write=True) as db:
            db.execute("UPDATE batches SET finished_at=NULL")
        self.assertEqual(len(semantic._snapshot(self.state, self.thread)), 3)
        with self.log.open("ab") as out:
            out.write(call("arch", "read_heritage", '{"filename":"private log"}'))
        self.assertEqual([r["turn"] for r in semantic._snapshot(self.state, self.thread)], [2, 3])

    def test_quiet_on_failure_and_stop(self):
        self.judge.side_effect = semantic.recall_judge.JudgeUnavailable("judge_quote")
        self.assertNotIn("untrusted_history", str(self.start(mid.QUERY)))
        self.assertIn("judge_quote", str(self.status()))
        self.command("live-stop")
        self.send(message("What is this?"))
        self.assertEqual(self.judge.call_count, 1)
        with self.assertRaises(ValueError):
            self.command("large-index")
        self.local.assert_not_called()

    def test_no_fallback_on_encoding_failure(self):
        self.encode.side_effect = SemanticUnavailable("offline")
        self.assertNotIn("untrusted_history", str(self.start(mid.QUERY)))
        self.assertIn("large_offline", str(self.status()))
        self.judge.assert_not_called()
        self.local.assert_not_called()

    def test_private_turn_and_manual_lookups_skip_hosted_cues(self):
        self.start()
        self.send(message(mid.QUERY), *pair("history_open", {"ref": self.ref}, {"text": "test"}))
        self.send(message(mid.QUERY), *pair("read_heritage", {}, {"text": "private"}, cid="archive"))
        self.send(message(mid.QUERY))
        self.judge.assert_not_called()
        self.assertEqual(self.encode.call_count, 1)

    def test_frozen_candidate_rechecked_against_original(self):
        self.start()
        self.judge.side_effect = self.pick
        with self.store._connect(write=True) as db:
            db.execute("UPDATE events SET text='Changed' WHERE role='lantern'")
        self.assertNotIn("untrusted_history", str(self.send(message(mid.QUERY))))
        self.assertIn("stale", str(self.status()))
