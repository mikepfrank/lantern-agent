from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from lantern import history_shadow as shadow
from lantern.history_pilot import start_campaign, stop_campaign


class MockProvider:
    identity = "fixture-provider"

    def __init__(self):
        self.calls = 0

    def encode(self, texts):
        self.calls += 1
        return [[1, 0] if "nearby" in text else [0, 1] for text in texts]

    def usage(self):
        return {"calls": self.calls, "failed_calls": 0, "unknown_cost_calls": 0,
                "input_tokens": self.calls * 5, "estimated_cost_usd": self.calls * 0.0000001,
                "usd_per_million_input_tokens": 0.02}


class HistoryShadowTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)
        patcher = patch.dict(os.environ, {"LANTERN_HISTORY_SHADOW": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)
        provider = patch.object(shadow, "HostedEmbedder", MockProvider)
        provider.start()
        self.addCleanup(provider.stop)
        self.query = "private nearby question"
        self.docs = [{"ref": "room:1", "offset": 0, "source": "operator", "text": "nearby private corpus"},
                     {"ref": "room:2", "offset": 3, "source": "lantern", "text": "other private corpus"}]
        self.local = {"matches": [{**doc, "length": len(doc["text"]), "excerpt": doc["text"]}
                                  for doc in reversed(self.docs)],
                      "semantic": {"model": "local", "new_vectors": 0}}

    def start(self, docs=None, thread="room", call_id=None):
        return shadow.start_comparison(self.state, thread, self.query,
                                       self.docs if docs is None else docs, 8, call_id=call_id)

    def receipt(self, ticket):
        with closing(shadow.open_metrics(self.state)) as db:
            status, body = db.execute("SELECT status,details FROM comparisons WHERE id=?",
                                      (ticket.id,)).fetchone()
        return status, json.loads(body)

    def test_opt_in_requires_worker_setting_and_live_campaign(self):
        self.assertIsNone(self.start())
        self.assertFalse((self.state / "history-shadow").exists())
        start_campaign(self.state)
        with patch.dict(os.environ, {"LANTERN_HISTORY_SHADOW": ""}):
            self.assertIsNone(self.start())
        stop_campaign(self.state)
        self.assertIsNone(self.start())
        self.assertFalse((self.state / "history-shadow" / "metrics.sqlite").exists())

    def test_same_candidates_rank_overlap_warm_cache_separate_room_and_private_receipts(self):
        start_campaign(self.state)
        for expected_new, thread in [(2, "room"), (0, "room"), (2, "different")]:
            with self.subTest(expected_new=expected_new, thread=thread):
                ticket = self.start(thread=thread)
                shadow._jobs.join()
                self.assertEqual(self.receipt(ticket)[0], "hosted_ready")
                shadow.finish_comparison(ticket, self.local, .125)
                status, data = self.receipt(ticket)
                self.assertEqual(status, "complete")
                self.assertEqual(data["hosted_new_vectors"], expected_new)
                self.assertEqual(data["hosted_ranks"][0]["ref"], "room:1")
                self.assertEqual(data["local_ranks"][0]["ref"], "room:2")
                self.assertEqual(data["overlap_fraction"], 1.0)
                self.assertFalse(data["top1_agrees"])
                self.assertEqual(data["local_seconds"], .125)
                self.assertEqual(data["usage"]["calls"], 2 if expected_new else 1)
                if not expected_new:
                    self.assertEqual(data["hosted_index_seconds"], 0)
        contents = b"".join(path.read_bytes() for path in self.state.rglob("*.sqlite"))
        for text in [self.query, *[doc["text"] for doc in self.docs]]:
            self.assertNotIn(text.encode("ascii"), contents)

    def test_blocked_provider_does_not_block_local_results_and_queue_is_bounded(self):
        start_campaign(self.state)
        entered = threading.Event()
        release = threading.Event()

        class WaitingProvider(MockProvider):
            def encode(self, texts):
                entered.set()
                if not release.wait(4):
                    raise ValueError("Mock timeout")
                return super().encode(texts)

        with patch.object(shadow, "HostedEmbedder", WaitingProvider):
            first = self.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertFalse(shadow.is_idle())
                active_thread = shadow._worker
                shadow.finish_comparison(first, self.local, .03)
                running, receipt = self.receipt(first)
                self.assertEqual(running, "running")
                self.assertTrue(receipt["pending_call"])
                queued = [self.start(), self.start()]
                dropped = self.start()
                self.assertEqual(self.receipt(dropped)[0], "queue_full")
                self.assertFalse(self.receipt(dropped)[1]["admitted"])
                stop_campaign(self.state)
            finally:
                release.set()
                shadow._jobs.join()
            self.assertEqual(self.receipt(first)[0], "stopped")
            self.assertEqual(self.receipt(first)[1]["usage"]["calls"], 1)
            self.assertFalse(self.receipt(first)[1]["pending_call"])
            self.assertTrue(all(self.receipt(job)[0] == "stopped" for job in queued))
            self.assertTrue(all(self.receipt(job)[1].get("usage", {}).get("calls", 0) == 0 for job in queued))
            active_thread.join(2)
            self.assertFalse(active_thread.is_alive())
            self.assertTrue(shadow.is_idle())

    def test_unpaired_failure_and_partial_usage_have_no_raw_errors(self):
        start_campaign(self.state)
        original = MockProvider.encode

        def fail_on_index(provider, texts):
            if texts == [self.query]:
                return original(provider, texts)
            provider.last_failure = "invalid_response"
            raise RuntimeError("raw vendor message with private corpus")

        with patch.object(MockProvider, "encode", fail_on_index):
            failed = self.start()
            shadow.finish_comparison(failed, self.local, .1)
            shadow._jobs.join()
        status, data = self.receipt(failed)
        self.assertEqual(status, "failed")
        self.assertEqual(data["failure_code"], "invalid_response")
        self.assertEqual(data["usage"]["input_tokens"], 5)
        self.assertNotIn("raw vendor", str(data))
        self.assertNotIn("overlap_fraction", data)
        failed_local = self.start()
        shadow.finish_comparison(failed_local, None, .13)
        shadow._jobs.join()
        self.assertEqual(self.receipt(failed_local)[0], "local_failed")
        self.assertNotIn("overlap_fraction", self.receipt(failed_local)[1])

    def test_restricted_sources_bounds_and_persistent_admission_cap(self):
        start_campaign(self.state, max_queries=1)
        restricted = {**self.docs[0], "source": "result", "tool": "read_heritage"}
        self.assertEqual(self.receipt(self.start([restricted]))[0], "no_candidates")
        self.assertEqual(self.receipt(self.start(self.docs * 1025))[0], "oversize")
        ticket = self.start([restricted, *self.docs])
        shadow._jobs.join()
        _, data = self.receipt(ticket)
        self.assertEqual(data["excluded_passages"], 1)
        self.assertEqual(data["candidate_passages"], 2)
        self.assertIsNone(self.start())

    def test_interrupted_unsettled_call_is_visible_without_reissuing_it(self):
        campaign = start_campaign(self.state)
        previous = {"admitted": True, "pending_call": True, "usage": {"calls": 2, "input_tokens": 123}}
        with closing(shadow.open_metrics(self.state)) as db, db:
            db.execute("INSERT INTO comparisons VALUES(?,?,?,?,?,?,?)",
                       ("old-job", campaign["id"], "previous-process", "2026-01-01", "running", 1,
                        json.dumps(previous)))
        ticket = self.start([])
        self.assertEqual(self.receipt(ticket)[0], "no_candidates")
        with closing(shadow.open_metrics(self.state)) as db:
            status, raw = db.execute("SELECT status,details FROM comparisons WHERE id='old-job'").fetchone()
        self.assertEqual(status, "interrupted")
        self.assertEqual(json.loads(raw), previous)
        with closing(sqlite3.connect(self.state / "history-shadow" / "campaigns.sqlite")) as db, db:
            db.execute("UPDATE campaigns SET until='2000-01-01T00:00:00+00:00'")
        self.assertIsNone(self.start())

    def test_excess_skips_aggregate_and_only_opaque_call_ids_are_recorded(self):
        start_campaign(self.state)
        with patch.object(shadow, "_MAX_SKIPPED_DETAILS", 2):
            first = self.start([], call_id="call_private-id")
            self.assertEqual(self.receipt(first)[1]["call_id"], "call_private-id")
            self.assertNotIn("call_id", self.receipt(self.start([], call_id="private query text"))[1])
            for _ in range(3):
                self.assertIsNone(self.start([]))
        with closing(shadow.open_metrics(self.state)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM comparisons").fetchone(), (2,))
            self.assertEqual(db.execute("SELECT status,count FROM skipped_comparisons").fetchall(),
                             [("no_candidates", 3)])
