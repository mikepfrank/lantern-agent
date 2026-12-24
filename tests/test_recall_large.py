"""Private retrieval uses only verified, metered batches. No network access."""

from array import array
import base64
from io import BytesIO
import json
import math
import struct
from threading import Event
from time import monotonic
import unittest
from unittest.mock import patch

from lantern import recall_large as large
from lantern.history_vectors import SemanticUnavailable


def encoded(first, second=0.):
    raw = struct.pack("<ff", first, second) + bytes((3072 - 2) * 4)
    return base64.b64encode(raw).decode("ascii")


def reply(count, tokens):
    one, two = encoded(.6, .8), encoded(-1)
    return {"model": "text-embedding-3-large", "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
            "data": [{"index": i, "embedding": one if i % 2 == 0 else two} for i in reversed(range(count))]}


def response(payload, status=200):
    stream = BytesIO(json.dumps(payload).encode())
    stream.status = status
    return stream


class EncoderTests(unittest.TestCase):
    def setUp(self):
        self.dial = self.enterContext(patch.object(large.http.client, "HTTPSConnection"))
        self.key = self.enterContext(patch.object(large.history_hosted, "_read_key", return_value="test-only"))
        self.meter = self.enterContext(patch.object(large, "spend"))
        self.receipt = self.meter.return_value.__enter__.return_value
        self.encoder = large.LargeEncoder("state", "thread", purpose="test")

    def test_direct_origin_bounded_batches_ordered_vectors_and_measured_cost(self):
        deadline = monotonic() + 12
        encoder = large.LargeEncoder("state", "thread", deadline=deadline)
        self.assertEqual(encoder.identity, "openai:text-embedding-3-large:3072:v1")
        conn = self.dial.return_value
        conn.getresponse.side_effect = [response(reply(128, 221)), response(reply(1, 2))]
        texts = ["Résumé " + str(i) for i in range(129)]
        vectors = encoder.encode(iter(texts))
        self.assertEqual(len(vectors), 129)
        self.assertEqual(len(vectors[0]), 3072)
        self.assertAlmostEqual(vectors[0][0], .6)
        self.assertAlmostEqual(math.hypot(*vectors[0]), 1.)
        self.assertEqual(vectors[1][0], -1.)
        self.assertEqual([c.args for c in self.receipt.usage.call_args_list], [(221, 0), (2, 0)])
        self.assertEqual(self.meter.call_count, 2)
        self.assertEqual(self.dial.call_count, 2)
        for i, part in enumerate((texts[:128], texts[128:])):
            reservation = self.meter.call_args_list[i]
            self.assertEqual(reservation.args, ("state", "thread", "manual", "embedding"))
            self.assertEqual(reservation.kwargs, {"deadline": deadline, "max_output": 0,
                                                  "input_bytes": sum(len(s.encode()) for s in part)})
            dial = self.dial.call_args_list[i]
            self.assertEqual(dial.args, ("api.openai.com",))
            self.assertTrue(0 < dial.kwargs["timeout"] <= 12)
            request = conn.request.call_args_list[i]
            self.assertEqual(request.args, ("POST", "/v1/embeddings"))
            self.assertEqual(request.kwargs["headers"]["Authorization"], "Bearer test-only")
            self.assertEqual(json.loads(request.kwargs["body"]),
                             {"input": part, "model": large.MODEL, "encoding_format": "base64"})
        self.assertEqual(conn.close.call_count, 2)

    def test_total_input_limit_and_manual_query_sizes(self):
        text = "🌙" * 1200
        self.dial.return_value.getresponse.side_effect = [response(reply(52, 2000)), response(reply(1, 50))]
        self.assertEqual(len(self.encoder.encode([text] * 52 + ["🌙" * 512])), 53)
        self.assertEqual([c.kwargs["input_bytes"] for c in self.meter.call_args_list], [249600, 2048])

    def test_check_all_inputs_before_dispatch_and_reject_expired_deadline(self):
        self.assertEqual(self.encoder.encode([]), [])
        for bad in ("", 42, "  ", "heritage", "sk-" + "x" * 30, "abc token=secret",
                    "read_heritage", "\udcff", "x" * 4097, "🌙" * 2049):
            with self.subTest(bad=type(bad)), self.assertRaises(SemanticUnavailable):
                self.encoder.encode(["allowed"] * 128 + [bad])
        with self.assertRaises(SemanticUnavailable):
            large.LargeEncoder("state", "thread", deadline=monotonic()-1).encode(["safe"])
        self.key.assert_not_called()
        self.meter.assert_not_called()
        self.dial.assert_not_called()

    def test_no_redirect_retry_or_raw_network_errors(self):
        conn = self.dial.return_value
        conn.getresponse.side_effect = [response({"error": "sensitive"}, 307), OSError("sensitive"),
                                        response({"bad": "sensitive"})]
        for _ in range(3):
            with self.assertRaises(SemanticUnavailable) as error:
                self.encoder.encode(["sensitive"])
            self.assertNotIn("sensitive", str(error.exception))
        self.assertEqual(self.dial.call_count, 3)
        self.receipt.usage.assert_not_called()

    def test_shared_luna_transport_bounds_paths_and_response_bytes(self):
        conn = self.dial.return_value
        conn.getresponse.side_effect = [response({}), response({"comment": "private"})]
        for path, limit in (("//another.host", 2), ("/v1/responses", -1)):
            with self.assertRaises(SemanticUnavailable):
                large._post("test-only", b"{}", monotonic() + 5, path=path, max_response=limit)
        self.dial.assert_not_called()
        self.assertEqual(large._post("test-only", b"{}", monotonic() + 5, path="/v1/responses",
                                     max_response=2), b"{}")
        self.assertEqual(conn.request.call_args.args, ("POST", "/v1/responses"))
        with self.assertRaisesRegex(SemanticUnavailable, "Oversized"):
            large._post("test-only", b"{}", monotonic() + 5, path="/v1/responses", max_response=2)

    def test_deadline_during_connect_prevents_late_send(self):
        started, release, finished = Event(), Event(), Event()
        conn = self.dial.return_value

        def delay():
            started.set()
            release.wait(3.)

        conn.connect.side_effect = delay
        conn.close.side_effect = finished.set
        try:
            with self.assertRaises(SemanticUnavailable):
                large.LargeEncoder("state", "thread", deadline=monotonic() + .2).encode(["passage"])
            self.assertTrue(started.is_set())
            self.assertFalse(finished.is_set())
        finally:
            release.set()
        self.assertTrue(finished.wait(2.))
        conn.request.assert_not_called()

    def test_invalid_responses_do_not_create_vectors_but_usage_still_counts(self):
        good = reply(2, 7)
        second, first = good["data"]
        for data in ([first], [first, first], [first, dict(second, index=True)], [first, dict(second, index=2)],
                     [first, dict(second, embedding=encoded(0.))], [first, dict(second, embedding=encoded(math.inf))],
                     [first, dict(second, embedding="!" * 16384)], [first, dict(second, embedding="AAAA")]):
            with patch.object(large, "_request", return_value=dict(good, data=data)):
                with self.assertRaises(SemanticUnavailable):
                    self.encoder.encode(["four", "more"])
            self.receipt.usage.assert_called_once_with(7, 0)
            self.receipt.reset_mock()
        for invalid in (dict(good, model="other"), dict(good, usage=None),
                        dict(good, usage={"prompt_tokens": True}), dict(good, usage={"prompt_tokens": 1000})):
            with patch.object(large, "_request", return_value=invalid), self.assertRaises(SemanticUnavailable):
                self.encoder.encode(["four", "more"])
        self.receipt.usage.assert_not_called()

    def test_meter_refusal_is_not_swallowed_or_retried(self):
        self.meter.side_effect = RuntimeError("denied")
        with self.assertRaisesRegex(RuntimeError, "denied"):
            self.encoder.encode(["eligible"])
        self.dial.assert_not_called()


class RankingTests(unittest.TestCase):
    def test_highest_cosine_per_record_stable_ties_and_no_missing_vectors(self):
        rows = [dict(ref="b", text="high", offset=4), dict(ref="a", text="high", offset=13),
                dict(ref="a", text="low", offset=0), dict(ref="a", text="high", offset=2),
                dict(ref="c", text="low"), dict(ref="z", text="uncached")]
        vectors = {"low": array("f", [-1., 0.]), "high": (.6, .8)}
        result = large.rank(reversed(rows), vectors, (1., 0.))
        self.assertEqual([r["ref"] for r in result], ["a", "b", "c"])
        self.assertEqual(result[0]["offset"], 2)
        self.assertEqual([r["similarity"] for r in result], [.6, .6, -1.])
        self.assertNotIn("similarity", rows[3])

    def test_top_twenty_and_malformed_cache(self):
        rows = [dict(ref=str(i), text="passage") for i in range(25)]
        self.assertEqual(len(large.rank(rows, {"passage": (1.,)}, (1.,))), 20)
        with self.assertRaises(ValueError):
            large.rank(rows, {}, (1.,), 21)
        for vector in ((2.,), (math.nan,), (0., 1.)):
            with self.assertRaises(SemanticUnavailable):
                large.rank(rows, {"passage": vector}, (1.,))
