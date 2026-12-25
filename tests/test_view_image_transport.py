"""Native private previews use current-turn bytes and never publish a message."""

import asyncio
from contextlib import contextmanager, redirect_stderr
from io import StringIO
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lantern.__main__ import main
from lantern.attachments import MAX_TURN_IMAGES, parse_image
from lantern.chat_store import ChatStore
from lantern.chat_worker import process_batch
from lantern.rolling_history import RawTurn
from lantern.rolling_request import prepare_rolling_request
from lantern.transport import ProtocolError, _prepare_input
from lantern.x_room import TurnContent
from test_attachments import png, upload
from test_codex_smoke import reply


class PreviewTransport(unittest.TestCase):
    def setUp(self):
        self.turn = TurnContent()
        self.image = parse_image(upload(png()))
        self.url = "data:image/png;base64," + upload(self.image.data)["data"]
        self.call = {"type": "function_call", "call_id": "figure", "name": "view_image",
                     "arguments": json.dumps({"source": "workspace", "path": "chart.png"})}
        self.receipt = self.turn.remember_preview("figure", "workspace", self.image)
        self.item = {"type": "function_call_output", "call_id": "figure",
                     "output": json.dumps({**self.receipt, "opus_review_text": "Allowed fixture"})}

    def test_only_the_original_reviewed_call_can_supply_pixels(self):
        expand = self.turn.snapshot()
        output = expand(self.item)
        self.assertEqual(output["output"][1]["image_url"], self.url)
        self.assertIn("Allowed fixture", output["output"][0]["text"])
        changed = dict(self.item, output=json.dumps(dict(self.receipt, source="url")))
        self.assertIs(expand(changed), changed)
        for inputs in ([self.call, json.loads(json.dumps(output))],
                       [dict(self.call, name="share_image"), output],
                       [dict(self.call, call_id="other"), dict(output, call_id="other")],
                       [{"role": "user", "content": output["output"]}]):
            with self.assertRaises(ProtocolError):
                _prepare_input(inputs, {"view_image", "share_image"}, None, None)

    def test_shared_transient_limit_and_snapshot(self):
        frozen = self.turn.snapshot()
        for i in range(MAX_TURN_IMAGES):
            self.turn.remember_image(str(i), "123", "3_1", self.image, tool="view_image")
        self.assertIs(self.turn.snapshot()(self.item), self.item)
        self.assertEqual(frozen(self.item)["output"][1]["image_url"], self.url)
        self.assertEqual(self.turn.viewed_image("123", "3_1"), self.image)

    def test_rolling_replays_receipt_without_preview(self):
        opening = {"type": "message", "role": "user", "content": "Inspect the plot privately."}
        raw = RawTurn("one", (opening, self.call, self.item))
        other = RawTurn("two", ({**opening, "content": "What did you find?"},))
        prepared = {"tools": [{"name": "view_image"}], "max_output_tokens": 64}
        for mode in ("batched", "max_fit"):
            options = {"mode": mode, "window_tokens": 9000, "x_expand": self.turn.snapshot()}
            wire, _ = prepare_rolling_request(prepared, list(raw.items), (), raw, **options)
            self.assertEqual(wire["input"][-1]["output"][1]["image_url"], self.url)
            later, _ = prepare_rolling_request(prepared, list(other.items), (raw,), other, **options)
            self.assertIn("reference_only", json.dumps(later))
            self.assertNotIn("base64", json.dumps(later))
            self.assertNotIn("base64", json.dumps(raw.items))

    @unittest.skipUnless(os.environ.get("LANTERN_TEST_CODEX") == "1", "requires native Codex")
    def test_native_worker_inspects_and_resumes_without_sharing_or_x_credentials(self):
        binary = os.environ.get("LANTERN_CODEX_BIN") or shutil.which("codex")
        self.assertTrue(binary)
        requests, screened = [], []

        @contextmanager
        def provider(body, headers):
            requests.append(json.loads(body))
            n = len(requests)
            if n == 1:
                args = {**json.loads(self.call["arguments"]), "rationale": "Check the plot privately."}
                item = {**self.call, "id": "fc_1", "status": "completed", "arguments": json.dumps(args)}
            else:
                item = {"type": "message", "role": "assistant", "id": f"msg_{n}", "status": "completed",
                        "content": [{"type": "output_text", "text": "Checked."}]}
            yield reply(n, item)

        def screen(packet):
            if packet["kind"] == "tool":
                screened.append(packet["tool"])
            return {"escalate": False, "evidence": "", "summary": "Private image inspection."}

        async def run_once(state, store, turn, route, *, background_idle, on_start, **kwargs):
            on_start()
            await process_batch(store, store.claim(), turn, route)
            async with asyncio.timeout(10):
                while not background_idle():
                    await asyncio.sleep(0.02)

        with TemporaryDirectory() as tmp, patch.dict(os.environ, OPENROUTER_API_KEY="fixture",
                LANTERN_X_BEARER_FILE="", LANTERN_ADJUDICATOR="sonnet", LANTERN_IMAGE_DAILY_USD="0"), \
                patch("lantern.__main__.serve", run_once), patch("lantern.transport._open_upstream", provider), \
                patch("lantern.luna.Luna.screen", side_effect=screen), \
                patch("lantern.sonnet.review", return_value={"decision": "allow", "reason": "Fixture."}), \
                redirect_stderr(StringIO()):
            state = Path(tmp).resolve()
            store = ChatStore(state)
            files = state / "workspace" / "files"
            files.mkdir(parents=True)
            (files / "chart.png").write_bytes(self.image.data)
            args = SimpleNamespace(command="worker", state=state, codex=binary, persona=None, route="fastest",
                                   private_lightsail_cli=True, heritage_dir=None, heartbeat_minutes=60)
            for text in ("Inspect chart.png privately.", "Recall the result."):
                store.submit(text)
                asyncio.run(main(args))
                self.assertEqual(store.recent(1)[0].text, "Checked.")
            events = store.events()
            self.assertEqual(len(events), 4)
            self.assertFalse(any(event.images for event in events))
            self.assertEqual(store.export_page(after=0, through=None, since=None, limit=10)[1], events)
            rollout, = (state / "codex" / "sessions").rglob("rollout-*.jsonl")
            saved = rollout.read_text(encoding="utf-8")
            self.assertIn("reference_only", saved)
            self.assertNotIn(self.url, saved)
        self.assertEqual(screened, ["view_image"])
        self.assertEqual(len(requests), 3)
        self.assertEqual([t["name"] for t in requests[0]["tools"]].count("view_image"), 1)
        self.assertIn(self.url, json.dumps(requests[1]["input"]))
        self.assertNotIn(self.url, json.dumps(requests[2]["input"]))
        self.assertIn("reference_only", json.dumps(requests[2]["input"]))
