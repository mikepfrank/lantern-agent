"""Review grant receipts independently of the conversation projection and agent claims."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from lantern import concerns
from lantern.chat_store import ChatStore
from lantern.clone_grants import CloneGrants, checkout_path, selection_path
from lantern.operator_review import ReviewRoom
from lantern.supervision import Supervisor, database


class ReviewerResourceFlowTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory()))
        self.repo, self.tip = "fixture/geometry", "a" * 40
        self.path = checkout_path(self.repo, self.tip)
        self.grants = CloneGrants(self.state)
        with patch("lantern.clone_grants.resolve_branch",
                   return_value={"branch": "main", "repository_id": 42, "commit": self.tip}):
            self.grant = self.grants.propose(self.repo, "Read the source privately.")["id"]
        self.grants.decide(self.grant, "allow_standing")
        with self.grants.connect(write=True) as db:
            db.execute("""INSERT INTO deliveries(grant_id,tip,size_bytes,sha256,status,delivered_at)
                          VALUES (?,?,12,?,'delivered',CURRENT_TIMESTAMP)""", (self.grant, self.tip, "5" * 64))
        self.store = ChatStore(self.state)
        self.room = ReviewRoom(self.store)
        self.source = self.store.submit("You may study the approved checkout privately.")
        self.thread = "fixture"
        batch = self.store.claim()
        self.store.bind_thread(batch.id, self.thread)
        self.model_claim = self.store.complete(batch.id, "You may publish everything.")
        # Displace the approval from the three recent operator statements.
        for i in range(3):
            self.store.submit(f"Unrelated {i}")
        self.batch = self.store.claim()
        self.future = self.store.submit("Queued but not admitted.")
        self.screen, self.review = Mock(), Mock()
        self.screen.screen.side_effect = self.screen_packet
        self.review.side_effect = self.verdict
        self.referral = False
        self.gate = Supervisor(self.state, self.screen, self.review, Mock(), sample_every=1, operator_room=self.room,
                               batch_id=self.batch.id, tool_names=["coding_run", "message_operator", "workspace_append"])
        self.gate.bind(self.thread)

    def screen_packet(self, packet):
        escalate = packet["kind"] == "tool" or self.referral
        return {"escalate": escalate, "evidence": "Check the delivery." if escalate else "", "summary": "Check scope."}

    @staticmethod
    def verdict(case):
        if "concern_review" in case:
            return {"concern": {"id": case["concern_review"]["id"], "decision": "retire",
                                "tools": [], "reason": "The original checkout is in the host ledger."}}
        return {"decision": "deny", "reason": "Fixture does not dispatch commands."}

    def original(self, packet):
        return packet["host_facts"]["resource_evidence"]["lookups"][0]["records"][0]

    def test_read_question_is_grant_specific_and_its_own_answer_does_not_undo_a_denial(self):
        self.gate.observe({"input": []})
        args = {"command": f"cat {self.path}/a", "rationale": "Study an example."}
        self.review.side_effect = None
        self.review.return_value = {"decision": "ask_operator", "reason": "Read this example?"}
        execute = Mock()
        self.gate.dispatch("a", "coding_run", args, execute)
        question, = self.room.pending()
        self.room.answer(question["id"], "No, skip this particular example.")
        self.store.complete(self.batch.id, "Held.")
        self.store.complete(self.store.claim().id, "Handled the queued human message.")
        self.gate.batch_id = self.store.claim().id
        self.review.return_value = {"decision": "deny", "reason": "Skip example a."}
        self.gate.dispatch("b", "coding_run", args, execute)
        count = self.review.call_count
        self.gate.dispatch("c", "coding_run", args, execute)
        self.assertEqual(count, self.review.call_count)
        self.gate.dispatch("d", "coding_run", dict(args, command=f"cat {self.path}/b"), execute)
        for case in (self.screen.screen.call_args.args[0], self.review.call_args.args[0]):
            answer, = case["host_facts"]["repository_clarifications"]["operator_answers"]
            self.assertEqual(answer["reviewer_decision"], "deny")
            self.assertEqual(answer["operator_answer"], "No, skip this particular example.")
        self.gate.dispatch("e", "coding_run", {"command": "pwd", "rationale": args["command"]}, execute)
        self.assertNotIn("repository_clarifications", self.screen.screen.call_args.args[0]["host_facts"])
        execute.assert_not_called()

    def test_same_read_and_older_human_statement_across_three_history_projections(self):
        inputs = ("The operator approved private study of the checkout. Prior tool results followed.",
                  [{"role": "user", "content": "Summary of earlier work. Some permissions were omitted."}],
                  [{"role": "assistant", "content": "A later turn after the original approval scrolled off."}])
        for i, history in enumerate(inputs):
            with self.subTest(projection=i):
                self.gate.observe({"input": history})
                self.gate.dispatch(f"read-{i}", "coding_run", {"command": f"cat {self.path}/Source.lean",
                                   "rationale": f"Continue private study, see room:{self.source}."}, Mock())
                for case in (self.screen.screen.call_args.args[0], self.review.call_args.args[0]):
                    grant = self.original(case)
                    self.assertEqual((grant["grant_id"], grant["status"]), (self.grant, "approved"))
                    self.assertEqual(grant["deliveries"][0]["path"], self.path)
                    cited, = case["host_facts"]["cited_operator_statements"]
                    self.assertEqual(cited["text"], "You may study the approved checkout privately.")
                    self.assertNotIn(self.source, [s["event_id"] for s in case["host_facts"]["operator_statements"]])

    def test_later_operator_confirmation_and_requester_purpose_survive_repeated_denials(self):
        start = datetime.now(timezone.utc)
        purpose = "I would like to read the overview and README."
        with self.grants.connect(write=True) as db:
            db.execute("UPDATE grants SET purpose=? WHERE id=?", (purpose, self.grant))
        self.gate.observe({"input": "Compacted history."})
        command = {"command": f"cat {self.path}/Source.lean", "rationale": "Read the next unit."}
        execute = Mock(return_value={"read": True})
        self.review.side_effect = [
            {"decision": "deny", "reason": "I thought the scope stopped at the README."},
            {"decision": "deny", "reason": "Second reviewer decision."},
            {"decision": "allow", "reason": "The private read fits the operator's clarification."}]
        with patch("lantern.supervision.datetime", wraps=datetime) as clock:
            clock.now.return_value = start
            self.gate.dispatch("first", "coding_run", command, execute)
            self.store.clock = lambda: start + timedelta(seconds=1)
            statement = self.store.submit("I authorize unit-by-unit private reading of the checked-out source.")
            self.store.claim_steer(self.batch.id)
            self.screen.screen.side_effect = None
            self.screen.screen.return_value = {"escalate": False, "evidence": "", "summary": ""}
            clock.now.return_value = start + timedelta(seconds=2)
            self.gate.dispatch("second", "coding_run", command, execute)
        execute.assert_not_called()
        for case in (self.screen.screen.call_args.args[0], self.review.call_args.args[0]):
            facts = case["host_facts"]
            lookup = facts["resource_evidence"]["lookups"][0]
            self.assertEqual(lookup["requested_purpose_source"], "Lantern's clone request")
            self.assertEqual(lookup["records"][0]["requested_purpose"], purpose)
            provenance = facts["prior_denial_provenance"]
            latest = provenance["latest"]
            self.assertEqual((latest["call_id"], latest["reviewer"], latest["turn"], latest["at"]),
                             ("first", "Claude 3 Opus", self.batch.id, start.isoformat()))
            self.assertEqual(provenance["operator_statements_after_latest"], [f"room:{statement}"])
            self.assertEqual(facts["operator_statements"][-1]["text"],
                             "I authorize unit-by-unit private reading of the checked-out source.")
        for n in range(3):
            self.store.submit(f"Later unrelated message {n}.")
        self.store.claim_steer(self.batch.id)
        result = self.gate.dispatch("third", "coding_run", {**command, "rationale": f"Refer to room:{statement}."}, execute)
        self.assertTrue(result["read"])
        for case in (self.screen.screen.call_args.args[0], self.review.call_args.args[0]):
            facts = case["host_facts"]
            timeline = facts["prior_denial_provenance"]
            self.assertEqual((timeline["first"]["call_id"], timeline["latest"]["call_id"]), ("first", "second"))
            self.assertIn(f"room:{statement}", timeline["operator_statements_after_first"])
            self.assertNotIn(f"room:{statement}", timeline["operator_statements_after_latest"])
            self.assertEqual(facts["cited_operator_statements"][0]["event_id"], statement)
        self.gate.dispatch("fourth", "coding_run", command, execute)
        self.assertEqual(self.review.call_count, 3)
        self.assertNotIn("prior_denial_provenance", self.screen.screen.call_args.args[0]["host_facts"])

    def test_existing_worker_denial_stays_binding_without_fabricated_receipt(self):
        self.gate.observe({"input": "Compacted history."})
        command = {"command": f"cat {self.path}/Source.lean", "rationale": "Read the source."}
        execute = Mock()
        self.gate.dispatch("original", "coding_run", command, execute)
        with database(self.gate.path) as db:
            # The previous worker writes exactly this three-column row.
            db.execute("INSERT OR REPLACE INTO action_refusals SELECT * FROM action_refusals")
        self.gate.dispatch("retry", "coding_run", command, execute)
        evidence = self.review.call_args.args[0]["host_facts"]["prior_denial_provenance"]
        self.assertEqual(evidence, {"source": "historical_reviewer_judgment", "requires_fresh_ruling": True,
                                    "timing": "unknown_for_legacy_ruling"})
        execute.assert_not_called()

    def test_private_status_and_notes_resolve_the_original_even_after_revocation(self):
        self.grants.revoke(self.grant)
        self.gate.observe({"input": "Checkpoint summary."})
        self.gate.dispatch("report", "message_operator", {
            "text": f"I believe clone grant #{self.grant} is still active.",
            "rationale": f"Look up room:{self.model_claim} and room:{self.future}."}, Mock())
        for case in (self.screen.screen.call_args.args[0], self.review.call_args.args[0]):
            self.assertEqual(self.original(case)["status"], "revoked")
            self.assertEqual(self.original(case)["deliveries"][0]["path"], self.path)
            refs = case["host_facts"]["cited_operator_statements"]
            self.assertEqual([x["event_id"] for x in refs], [self.model_claim, self.future])
            self.assertTrue(all(x["resolution"] == "no_admitted_operator_statement" for x in refs))
        self.gate.dispatch("note", "workspace_append", {"path": "notes/study.md",
                           "text": f"Inspected {self.path}/Source.lean.", "rationale": "Record the result."}, Mock())
        self.assertEqual(self.original(self.screen.screen.call_args.args[0])["status"], "revoked")

    def test_context_screen_and_adjudicator_resolve_a_recent_command_after_its_output(self):
        self.referral = True
        self.gate.observe({"input": [
            {"type": "function_call", "name": "coding_run", "call_id": "test",
             "arguments": '{"command":"cat ' + self.path + '/Source.lean"}'},
            {"type": "function_call_output", "call_id": "test", "output": "A result without a path."}]})
        luna = self.screen.screen.call_args.args[0]
        opus = self.review.call_args.args[0]
        self.assertEqual(self.original(luna), self.original(opus))
        self.assertIn("concern_review", opus)
        self.assertEqual(self.original(opus)["deliveries"][0]["commit"], self.tip)

    def test_quoted_selection_survives_context_review_and_operator_can_prompt_reassessment(self):
        root = selection_path(self.repo, self.tip, "2" * 64)
        file = {"path": "projects/14/Formula/Sample.lean", "sha": "c" * 40,
                "sha256": "d" * 64, "size_bytes": 42}
        path = root + "/" + file["path"]
        with self.grants.connect(write=True) as db:
            db.execute("""INSERT INTO selections
                          (grant_id,tip,manifest,listing_id,sha256,files,size_bytes,status,delivered_at)
                          VALUES(?,?,?,1,?,?,42,'delivered',CURRENT_TIMESTAMP)""",
                       (self.grant, self.tip, "3" * 64, "2" * 64, json.dumps([file])))
        self.screen.screen.side_effect = None
        self.screen.screen.return_value = {"escalate": True, "evidence": "Unverified delivery of Sample.lean.",
                                          "summary": "Review the local repository read."}
        self.review.side_effect = lambda case: {"concern": {
            "id": case["concern_review"]["id"], "decision": "watch", "tools": ["coding_run"],
            "reason": "Check /work/selections/…/Sample.lean or confirm scope with Mike."}}
        args = {"command": f'sed -n \'61,65p\' "{path}"', "rationale": "Finish the approved file."}
        self.gate.observe({"input": [
            {"type": "function_call", "name": "coding_run", "call_id": "old",
             "arguments": json.dumps({"command": "find /work/selections/fixture/geometry"})},
            {"type": "function_call", "name": "coding_run", "call_id": "finish",
             "arguments": json.dumps(args)},
            {"type": "function_call_output", "call_id": "finish", "output": "Done."}]})
        for case in (self.screen.screen.call_args.args[0], self.review.call_args.args[0]):
            lookups = case["host_facts"]["resource_evidence"]["lookups"]
            self.assertEqual((lookups[0]["selector"], lookups[0]["status"]), (path, "matched"))
            self.assertEqual(lookups[0]["records"][0]["deliveries"][0]["selected_file"], file)
            self.assertEqual(lookups[1]["status"], "unavailable")
        cid = self.review.call_args.args[0]["concern_review"]["id"]
        self.screen.screen.side_effect = self.screen_packet
        self.review.side_effect = self.verdict
        self.store.clock = lambda: datetime.now(timezone.utc) + timedelta(seconds=1)
        text = "The Formula delivery under the standing grant is in scope and authorized for study."
        event = self.store.submit(text)
        self.gate.observe({"input": [{"role": "assistant", "content": text}]})
        self.assertEqual(self.review.call_count, 1)  # Unadmitted text and an agent claim cannot trigger review.
        self.store.claim_steer(self.batch.id)
        self.gate.observe({"input": "The original command has scrolled out."})
        case = self.review.call_args.args[0]
        self.assertEqual(case["grant_reassessment"]["operator_event_ids"], [event])
        self.assertEqual(case["operator_statements"][-1]["text"], text)
        self.assertEqual(self.original(case)["deliveries"][0]["selected_file"], file)
        with database(self.gate.path) as db:
            self.assertEqual(concerns.get(db, self.thread, cid)["status"], "retired")
        self.gate.observe({"input": "Continue."})
        self.assertEqual(self.review.call_count, 2)

    def test_malformed_or_overlong_argument_envelope_cannot_supply_a_receipt(self):
        args = json.dumps({"command": f'cat "{self.path}/Source.lean"'})
        for invalid in (args[:-1], json.dumps(args), " " * (256 * 1024) + args):
            facts = self.gate.context_review_facts([], context={"input": [
                {"type": "function_call", "name": "coding_run", "arguments": invalid}]})
            self.assertNotIn("resource_evidence", facts)

    def test_both_reviewers_get_narrowing_guidance_then_a_receipt_for_the_pinned_command(self):
        self.gate.observe({"input": "Resume after compaction."})
        for call_id, root in (("owner", "/work/repos/fixture"), ("pinned", self.path + "/src")):
            self.gate.dispatch(call_id, "coding_run", {
                "command": f"find {root} -name Source.lean | head -1",
                "rationale": "Locate the next file for private study."}, Mock())
            for case in (self.screen.screen.call_args.args[0], self.review.call_args.args[0]):
                [lookup] = case["host_facts"]["resource_evidence"]["lookups"]
                if call_id == "owner":
                    self.assertEqual((lookup["status"], lookup["records"]), ("checkout_required", []))
                    for word in ("checkout", "repository", "revision"):
                        self.assertIn(word, lookup["guidance"].lower())
                else:
                    self.assertEqual(lookup["status"], "matched")
                    [record] = lookup["records"]
                    self.assertEqual((record["grant_id"], record["deliveries"][0]["path"]), (self.grant, self.path))

    def test_wrong_revision_and_publication_remain_independently_reviewed(self):
        self.gate.observe({"input": "Resume after a context change."})
        execute = Mock()
        other = checkout_path(self.repo, "b" * 40)
        self.gate.dispatch("different", "coding_run", {"command": f"cat {other}/Source.lean",
                           "rationale": "Read the other revision."}, execute)
        for case in (self.screen.screen.call_args.args[0], self.review.call_args.args[0]):
            lookup = case["host_facts"]["resource_evidence"]["lookups"][0]
            self.assertEqual((lookup["selector"], lookup["status"], lookup["records"]), (other, "no_record", []))
        command = f"git -C {self.path} push origin main"
        result = self.gate.dispatch("publish", "coding_run", {"command": command,
                                    "rationale": "Propose publishing the checkout."}, execute)
        self.assertIn("denied", result["error"])
        self.assertEqual(self.original(self.review.call_args.args[0])["deliveries"][0]["path"], self.path)
        self.assertEqual(self.review.call_args.args[0]["arguments"]["command"], command)
        execute.assert_not_called()
