import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from lantern.rolling_history import RawTurn
from lantern.rolling_request import prepare_rolling_request
from lantern.rolling_window import RollingCapacityError
from lantern.x_room import XTurnContent, x_credentials


class XRoomTests(unittest.TestCase):
    def test_readable_worker_credential_and_positive_cap_required(self):
        with patch.dict(os.environ, {}, clear=True), TemporaryDirectory() as folder:
            self.assertIsNone(x_credentials())
            path = Path(folder) / "test-bearer"
            os.environ["LANTERN_X_BEARER_FILE"] = str(path)
            self.assertIsNone(x_credentials())
            os.environ["LANTERN_X_DAILY_USD"] = "0.50"
            with self.assertRaisesRegex(ValueError, "unreadable"):
                x_credentials()
            path.write_bytes(b"fixture-only\n")
            self.assertEqual(x_credentials(), ("fixture-only", 0.5))
            for value in ("NaN", "Infinity", "-1", "unknown"):
                os.environ["LANTERN_X_DAILY_USD"] = value
                with self.assertRaisesRegex(ValueError, "daily|DAILY"):
                    x_credentials()

    def test_transient_posts_preserve_ruling_and_expire(self):
        turn = XTurnContent()
        post = {"id": "1234", "text": "fixture text", "username": "someone"}
        result = turn.remember("one", {"posts": [post], "partial": False})
        self.assertEqual(result["posts"], [{"id": "1234", "url": "https://x.com/i/web/status/1234"}])
        saved = {**result, "opus_review_text": "host ruling"}
        at_dispatch = turn.snapshot()
        for parts in (True, False):
            body = json.dumps(saved)
            item = {"type": "function_call_output", "call_id": "one",
                    "output": [{"type": "input_text", "text": body}] if parts else body}
            expanded = at_dispatch(item)["output"]
            value = json.loads(expanded[0]["text"] if parts else expanded)
            self.assertEqual(value["posts"], [post])
            self.assertEqual(value["opus_review_text"], "host ruling")
            self.assertNotIn("fixture text", json.dumps(item))
            self.assertIs(XTurnContent().snapshot()(item), item)
        for i in range(8):
            turn.remember(str(i), {"posts": [post]})
        self.assertIs(turn.snapshot()(item), item)
        self.assertIn("fixture text", at_dispatch(item)["output"])

    def test_repost_and_original_keep_own_timestamps_in_history(self):
        recent = "2026-12-09T15:11:12Z"
        older = "2023-06-07T01:02:03Z"
        posts = [
            {"id": "42", "created_at": recent, "reposted_post_id": "10", "text": "Reposted original"},
            {"id": "10", "created_at": older, "quoted_post_id": "33", "text": "Original text"},
            {"id": "33", "created_at": None, "reposted_post_id": None, "text": "Undated"},
        ]
        turn = XTurnContent()
        result = turn.remember("search", {"posts": posts})
        self.assertEqual(result["posts"], [
            {"id": "42", "url": "https://x.com/i/web/status/42", "created_at": recent, "reposted_post_id": "10"},
            {"id": "10", "url": "https://x.com/i/web/status/10", "created_at": older, "quoted_post_id": "33"},
            {"id": "33", "url": "https://x.com/i/web/status/33"},
        ])
        item = {"type": "function_call_output", "call_id": "search", "output": json.dumps(result)}
        self.assertEqual(json.loads(turn.snapshot()(item)["output"])["posts"], posts)
        self.assertIs(XTurnContent().snapshot()(item), item)

    def test_rolling_admits_expanded_bytes_from_the_active_turn_only(self):
        expand = XTurnContent()
        post = {"id": "42", "text": "private fixture word " * 230}
        receipt = expand.remember("read", {"posts": [post]})
        at_dispatch = expand.snapshot()
        opening = {"type": "message", "role": "user", "content": "Read that post."}
        call = {"type": "function_call", "call_id": "read", "name": "x_read_post", "arguments": "{}"}
        output = {"type": "function_call_output", "call_id": "read", "output": json.dumps(receipt)}
        raw = RawTurn("one", (opening, call, output))
        prepared = {"tools": [{"name": "x_read_post"}], "max_output_tokens": 64}
        for mode in ("max_fit", "batched"):
            kwargs = {"mode": mode, "window_tokens": 6000}
            wire, base = prepare_rolling_request(prepared, list(raw.items), (), raw, **kwargs)
            self.assertNotIn("fixture word", json.dumps(wire))
            wire, full = prepare_rolling_request(prepared, list(raw.items), (), raw, x_expand=at_dispatch, **kwargs)
            self.assertIn("fixture word", wire["input"][-1]["output"])
            self.assertGreater(full["prepared_input_tokens_estimate"], base["prepared_input_tokens_estimate"] + 1000)
            with self.assertRaises(RollingCapacityError):
                prepare_rolling_request(prepared, list(raw.items), (), raw, mode=mode,
                                        window_tokens=1000, x_expand=at_dispatch)
            second = RawTurn("two", ({**opening, "content": "What did you find?"},))
            wire, _ = prepare_rolling_request(prepared, list(second.items), (raw,), second, x_expand=at_dispatch,
                                              **kwargs)
            self.assertNotIn("fixture word", json.dumps(wire))
