from contextlib import closing
import os
from pathlib import Path
import sqlite3
import struct
from tempfile import TemporaryDirectory
from time import monotonic
import unittest
from unittest.mock import patch

from lantern import history_encoder_client as client
from lantern import recall_index as index
from lantern import recall_similar as similar
from test_history_encoder_client import fixture_service


def report(number, text):
    return dict(source="lantern", author="lantern", kind="report", text=text,
                ref=f"room:{number}", turn=number, offset=0)


class SimilarTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.path = self.state / "encoder.sock"
        self.enterContext(patch.dict(os.environ, LANTERN_HISTORY_EMBEDDING_SOCKET=str(self.path)))
        with closing(sqlite3.connect(self.state / "chat.sqlite")) as chat, chat:
            chat.execute("CREATE TABLE room(id INTEGER PRIMARY KEY, thread_id TEXT)")
            chat.execute("INSERT INTO room VALUES(1,'private')")
        self.cache = self.state / "recall" / "pilot-v1.sqlite"
        self.query = "the cyclist had a flat"
        self.rows = [report(1, "I read the weather bulletin."), report(2, "I repaired a bicycle tyre.")]
        self.calls = []
        self.diagnostics = set()

    def store(self, rows):
        with index.database(self.state, "private") as db, db:
            for row, x, y in rows:
                data = struct.pack("<384f", x, y, *([0] * 382))
                db.execute("INSERT INTO vectors VALUES('private','fixture',?,?)", (index.digest(row["text"]), data))

    def answer(self, request):
        self.calls.append(request)
        if request["op"] == "identity":
            return {"identity": "fixture", "dimensions": 384}
        return {"identity": "fixture", "vectors": [[3] + [0] * 383]}

    def lookup(self, **kwargs):
        return similar.candidates(self.state, "private", self.query, self.rows,
                                  diagnostics=self.diagnostics, **kwargs)

    def test_local_query_only_reuses_eligible_passages_and_preserves_input_and_cache(self):
        self.store([(self.rows[0], 0, 1), (self.rows[1], .8, .6), (report(3, "future"), 1, 0)])
        before = self.cache.read_bytes()
        self.rows.append(report(4, "An uncached report."))
        with fixture_service(self.path, self.answer):
            hits = self.lookup()
        self.assertEqual([h["ref"] for h in hits], ["room:2", "room:1"])
        self.assertAlmostEqual(hits[0]["similarity"], .8)
        self.assertEqual(self.calls, [{"op": "identity"},
                                      {"op": "encode", "identity": "fixture", "texts": [self.query]}])
        self.assertEqual(self.diagnostics, {"vector_scored"})
        self.assertFalse(any("similarity" in row for row in self.rows))
        self.assertEqual(before, self.cache.read_bytes())

    def test_uncached_revision_or_different_thread_cannot_borrow_a_vector(self):
        self.store([(self.rows[0], 1, 0)])
        self.rows[0]["text"] += " corrected"
        with fixture_service(self.path, self.answer):
            self.assertFalse(self.lookup())
            self.assertFalse(similar.candidates(self.state, "other", self.query, self.rows))
        self.assertEqual(self.calls, [{"op": "identity"}])
        self.assertEqual(self.diagnostics, {"vector_empty"})

    def test_skip_private_query_and_nonreport_sources_before_encoding(self):
        with patch.object(client, "_connect") as connect:
            self.assertFalse(similar.candidates(self.state, "private", "read_heritage", self.rows))
            self.assertFalse(similar.candidates(self.state, "private", "z" * 2049, self.rows))
            self.rows = [dict(self.rows[0], kind="question"),
                         dict(self.rows[1], source="operator", author="operator", kind="mark")]
            self.assertFalse(self.lookup())
            connect.assert_not_called()

    def test_no_in_process_fallback_or_file_creation_when_service_unavailable(self):
        with patch.object(client, "_connect") as connect:
            self.assertFalse(self.lookup())
            connect.assert_not_called()
        with patch.dict(os.environ, LANTERN_HISTORY_EMBEDDING_SOCKET=""), \
                patch("lantern.history_vectors._local_model") as local:
            self.assertFalse(self.lookup())
            local.assert_not_called()
        self.assertFalse(self.cache.exists())
        self.assertEqual(self.diagnostics, {"vector_offline"})

    def test_invalid_vectors_excluded_and_result_count_bounded(self):
        self.rows = [report(i, f"Study {i}") for i in range(15)]
        self.store([(row, 1, 0) for row in self.rows[:-2]] +
                   [(self.rows[-2], float("nan"), 0), (self.rows[-1], 2, 0)])
        with fixture_service(self.path, self.answer):
            hits = self.lookup()
        self.assertEqual([h["turn"] for h in hits], list(range(12, 0, -1)))

    def test_service_failure_different_model_and_locked_cache_allow_exact_fallback(self):
        self.store([(self.rows[0], 1, 0)])
        with patch.object(client, "_connect", side_effect=OSError):
            self.assertFalse(self.lookup())
        with patch.object(client.SocketEncoder, "_request", return_value={"identity": "other", "dimensions": 384}):
            self.assertFalse(self.lookup())
        with fixture_service(self.path, self.answer), closing(sqlite3.connect(self.cache)) as db:
            db.execute("BEGIN EXCLUSIVE")
            self.assertFalse(self.lookup())
        self.assertEqual(self.calls, [{"op": "identity"}])
        self.assertEqual(self.diagnostics, {"vector_offline", "vector_empty"})

    def test_deadline_shared_by_negotiation_and_encode(self):
        self.store([(self.rows[0], 1, 0)])
        stop = monotonic() + .2
        with patch.object(client, "_connect") as connect, patch.object(client, "send_frame"), \
                patch.object(client, "receive_frame", side_effect=[self.answer({"op": "identity"}),
                                                                    self.answer({"op": "encode"})]):
            self.assertTrue(self.lookup(deadline=stop))
            self.assertEqual([args.args[1] for args in connect.call_args_list], [stop, stop])
            connect.reset_mock()
            self.assertFalse(self.lookup(deadline=monotonic() - .01))
            connect.assert_not_called()
        self.assertEqual(self.diagnostics, {"vector_scored", "vector_deadline"})

    def test_late_answer_does_not_contribute_partial_scores(self):
        self.store([(self.rows[0], 1, 0)])
        with patch.object(similar, "monotonic", return_value=monotonic()) as clock:
            def slow_query(request):
                if request["op"] == "encode":
                    clock.return_value += 1
                return self.answer(request)

            with patch.object(client.SocketEncoder, "_request", side_effect=slow_query):
                self.assertFalse(self.lookup())
        self.assertEqual(self.diagnostics, {"vector_deadline"})
