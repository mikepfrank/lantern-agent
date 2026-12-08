"""X photos are visible on this dispatch and leave only IDs across turns."""

import asyncio
import base64
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from lantern.attachments import MAX_TURN_IMAGES, parse_image
from lantern.codex_session import run_turn
from lantern.image_ref import image_reference
from lantern.luna import _screening_content
from lantern.rolling_history import RawTurn
from lantern.rolling_request import prepare_rolling_request
from lantern.supervision import recent_messages
from lantern.transport import MODEL, OpenRouterGateway, ProtocolError, _prepare_input
from lantern.x_room import XTurnContent
from test_attachments import png
from test_codex_smoke import reply


class XPhotoTransport(unittest.TestCase):
    def setUp(self):
        self.data = png()
        encoded = base64.b64encode(self.data).decode("ascii")
        self.image = parse_image({"mime_type": "image/png", "data": encoded})
        self.data_url = "data:image/png;base64," + encoded
        self.turn = XTurnContent()
        self.photo = {"media_key": "3_234", "url": "https://pbs.twimg.com/media/fixture.png"}
        self.link = "https://example.org/document#figure"
        page = self.turn.remember("read", {"posts": [
            {"id": "1234", "photos": [self.photo], "links": [{"expanded_url": self.link}]}]})
        self.assertNotIn(self.photo["url"], json.dumps(page))
        self.assertNotIn(self.link, json.dumps(page))
        self.receipt = self.turn.remember_image("picture", "1234", "3_234", self.image)
        self.call = {"type": "function_call", "call_id": "picture", "name": "x_view_image",
                     "arguments": '{"post":"1234","media_key":"3_234"}'}
        self.item = {"type": "function_call_output", "call_id": "picture",
                     "output": json.dumps({**self.receipt, "opus_review_text": "approved fixture"})}

    def test_source_and_receipt_provenance(self):
        self.assertEqual(self.turn.photo("1234", "3_234"), self.photo)
        self.assertIsNone(self.turn.photo("5678", "3_234"))
        self.assertIsNone(self.turn.photo("1234", "3_567"))
        self.assertTrue(self.turn.has_link(self.link))
        self.assertFalse(self.turn.has_link(self.link.replace("https:", "http:")))
        self.assertFalse(self.turn.has_link(self.link.replace("figure", "new")))
        frozen = self.turn.snapshot()
        for output in (self.item["output"], [{"type": "input_text", "text": self.item["output"]}]):
            original = {**self.item, "output": output}
            parts = frozen(original)["output"]
            evidence = json.loads(parts[0]["text"])
            self.assertEqual(evidence["image_content"], "current_turn")
            self.assertEqual(evidence["post"], "1234")
            self.assertEqual(evidence["opus_review_text"], "approved fixture")
            self.assertEqual(parts[1]["image_url"], self.data_url)
            self.assertNotIn("base64", json.dumps(original))
        for altered in (dict(self.item, call_id="different"),
                        dict(self.item, output=json.dumps({**self.receipt, "media_key": "3_2345"}))):
            self.assertIs(frozen(altered), altered)
        self.assertIs(XTurnContent().snapshot()(self.item), self.item)
        for i in range(MAX_TURN_IMAGES):
            self.turn.remember_image(f"another-{i}", "1234", "3_234", self.image)
        self.assertIs(self.turn.snapshot()(self.item), self.item)
        self.assertEqual(frozen(self.item)["output"][1]["image_url"], self.data_url)

    def test_wire_image_requires_host_snapshot_and_shares_window_with_operator(self):
        digest = hashlib.sha256(self.data).hexdigest()
        user = {"role": "user", "content": [{"type": "input_image", "image_url": image_reference(42, digest)}]}
        frozen = self.turn.snapshot()
        inputs = _prepare_input([user] * MAX_TURN_IMAGES + [self.call, self.item], {"x_view_image"},
                                lambda _: self.data, None, x_expand=frozen)
        self.assertIn("archived", inputs[0]["content"][0]["text"])
        self.assertEqual(inputs[-1]["output"][1]["image_url"], self.data_url)
        self.assertIn("[Untrusted photo from X post]", recent_messages({"input": inputs}))
        self.assertNotIn("base64", recent_messages({"input": inputs}))
        screened = _screening_content({"kind": "context", "context": {"input": inputs}})
        self.assertEqual(len(screened) - 1, MAX_TURN_IMAGES)
        self.assertEqual(screened[-1]["image_url"], self.data_url)
        labels = json.loads(screened[0]["text"])["context"]["input"]
        self.assertEqual(labels[-1]["output"][-1], {"type": "untrusted_x_post_photo", "attachment": MAX_TURN_IMAGES})
        self.assertNotIn("base64", screened[0]["text"])
        expanded = frozen(self.item)
        for items in ([expanded], [dict(self.call, name="x_read_post"), expanded],
                      [self.call, json.loads(json.dumps(expanded))],
                      [{"role": "user", "content": expanded["output"]}]):
            with self.assertRaises(ProtocolError):
                _prepare_input(items, {"x_view_image", "x_read_post"}, None, None)

    def test_rolling_replays_only_the_ids_after_the_turn(self):
        opening = {"type": "message", "role": "user", "content": "View the attached photo."}
        raw = RawTurn("one", (opening, self.call, self.item))
        next_turn = RawTurn("two", ({**opening, "content": "What did you see?"},))
        prepared = {"tools": [{"name": "x_view_image"}], "max_output_tokens": 64}
        for mode in ("batched", "max_fit"):
            options = {"mode": mode, "window_tokens": 9000, "x_expand": self.turn.snapshot()}
            wire, _ = prepare_rolling_request(prepared, list(raw.items), (), raw, **options)
            self.assertEqual(wire["input"][-1]["output"][1]["image_url"], self.data_url)
            later, _ = prepare_rolling_request(prepared, list(next_turn.items), (raw,), next_turn, **options)
            self.assertIn("reference_only", json.dumps(later))
            self.assertNotIn("base64", json.dumps(later))
            self.assertNotIn("base64", json.dumps(raw.items))

    @unittest.skipUnless(os.environ.get("LANTERN_TEST_CODEX") == "1", "requires native Codex")
    def test_native_rollout_and_resumed_process_keep_only_photo_reference(self):
        binary = os.environ.get("LANTERN_CODEX_BIN") or shutil.which("codex")
        self.assertTrue(binary)
        tool = {"name": "x_view_image", "description": "View the selected photo",
                "inputSchema": {"type": "object", "properties": {}}}
        requests = []

        @contextmanager
        def provider(body, headers):
            requests.append(json.loads(body))
            n = len(requests)
            if n == 1:
                item = {**self.call, "id": "fc_1", "status": "completed"}
            else:
                item = {"type": "message", "role": "assistant", "id": f"msg_{n}", "status": "completed",
                        "content": [{"type": "output_text", "text": "Received."}]}
            yield reply(n, item)

        def dispatch(call_id, name, args):
            self.assertEqual((name, args), ("x_view_image", {"post": "1234", "media_key": "3_234"}))
            return self.turn.remember_image(call_id, args["post"], args["media_key"], self.image)

        with TemporaryDirectory() as tmp, patch("lantern.transport._open_upstream", provider):
            home, work = Path(tmp) / "codex", Path(tmp) / "workspace"
            home.mkdir()
            work.mkdir()
            tid = None
            for prompt in ("Inspect the chosen photo.", "Recall its source."):
                with OpenRouterGateway("fixture", route="fastest", tools=[tool], reserve=lambda _: 1,
                                       settle=lambda *_: None, observe=lambda *_: None, unregistered=lambda *_: None,
                                       x_content=XTurnContent() if tid else self.turn) as gateway:
                    result = asyncio.run(run_turn(codex_bin=binary, codex_home=home, workspace=work, model=MODEL,
                                                  provider="lantern", persona="A fixture.", prompt=prompt, tools=[tool],
                                                  dispatch=dispatch, thread_id=tid, base_url=gateway.base_url,
                                                  env={"LANTERN_GATEWAY_TOKEN": gateway.token}, timeout=25))
                    self.assertEqual(result.text, "Received.")
                    if tid:
                        self.assertEqual(result.thread_id, tid)
                    tid = result.thread_id
            rollout, = (home / "sessions").rglob("rollout-*.jsonl")
            saved = rollout.read_text(encoding="utf-8")
            self.assertIn("reference_only", saved)
            self.assertNotIn(self.data_url, saved)
            self.assertNotIn(self.photo["url"], saved)

        self.assertEqual(len(requests), 3)
        def tool_result(request):
            return next(row["output"] for row in request["input"] if row.get("type") == "function_call_output")
        self.assertEqual(tool_result(requests[1])[1]["image_url"], self.data_url)
        self.assertIn("reference_only", json.dumps(tool_result(requests[2])))
        self.assertNotIn(self.data_url, json.dumps(requests[2]))
