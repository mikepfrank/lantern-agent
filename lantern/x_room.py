"""Worker-only X configuration and per-turn content for X reads and private images."""

import base64
from decimal import Decimal, InvalidOperation
from functools import partial
import json
import os
from pathlib import Path
import re
from threading import Lock

from .attachments import ImageAttachment, MAX_TURN_IMAGES, parse_image


def x_credentials():
    path = os.environ.get("LANTERN_X_BEARER_FILE")
    if not path:
        return None
    try:
        limit = Decimal(os.environ.get("LANTERN_X_DAILY_USD", "0"))
        if not limit.is_finite() or limit < 0:
            raise ValueError
    except (ValueError, InvalidOperation):
        raise ValueError("LANTERN_X_DAILY_USD must be a finite nonnegative USD amount.") from None
    if not limit:
        return None
    try:
        if not Path(path).is_absolute():
            raise ValueError
        with Path(path).open("rb") as stream:
            raw = stream.read(2051)
        token = raw.rstrip(b"\r\n").decode("ascii")
        if len(raw) > 2050 or not re.fullmatch(r"[A-Za-z0-9._~%+/=\-]{1,2048}", token):
            raise ValueError
    except (ValueError, OSError):
        raise ValueError("The X app credential file is unreadable or invalid.") from None
    return token, limit


class TurnImagePart(dict):
    """In-process pixels bound to the supervised call that loaded them."""

    def __init__(self, call_id, tool, label, image):
        url = "data:image/png;base64," + base64.b64encode(image.data).decode("ascii")
        super().__init__(type="input_image", image_url=url, detail="auto")
        self.call_id = call_id
        self.tool = tool
        self.label = label


class TurnContent:
    """Expand compact receipts only while their source turn is active."""

    def __init__(self):
        self.pages = {}
        self.images = {}
        self.lock = Lock()

    def remember(self, call_id, result):
        posts = result.get("posts")
        if not posts:
            return result
        refs = []
        for post in posts:
            ref = {"id": post["id"], "url": f"https://x.com/i/web/status/{post['id']}"}
            # format_x_page validates these fields. This time belongs to this
            # post ID, even when it points to an older original.
            for field in ("created_at", "reposted_post_id", "quoted_post_id"):
                if post.get(field) is not None:
                    ref[field] = post[field]
            refs.append(ref)
        # Each API page already has a bounded text budget. Keep only the last
        # eight in RAM. This also bounds their contribution to subsequent queries.
        with self.lock:
            if len(self.pages) >= 8:
                del self.pages[next(iter(self.pages))]
            self.pages[call_id] = refs, posts
        return {**result, "posts": refs, "post_content": "references_only"}

    @property
    def has_content(self):
        with self.lock:
            return bool(self.pages or self.images)

    def has_link(self, url):
        if not isinstance(url, str) or not url.startswith("https://"):
            return False
        with self.lock:
            return any(link["expanded_url"] == url for _, posts in self.pages.values()
                       for post in posts for link in post.get("links", ()))

    def photo(self, post_id, media_key):
        with self.lock:
            for _, posts in reversed(self.pages.values()):
                for post in posts:
                    if post["id"] == post_id:
                        return next((photo for photo in post.get("photos", ())
                                     if photo["media_key"] == media_key), None)
        return None

    def remember_image(self, call_id, post_id, media_key, image, *, tool="x_view_image"):
        if tool not in ("x_view_image", "view_image"):
            raise ValueError("Expected an image inspection tool.")
        receipt = {"post": post_id, "media_key": media_key, "url": f"https://x.com/i/web/status/{post_id}",
                   "image_content": "reference_only", "trust": "untrusted_external_content",
                   "notice": "Photo available during the viewing turn. Open the source post again to revisit it."}
        return self._remember_pixels(call_id, tool, f"X photo from post {post_id}", receipt, image)

    def remember_preview(self, call_id, source, image):
        if source not in ("room", "workspace", "url", "generated") or not isinstance(image, ImageAttachment):
            raise ValueError("Expected a validated image and preview source.")
        receipt = {"source": source, "width": image.width, "height": image.height,
                   "sha256": image.sha256, "image_content": "reference_only", "trust": "untrusted_image",
                   "notice": "Private preview only. Pixels expire after this turn. Reopen the source to inspect again."}
        return self._remember_pixels(call_id, "view_image", f"private {source} preview", receipt, image)

    def _remember_pixels(self, call_id, tool, label, receipt, image):
        if not isinstance(image, ImageAttachment):
            raise ValueError("Expected a validated image.")
        pixels = TurnImagePart(call_id, tool, label, image)
        with self.lock:
            if len(self.images) >= MAX_TURN_IMAGES and call_id not in self.images:
                del self.images[next(iter(self.images))]
            self.images[call_id] = receipt.copy(), pixels
        return receipt

    def viewed_image(self, post_id, media_key):
        """Reuse the exact rendition Lantern saw when sharing it to the room."""
        with self.lock:
            for receipt, pixels in reversed(self.images.values()):
                if "post" in receipt and (receipt["post"], receipt["media_key"]) == (post_id, media_key):
                    encoded = pixels["image_url"].split(",", 1)[1]
                    return parse_image({"mime_type": "image/png", "data": encoded})
        return None

    def snapshot(self):
        # Parallel comparison arms can start later. Each must see exactly
        # the same set of pages as the speaker did on this model request.
        with self.lock:
            return partial(self._expand, self.pages.copy(), self.images.copy())

    @staticmethod
    def _expand(pages, images, item):
        if item.get("type") != "function_call_output":
            return item
        page = pages.get(item.get("call_id"))
        image = images.get(item.get("call_id"))
        if page is None and image is None:
            return item
        output = item.get("output")
        parts = isinstance(output, list)
        if parts and (len(output) != 1 or not isinstance(output[0], dict) or output[0].get("type") != "input_text"):
            return item
        try:
            value = json.loads(output[0]["text"] if parts else output)
        except (ValueError, TypeError, KeyError):
            return item
        if image is not None:
            receipt, pixels = image
            if not isinstance(value, dict) or any(value.get(k) != v for k, v in receipt.items()):
                return item
            text = json.dumps({**value, "image_content": "current_turn"}, ensure_ascii=False)
            return {**item, "output": [{"type": "input_text", "text": text}, pixels]}
        refs, posts = page
        if not isinstance(value, dict) or value.get("post_content") != "references_only" or value.get("posts") != refs:
            return item
        # Preserve the supervisor's ruling attached after the tool was executed.
        text = json.dumps({**value, "posts": posts, "post_content": "current_turn"}, ensure_ascii=False)
        return {**item, "output": [{**output[0], "text": text}] if parts else text}


# Existing X-only callers use the same per-turn storage and image limit.
XTurnContent = TurnContent
