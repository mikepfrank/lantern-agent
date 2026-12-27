from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from lantern import turn_threads as threads
from lantern.chat_store import ChatStore
from lantern.diagnostics import read_diagnostics
from lantern.rolling_gateway import TurnHistory
from lantern.rolling_window import RollingArchiveError


class RoomIdentityTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.store = ChatStore(self.state)
        self.home = self.state / "codex"
        self.home.mkdir()
        self.root, self.child, self.turn = (str(uuid4()) for _ in range(3))
        self.store.submit("First message")
        first = self.store.claim().id
        self.store.bind_thread(first, self.root)
        self.store.complete(first, "Received")
        self.store.submit("/context max-fit")
        self.store.submit("Next message")
        self.batch = self.store.claim().id

    def begin(self):
        threads.register(self.store, self.root, self.batch, self.child)
        self.assertFalse(threads.history_segments(self.home, self.root))
        threads.started(self.store, self.root, self.batch, self.child, self.turn)

    def test_new_turn_is_opt_in_then_cannot_resume_archived_native_threads(self):
        args = self.store, self.root, self.batch, self.store.context_trial()
        self.assertFalse(threads.uses_segments(*args, False))
        self.assertTrue(threads.uses_segments(*args, True))
        threads.protect_resume(self.home, self.root)
        self.begin()
        self.assertTrue(threads.uses_segments(*args, False))
        with self.assertRaises(ValueError):
            threads.uses_segments(*args[:3], None, False)
        for identity in (self.root, self.child):
            with self.assertRaises(ValueError):
                threads.protect_resume(self.home, identity)
        threads.protect_resume(self.home, str(uuid4()))
        self.store.recover()
        self.assertEqual(threads.history_segments(self.home, self.root), ((self.batch, self.child, self.turn),))
        self.assertEqual(self.store.status()["thread_id"], self.root)

    def test_preflight_protects_root_even_before_first_child_is_created(self):
        self.store.complete(self.batch, "Pre-migration")
        self.store.submit("/context off")
        threads.seal_room(self.store, self.root)
        self.assertIsNone(self.store.claim(include_scheduled=False))
        self.assertEqual(self.store.context_trial().mode, "max_fit")
        self.assertEqual(threads.history_segments(self.home, self.root), ())
        with self.assertRaises(ValueError):
            threads.protect_resume(self.home, self.root.upper())

    def test_start_and_binding_must_match_one_active_room_turn(self):
        for root, child in ((self.root, self.root), (str(uuid4()), self.child), (self.root, "bad")):
            with self.assertRaises(ValueError):
                threads.register(self.store, root, self.batch, child)
        self.begin()
        threads.started(self.store, self.root, self.batch, self.child, self.turn)
        for child, turn in ((self.child, str(uuid4())), (str(uuid4()), self.turn)):
            with self.assertRaises(ValueError):
                threads.started(self.store, self.root, self.batch, child, turn)
        self.store.complete(self.batch, "Done")
        self.store.submit("Another turn")
        next_batch = self.store.claim().id
        with self.assertRaises(ValueError):
            threads.register(self.store, self.root, next_batch, self.child)
        child = str(uuid4())
        threads.register(self.store, self.root, next_batch, child)
        with self.assertRaises(ValueError):
            threads.started(self.store, self.root, next_batch, child, self.turn)
        with self.assertRaises(ValueError):
            threads.history_segments(self.home, child)

    def test_legacy_policies_blocked_even_during_steering(self):
        self.begin()
        for choice in ("parallel", "compaction", "off"):
            self.store.submit("/context " + choice)
            self.assertFalse(self.store.claim_steer(self.batch))
            self.assertIn("unchanged", self.store.events()[-1].text)
            self.assertEqual(self.store.context_trial().mode, "max_fit")
        self.store.complete(self.batch, "OK")
        self.store.submit("/context batched")
        self.store.submit("/context status")
        self.assertIsNone(self.store.claim(include_scheduled=False))
        self.assertEqual(self.store.context_trial().mode, "batched")
        self.assertNotIn("/context off", self.store.events()[-1].text)

    def test_first_request_deferred_requeues_once_without_projection(self):
        self.begin()
        self.store.defer_for_budget(self.batch, SimpleNamespace(dispatched=False, reset_at=datetime.now(timezone.utc)))
        self.assertFalse(threads.history_segments(self.home, self.root))
        next_batch = self.store.claim()
        self.assertEqual([e.text for e in next_batch.messages], ["Next message"])
        self.assertGreater(next_batch.id, self.batch)

    def test_post_dispatch_budget_pause_preserves_history_for_continuation(self):
        self.begin()
        self.store.defer_for_budget(self.batch, SimpleNamespace(dispatched=True, reset_at=datetime.now(timezone.utc)))
        self.assertTrue(threads.history_segments(self.home, self.root))
        self.assertIn("continuation", self.store.claim().messages[0].text)

    def test_sanitized_archive_error_is_distinct_from_oversized_request(self):
        history = TurnHistory(self.home, "test", self.store, self.root, self.batch, expected_window=123)
        with patch.object(history, "_verified_sources", side_effect=OSError("private path")):
            with self.assertRaises(RollingArchiveError) as caught:
                history.for_rolling([], None)
        self.assertNotIn("private", str(caught.exception))
        self.store.fail(self.batch, str(caught.exception))
        self.store.submit("new")
        self.store.fail(self.store.claim().id, "Local Codex request size rejected before selection. Received 40 bytes.")
        records = read_diagnostics(self.state, {})["records"]
        self.assertEqual({r.get("outcome_code") for r in records if r["status"] == "failed"},
                         {"rolling_archive", "native_request_size"})
