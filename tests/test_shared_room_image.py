"""A shared raster appears once in the room and resolves only for its genuine tool call."""

import asyncio
import base64
from contextlib import contextmanager
from functools import partial
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from lantern.attachments import parse_image
from lantern.chat_store import ChatStore
from lantern.codex_session import run_turn
from lantern.image_ref import image_reference, SHARED_TAG
from lantern.luna import _screening_content
from lantern.rolling_history import RawTurn
from lantern.rolling_request import prepare_rolling_request
from lantern.supervision import recent_messages
from lantern.transport import MODEL, OpenRouterGateway, ProtocolError, _prepare_input
from test_attachments import png, upload
from test_codex_smoke import reply


class SharedRoomImages(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory()))
        self.store = ChatStore(self.state)
        self.image = parse_image(upload(png()))
        self.pixels = "data:image/png;base64," + base64.b64encode(self.image.data).decode("ascii")
        self.store.submit("Share a figure.")
        self.batch = self.store.claim().id
        self.call = {"type": "function_call", "name": "share_image", "call_id": "share1", "arguments": "{}"}

    def test_share_survives_retry_restart_and_exports_as_lantern(self):
        self.store.bind_thread(self.batch, "room")

        def share(caption="Figure", image=self.image):
            return self.store.share_image("room", self.batch, "share1", caption, image)

        first = share()
        event = self.store.recent(1)[0]
        self.assertEqual((event.role, event.text, event.id), ("lantern", "Figure", first["event_id"]))
        self.assertEqual(event.image["sha256"], self.image.sha256)
        self.assertEqual(self.store.complete(self.batch, ""), event.id)
        self.store = ChatStore(self.state)
        self.assertEqual(share(), first)
        with self.assertRaises(ValueError):
            share("Other")
        with self.assertRaises(ValueError):
            share(image=parse_image(upload(png(pixels=b"\0abc"))))
        self.assertEqual(len(self.store.events()), 2)
        self.assertEqual(self.store.image_data(event.id), self.image.data)
        self.assertIsNone(self.store.image_data_by_digest(event.id, self.image.sha256))
        self.assertIsNone(self.store.shared_image_data(event.id, "wrong", thread_id="room"))
        self.assertIsNone(self.store.shared_image_data(event.id, "share1", thread_id="other"))
        self.assertEqual(self.store.shared_image_data(event.id, "share1", thread_id="room"), self.image.data)
        self.assertEqual(self.store.export_page(after=0, through=None, since=None, limit=10)[1][-1], event)
        with self.assertRaises(ValueError):
            self.store.share_image("room", self.batch, "late", "Late", self.image)

    def test_role_binding_window_and_rolling_replay(self):
        self.store.bind_thread(self.batch, "room")
        event_id = self.store.share_image("room", self.batch, "share1", "Diagram", self.image)["event_id"]
        uri = image_reference(event_id, self.image.sha256, tag=SHARED_TAG)
        output = {"type": "function_call_output", "call_id": "share1", "output": [
            {"type": "input_text", "text": "Shared."}, {"type": "input_image", "image_url": uri}]}
        opening = {"type": "message", "role": "user", "content": "Please share the image."}
        names = {"share_image", "view_pdf_page"}
        load = partial(self.store.shared_image_data, thread_id="room")

        def prepare(items):
            return _prepare_input(items, names, lambda _: self.image.data, lambda *_: self.image.data,
                                  shared_image_loader=load)
        for attempted in ([dict(opening, content=output["output"])],
                          [dict(self.call, name="view_pdf_page"), output],
                          [dict(self.call, call_id="wrong"), dict(output, call_id="wrong")]):
            with self.assertRaises(ProtocolError):
                prepare(attempted)

        raw = RawTurn("one", (opening, self.call, output))
        next_turn = RawTurn("two", (dict(opening, content="What were the colors?"),))
        for mode in ("batched", "max_fit"):
            envelope = {"tools": [{"name": "share_image"}], "max_output_tokens": 64}
            wire, _ = prepare_rolling_request(envelope, list(next_turn.items), (raw,), next_turn, mode=mode,
                                              window_tokens=9000, shared_image_loader=load)
            item = next(i for i in wire["input"] if i.get("type") == "function_call_output")
            self.assertEqual(item["output"][1]["image_url"], self.pixels)
            self.assertIn("[Image shared by Lantern]", recent_messages(wire))
            screened = _screening_content({"kind": "context", "context": wire})
            self.assertIn("lantern_shared_image", screened[0]["text"])
        user_id = self.store.submit("Another upload", image=self.image)
        user_ref = image_reference(user_id, self.image.sha256)
        upload_event = dict(opening, content=[{"type": "input_image", "image_url": user_ref}])
        inputs = prepare([self.call, output] + [upload_event] * 4)
        self.assertIn("image shared by Lantern", inputs[1]["output"][1]["text"])

    @unittest.skipUnless(os.environ.get("LANTERN_TEST_CODEX") == "1", "requires native Codex")
    def test_native_share_delivers_pixels_on_same_turn_and_after_restart(self):
        binary = os.environ.get("LANTERN_CODEX_BIN") or shutil.which("codex")
        tool = {"name": "share_image", "description": "Share a selected image in the room",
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
                        "content": [{"type": "output_text", "text": "Seen."}]}
            yield reply(n, item)

        work, home = self.state / "work", self.state / "codex"
        work.mkdir()
        home.mkdir()
        thread = None

        def bound(tid):
            nonlocal thread
            self.store.bind_thread(self.batch, tid)
            thread = tid

        def share(call_id, name, args):
            self.assertEqual(name, "share_image")
            return self.store.share_image(thread, self.batch, call_id, "Figure", self.image)

        def load(event_id, call_id):
            return self.store.shared_image_data(event_id, call_id, thread_id=thread)

        with patch("lantern.transport._open_upstream", provider):
            for prompt in ("Share a figure.", "Examine your earlier image."):
                with OpenRouterGateway("fixture", route="fastest", tools=[tool], reserve=lambda _: 1,
                                       settle=lambda *_: None, observe=lambda *_: None, unregistered=lambda *_: None,
                                       shared_image_loader=load) as gate:
                    result = asyncio.run(run_turn(codex_bin=binary, codex_home=home, workspace=work, model=MODEL,
                        provider="lantern", persona="A fixture.", prompt=prompt, tools=[tool], on_thread=bound,
                        dispatch=share, thread_id=thread, base_url=gate.base_url,
                        env={"LANTERN_GATEWAY_TOKEN": gate.token}, timeout=25))
                    self.assertEqual(result.text, "Seen.")
        self.assertEqual(len(self.store.events()), 2)
        self.assertEqual(len(requests), 3)
        for wire in requests[1:]:
            item, = [i for i in wire["input"] if i.get("type") == "function_call_output"]
            self.assertEqual(item["output"][1]["image_url"], self.pixels)
        rollout, = (home / "sessions").rglob("rollout-*.jsonl")
        self.assertNotIn(self.pixels, rollout.read_text(encoding="utf-8"))
