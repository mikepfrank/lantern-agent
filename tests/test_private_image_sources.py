"""Private previews use the reviewed image sources without publishing room attachments."""

from decimal import Decimal
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from lantern.attachments import parse_image
from lantern.chat_store import ChatStore
from lantern.image_generation import generate_image
from lantern.room_image_tools import SHARE_IMAGE_TOOL, VIEW_IMAGE_TOOL, share_image, view_image
from lantern.x_room import XTurnContent
from test_attachments import png, upload


class PrivateImageSources(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.store = ChatStore(self.state)
        self.files = self.state / "workspace"
        self.files.mkdir()
        self.chart = parse_image(upload(png()))
        self.second = parse_image(upload(png(pixels=b"\x00\x11\x22\xff")))
        self.url = "https://example.org/plot.png"
        self.event = self.store.submit(f"Look at {self.url}", images=[self.chart, self.second])
        batch = self.store.claim().id
        self.store.bind_thread(batch, "room")
        self.turn = XTurnContent()
        self.args = dict(state=self.state, store=self.store, thread="room", batch_id=batch,
                         workspace_root=self.files, socket_path="test-broker", x_turn=self.turn)

    def preview(self, call_id, image, **arguments):
        before = self.store.events()
        result = view_image(arguments, call_id=call_id, previews=self.turn, **self.args)
        self.assertNotIn("error", result, result)
        self.assertNotIn("room_image", result)
        self.assertNotIn("data:image/", json.dumps(result))
        item = {"type": "function_call_output", "call_id": call_id, "output": json.dumps(result)}
        expanded = self.turn.snapshot()(item)
        self.assertEqual(expanded["output"][1]["image_url"], "data:image/png;base64," + upload(image.data)["data"])
        self.assertEqual(XTurnContent().snapshot()(item), item)
        self.assertEqual(self.store.events(), before)
        self.assertEqual(self.store.export_page(after=0, through=None, since=None, limit=10)[1], before)

    def test_view_has_same_sources_but_no_caption(self):
        schema = VIEW_IMAGE_TOOL["inputSchema"]
        properties = SHARE_IMAGE_TOOL["inputSchema"]["properties"].copy()
        del properties["caption"]
        self.assertEqual(schema["properties"], properties)
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(schema["required"], ["source"])

    def test_workspace_and_imported_plots_when_x_is_disabled(self):
        self.args["x_turn"] = None
        (self.files / "plot.png").write_bytes(self.chart.data)
        self.preview("local", self.chart, source="workspace", path="plot.png")
        path = "/work/imports/plot.png"
        with patch("lantern.image_sources.request_raster", return_value={"png": upload(self.second.data)["data"]}) as read:
            self.preview("coding", self.second, source="workspace", path=path)
            read.assert_called_once_with("test-broker", {"image_path": path}, kind="image", payload=None)

    def test_room_attachment_selection_and_web_authorization(self):
        self.preview("first", self.chart, source="room", event_id=self.event)
        self.preview("second", self.second, source="room", event_id=self.event, position=1)
        with patch("lantern.room_image_tools.fetch_web_image", return_value=self.chart) as fetch:
            self.preview("url", self.chart, source="url", url=self.url)
            fetch.assert_called_once_with(self.url, socket_path="test-broker")

    def test_generated_image_reuses_original_in_same_room_only(self):
        response = {"data": [{"b64_json": upload(self.chart.data)["data"]}],
                    "usage": {"input_tokens": 20, "output_tokens": 1449}}
        with patch.dict(os.environ, OPENAI_API_KEY="fixture"), \
                patch("lantern.image_generation._request", return_value=response) as generate:
            created = generate_image(self.state, "room", "create", {"prompt": "chart"},
                                     daily_limit=Decimal("2"), socket_path="test-broker")
            fields = {"source": "generated", "image_id": created["image_id"]}
            self.preview("view", self.chart, **fields)
            self.assertIn("error", view_image(fields, call_id="other", previews=self.turn,
                                              **{**self.args, "thread": "another-room"}))
            generate.assert_called_once()

    def test_x_preview_then_explicit_share_keeps_attribution(self):
        self.preview("earlier", self.chart, source="room", event_id=self.event)
        media = "https://pbs.twimg.com/media/photo.jpg"
        self.turn.remember("post", {"posts": [{"id": "345", "photos": [{"media_key": "3_233", "url": media}]}]})
        fields = {"source": "x", "post": "345", "media_key": "3_233"}
        with patch("lantern.x_browsing.fetch_x_photo", return_value=self.second) as fetch:
            self.preview("photo", self.second, **fields)
            published = share_image(fields, call_id="publish", **self.args)
            fetch.assert_called_once_with(media)
        self.assertEqual(published["caption"], "https://x.com/i/web/status/345")
        self.assertEqual(self.store.image_data(published["event_id"]), self.second.data)
        self.assertEqual(len(self.store.events()), 2)

    def test_invalid_or_unauthorized_arguments_do_not_fetch_preview_or_publish(self):
        with patch("lantern.room_image_tools.fetch_web_image") as fetch:
            for fields in (None, {}, {"source": "room", "event_id": True},
                           {"source": "room", "event_id": self.event, "position": -1},
                           {"source": "room", "event_id": self.event, "position": 2},
                           {"source": "workspace", "path": "../outside.png"},
                           {"source": "url", "url": self.url, "caption": "post this"},
                           {"source": "url", "url": self.url, "event_id": self.event},
                           {"source": "url", "url": self.url + "?other"},
                           {"source": "x", "post": "345", "media_key": "3_233"}):
                with self.subTest(fields=fields):
                    result = view_image(fields, call_id="bad", previews=self.turn, **self.args)
                    self.assertIn("error", result)
            fetch.assert_not_called()
        self.assertFalse(self.turn.has_content)
        self.assertEqual(len(self.store.events()), 1)
