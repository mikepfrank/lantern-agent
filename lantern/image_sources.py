"""Load a bounded room raster from a reviewed source."""

import base64
import http.client
import os
from pathlib import Path
import ssl
import subprocess
import sys

from .attachments import MAX_IMAGE_BYTES, SIGNATURE, parse_image
from .coding_broker import IMAGE_SOURCE_LIMIT, raster_path
from .coding_tools import DEFAULT_SOCKET
from .page_fetch import (_bounded_body, _checked_url, _fetch_public_resource, DEADLINE_SECONDS, PageFetchError)
from .pdf_client import request_raster
from .workspace import _parent, _parts, _read


_SIZE_ERROR = "Choose an image of at most 16 MiB."
_MIME = ("image/png", "image/jpeg", "image/webp", "image/gif")


def _render(socket_path, fields, payload=None):
    body = request_raster(socket_path, fields, kind="image", payload=payload)
    if set(body) != {"png"}:
        raise ValueError("Invalid or incomplete image renderer response.")
    return parse_image({"mime_type": "image/png", "data": body["png"]})


def normalize_image(raw_bytes, *, socket_path=DEFAULT_SOCKET):
    if not isinstance(raw_bytes, bytes) or not 0 < len(raw_bytes) <= IMAGE_SOURCE_LIMIT:
        raise ValueError(_SIZE_ERROR)
    if len(raw_bytes) <= MAX_IMAGE_BYTES and raw_bytes.startswith(SIGNATURE):
        try:
            return parse_image({"mime_type": "image/png", "data": base64.b64encode(raw_bytes).decode("ascii")})
        except ValueError:
            # A valid source can be indexed, interlaced, or larger than the room raster.
            pass
    return _render(socket_path, {"image_bytes": len(raw_bytes)}, raw_bytes)


def read_workspace_image(path, *, workspace_root, socket_path=DEFAULT_SOCKET):
    if not isinstance(path, str):
        raise ValueError("Supply a relative private workspace path or an absolute /work path.")
    # The seed provides this convenience symlink. Map the documented alias
    # explicitly so the sandbox never has to follow a caller-controlled link.
    for alias in ("~/src/lantern/", "/work/.home/src/lantern/"):
        if path.startswith(alias):
            path = "/work/lantern/" + path[len(alias):]
            break
    if path.startswith("/work/"):
        return _render(socket_path, {"image_path": raster_path(path)})
    parts = _parts(path)
    try:
        with _parent(workspace_root, parts[:-1], preview=True) as parent:
            if parent is None:
                raise FileNotFoundError
            data = _read(parent, parts[-1], limit=IMAGE_SOURCE_LIMIT, oversize=_SIZE_ERROR)
    except OSError:
        raise ValueError("Image file unavailable. Check the relative private workspace path and its permissions.") from None
    return normalize_image(data, socket_path=socket_path)


def _image_size(size, limit):
    if size > limit:
        raise PageFetchError(_SIZE_ERROR)


def _image_body(response):
    content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
    if content_type not in (*_MIME, "application/octet-stream"):
        raise PageFetchError("The URL must return a PNG, JPEG, WebP or GIF image.")
    return _bounded_body(response, IMAGE_SOURCE_LIMIT, _image_size)


def _web_child():
    try:
        _, data = _fetch_public_resource(sys.stdin.buffer.read().decode("utf-8"), ", ".join(_MIME), _image_body)
        sys.stdout.buffer.write(data)
        return
    except PageFetchError as exc:
        error = str(exc)
    except ssl.SSLCertVerificationError:
        error = "The image server's HTTPS certificate could not be verified."
    except (ValueError, OSError, http.client.HTTPException):
        error = "The image could not be retrieved from the public server."
    sys.stderr.write(error)
    raise SystemExit(1)


def fetch_web_image(url, *, socket_path=DEFAULT_SOCKET):
    url = _checked_url(url)
    runner = ("import sys; sys.path.insert(0, sys.argv[1]); "
              "from lantern.image_sources import _web_child; _web_child()")
    env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
    try:
        proc = subprocess.run([sys.executable, "-I", "-c", runner, str(Path(__file__).resolve().parent.parent)],
                              input=url.encode("utf-8"), env=env, capture_output=True, timeout=DEADLINE_SECONDS)
    except subprocess.TimeoutExpired:
        raise ValueError("The public image exceeded the retrieval deadline.") from None
    except (OSError, subprocess.SubprocessError):
        raise ValueError("The public image could not be fetched.") from None
    if proc.returncode:
        message = proc.stderr.decode("utf-8", errors="replace")
        raise ValueError(message if proc.returncode == 1 and 0 < len(message) <= 180 and message.isprintable()
                         else "The public image could not be fetched.")
    return normalize_image(proc.stdout, socket_path=socket_path)
