"""Select each supported image source through the private room's tool entry point."""

from decimal import Decimal
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from lantern.attachments import parse_image
from lantern.chat_store import ChatStore
from lantern.image_generation import generate_image
from lantern.room_image_tools import share_image
from lantern.x_browsing import x_view_image
from lantern.x_room import XTurnContent
from test_attachments import png, upload


class RoomImageTools(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.store = ChatStore(self.state)
        self.workspace = self.state / "workspace"
        self.workspace.mkdir()
        self.green = parse_image(upload(png(pixels=b"\x00\x11\xff\x33")))
        self.blue = parse_image(upload(png(pixels=b"\x00\x11\x22\xff")))
        self.url = "https://example.org/chart.png"
        self.original = self.store.submit(f"Here are two charts. The website also has {self.url}",
                                          images=[self.green, self.blue])
        self.batch = self.store.claim().id
        self.thread = "private-room"
        self.store.bind_thread(self.batch, self.thread)
        self.x = XTurnContent()

    def share(self, source, *, call_id="share", **options):
        return share_image({"source": source, **options}, state=self.state, store=self.store,
                           thread=self.thread, batch_id=self.batch, call_id=call_id,
                           workspace_root=self.workspace, socket_path="fixture-broker", x_turn=self.x)

    def assert_shared(self, result, image, caption, call_id="share"):
        self.assertNotIn("error", result, result)
        event = self.store.recent(1)[0]
        self.assertEqual((event.role, event.text, event.id), ("lantern", caption, result["event_id"]))
        self.assertEqual(result["room_image"], {"id": event.id, "sha256": image.sha256})
        self.assertEqual(self.store.image_data(event.id), image.data)
        self.assertEqual(self.store.shared_image_data(event.id, call_id, thread_id=self.thread), image.data)

    def test_generate_then_share_after_worker_restart(self):
        provider = {"data": [{"b64_json": upload(self.blue.data)["data"]}],
                    "usage": {"input_tokens": 20, "output_tokens": 1449}}
        with patch.dict(os.environ, OPENAI_API_KEY="fixture-key"), \
                patch("lantern.image_generation._request", return_value=provider) as generate:
            receipt = generate_image(self.state, self.thread, "create", {"prompt": "A blue tile"},
                                     daily_limit=Decimal("2"), socket_path="fixture-broker")
            self.assertNotIn("error", receipt)
            self.assertEqual(len(self.store.events()), 1)
            self.store.complete(self.batch, "I saved the image.")
            self.store = ChatStore(self.state)
            self.store.submit("Show me the saved image.")
            self.batch = self.store.claim().id
            result = self.share("generated", image_id=receipt["image_id"], caption="Blue tile")
        self.assert_shared(result, self.blue, "Blue tile")
        generate.assert_called_once()

    def test_second_room_attachment_and_retry(self):
        fields = {"event_id": self.original, "position": 1, "caption": "The second chart"}
        published = self.share("room", **fields)
        self.assert_shared(published, self.blue, fields["caption"])
        self.assertEqual(self.share("room", **fields), published)
        self.assertIn("error", self.share("room", **{**fields, "position": 0}))
        self.assertEqual(len(self.store.events()), 2)

    def test_private_workspace_and_coding_paths_use_their_respective_readers(self):
        (self.workspace / "diagram.png").write_bytes(self.blue.data)
        self.assert_shared(self.share("workspace", path="diagram.png"), self.blue, "")
        for index, path in enumerate(("/work/imports/paper/plot.png", "/work/repos/team/project/diagram.png")):
            call_id = f"coding-{index}"
            with self.subTest(path=path), patch("lantern.image_sources.request_raster",
                                               return_value={"png": upload(self.green.data)["data"]}) as render:
                result = self.share("workspace", call_id=call_id, path=path, caption="Imported figure")
                self.assert_shared(result, self.green, "Imported figure", call_id)
                render.assert_called_once_with("fixture-broker", {"image_path": path}, kind="image", payload=None)

    def test_exact_web_source_from_operator_or_x_only(self):
        observed = "https://science.example/nebula.png"
        self.x.remember("post", {"posts": [{"id": "880", "links": [
            {"short_url": "https://t.co/fixture", "expanded_url": observed}]}]})
        with patch("lantern.room_image_tools.fetch_web_image", return_value=self.blue) as fetch:
            for rejected in (self.url + "?another", "https://science.example/other.png", "file:///tmp/chart.png"):
                with self.subTest(url=rejected):
                    self.assertIn("error", self.share("url", url=rejected))
            fetch.assert_not_called()
            self.assert_shared(self.share("url", url=self.url, caption="Web chart"), self.blue, "Web chart")
            self.assert_shared(self.share("url", call_id="linked", url=observed), self.blue, "", "linked")
            self.assertEqual([call.args[0] for call in fetch.call_args_list], [self.url, observed])
            self.assertTrue(all(call.kwargs == {"socket_path": "fixture-broker"} for call in fetch.call_args_list))

    def test_sharing_a_viewed_x_photo_uses_the_viewed_raster_and_cites_the_post(self):
        post_id, key = "345", "3_233"
        media_url = "https://pbs.twimg.com/media/fixture.jpg"
        self.x.remember("post", {"posts": [{"id": post_id, "photos": [{"media_key": key, "url": media_url}]}]})
        with patch("lantern.x_browsing.fetch_x_photo", return_value=self.green) as fetch:
            view = x_view_image({"post": post_id, "media_key": key}, self.x, "view")
            self.assertEqual(view["image_content"], "reference_only")
            published = self.share("x", post=post_id, media_key=key, caption="Viewed on X")
            self.assert_shared(published, self.green, "Viewed on X\n\nhttps://x.com/i/web/status/345")
            fetch.assert_called_once_with(media_url)
            self.assertIn("error", self.share("x", call_id="bad", post="346", media_key=key))
        self.assertEqual(len(self.store.events()), 2)

    def test_invalid_source_fields_do_not_publish(self):
        for source, fields in (
                ("generated", {"image_id": "img_dead000000000000"}),
                ("generated", {"image_id": "img_dead000000000000", "url": self.url}),
                ("url", {}), ("x", {"post": "123"}), ("workspace", {"path": "../outside.png"}),
                ("room", {"event_id": True}), ("room", {"event_id": self.original, "position": -1}),
                ("room", {"event_id": self.original, "position": 2}), ("room", {"event_id": self.original,
                 "caption": "x" * 2001}), ("unknown", {})):
            with self.subTest(source=source, fields=fields):
                self.assertIn("error", self.share(source, **fields))
        self.assertEqual(len(self.store.events()), 1)
