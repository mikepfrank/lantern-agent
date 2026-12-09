import base64
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from lantern import coding_broker as broker, image_sources as sources
from lantern.attachments import MAX_IMAGE_BYTES, parse_image
from test_attachments import png
from test_page_fetch import response

try:
    from PIL import Image
    from deploy.coding import render_image
except ImportError:
    Image = None


class ImageSourceTests(unittest.TestCase):
    def test_path_selection_and_private_workspace_read(self):
        raw = png()
        answer = {"png": base64.b64encode(raw).decode("ascii")}
        with tempfile.TemporaryDirectory() as folder, patch.object(sources, "request_raster", return_value=answer) as rpc:
            root = Path(folder).resolve()
            (root / "note.png").write_bytes(raw)
            self.assertEqual(sources.read_workspace_image("note.png", workspace_root=root).data, raw)
            rpc.assert_not_called()
            for path, resolved in (("/work/imports/a.jpg", "/work/imports/a.jpg"),
                                   ("/work/repos/sample/a.png", "/work/repos/sample/a.png"),
                                   ("~/src/lantern/fig.png", "/work/lantern/fig.png")):
                with self.subTest(path=path):
                    self.assertEqual(sources.read_workspace_image(path, workspace_root=root, socket_path="test").width, 1)
                    rpc.assert_called_with("test", {"image_path": resolved}, kind="image", payload=None)
            for path in ("/etc/passwd", "../file.png", "/work/../host", "/work/dir//x", r"/work/x\file"):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    sources.read_workspace_image(path, workspace_root=root)

    def test_web_body_limit_type_and_checked_destination(self):
        accept = {"Content-Type": "image/png"}
        for mime in ("image/png", "image/jpeg", "image/webp", "image/gif", "application/octet-stream"):
            self.assertEqual(sources._image_body(response(body=b"test", **{"Content-Type": mime})), b"test")
        for reply in (response(**{"Content-Type": "image/svg+xml"}),
                      response(**accept, **{"Content-Length": str(broker.IMAGE_SOURCE_LIMIT + 1)}),
                      response(**accept, **{"Content-Length": "20"}),
                      response(**accept, **{"Content-Encoding": "gzip"})):
            with self.subTest(headers=reply.headers), self.assertRaises(ValueError):
                sources._image_body(reply)
        with patch.object(sources.subprocess, "run") as launch:
            for url in ("file:///x.png", "http://a.org/x", "https://127.0.0.1/x"):
                with self.subTest(url=url), self.assertRaises(ValueError):
                    sources.fetch_web_image(url)
            launch.assert_not_called()

    def test_broker_validates_frame_and_uses_read_only_container(self):
        image = "sha256:" + "a1" * 32
        def decode(raw):
            peer = Mock()
            peer.recv.side_effect = io.BytesIO(raw).read
            return broker.read_command(peer)
        raw = b"a\nbc" * 7000
        cmd = decode(json.dumps({"image_bytes": len(raw)}).encode() + b"\n" + raw)
        self.assertEqual(cmd, broker.RasterInput(None, raw))
        self.assertNotIn("--volume", broker.create_args(image, cmd))
        cmd = decode(b'{"image_path":"/work/repos/a/x.jpg"}\n')
        args = broker.create_args(image, cmd)
        self.assertIn("--network=none", args)
        self.assertIn(str(broker.VOLUME) + "/files:/work:ro,z", args)
        self.assertNotIn(broker.HERITAGE_COPY, " ".join(args))
        self.assertEqual(args[-3:], ["-I", "/opt/lantern/render_image.py", "/work/repos/a/x.jpg"])
        for raw in (b'{"image_path":"/home/lantern"}\n', b'{"image_bytes":false}\n',
                    b'{"image_bytes":1}\nab', b'{"image_bytes":3}\nhi', b'{"image_bytes":16777217}\n'):
            with self.subTest(raw=raw), self.assertRaises(broker.BadRequest):
                decode(raw)

    @unittest.skipUnless(Image, "Pillow is installed in the isolated image rendering container")
    def test_raster_formats_metadata_and_visual_limits(self):
        with self.assertRaises((ValueError, OSError)):
            render_image.render(b"<svg/>")
        for fmt in ("GIF", "WEBP", "JPEG", "PNG"):
            with self.subTest(fmt=fmt):
                buffer = io.BytesIO()
                image = Image.new("RGB", (2000, 1000), "#007f0c")
                image.save(buffer, format=fmt)
                rendered = render_image.render(buffer.getvalue())
                attachment = parse_image({"mime_type": "image/png", "data": base64.b64encode(rendered).decode("ascii")})
                self.assertEqual((attachment.width, attachment.height), (1600, 800))
                self.assertLessEqual(len(attachment.data), MAX_IMAGE_BYTES)
        buffer = io.BytesIO()
        Image.frombytes("RGB", (1000, 1000), os.urandom(3000000)).save(buffer, format="PNG")
        rendered = render_image.render(buffer.getvalue())
        self.assertLessEqual(len(rendered), MAX_IMAGE_BYTES)
        self.assertLess(Image.open(io.BytesIO(rendered)).width, 1000)

    @unittest.skipUnless(Image and os.name == "posix", "Requires POSIX pinned directory reads and container Pillow")
    def test_coding_image_file_cannot_follow_files_links_or_directories(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "photo").write_bytes(png())
            with render_image.open_image_file("/work/photo", root) as stream:
                self.assertEqual(stream.read(), png())
            (root / "soft").symlink_to(root / "photo")
            (root / "directory").symlink_to(root, target_is_directory=True)
            (root / "hard").hardlink_to(root / "photo")
            os.mkfifo(root / "fifo")
            for path in ("/work/soft", "/work/directory/photo", "/work/hard", "/work/fifo"):
                with self.subTest(path=path), self.assertRaises((ValueError, OSError)):
                    with render_image.open_image_file(path, root):
                        self.fail("unsafe image source opened")
