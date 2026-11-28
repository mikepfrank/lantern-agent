from copy import deepcopy
import json
import unittest

from lantern.context_measurement import measure_context


def prepared(*items, tools=()):
    return {"instructions": "private persona", "tools": list(tools), "input": list(items),
            "max_output_tokens": 32_768}


class ContextMeasurementTests(unittest.TestCase):
    def test_tracks_actual_history_and_preserves_only_scalar_metadata(self):
        user = {"role": "user", "content": "private conversation 🏮"}
        call = {"type": "function_call", "name": "search", "arguments": '{"q":"private query"}'}
        result = {"type": "function_call_output", "output": "private result"}
        harness = {"role": "developer", "content": "private volatile harness text"}
        request = prepared(harness, user, call, result, tools=["tool schema"])
        snapshot = measure_context(request, native_context_window=258_400)
        self.assertEqual(snapshot["input_budget_tokens"], 225_632)
        self.assertEqual(snapshot["output_budget_tokens"], 32_768)
        self.assertEqual(snapshot["request_kind"], "tool_enabled")
        self.assertEqual(snapshot["history_items"], 3)
        self.assertEqual(snapshot["image_parts"], 0)
        expected = sum(len(json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                       for item in (user, call, result))
        self.assertEqual(snapshot["history_bytes"], expected)
        self.assertEqual(snapshot["history_tokens_estimate"], (expected + 3) // 4)
        self.assertNotIn("private", json.dumps(snapshot))
        self.assertNotIn("schema", json.dumps(snapshot))
        self.assertIsNone(snapshot["evicted_items"])
        reordered_user = {"content": user["content"], "role": "user"}
        appended = measure_context(prepared(reordered_user, harness, call, result, user))
        self.assertEqual(snapshot["oldest_fingerprint"], appended["oldest_fingerprint"])
        shifted = measure_context(prepared(harness, call, result, user))
        self.assertNotEqual(snapshot["oldest_fingerprint"], shifted["oldest_fingerprint"])
        self.assertIsNone(shifted["evicted_items"])

    def test_binary_and_opaque_items_do_not_inflate_visible_history_estimate(self):
        def mixed_request(pixels, encrypted):
            part = {"type": "input_image", "image_url": "data:image/png;base64," + pixels}
            return prepared({"role": "user", "content": [part]},
                            {"type": "function_call_output", "output": [part]},
                            {"type": "reasoning", "encrypted_content": encrypted, "summary": []})
        short = mixed_request("abcd", "secret")
        large = mixed_request("abcd" * 500, "secret" * 50)
        before = deepcopy(short)
        a, b = measure_context(short), measure_context(large)
        self.assertEqual(a["image_parts"], 2)
        self.assertEqual(a["history_items"], 3)
        self.assertEqual(a["history_bytes"], b["history_bytes"])
        self.assertNotEqual(a["oldest_fingerprint"], b["oldest_fingerprint"])
        self.assertIsNone(a["history_tokens_estimate"])
        self.assertEqual(short, before)
        reasoning = measure_context(prepared({"type": "reasoning", "encrypted_content": "opaque"}))
        self.assertEqual(reasoning["image_parts"], 0)
        self.assertIsNone(reasoning["history_tokens_estimate"])

    def test_classification_uses_native_signal_and_keeps_unknown_limits_unknown(self):
        request = prepared({"role": "developer", "content": "timestamp"})
        snapshot = measure_context(request)
        self.assertEqual(snapshot["request_kind"], "tool_free")
        self.assertEqual(snapshot["history_items"], 0)
        self.assertIsNone(snapshot["oldest_fingerprint"])
        self.assertEqual(snapshot["history_tokens_estimate"], 0)
        self.assertIsNone(snapshot["input_budget_tokens"])
        self.assertEqual(measure_context(request, compaction_in_progress=True)["request_kind"],
                         "native_compaction")
        request["tools"] = ["read"]
        self.assertEqual(measure_context(request, compaction_in_progress=True)["request_kind"],
                         "tool_enabled")
        small_window = measure_context(request, native_context_window=100)
        self.assertEqual(small_window["native_context_window"], 100)
        self.assertIsNone(small_window["input_budget_tokens"])
        self.assertIsNone(measure_context({}))
        request["input"] = "\ud800"
        self.assertEqual(measure_context(request)["history_items"], 1)

    def test_exposes_only_recognized_wire_identifiers_for_the_earliest_item(self):
        msg = "msg_00000000-0000-4000-8000-000000000001"
        call = "call_abcd1234567890ab"
        examples = [
            ({"role": "user", "id": msg}, "native:" + msg),
            ({"type": "function_call", "call_id": call}, "call:" + call),
            ({"type": "function_call_output", "call_id": call}, "result:" + call),
            ({"role": "user", "id": "private text"}, None),
            ({"type": "function_call", "call_id": "not-a-receipt"}, None),
        ]
        for item, expected in examples:
            with self.subTest(expected=expected):
                data = measure_context(prepared(item, {"role": "user", "id": msg}))
                self.assertEqual(data["oldest_ref"], expected)
