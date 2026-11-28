import http.client
from io import BytesIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

from lantern import history_hosted as hosted
from lantern.history_vectors import SemanticUnavailable, search_passages


def reply(inputs, tokens=7):
    data = [{"index": i, "embedding": [float(i + 1)] * hosted.DIMENSIONS} for i in range(len(inputs))]
    return {"model": hosted.MODEL, "data": list(reversed(data)),
            "usage": {"prompt_tokens": tokens, "total_tokens": tokens}}


class HostedEmbeddingsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.key_path = self.root / "embedding-key"
        self.key_path.write_text("dedicated-test-key\n", encoding="ascii")
        self.enterContext(patch.dict(os.environ, {hosted.KEY_FILE: str(self.key_path),
                                                  "OPENAI_API_KEY": "ambient-key-must-stay-unused"}))

    def test_dedicated_key_is_required_before_any_request(self):
        with patch.object(hosted.http.client, "HTTPSConnection") as connection:
            for path in ("", "relative-path", str(self.root / "absent")):
                with self.subTest(path=path), patch.dict(os.environ, {hosted.KEY_FILE: path}):
                    with self.assertRaises(SemanticUnavailable):
                        hosted.HostedEmbedder()
            for contents in (b"", b" \n", b"a\nb", b"a" * 4097, b"\xff"):
                self.key_path.write_bytes(contents)
                with self.subTest(length=len(contents)), self.assertRaises(SemanticUnavailable):
                    hosted.HostedEmbedder()
            connection.assert_not_called()

    def test_fixed_origin_ordered_batches_and_reported_spend(self):
        texts = ["passage " + str(i) for i in range(17)]
        connection = MagicMock()
        responses = []
        for batch in (texts[:16], texts[16:]):
            response = BytesIO(json.dumps(reply(batch, len(batch))).encode())
            response.status = 200
            responses.append(response)
        connection.getresponse.side_effect = responses
        with patch.object(hosted.http.client, "HTTPSConnection", return_value=connection) as dial:
            encoder = hosted.HostedEmbedder()
            self.assertIsNone(encoder.last_failure)
            with self.assertRaises(SemanticUnavailable):
                encoder.encode([""])
            self.assertEqual(encoder.last_failure, "invalid_input")
            self.assertEqual(encoder.encode([]), [])
            dial.assert_not_called()
            vectors = encoder.encode(iter(texts))
            self.assertIsNone(encoder.last_failure)
        self.assertEqual([vector[0] for vector in vectors], list(range(1, 17)) + [1])
        self.assertEqual(len(dial.call_args_list), 2)
        for call, batch in zip(connection.request.call_args_list, (texts[:16], texts[16:])):
            self.assertEqual(call.args, ("POST", "/v1/embeddings"))
            self.assertEqual(call.kwargs["headers"]["Authorization"], "Bearer dedicated-test-key")
            self.assertEqual(json.loads(call.kwargs["body"]),
                             {"input": batch, "model": hosted.MODEL, "encoding_format": "float"})
        for call in dial.call_args_list:
            self.assertEqual(call.args, ("api.openai.com",))
        self.assertEqual(connection.close.call_count, 2)
        self.assertEqual(encoder.usage(), {"calls": 2, "failed_calls": 0, "unknown_cost_calls": 0,
                                         "input_tokens": 17, "estimated_cost_usd": 0.00000034,
                                         "usd_per_million_input_tokens": 0.02})

    def test_malformed_vectors_are_still_priced_when_usage_was_reported(self):
        response = reply(["a", "b"])
        second, first = response["data"]
        cases = {
            "missing embedding": [first], "duplicate index": [first, first],
            "boolean index": [first, {**second, "index": True}],
            "wrong index": [first, {**second, "index": 2}],
            "wrong dimensions": [first, {**second, "embedding": []}],
            "zero norm": [first, {**second, "embedding": [0] * hosted.DIMENSIONS}],
            "nonfinite": [first, {**second, "embedding": [float("nan")] * hosted.DIMENSIONS}],
        }
        for name, data in cases.items():
            with self.subTest(name=name):
                encoder = hosted.HostedEmbedder()
                with patch.object(hosted, "_request", return_value={**response, "data": data}), \
                        self.assertRaises(SemanticUnavailable):
                    encoder.encode(["a", "b"])
                self.assertEqual(encoder.usage()["failed_calls"], 1)
                self.assertEqual(encoder.last_failure, "invalid_response")
                self.assertEqual(encoder.usage()["unknown_cost_calls"], 0)
                self.assertEqual(encoder.usage()["input_tokens"], 7)

    def test_missing_usage_and_transport_failures_are_separately_counted(self):
        response = reply(["one"])
        del response["usage"]
        encoder = hosted.HostedEmbedder()
        with patch.object(hosted, "_request", side_effect=[
                response, http.client.RemoteDisconnected("sensitive remote content"),
                {"model": "other", "usage": {"prompt_tokens": 500}}]):
            self.assertEqual(len(encoder.encode(["one"])), 1)
            for text, code in (("two", "network"), ("three", "invalid_response")):
                with self.assertRaises(SemanticUnavailable) as error:
                    encoder.encode([text])
                self.assertNotIn("sensitive", str(error.exception))
                self.assertEqual(encoder.last_failure, code)
        self.assertEqual(encoder.usage()["calls"], 3)
        self.assertEqual(encoder.usage()["failed_calls"], 2)
        self.assertEqual(encoder.usage()["unknown_cost_calls"], 3)
        self.assertEqual(encoder.usage()["input_tokens"], 0)

    def test_redirect_is_rejected_without_forwarding_body_or_key(self):
        connection = MagicMock()
        response = connection.getresponse.return_value.__enter__.return_value
        response.status = 307
        with patch.object(hosted.http.client, "HTTPSConnection", return_value=connection) as dial:
            encoder = hosted.HostedEmbedder()
            with self.assertRaises(SemanticUnavailable):
                encoder.encode(["private test text"])
            self.assertEqual(encoder.last_failure, "http_307")
        dial.assert_called_once()
        response.read.assert_not_called()
        self.assertEqual(encoder.usage()["failed_calls"], 1)
        self.assertEqual(encoder.usage()["unknown_cost_calls"], 1)

    def test_retrieval_sends_only_eligible_text_and_reuses_cached_passages(self):
        inputs = []

        def request(key, body):
            batch = json.loads(body)["input"]
            inputs.append(batch)
            return reply(batch, len(batch))

        passage = {"text": "selected evidence", "ref": "call:private-reference", "offset": 5,
                   "tool": "workspace_read", "turn": 99}
        for _ in range(2):
            encoder = hosted.HostedEmbedder()
            with patch.object(hosted, "_request", side_effect=request):
                result = search_passages(self.root, "private room id", "the query", [passage], embedder=encoder)
            self.assertEqual(result["matches"][0]["ref"], passage["ref"])
        self.assertEqual(inputs, [["the query"], ["workspace_read\nselected evidence"], ["the query"]])
        self.assertEqual(encoder.usage()["calls"], 1)
