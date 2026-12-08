import base64
from contextlib import nullcontext
import hashlib
import io
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from lantern import x_photo_fetch as photo
from lantern.image_ref import image_reference


SAMPLE = "https://pbs.twimg.com/media/Hello_2-A.jpg"
PNG = base64.b64decode(image_reference(5, "ab" * 32).split(",", 1)[1])


class XPhotoFetchTests(unittest.TestCase):
    def test_only_photo_urls_are_accepted(self):
        for url in (SAMPLE, SAMPLE[:-4], SAMPLE[:-4] + "?format=jpg&name=orig"):
            self.assertTrue(photo.safe_photo_url(url), url)
        for url in (
            None, SAMPLE.replace("https:", "http:"), SAMPLE.replace("pbs.", "x.pbs."),
            SAMPLE.replace("com/", "com.evil/"), SAMPLE.replace("com/", "com@evil/"),
            SAMPLE.replace("com/", "com:443/"), SAMPLE.replace("media/", "profile_images/"),
            SAMPLE.replace("media/", "media/../"), SAMPLE + "?name=small&url=https://outside/",
            SAMPLE + "#x", SAMPLE + "\n", SAMPLE.replace("media/", "media%2f"), "https://t.co/test",
        ):
            with self.subTest(url=url), patch.object(photo.subprocess, "run") as run:
                self.assertFalse(photo.safe_photo_url(url))
                with self.assertRaises(photo.XPhotoError) as caught:
                    photo.fetch_x_photo(url)
                self.assertEqual(caught.exception.code, "invalid_url")
                run.assert_not_called()

    def rendition(self, status=200, headers=None, body=PNG):
        response = Mock(status=status)
        response.getheader.side_effect = {"Content-Type": "image/png", **(headers or {})}.get
        response.read.side_effect = io.BytesIO(body).read
        conn = Mock()
        conn.getresponse.return_value = nullcontext(response)
        with patch.object(photo.http.client, "HTTPSConnection", return_value=conn) as connect:
            try:
                return photo._rendition("Photo_1", "medium")
            finally:
                connect.assert_called_once_with("pbs.twimg.com", timeout=6)
                conn.request.assert_called_once_with(
                    "GET", "/media/Photo_1?format=png&name=medium",
                    headers={"Accept": "image/png", "Accept-Encoding": "identity"})
                conn.close.assert_called_once_with()

    def test_bounded_response(self):
        self.assertEqual(self.rendition(headers={"Content-Length": str(len(PNG))}), PNG)
        self.assertIsNone(self.rendition(headers={"Content-Length": str(photo.MAX_IMAGE_BYTES + 1)}))
        self.assertIsNone(self.rendition(body=b"a" * (photo.MAX_IMAGE_BYTES + 1)))
        for status, headers, code in (
            (301, {"Location": "https://outside/"}, "redirect"), (404, {}, "unavailable"),
            (503, {}, "network_error"), (200, {"Content-Type": "image/jpeg"}, "invalid_image"),
            (200, {"Content-Encoding": "gzip"}, "invalid_image"),
            (200, {"Content-Length": "-1"}, "invalid_image"),
            (200, {"Content-Length": str(len(PNG) + 1)}, "invalid_image"),
        ):
            with self.subTest(status=status, headers=headers), self.assertRaises(photo.XPhotoError) as caught:
                self.rendition(status, headers)
            self.assertEqual(caught.exception.code, code)

    def test_smaller_renditions_and_final_size_limit(self):
        for replies, success in (([None, PNG], True), ([None] * 3, False)):
            stdout, stderr = io.BytesIO(), io.StringIO()
            with patch.object(photo.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b"Photo_1"))), \
                 patch.object(photo.sys, "stdout", SimpleNamespace(buffer=stdout)), \
                 patch.object(photo.sys, "stderr", stderr), \
                 patch.object(photo, "_rendition", side_effect=replies) as rendition:
                if success:
                    photo._fetch_child()
                    self.assertEqual(stdout.getvalue(), PNG)
                else:
                    with self.assertRaises(SystemExit):
                        photo._fetch_child()
                    self.assertEqual(stderr.getvalue(), "too_large")
                    self.assertEqual(stdout.getvalue(), b"")
            self.assertEqual(rendition.call_args_list, [
                call("Photo_1", size) for size in ("medium", "small", "360x360")[:len(replies)]])

    def test_child_has_only_id_and_validates_result(self):
        result = subprocess.CompletedProcess([], 0, stdout=PNG, stderr=b"")
        with patch.dict(photo.os.environ, {"X_BEARER_TOKEN": "unused", "HTTPS_PROXY": "unused"}), \
             patch.object(photo.subprocess, "run", return_value=result) as run:
            image = photo.fetch_x_photo(SAMPLE + "?name=orig")
            args, kwargs = run.call_args
            self.assertIn("-I", args[0])
            self.assertEqual(kwargs["input"], b"Hello_2-A")
            self.assertEqual(kwargs["timeout"], photo._DEADLINE)
            self.assertLessEqual(set(kwargs["env"]), {"SystemRoot", "WINDIR"})
            self.assertEqual((image.width, image.height, image.data), (48, 1, PNG))
            self.assertEqual(image.sha256, hashlib.sha256(PNG).hexdigest())
            for blob in (b"", b"<svg/>", PNG[:-1]):
                result.stdout = blob
                with self.subTest(blob=blob), self.assertRaises(photo.XPhotoError) as caught:
                    photo.fetch_x_photo(SAMPLE)
                self.assertEqual(caught.exception.code, "invalid_image")

    def test_child_failures_return_known_codes_only(self):
        with patch.object(photo.subprocess, "run") as run:
            for reason, expected in ((b"redirect", "redirect"), (b"server-controlled", "network_error")):
                run.return_value = subprocess.CompletedProcess([], 1, stdout=b"", stderr=reason)
                with self.assertRaises(photo.XPhotoError) as caught:
                    photo.fetch_x_photo(SAMPLE)
                self.assertEqual(caught.exception.code, expected)
            run.side_effect = subprocess.TimeoutExpired("fetch", photo._DEADLINE)
            with self.assertRaises(photo.XPhotoError) as caught:
                photo.fetch_x_photo(SAMPLE)
            self.assertEqual(caught.exception.code, "timeout")
