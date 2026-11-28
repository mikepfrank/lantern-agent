"""Measure the admitted Qwen input without saving a copy of its contents."""

import hashlib
import json
import re


def _wire_ref(item):
    kind = item.get("type", "message")
    if kind == "message":
        value = item.get("id")
        if isinstance(value, str) and re.fullmatch(r"msg_[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value):
            return "native:" + value
    elif kind in ("function_call", "function_call_output"):
        value = item.get("call_id")
        if isinstance(value, str) and re.fullmatch(r"call_[0-9a-f]{16,64}", value):
            return ("call:" if kind == "function_call" else "result:") + value
    return None


def _canonical_bytes(item):
    # The wire accepts lone UTF-16 surrogates in escaped JSON strings. Keep
    # those escapes countable even on platforms using strict UTF-8.
    return json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8", errors="backslashreplace")


def _text_shape(item):
    """Exclude pixel payloads and opaque reasoning tokens from the text size."""
    images = 0
    opaque = False
    if item.get("type") == "reasoning" and item.get("encrypted_content"):
        item = {**item, "encrypted_content": ""}
        opaque = True
    field = "output" if item.get("type") == "function_call_output" else "content"
    parts = item.get(field)
    if isinstance(parts, list):
        for index, part in enumerate(parts):
            if isinstance(part, dict) and part.get("type") == "input_image":
                if images == 0:
                    parts = list(parts)
                    item = {**item, field: parts}
                parts[index] = {**part, "image_url": ""}
                images += 1
    return item, images, opaque


def measure_context(payload, *, native_context_window=None, compaction_in_progress=False):
    """Return private scalar metadata for a prepared request on the compaction path.

    History here means non-system/developer input items, including native
    summaries, reasoning and tool traffic. The oldest fingerprint identifies
    the representation in this request. Native summaries and rewritten image
    parts do not expose a reliable original room event or an eviction count.
    """
    items = payload.get("input")
    if isinstance(items, str):
        items = [{"role": "user", "content": items}]
    tools = payload.get("tools")
    output = payload.get("max_output_tokens")
    if (not isinstance(items, list) or not isinstance(tools, list)
            or type(output) is not int or output <= 0):
        return None
    count = size = images = 0
    opaque = False
    oldest = oldest_ref = None
    for item in items:
        if not isinstance(item, dict):
            return None
        if item.get("type", "message") == "message" and item.get("role") in ("system", "developer"):
            continue
        text_item, image_count, encrypted = _text_shape(item)
        encoded = _canonical_bytes(text_item)
        if count == 0:
            oldest_ref = _wire_ref(item)
            original = encoded if item is text_item else _canonical_bytes(item)
            oldest = hashlib.sha256(original).hexdigest()
        count += 1
        size += len(encoded)
        images += image_count
        opaque |= encrypted
    if type(native_context_window) is not int or not 0 < native_context_window < 2**63:
        native_context_window = None
    input_budget = None
    if native_context_window is not None and native_context_window >= output:
        input_budget = native_context_window - output
    kind = "tool_enabled" if tools else "tool_free"
    if not tools and compaction_in_progress is True:
        kind = "native_compaction"
    return {
        "mode": "compaction", "request_kind": kind,
        "batch_size": None, "native_context_window": native_context_window,
        "input_budget_tokens": input_budget, "output_budget_tokens": output,
        "history_items": count, "history_bytes": size, "image_parts": images,
        "history_tokens_estimate": None if images or opaque else (size + 3) // 4,
        "oldest_ref": oldest_ref, "oldest_fingerprint": oldest, "evicted_items": None,
    }
