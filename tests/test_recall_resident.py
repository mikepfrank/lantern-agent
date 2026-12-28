"""Worker-scoped cache, idle refresh, and bounded live-trial integration."""

from array import array
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lantern import recall_catalog, recall_resident, recall_semantic
from lantern.history_vectors import SemanticUnavailable
import test_recall_semantic as hosted
import test_recall_midturn as mid
from test_recall_signals import message


class ResidentTests(unittest.TestCase):
    ask = hosted.HostedTests.ask
    timeline = hosted.HostedTests.timeline
    command = hosted.HostedTests.command
    send = hosted.HostedTests.send
    status = hosted.HostedTests.status

    def setUp(self):
        hosted.HostedTests.setUp(self)
        self.cache = recall_resident.ResidentIndex(self.state)
        self.command("live-start")
        self.selection = SimpleNamespace(mode="max_fit")
        self.enterContext(patch.object(self.store, "context_trial", return_value=self.selection))

    def refresh(self, turn=4):
        return self.cache.prepare(self.thread, turn, 3, monotonic()+10.)

    def wait_idle(self):
        self.cache.schedule(self.store)
        self.cache._job.join(8)
        self.assertTrue(self.cache.idle())

    def test_update_restart_and_reconcile_use_only_missing_embeddings(self):
        self.wait_idle()
        self.assertEqual(self.encode.call_count, 1)
        with patch.object(recall_semantic, "_cached", side_effect=AssertionError):
            rows, old_rank = self.refresh()
        target = array("f", [1.] + [0.] * 3071)
        self.assertEqual(len(old_rank(rows, target)), 3)
        self.ask("Next?", "One more observation.")
        self.wait_idle()
        self.assertEqual(self.encode.call_args.args[0], ["One more observation."])
        with self.assertRaises(SemanticUnavailable):
            old_rank(rows, target)
        rows, rank = self.refresh(5)
        wanted = rank(rows, target)
        self.assertEqual(len(wanted), 4)
        self.cache = recall_resident.ResidentIndex(self.state)
        restored, rank = self.refresh(5)
        self.assertEqual(rank(restored, target), wanted)
        with patch.object(recall_resident, "_RECONCILE_TURNS", 1), patch.object(
                recall_semantic, "_snapshot", return_value=[]) as original:
            with self.assertRaises(SemanticUnavailable):
                self.refresh(6)
            original.assert_called_once()
        self.assertEqual(self.encode.call_count, 2)

    def test_changed_and_withdrawn_sources_leave_resident_matrix(self):
        self.refresh()
        with self.store._connect(write=True) as db:
            db.execute("UPDATE events SET text='Different comet.' WHERE id=(SELECT outcome FROM batches WHERE id=1)")
            db.execute("UPDATE events SET text='Private heritage.' WHERE id=(SELECT outcome FROM batches WHERE id=2)")
        rows, _ = self.refresh()
        self.assertEqual(len(rows), 2)
        self.assertNotIn(mid.FINDING, self.cache._matrix)
        self.assertEqual(len(self.cache._matrix), 2)
        self.assertEqual(self.encode.call_args.args[0], ["Different comet."])
        self.log.unlink()
        with self.assertRaises(SemanticUnavailable):
            self.refresh()
        self.assertIsNone(self.cache._matrix)

    def test_no_background_indexing_when_disabled_or_busy(self):
        self.selection.mode = "parallel"
        self.wait_idle()
        self.selection.mode = "max_fit"
        self.store.submit("A new question")
        self.wait_idle()
        n = self.store.claim().id
        self.wait_idle()
        self.store.complete(n, "An answer.")
        self.command("live-stop")
        self.wait_idle()
        self.encode.assert_not_called()
        with self.assertRaises(SemanticUnavailable):
            self.refresh(5)

    def test_arrival_during_idle_refresh_does_not_reembed(self):
        ready, release = Event(), Event()
        original = self.encode.side_effect

        def wait(texts):
            ready.set()
            self.assertTrue(release.wait(8))
            return original(texts)

        self.encode.side_effect = wait
        self.cache.schedule(self.store)
        self.assertTrue(ready.wait(8))
        try:
            self.assertFalse(self.cache.idle())
            self.store.submit("A real prompt")
            self.store.claim()
            with self.assertRaises(SemanticUnavailable):
                self.cache.prepare(self.thread, 4, 3, monotonic()+.01)
            with ThreadPoolExecutor(1) as executor:
                query = executor.submit(self.refresh)
                release.set()
                rows, rank = query.result(timeout=8)
        finally:
            release.set()
            self.cache._job.join(8)
        self.wait_idle()
        self.assertEqual(len(rank(rows, original(["query"])[0])), 3)
        self.encode.assert_called_once()
        self.judge.assert_not_called()

    def test_worker_opening_and_midturn_reuse_a_frozen_snapshot(self):
        self.wait_idle()
        with patch.object(recall_catalog, "refresh", wraps=recall_catalog.refresh) as refresh:
            mid.MidTurnTests.start(self, "Any discoveries?", resident=self.cache)
            self.judge.side_effect = hosted.HostedTests.pick.__get__(self)
            self.assertIn(mid.FINDING, str(self.send(message(mid.QUERY))))
            refresh.assert_called_once()
        self.assertEqual(self.encode.call_count, 3)  # One warm-up and two queries.
        self.assertEqual(self.judge.call_count, 2)
        self.assertEqual(self.status()["diagnostics"]["resident_" + self.cache.backend], 1)
        self.assertTrue(all(i["usable"] for i in self.status()["receipts"]))

    def test_approval_defers_resident_lookup_until_independent_cue(self):
        self.wait_idle()
        self.encode.reset_mock()
        with patch.object(recall_catalog, "refresh", wraps=recall_catalog.refresh) as refresh:
            mid.MidTurnTests.start(self, "Approved RedRose.", approval="repository", resident=self.cache)
            refresh.assert_not_called()
            self.encode.assert_not_called()
            self.judge.side_effect = hosted.HostedTests.pick.__get__(self)
            self.assertIn(mid.FINDING, str(self.send(message(mid.QUERY))))
            refresh.assert_called_once()
        self.encode.assert_called_once_with([mid.QUERY])
        self.assertNotIn("RedRose", str(self.judge.call_args))

    def test_restart_guard_waits_for_foreground_cache_update(self):
        ready, release = Event(), Event()
        original = recall_catalog.refresh

        def slow(*args, **kwargs):
            ready.set()
            self.assertTrue(release.wait(8))
            return original(*args, **kwargs)

        with patch.object(recall_catalog, "refresh", slow), ThreadPoolExecutor(1) as executor:
            future = executor.submit(self.refresh)
            try:
                self.assertTrue(ready.wait(8))
                self.assertFalse(self.cache.idle())
            finally:
                release.set()
            future.result(timeout=8)
        self.assertTrue(self.cache.idle())
