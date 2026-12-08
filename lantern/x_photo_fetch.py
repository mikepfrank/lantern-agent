"""Fetch an API-identified X photo as a bounded still raster from X's media CDN."""

import base64
from contextlib import closing
import http.client
import os
from pathlib import Path
import re
import subprocess
import sys

from .attachments import ImageAttachment, MAX_IMAGE_BYTES, parse_image


_HOST = "pbs.twimg.com"
_KEY = r"[A-Za-z0-9_-]{1,128}"
_FORMAT = r"(?:jpe?g|png|webp|gif)"
_PARAM = rf"(?:format={_FORMAT}|name=[A-Za-z0-9_]{{1,24}})"
_URL = re.compile(rf"https://pbs\.twimg\.com/media/({_KEY})(?:\.{_FORMAT})?(?:\?{_PARAM}(?:&{_PARAM})?)?")
_DEADLINE = 18
_ERRORS = {
    "invalid_url": "The attachment does not have a supported X photo URL.",
    "unavailable": "X's image host reports that the photo is unavailable.",
    "redirect": "X's image host redirected the request. The photo was not opened.",
    "invalid_image": "X returned a damaged or unsupported still image.",
    "too_large": "The available X photo renditions exceed the image size limit.",
    "timeout": "The X photo retrieval deadline expired.",
    "network_error": "The X photo could not be retrieved from the image host.",
}


class XPhotoError(ValueError):
    def __init__(self, code):
        self.code = code if code in _ERRORS else "network_error"
        super().__init__(_ERRORS[self.code])


def safe_photo_url(url):
    return isinstance(url, str) and len(url) <= 300 and _URL.fullmatch(url) is not None


def _rendition(key, size):
    # Construct the request solely from the media ID. No caller headers, URL
    # parameters, bearer token, proxy settings or redirect can select a destination.
    path = f"/media/{key}?format=png&name={size}"
    with closing(http.client.HTTPSConnection(_HOST, timeout=6)) as conn:
        conn.request("GET", path, headers={"Accept": "image/png", "Accept-Encoding": "identity"})
        with conn.getresponse() as response:
            if 300 <= response.status < 400:
                raise XPhotoError("redirect")
            if response.status in (401, 403, 404, 410):
                raise XPhotoError("unavailable")
            if response.status != 200:
                raise XPhotoError("network_error")
            if (response.getheader("Content-Type", "").split(";", 1)[0].strip().lower() != "image/png"
                    or response.getheader("Content-Encoding", "identity").lower() != "identity"):
                raise XPhotoError("invalid_image")
            length = response.getheader("Content-Length")
            if length is not None:
                if not re.fullmatch(r"[0-9]{1,20}", length):
                    raise XPhotoError("invalid_image")
                if int(length) > MAX_IMAGE_BYTES:
                    return None
            raw = response.read(MAX_IMAGE_BYTES + 1)
            if len(raw) > MAX_IMAGE_BYTES:
                return None
            if not raw or (length is not None and len(raw) != int(length)):
                raise XPhotoError("invalid_image")
            return raw


def _fetch_child():
    """Exit with a fixed error code or write at most one bounded binary image."""
    try:
        key = sys.stdin.buffer.read(129).decode("ascii")
        if not re.fullmatch(_KEY, key):
            raise XPhotoError("invalid_url")
        # Try to preserve lettering in screenshots. On bulky images, ask X
        # for a smaller rendition within the same wall-clock deadline.
        for size in ("medium", "small", "360x360"):
            raw = _rendition(key, size)
            if raw is not None:
                sys.stdout.buffer.write(raw)
                return
        raise XPhotoError("too_large")
    except XPhotoError as exc:
        code = exc.code
    except TimeoutError:
        code = "timeout"
    except (OSError, http.client.HTTPException, UnicodeError):
        code = "network_error"
    sys.stderr.write(code)
    raise SystemExit(1)


def fetch_x_photo(url) -> ImageAttachment:
    if not safe_photo_url(url):
        raise XPhotoError("invalid_url")
    key = _URL.fullmatch(url)[1]
    runner = ("import sys; sys.path.insert(0, sys.argv[1]); "
              "from lantern.x_photo_fetch import _fetch_child; _fetch_child()")
    env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
    try:
        proc = subprocess.run([sys.executable, "-I", "-c", runner, str(Path(__file__).resolve().parent.parent)],
                              input=key.encode("ascii"), env=env, capture_output=True, timeout=_DEADLINE)
    except subprocess.TimeoutExpired:
        raise XPhotoError("timeout") from None
    except (OSError, subprocess.SubprocessError):
        raise XPhotoError("network_error") from None
    if proc.returncode:
        raise XPhotoError(proc.stderr.decode("ascii", errors="replace"))
    try:
        return parse_image({"mime_type": "image/png", "data": base64.b64encode(proc.stdout).decode("ascii")})
    except ValueError:
        raise XPhotoError("invalid_image") from None
