"""Project archived tool output into Codex 0.169.0's retained model history.

Matches codex-rs/utils/{string,output-truncation} for the tool-result types
Lantern replays. The rollout records the original and its effective token limit.
"""


def _retain_text(text: str, tokens: int) -> tuple[str, int]:
    encoded = text.encode("utf-8")
    cost = (len(encoded) + 3) // 4
    if cost <= tokens:
        return text, cost

    # Native keeps half of its four-byte-per-token budget at either end.
    # The slices cross at most one UTF-8 scalar per cut; discard that fragment.
    half = 2 * tokens
    head = encoded[:half].decode("utf-8", errors="ignore")
    tail = encoded[len(encoded) - half:].decode("utf-8", errors="ignore")
    return f"{head}…{cost - tokens} tokens truncated…{tail}", tokens


def _retain_parts(parts: list, tokens: int) -> list:
    kept = []
    omitted = 0
    for part in parts:
        if not isinstance(part, dict):
            return parts
        if (part.get("type") == "input_image" and isinstance(part.get("image_url"), str)
                and part.keys() <= {"type", "image_url", "detail"}):
            kept.append(part)
            continue
        if part.get("type") != "input_text" or part.keys() != {"type", "text"} or not isinstance(part["text"], str):
            # An unknown shape remains eligible only for exact, unchanged matching.
            return parts
        text = part["text"]
        if not text:
            continue
        if tokens == 0:
            omitted += 1
            continue
        snippet, cost = _retain_text(text, tokens)
        tokens -= cost
        kept.append({"type": "input_text", "text": snippet})
    if omitted:
        kept.append({"type": "input_text", "text": f"[omitted {omitted} text items ...]"})
    return kept


def project_tool_result(item: dict, token_limit: int | None) -> dict:
    """Recreate the model-facing copy using the limit recorded for this item."""
    if item.get("type") != "function_call_output" or token_limit is None:
        return item
    if type(token_limit) is not int or not 0 <= token_limit < 2**64:
        raise ValueError("Invalid native tool-result token limit.")
    output = item.get("output")
    if isinstance(output, str):
        projected, _ = _retain_text(output, token_limit)
    elif isinstance(output, list):
        projected = _retain_parts(output, token_limit)
    else:
        return item
    return item if projected == output else {**item, "output": projected}
