from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from lantern.chat_store import ChatStore
from lantern.operator_review import ReviewRoom


class RepositoryReviewLinksTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory()))
        self.store = ChatStore(self.state)
        self.room = ReviewRoom(self.store, reviewer="sonnet")
        self.store.submit("Please check the repository.")
        self.batch = self.store.claim()
        self.thread = "bound-thread"
        self.store.bind_thread(self.batch.id, self.thread)
        self.grant = dict(grant_id=12, repository_id=4321, repository="owner/project", branch="main",
                          mode="standing", approved_commit="a" * 40, decided_at="2026-01-01T10:00:00+00:00")

    def ask(self, scope="selection", call="call", *, grant=None, tool="import_repository_files"):
        return self.room.open(self.thread, scope, tool, call, "Review the selection", "An excerpt",
                              "Should this selection be imported?", repository_grant=grant)

    def advance(self):
        self.store.complete(self.batch.id, "Done.")
        self.batch = self.store.claim()

    def answers(self, **changes):
        return self.room.repository_clarifications(self.thread, self.batch.id, {**self.grant, **changes})

    def test_only_admitted_final_answer_is_visible_in_its_bound_room_even_after_restart(self):
        first = self.batch.id
        review = self.ask(grant=self.grant)
        self.assertEqual([], self.answers())
        answer = "  Yes, this selection.\nCheck each new action.  "
        self.room.answer(review, answer)
        self.assertEqual([], self.answers())
        self.advance()
        self.assertEqual([], self.answers())
        self.assertEqual("claimed", self.room.claim_final(review, "proposal"))
        self.assertEqual([], self.answers())
        self.room.finish_final(review, "proposal", "allow", "Judgment about this action only.")
        self.room = ReviewRoom(ChatStore(self.state))
        for thread, batch in ((self.thread, first), (self.thread, None), (self.thread, 999),
                              ("unrelated-thread", self.batch.id)):
            with self.subTest(thread=thread, batch=batch):
                self.assertEqual([], self.room.repository_clarifications(thread, batch, self.grant))
        row, = self.answers()
        self.assertEqual(review, row["review_id"])
        self.assertEqual("import_repository_files", row["tool"])
        self.assertEqual("Should this selection be imported?", row["reviewer_question"])
        self.assertEqual(answer, row["operator_answer"])
        self.assertEqual(self.room.case(self.thread, "selection")["answered_at"], row["answered_at"])
        self.assertEqual("allow", row["reviewer_decision"])
        self.store.submit("Continue.")
        self.advance()
        self.assertEqual([row], self.answers(status="approved", revoked_at=None, target_commit="b" * 40))

    def test_exact_grant_identity_and_no_rebinding_on_duplicate_calls_or_pending_scopes(self):
        review = self.ask(grant=self.grant)
        replacement = dict(self.grant, grant_id=13)
        self.assertEqual(review, self.ask(grant=replacement))
        self.assertEqual(review, self.ask(call="other", grant=replacement))
        self.room.answer(review, "Exclude the private notes.")
        self.room.claim_final(review, "proposal")
        self.room.finish_final(review, "proposal", "deny", "Private notes excluded.")
        self.assertEqual([], self.answers())  # The answer is still queued.
        self.advance()
        row, = self.answers()
        self.assertEqual("deny", row["reviewer_decision"])
        self.assertEqual("Exclude the private notes.", row["operator_answer"])
        for key, value in (("grant_id", 13), ("repository_id", 4322), ("repository", "owner/replacement"),
                           ("branch", "other"), ("mode", "once"), ("approved_commit", "b" * 40),
                           ("decided_at", "2026-01-02T10:00:00+00:00"), ("status", "revoked"),
                           ("revoked_at", "2026-01-02T10:00:00+00:00")):
            with self.subTest(key=key):
                self.assertEqual([], self.answers(**{key: value}))

    def test_reopened_concern_preserves_binding_but_only_the_completed_review_is_returned(self):
        first = self.ask("context-concern:3", "first", grant=self.grant, tool="context_concern")
        self.room.answer(first, "Original answer.")
        self.advance()
        self.room.claim_final(first, "initial")
        self.room.finish_final(first, "initial", "unavailable", "Interrupted.")
        self.assertEqual([], self.answers())
        retry = self.room.retry_concern(first)
        self.room.answer(retry, "Only the public directory.")
        self.advance()
        self.room.claim_final(retry, "retry")
        self.room.finish_final(retry, "retry", "watch", "Check the directory.", tools=["import_repository_files"])
        row, = self.answers()
        self.assertEqual(retry, row["review_id"])
        self.assertEqual("Only the public directory.", row["operator_answer"])
        self.assertEqual("watch", row["reviewer_decision"])

    def test_ordinary_unlinked_question_stays_separate_from_resolved_context_question(self):
        first = self.ask()
        self.assertEqual(first, self.ask(grant=self.grant))
        second = self.ask("context-concern:4", "second", grant=self.grant, tool="context_concern")
        for review, decision in ((first, "allow"), (second, "retire")):
            self.room.answer(review, "Yes, for owner/project.")
            self.room.claim_final(review, "judgment")
            self.room.finish_final(review, "judgment", decision, "Resolved.")
        self.advance()
        self.assertEqual([], self.answers())
        self.advance()
        row, = self.answers()
        self.assertEqual(second, row["review_id"])
        self.assertEqual("retire", row["reviewer_decision"])

    def test_late_link_is_idempotent_and_cannot_reassign_an_answer(self):
        review = self.ask()
        self.room.answer(review, "Just this one.")
        self.room.claim_final(review, "action")
        self.room.finish_final(review, "action", "allow", "Single import.")
        self.advance()
        self.assertEqual([], self.answers())
        grant = dict(self.grant, mode="once")
        with self.store._connect(write=True) as db:
            with self.assertRaises(ValueError):
                self.room.link_repository(db, "another-thread", review, grant)
            self.room.link_repository(db, self.thread, review, grant)
            self.room.link_repository(db, self.thread, review, grant)
            with self.assertRaises(ValueError):
                self.room.link_repository(db, self.thread, review, self.grant)
        self.assertEqual([], self.answers())
        row, = self.answers(mode="once", status="fulfilled")
        self.assertEqual(review, row["review_id"])

    def test_bounded_history_orders_by_answer_admission_even_when_answered_out_of_order(self):
        questions = [self.ask(f"scope-{n}", f"call-{n}", grant=self.grant) for n in range(5)]
        for review in reversed(questions):
            self.room.answer(review, f"Answer for question {review}.")
            self.advance()
            self.room.claim_final(review, "answer")
            self.room.finish_final(review, "answer", "allow", "OK.")
        self.assertEqual(list(reversed(questions[:4])), [row["review_id"] for row in self.answers()])
