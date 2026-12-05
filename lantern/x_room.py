"""Worker-only configuration and per-turn content for supervised X reads."""

from decimal import Decimal, InvalidOperation
from functools import partial
import json
import os
from pathlib import Path
import re
from threading import Lock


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


class XTurnContent:
    """Codex and tool receipts keep stable IDs. Only this turn can expand post text."""

    def __init__(self):
        self.pages = {}
        self.lock = Lock()

    def remember(self, call_id, result):
        posts = result.get("posts")
        if not posts:
            return result
        refs = [{"id": post["id"], "url": f"https://x.com/i/web/status/{post['id']}"} for post in posts]
        # Each API page already has a bounded text budget. Keep only the last
        # eight in RAM. This also bounds their contribution to subsequent queries.
        with self.lock:
            if len(self.pages) >= 8:
                del self.pages[next(iter(self.pages))]
            self.pages[call_id] = refs, posts
        return {**result, "posts": refs, "post_content": "references_only"}

    def snapshot(self):
        # Parallel comparison arms can start later. Each must see exactly
        # the same set of pages as the speaker did on this model request.
        with self.lock:
            return partial(self._expand, self.pages.copy())

    @staticmethod
    def _expand(pages, item):
        if item.get("type") != "function_call_output":
            return item
        page = pages.get(item.get("call_id"))
        if page is None:
            return item
        output = item.get("output")
        parts = isinstance(output, list)
        if parts and (len(output) != 1 or not isinstance(output[0], dict) or output[0].get("type") != "input_text"):
            return item
        try:
            value = json.loads(output[0]["text"] if parts else output)
        except (ValueError, TypeError, KeyError):
            return item
        refs, posts = page
        if not isinstance(value, dict) or value.get("post_content") != "references_only" or value.get("posts") != refs:
            return item
        # Preserve the supervisor's ruling attached after the tool was executed.
        text = json.dumps({**value, "posts": posts, "post_content": "current_turn"}, ensure_ascii=False)
        return {**item, "output": [{**output[0], "text": text}] if parts else text}
