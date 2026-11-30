"""Prepare summary-free Responses requests for an isolated rolling-context trial."""

from dataclasses import replace

from .context_measurement import _canonical_bytes, _text_shape, measure_context
from .rolling_window import RollingWindowError, group_turn, select_window
from .transport import _prepare_input, _with_request_context


SCROLL_NOTICE = ("The beginning of the visible conversation has moved forward. "
                 "Use history_search and history_open to consult earlier events.")


def _wire_item(item):
    # Native durability metadata is absent from the Responses wire protocol.
    # Responses also accepts a message with an implicit type. Keep every other
    # field, including roles, IDs, original arguments and receipt contents.
    return {"type": "message", **{k: v for k, v in item.items()
                                  if k != "internal_chat_message_metadata_passthrough"}}


def _host_item(item):
    return item.get("type", "message") == "message" and item.get("role") in ("system", "developer")


def _scaffold_message(item):
    # Native resume can regenerate message IDs for the exact same host
    # instructions. Authorize and emit the independently supplied role, text
    # and structure; the transient ID confers no authority.
    return {k: v for k, v in _wire_item(item).items() if k != "id"}


def _text_cost(item, text_token_count):
    data = _canonical_bytes(item)
    if text_token_count is None:
        return len(data)
    count = text_token_count(data.decode("utf-8"))
    if type(count) is not int or count <= 0:
        raise RollingWindowError("The text tokenizer returned an invalid size estimate.")
    return count


def _item_cost(item, image_tokens, text_token_count):
    shaped, images, opaque = _text_shape(item)
    if opaque:
        shaped = {**shaped, "encrypted_content": item["encrypted_content"]}
    # A byte per token is a conservative text projection for this pilot, not
    # the provider tokenizer. Budget full opaque content and the larger of the
    # operator's pixel allowance and the gateway's short archived-image label.
    return _text_cost(shaped, text_token_count) + images * max(image_tokens, 256) + 1


def _with_compaction_notices(groups, notices_after, image_tokens, text_token_count):
    """Keep a room notice with the original group containing its historical position."""
    if not notices_after:
        yield from groups
        return
    markers = {
        offset: tuple({"type": "message", "role": "developer",
                       "content": [{"type": "input_text", "text": text}]} for text in texts)
        for offset, texts in notices_after.items()
    }
    start = 0
    for group in groups:
        end = start + len(group.items)
        before = markers.get(0, ()) if start == 0 else ()
        # A group can contain several parallel tool calls and their results.
        # Place intervening notices after the last result, in their original order.
        after = tuple(marker for offset in range(start + 1, end + 1)
                      for marker in markers.get(offset, ()))
        if before or after:
            cost = sum(_item_cost(item, image_tokens, text_token_count) for item in before + after)
            group = replace(group, items=before + group.items + after, tokens=group.tokens + cost)
        yield group
        start = end


def prepare_rolling_request(prepared, native_input, sealed, current, *, mode, window_tokens,
                            batch_size=1, image_tokens=2048, previous_oldest=None,
                            previous_newest=None, trusted_scaffold=(), reviewed_calls=None,
                            image_loader=None, page_image_loader=None, image_by_digest=None,
                            offered_tools=(), text_token_count=None):
    """Return (wire request, content-free measurement) for one verified dispatch.

    The caller supplies the authenticated native open-turn cut and trusted
    system/developer messages. Only a matching active suffix is admitted.
    Previously compacted input outside that suffix is never a history source.
    Store the oldest/newest refs together after admitting the request. The
    optional local text_token_count counts serialized text per item and for
    the envelope. Counts are projections: calibrate against actual provider
    receipts before comparing capacity. Selection reserves image allowances
    even for old images the gateway ultimately represents with short labels.
    """
    if not isinstance(native_input, list) or any(not isinstance(i, dict) for i in native_input):
        raise RollingWindowError("Rolling requests require a stateless list of native items.")
    if not prepared.get("tools"):
        raise RollingWindowError("A native compaction or tool-free request cannot enter this trial.")
    if type(image_tokens) is not int or image_tokens <= 0:
        raise RollingWindowError("A positive image token allowance is required.")
    if (previous_oldest is None) != (previous_newest is None):
        raise RollingWindowError("A prior request needs both rolling cursor references.")

    scaffold = list(trusted_scaffold)
    if any(not isinstance(i, dict) or not _host_item(i) for i in scaffold):
        raise RollingWindowError("Expected a trusted system or developer scaffold.")
    native_host = [i for i in native_input if _host_item(i)]
    scaffold = [_scaffold_message(item) for item in scaffold]
    if list(map(_scaffold_message, native_host)) != scaffold:
        raise RollingWindowError("Native system/developer messages disagree with the trusted scaffold.")
    wire_history = [_wire_item(i) for i in native_input if not _host_item(i)]
    active = current.items
    if not active or active[0].get("role") != "user":
        raise RollingWindowError("A rolling dispatch requires the original active user input.")
    active_wire = list(map(_wire_item, active))
    cutoff = len(wire_history) - len(active)
    if cutoff < 0 or wire_history[cutoff:] != active_wire:
        raise RollingWindowError("The native request does not end at the verified active-turn cutoff.")
    if any(wire_history[i] == active_wire[0] and wire_history[i:i + len(active)] == active_wire
           for i in range(cutoff)):
        raise RollingWindowError("The original active turn also matches an earlier native request segment.")

    turns = (*sealed, current)
    if len({turn.key for turn in turns}) != len(turns):
        raise RollingWindowError("A native turn occurs twice in this rolling snapshot.")
    positions = {}
    units = []
    for turn in turns:
        entries = []
        for index, item in enumerate(turn.items, 1):
            item = _wire_item(item)
            if item.get("type", "message") == "message" and item.get("role") not in ("user", "assistant"):
                raise RollingWindowError("Original history contains an unexpected message role.")
            ref = f"{turn.key}/{index}"
            positions[ref] = len(positions)
            entries.append((ref, item, _item_cost(item, image_tokens, text_token_count)))
        groups = group_turn(turn.key, entries)
        units.extend(_with_compaction_notices(groups, turn.notices_after, image_tokens, text_token_count))
    if previous_newest is not None:
        if (previous_newest not in positions or previous_oldest not in positions
                or positions[previous_newest] < positions[previous_oldest]):
            raise RollingWindowError("The prior request range is absent or invalid in this snapshot.")

    host = _with_request_context([], offered_tools)[0]
    pinned = _text_cost({**prepared, "input": []}, text_token_count)
    pinned += sum(_item_cost(item, image_tokens, text_token_count) for item in scaffold)

    def select(host_item):
        return select_window(units, mode=mode, window_tokens=window_tokens,
                             output_reserve=prepared["max_output_tokens"],
                             pinned_tokens=pinned + _item_cost(host_item, image_tokens, text_token_count),
                             previous_oldest=previous_oldest, batch_size=batch_size,
                             required_key=f"{current.key}/1")

    selection = select(host)
    moved = positions[selection.oldest_key] > positions.get(previous_oldest, 0)
    if moved:
        host["content"][0]["text"] += "\n" + SCROLL_NOTICE
        selection = select(host)
    kept = [item for unit in selection.units for item in unit.items]
    newest_user = max(i for i, item in enumerate(kept) if item.get("role") == "user")
    items = scaffold + kept[:newest_user] + [host] + kept[newest_user:]
    names = {tool["name"] for tool in prepared["tools"]}
    wire = {**prepared, "input": _prepare_input(items, names, image_loader, page_image_loader,
                                                reviewed_calls, image_by_digest=image_by_digest)}
    cost = _text_cost({**wire, "input": []}, text_token_count) + sum(
        _item_cost(item, image_tokens, text_token_count) for item in wire["input"])
    if cost + prepared["max_output_tokens"] > window_tokens:
        raise RollingWindowError("The full prepared rolling request exceeds the input allowance.")
    metadata = measure_context(wire, native_context_window=window_tokens)
    start = positions[selection.oldest_key]
    evicted = (None if previous_oldest is None else
               max(0, min(start, positions[previous_newest] + 1) - positions[previous_oldest]))
    metadata.update(mode=mode, batch_size=batch_size if mode == "batched" else 1,
                    oldest_ref=selection.oldest_key, newest_ref=f"{current.key}/{len(active)}",
                    evicted_items=evicted, prepared_input_tokens_estimate=cost)
    return wire, metadata
