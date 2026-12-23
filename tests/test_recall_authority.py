import unittest

from lantern import recall_encounter_replay, recall_live_select
from lantern.history_records import history_records
from lantern.recall_authority import AUTHORITY, restricted
import test_recall_pilot as pilot


REFLECT = ("Let's try again. In the meantime, you can try musing about anything else interesting "
           "you discovered in your present context.")


class AuthorityTests(unittest.TestCase):
    def test_reflection_exception_only_for_live_operator_input(self):
        for text in (REFLECT, "You can think about the period of the comet.",
                     "You can reflect on the earlier observation.", "You can try to wonder about the result."):
            with self.subTest(text=text):
                self.assertFalse(restricted(text))
                self.assertTrue(AUTHORITY.search(text))
        self.assertFalse(restricted("Any more information about the comet?"))

    def test_real_permissions_and_mixed_clauses_remain_restricted(self):
        for text in ("You can download it.", "You can try running the script.", "Lantern can proceed.",
                     "You may read the file.", "Approval given. " + REFLECT, REFLECT + " You can import it.",
                     "You can think about the result and publish the note.", "You can think about a grant.",
                     "You can think about it, then read the file.", "You can think about it\n/context batched"):
            with self.subTest(text=text):
                self.assertTrue(restricted(text))


class OperatorOpeningTests(unittest.TestCase):
    setUp = pilot.PilotTests.setUp
    ask = pilot.PilotTests.ask

    def test_live_and_replayed_openings_agree_and_keep_privacy_check(self):
        for text, eligible in [(REFLECT, True), ("You can think about the heritage archive.", False),
                               ("You can think about the API key: private.", False),
                               ("You can try musing about it and upload it.", False)]:
            with self.subTest(text=text):
                self.store.submit(text)
                turn = self.store.claim().id
                opening = recall_live_select._opening(self.state, self.thread, turn)
                self.store.complete(turn, "Done.")
                self.assertEqual(bool(opening), eligible)
                with history_records(self.state, self.thread, snapshot=True) as (history, _):
                    trigger, _ = recall_encounter_replay._trigger(history, turn)
                self.assertEqual(trigger, "operator" if eligible else "private_or_restricted")
