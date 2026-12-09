from concurrent.futures import ThreadPoolExecutor
from configparser import ConfigParser
from decimal import Decimal
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from lantern import image_generation as gen
from test_attachments import png, upload


class ImageGenerationTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, OPENAI_API_KEY="fixture-worker-credential"))
        self.limit = Decimal("2")
        self.reply = {"data": [{"b64_json": upload(png())["data"]}],
                      "usage": {"input_tokens": 40, "output_tokens": 1449}}

    def call(self, call_id="c1", prompt="A geometric sunflower", thread="room"):
        return gen.generate_image(self.state, thread, call_id, {"prompt": prompt}, daily_limit=self.limit)

    def status(self):
        return gen.image_generation_status(self.state, self.limit)

    def test_success_is_durable_scoped_idempotent_and_priced_by_usage(self):
        with patch.object(gen, "_request", return_value=self.reply) as submit:
            receipt = self.call()
            self.assertRegex(receipt["image_id"], "^img_[0-9a-f]{16}$")
            self.assertEqual(receipt["estimated_usd"], "0.043670")
            self.assertEqual(self.status()["available_usd"], "1.956330")
            self.assertEqual(self.call(), receipt)
            self.assertIn("different prompt", self.call(prompt="Something else")["error"])
            submit.assert_called_once_with("fixture-worker-credential", "A geometric sunflower")
        image = gen.load_generated_image(self.state, "room", receipt["image_id"])
        self.assertEqual((image.data, image.sha256), (png(), receipt["sha256"]))
        self.assertNotIn("b64_json", json.dumps(receipt))
        self.assertNotIn("fixture-worker-credential", json.dumps(receipt))
        with self.assertRaisesRegex(ValueError, "no available generated image"):
            gen.load_generated_image(self.state, "different-room", receipt["image_id"])

    def test_failed_normalization_keeps_paid_image_and_retry_never_dispatches(self):
        with patch.object(gen, "_request", return_value=self.reply) as submit:
            with patch.object(gen, "normalize_image", side_effect=ValueError("broker offline")):
                first = self.call()
            self.assertIn("saved", first["error"])
            self.assertEqual(self.status()["estimated_usd"], "0.043670")
            self.assertEqual(gen.load_generated_image(self.state, "room", first["image_id"]).data, png())
            second = self.call()
            self.assertNotIn("error", second)
            self.assertEqual(second["image_id"], first["image_id"])
            submit.assert_called_once()

    def test_real_usage_over_reservation_is_fully_counted_for_future_admissions(self):
        self.limit = Decimal(".11")
        reply = {**self.reply, "usage": {"input_tokens": 40, "output_tokens": 8000}}
        with patch.object(gen, "_request", return_value=reply) as submit:
            self.assertEqual(self.call()["estimated_usd"], "0.240200")
            self.assertEqual(self.status()["available_usd"], "0")
            self.assertIn("reservation", self.call("next")["error"])
            submit.assert_called_once()

    def test_service_example_selects_the_approved_image_allowance(self):
        config = ConfigParser(interpolation=None)
        dropin = Path(__file__).resolve().parents[1] / "deploy" / "lantern-image-generation.conf"
        config.read(dropin, encoding="utf-8")
        name, value = config["Service"]["Environment"].split("=", 1)
        with patch.dict(os.environ, {name: value}):
            self.assertEqual(gen.image_generation_limit(), Decimal("2.00"))

    def test_moderation_error_holds_reservation_and_only_returns_fixed_description(self):
        provider = MagicMock()
        refused = provider.getresponse.return_value.__enter__.return_value
        refused.status = 400
        refused.read.return_value = json.dumps({"error": {"code": "moderation_blocked",
            "moderation_details": {"moderation_stage": "output"}, "message": "A private echoed prompt."}}).encode()
        stderr = StringIO()
        stdin = BytesIO(json.dumps(["secret-value", "A private prompt."]).encode())
        with patch.object(gen.http.client, "HTTPSConnection", return_value=provider), \
                patch.object(gen.sys, "stdin", SimpleNamespace(buffer=stdin)), patch.object(gen.sys, "stderr", stderr):
            self.assertEqual(gen._http_child(), 1)
        self.assertEqual(stderr.getvalue(), "moderation_blocked")
        with patch.object(gen.subprocess, "run", return_value=SimpleNamespace(returncode=1,
                          stderr=b"moderation_blocked", stdout=b"")) as send:
            failed = self.call()
            self.assertIn("content policy", failed["error"])
            self.assertNotIn("private echoed prompt", failed["error"])
            self.assertGreater(Decimal(self.status()["held_usd"]), 0)
            self.assertEqual(self.call(), failed)
            send.assert_called_once()

    def test_concurrent_calls_share_utc_allowance_and_idempotency(self):
        self.limit = Decimal(".20")
        arrived = threading.Event()
        release = threading.Event()

        def wait(*args):
            arrived.set()
            self.assertTrue(release.wait(5))
            return self.reply

        with patch.object(gen, "_request", side_effect=wait) as submit, ThreadPoolExecutor(1) as pool:
            result = pool.submit(self.call)
            try:
                self.assertTrue(arrived.wait(5))
                self.assertIn("dispatched", self.call()["error"])
                self.assertIn("reservation", self.call(call_id="c2", thread="other")["error"])
            finally:
                release.set()
            self.assertNotIn("error", result.result(timeout=5))
            submit.assert_called_once()

    def test_failures_and_missing_receipts_keep_only_ambiguous_holds(self):
        with patch.object(gen, "_request", side_effect=gen._APIError("HTTP 401", rejected=True)):
            self.assertIn("401", self.call()["error"])
        self.assertEqual(self.status()["available_usd"], "2.000000")
        with patch.object(gen, "_request", side_effect=gen._APIError("deadline")):
            self.assertIn("deadline", self.call("ambiguous")["error"])
        held = Decimal(self.status()["held_usd"])
        self.assertGreater(held, 0)
        with patch.object(gen, "_request", return_value={"data": self.reply["data"]}):
            unmetered = self.call("no-usage")
        self.assertIsNone(unmetered["estimated_usd"])
        self.assertEqual(Decimal(unmetered["held_usd"]), held)
        self.assertEqual(Decimal(self.status()["held_usd"]), 2*held)
        with patch.object(gen, "_today", return_value="2099-01-01"):
            self.assertEqual(Decimal(self.status()["held_usd"]), 0)
        with patch.object(gen, "_request", return_value={**self.reply, "data": [{"b64_json": "???"}]}):
            self.assertIn("incomplete image", self.call("bad-image")["error"])
        self.assertEqual(Decimal(self.status()["estimated_usd"]), Decimal("0.043670"))

    def test_disabled_or_invalid_calls_never_reach_provider(self):
        with patch.object(gen, "_request") as submit:
            for prompt in ("", [], " " * 10, "a" * 4001, "\ud800"):
                with self.subTest(prompt=repr(prompt)[:10]):
                    self.assertIn("error", self.call(prompt=prompt))
            self.limit = Decimal(0)
            self.assertIn("disabled", self.call()["error"])
            submit.assert_not_called()
        for value in ("oops", "Infinity", "-2", "NaN"):
            with self.subTest(limit=value), patch.dict(os.environ, LANTERN_IMAGE_DAILY_USD=value):
                with self.assertRaisesRegex(ValueError, "LANTERN_IMAGE_DAILY_USD"):
                    gen.image_generation_limit()
        with patch.dict(os.environ, LANTERN_IMAGE_DAILY_USD="2"):
            self.assertEqual(gen.image_generation_limit(), Decimal(2))

    def test_http_uses_fixed_model_endpoint_and_sanitizes_provider_errors(self):
        request = json.dumps(["secret-value", "A green sphere"]).encode()
        body = json.dumps(self.reply).encode()
        stdout = BytesIO()
        connection = MagicMock()
        response = connection.getresponse.return_value.__enter__.return_value
        response.status = 200
        response.read.return_value = body
        with patch.object(gen.http.client, "HTTPSConnection", return_value=connection) as connect, \
                patch.object(gen.sys, "stdin", SimpleNamespace(buffer=BytesIO(request))), \
                patch.object(gen.sys, "stdout", SimpleNamespace(buffer=stdout)):
            self.assertEqual(gen._http_child(), 0)
        connect.assert_called_once_with("api.openai.com", timeout=gen.DEADLINE_SECONDS)
        method, path = connection.request.call_args.args
        sent = connection.request.call_args.kwargs
        self.assertEqual((method, path), ("POST", "/v1/images/generations"))
        self.assertEqual(json.loads(sent["body"]), {"model": "gpt-image-2.6-sunburst", "prompt": "A green sphere",
                                                    "n": 1, "size": "1024x1024", "quality": "medium",
                                                    "output_format": "png"})
        self.assertEqual(sent["headers"]["Authorization"], "Bearer secret-value")
        self.assertEqual(stdout.getvalue(), body)
        denied = SimpleNamespace(returncode=1, stderr=b"403", stdout=b"")
        with patch.object(gen.subprocess, "run", return_value=denied) as run:
            with self.assertRaisesRegex(gen._APIError, "403") as error:
                gen._request("secret-value", "My private description")
        self.assertTrue(error.exception.rejected)
        args, kwargs = run.call_args
        self.assertNotIn("secret-value", str(args))
        self.assertNotIn("My private description", str(args))
        self.assertNotIn("OPENAI_API_KEY", kwargs["env"])
        self.assertEqual(kwargs["timeout"], 180)
        with patch.object(gen.subprocess, "run", side_effect=subprocess.TimeoutExpired("image", 180)):
            with self.assertRaisesRegex(gen._APIError, "deadline") as error:
                gen._request("secret-value", "Prompt")
        self.assertFalse(error.exception.rejected)
