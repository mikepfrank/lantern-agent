"""Review grant receipts independently of the conversation projection and agent claims."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from lantern.chat_store import ChatStore
from lantern.clone_grants import CloneGrants, checkout_path
from lantern.operator_review import ReviewRoom
from lantern.supervision import Supervisor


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
