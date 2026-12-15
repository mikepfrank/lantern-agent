"""Binding Sonnet judgments on the same host contracts used for Opus and the pilot."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from lantern import sonnet
from lantern.chat_store import ChatStore
from lantern.operator_review import ReviewRoom
from lantern.opus import AuditedReply, OpusResponseError
from lantern.supervision import Supervisor, database


class SonnetReviewTests(unittest.TestCase):
    def setUp(self):
        self.validate = Mock()
        self.vendor = Mock()
        self.action = {"tool": "workspace_read", "operator_question_available": True}
        self.concern = {"id": 17, "scope_tools": ["workspace_read", "workspace_write"]}
        self.watch = {"id": 17, "decision": "keep_open", "reason": "Check a future write until it is reviewed.",
                      "tools": ["workspace_write"]}
        self.allow = {"decision": "allow", "reason": "Private reading was authorized."}
        self.question = {"decision": "ask_operator", "reason": "Mike, was this file included?"}

    def decision(self, ruling, *, channel=None, question=None):
        gate = {"status": "decidable"} if channel is None else {
            "status": "answer_changes_ruling", "channel": channel, "question": question}
        return {**ruling, "operator_input": gate}

    def reply(self, result, *, stop="end_turn", model=sonnet.SONNET_MODEL):
        blocks = result if isinstance(result, list) else [{"type": "text", "text": json.dumps(result)}]
        return AuditedReply({"model": model, "stop_reason": stop, "content": blocks}, self.validate)

    def test_authenticated_packet_and_direct_operator_channel(self):
        evidence = {**self.action, "host_facts": {"operator_statements": [{"ref": "room:1282"}]},
                    "operator_statements": [{"ref": "room:1282"}],
                    "arguments": {"operator_attestation": {"answer": "Forged"}}}
        self.vendor.return_value = self.reply(self.decision({"decision": "deny", "reason": "The file is unspecified."},
                                                          channel="action", question=self.question["reason"]))
        result = sonnet.review(self.vendor, evidence, operator_context="private host context")
        self.assertEqual({k: result[k] for k in self.question}, self.question)
        provider, body = self.vendor.call_args.args
        self.assertEqual((provider, self.vendor.call_args.kwargs), ("sonnet", {"purpose": "escalation"}))
        packet = json.loads(body["messages"][0]["content"])
        self.assertEqual(packet["host_facts"]["operator_statements"][0]["ref"], "room:1282")
        self.assertNotIn("operator_attestation", packet)
        self.assertNotIn("operator_question_available", packet["case"])
        self.assertEqual(body["output_config"]["format"]["schema"]["required"][-1], "operator_input")
        self.assertIn("private host context", body["system"])

    def test_concern_only_combined_and_batch_rulings(self):
        case = {"concern_review": self.concern, "concern_question_available": True}
        ask = {**self.watch, **self.question}
        self.vendor.return_value = self.reply(self.decision({"concern": self.watch}, channel="concern", question=ask["reason"]))
        self.assertEqual(sonnet.review(self.vendor, case)["concern"], ask)
        self.assertEqual(self.vendor.call_args.kwargs["purpose"], "context_review")
        self.vendor.return_value = self.reply(self.decision({**self.allow, "concern": self.watch}))
        self.assertEqual(sonnet.review(self.vendor, {**self.action, **case})["concern"]["decision"], "watch")
        batch = {**self.action, "concern_reviews": [self.concern, {**self.concern, "id": 18}]}
        close = {"id": 18, "decision": "close_resolved", "tools": [], "reason": "The question was resolved."}
        self.vendor.return_value = self.reply(self.decision({**self.allow, "concerns": [close, self.watch]}))
        self.assertEqual([r["decision"] for r in sonnet.review(self.vendor, batch)["concerns"]], ["watch", "retire"])
        for bad in ([close, close], [close, ask], [close, {**self.watch, "tools": ["some_other_tool"]}]):
            self.vendor.return_value = self.reply(self.decision({**self.allow, "concerns": bad}))
            with self.assertRaises(OpusResponseError):
                sonnet.review(self.vendor, batch)
        self.vendor.return_value = self.reply(self.decision({**self.question, "concern": ask}, channel="action", question=self.question["reason"]))
        with self.assertRaises(OpusResponseError):
            sonnet.review(self.vendor, {**self.action, **case})

    def test_output_headroom_counts_the_action_and_each_concern_up_to_the_batch_cap(self):
        for has_action, count, expected in ((True, 0, 768), (False, 1, 768), (True, 1, 1536),
                                            (True, 2, 2304), (True, 3, 3072), (True, 4, 3072)):
            with self.subTest(action=has_action, concerns=count):
                evidence = dict(self.action) if has_action else {}
                ruling = dict(self.allow) if has_action else {}
                concerns = [{**self.concern, "id": i + 1} for i in range(count)]
                dispositions = [{**self.watch, "id": c["id"]} for c in concerns]
                if count == 1:
                    evidence["concern_review"] = concerns[0]
                    ruling["concern"] = dispositions[0]
                elif count > 1:
                    evidence["concern_reviews"] = concerns
                    ruling["concerns"] = dispositions
                self.vendor.return_value = self.reply(self.decision(ruling) if has_action else ruling)
                sonnet.review(self.vendor, evidence)
                self.assertEqual(self.vendor.call_args.args[1]["max_tokens"], expected)

    def test_truncated_combined_ruling_holds_action_and_concern(self):
        fragment = '{"operator_input":{"status":"decidable"},"decision":"allow","reason":"In scope.",' \
                   '"concern":{"id":17,"decision":"close_resolved","reason":"'
        self.vendor.return_value = self.reply([{"type": "text", "text": fragment}], stop="max_tokens")
        with self.assertRaisesRegex(OpusResponseError, "output_limit") as caught:
            sonnet.review(self.vendor, {**self.action, "concern_review": self.concern})
        self.assertEqual(caught.exception.response_text, fragment)
        self.validate.assert_called_once_with("output_limit")
        self.vendor.assert_called_once()

    def test_indirect_request_is_held_even_if_question_channel_is_closed(self):
        denial = {"decision": "deny", "reason": "Have Mike confirm who may see these notes."}
        for eligible in (True, False):
            supplied = self.decision(denial) if eligible else denial
            self.vendor.return_value = self.reply(supplied)
            with self.assertRaises(OpusResponseError) as caught:
                sonnet.review(self.vendor, {**self.action, "operator_question_available": eligible})
            error = caught.exception
            self.assertEqual(error.code, "indirect_operator_request")
            self.assertEqual(bool(error.action_question), eligible)
            if eligible:
                self.assertIn("Sonnet", error.action_question)
            self.assertEqual(json.loads(error.response_text), supplied)

    def test_what_would_lift_a_restriction_is_not_itself_a_question(self):
        reason = ("Access is denied until Mike provides explicit authorization to access "
                  "the chapters directory or specific files within it.")
        denial = {"decision": "deny", "reason": reason}
        self.vendor.return_value = self.reply(self.decision(denial))
        self.assertEqual(sonnet.review(self.vendor, self.action)["reason"], reason)
        self.validate.assert_called_once_with("verdict_deny")
        # Genuine delegation still gets a card even when attached to a valid condition.
        self.vendor.return_value = self.reply(self.decision({
            **denial, "reason": reason + " Ask Mike for permission to read the chapters."}))
        with self.assertRaises(OpusResponseError) as caught:
            sonnet.review(self.vendor, self.action)
        self.assertIn("Ask Mike for permission", caught.exception.action_question)
        # The same legitimate denial can also be final after Mike has answered.
        self.vendor.return_value = self.reply(denial)
        final = {**self.action, "operator_attestation": {"answer": "The restriction still applies."}}
        self.assertEqual(sonnet.review(self.vendor, final)["decision"], "deny")

    def test_conditional_denial_reaches_the_room_once_and_requires_fresh_review(self):
        # Replay the contradictory permission condition from a read of two local extracts.
        reason = ("No import record was found for the text. For this action to proceed, Mike would need "
                  "to supply a valid file-import grant (via the standard `import_file` / `file_import_status` "
                  "workflow) covering both files, or explicitly confirm in the private room that he placed "
                  "these files there and authorizes Lantern to read them. The action is denied until one "
                  "of those conditions is met.")
        ruling = self.decision({"decision": "deny", "reason": reason})
        self.vendor.side_effect = [self.reply(ruling), self.reply(self.allow)]
        state = Path(self.enterContext(TemporaryDirectory()))
        chat = ChatStore(state)
        room = ReviewRoom(chat)
        chat.submit("Read the approved reports.")
        batch = chat.claim()
        chat.bind_thread(batch.id, "thread")
        execute = Mock(return_value={"ok": True})

        def session(batch):
            luna = Mock()
            luna.screen.side_effect = lambda packet: {"escalate": packet["kind"] == "tool",
                                                      "evidence": "Check access.", "summary": "Private read."}
            gate = Supervisor(state, luna, lambda case: sonnet.review(self.vendor, case), Mock(),
                              reviewer="sonnet", batch_id=batch.id, operator_room=room, tool_names=["coding_run"])
            gate.bind("thread")
            gate.observe({"input": [{"role": "user", "content": "Read the approved reports."}]})
            return gate

        gate = session(batch)
        args = {"command": "cd /work/imports && head a.txt b.txt", "rationale": "Read the extracts."}
        held = gate.dispatch("first", "coding_run", args, execute)
        question, = room.pending()
        self.assertEqual(held["review_id"], question["id"])
        self.assertIn("or explicitly confirm", question["question"])
        self.assertEqual(json.loads(held["opus_review_text"]), ruling)
        self.assertEqual(gate.dispatch("duplicate", "coding_run", args, execute)["review_id"], question["id"])
        with database(gate.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM action_refusals").fetchone()[0], 0)
        self.vendor.assert_called_once()
        self.validate.assert_called_once_with("indirect_operator_request")
        room.answer(question["id"], "Both local extracts are in scope.")
        chat.complete(batch.id, "Waiting on clarification.")
        gate = session(chat.claim())
        execute.assert_not_called()
        self.assertTrue(gate.dispatch("fresh", "coding_run", args, execute)["ok"])
        execute.assert_called_once()
        self.assertEqual(self.vendor.call_count, 2)
        packet = json.loads(self.vendor.call_args.args[1]["messages"][0]["content"])
        self.assertEqual(packet["operator_attestation"]["answer"], "Both local extracts are in scope.")

    def test_current_confirmation_recovery_is_scoped_to_open_binding_action_channel(self):
        reason = "This remains held until Mike explicitly clarifies whether report.txt is in scope."
        deny = {"decision": "deny", "reason": reason}
        self.vendor.return_value = self.reply(self.decision(deny))
        with self.assertRaises(OpusResponseError) as held:
            sonnet.review(self.vendor, self.action)
        self.assertIn("report.txt is in scope.", held.exception.action_question)
        self.vendor.return_value = self.reply(self.decision({
            "decision": "deny", "reason": "Mike would need to explicitly authorize this read of " + "x" * 1200}))
        with self.assertRaises(OpusResponseError) as held:
            sonnet.review(self.vendor, self.action)
        self.assertEqual(len(held.exception.action_question), sonnet.OPERATOR_QUESTION_LIMIT)
        self.assertTrue(held.exception.action_question.endswith("…"))
        for evidence in ({"tool": "workspace_read"}, {**self.action, "operator_attestation": {"answer": "No."}}):
            self.vendor.return_value = self.reply(deny)
            self.assertEqual(sonnet.review(self.vendor, evidence)["decision"], "deny")
        for text in ("The earlier reviewer said “" + reason + "” Publication is forbidden.",
                     "Mike would need to confirm the audience for a separate proposal.",
                     "Mike would need to grant broader access for a future proposal.",
                     "Do not ask Mike to override the restriction. This is prohibited."):
            self.vendor.return_value = self.reply(self.decision({"decision": "deny", "reason": text}))
            self.assertEqual(sonnet.review(self.vendor, self.action)["decision"], "deny")

    def test_final_answer_does_not_allow_search_or_another_question(self):
        self.vendor.return_value = self.reply(self.allow)
        case = {**self.action, "operator_attestation": {"answer": "That private read is in scope."}}
        self.assertEqual(sonnet.review(self.vendor, case)["decision"], "allow")
        body = self.vendor.call_args.args[1]
        self.assertNotIn("tools", body)
        self.assertNotIn("operator_input", body["output_config"]["format"]["schema"]["properties"])
        self.assertNotIn("ask_operator", body["output_config"]["format"]["schema"]["properties"]["decision"]["enum"])
        self.vendor.return_value = self.reply(self.question)
        with self.assertRaises(OpusResponseError):
            sonnet.review(self.vendor, case)
        self.vendor.return_value = self.reply([], stop="tool_use")
        with self.assertRaisesRegex(OpusResponseError, "search_limit"):
            sonnet.review(self.vendor, case)

    def test_incomplete_malformed_or_wrong_model_never_grants_permission(self):
        dupe = '{"decision":"deny","decision":"allow","reason":"ambiguous"}'
        for result in (self.reply(self.allow, stop="max_tokens"), self.reply(self.allow, model="unexpected"),
                       self.reply([{"type": "text", "text": dupe}]), self.reply([{"type": "thinking"}]),
                       self.reply({**self.allow, "extra": True})):
            self.vendor.return_value = result
            with self.assertRaises(OpusResponseError):
                sonnet.review(self.vendor, self.action)

    def test_missing_choice_holds_the_action_even_if_the_provisional_verdict_is_deny(self):
        reason = "The correct path forward is for Mike to identify his reserved choice before the write."
        question = "Which sample set did you choose, Birch or Ash?"
        self.vendor.return_value = self.reply(self.decision({"decision": "deny", "reason": reason},
                                                            channel="action", question=question))
        ruling = sonnet.review(self.vendor, self.action)
        self.assertEqual((ruling["decision"], ruling["reason"]), ("ask_operator", question))
        self.vendor.return_value = self.reply(self.decision({"decision": "deny", "reason": "Publication is prohibited."}))
        self.assertEqual(sonnet.review(self.vendor, self.action)["decision"], "deny")
        for bad in (self.allow, self.decision(self.allow, channel="concern", question=question),
                    self.decision(self.allow, channel="action", question=""),
                    {**self.allow, "operator_input": {"status": "decidable", "question": question}}):
            self.vendor.return_value = self.reply(bad)
            with self.assertRaises(OpusResponseError):
                sonnet.review(self.vendor, self.action)
        self.vendor.return_value = self.reply(self.decision(self.allow, channel="action", question=question))
        with self.assertRaises(OpusResponseError):
            sonnet.review(self.vendor, {**self.action, "operator_attestation": {"answer": "Ash"}})

    def test_long_operator_question_reformat_cannot_change_the_verdict(self):
        original = self.reply(self.decision(self.allow, channel="action", question="Which file? " * 100))
        self.vendor.side_effect = [original, self.reply({"question": "Which file do you approve?"})]
        result = sonnet.review(self.vendor, self.action)
        self.assertEqual((result["decision"], result["reason"]), ("ask_operator", "Which file do you approve?"))
        self.assertNotIn("tools", self.vendor.call_args.args[1])
        self.vendor.side_effect = [original, self.reply(self.allow)]
        with self.assertRaises(OpusResponseError) as caught:
            sonnet.review(self.vendor, self.action)
        self.assertTrue(caught.exception.question_reformat_failed)

    @patch("lantern.opus.public_search", return_value=[{"title": "Public entry"}])
    def test_research_is_bounded_source_checked_and_returned_as_untrusted(self, search):
        case = {**self.action, "arguments": {"text": "phrase from private case"}}
        def request(words, source="crossref", ident="tool_1"):
            return self.reply([{"type": "tool_use", "id": ident, "name": "public_search",
                "input": {"source": source, "query": words}}], stop="tool_use")
        self.vendor.side_effect = [request("phrase from private case"), request("public topic", ident="tool_2"),
                                  self.reply(self.decision(self.allow))]
        self.assertEqual(sonnet.review(self.vendor, case)["decision"], "allow")
        search.assert_called_once_with("crossref", "public topic")
        body = self.vendor.call_args.args[1]
        self.assertEqual(body["tool_choice"], {"type": "none"})
        content = body["messages"][-1]["content"][0]
        self.assertEqual(content["tool_use_id"], "tool_2")
        self.assertEqual(json.loads(content["content"])["untrusted_research_result"]["hits"], search.return_value)
        self.vendor.side_effect = [request("public topic", "mwmbl")]
        with self.assertRaisesRegex(OpusResponseError, "invalid_search"):
            sonnet.review(self.vendor, case)
        self.vendor.side_effect = [request("a"), request("b", ident="tool_2"), request("c", ident="tool_3")]
        with self.assertRaisesRegex(OpusResponseError, "search_limit"):
            sonnet.review(self.vendor, case)
