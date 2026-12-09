"""Prepare summary-free Responses requests for an isolated rolling-context trial."""

from bisect import bisect_left
from dataclasses import replace
import json

from .context_measurement import measure_context
from .rolling_sizing import DEFAULT_BYTES_PER_TOKEN, OPAQUE_BYTES_PER_TOKEN, RollingSizer
from .rolling_window import RollingCapacityError, RollingWindowError, group_turn, select_window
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


def _nonblank_message(item):
    if item["type"] != "message" or item.get("role") not in ("user", "assistant"):
        return False
    content = item.get("content")
    if isinstance(content, str):
        return bool(content and not content.isspace())
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict):
                text = part.get("text")
                if part.get("type") == "input_image" or (isinstance(text, str) and text and not text.isspace()):
                    return True
    return False


def _window_notice(oldest, scroll, *, mode, room_turn, current_key, turn_numbers, positions, messages):
    def location(ref):
        if ref not in positions:
            return None
        native, record = ref.rsplit("/", 1)
        number = room_turn if native == current_key else turn_numbers.get(native)
        where = {"turn": number} if number is not None else {"turn": None, "native_turn": native}
        return {**where, "record": int(record)}

    data = {"starts_at": location(oldest)}
    if mode == "batched":
        event = None
        if scroll:
            count = scroll["records"]
            first = positions.get(scroll["from_ref"])
            nonblank = None
            if first is not None and first + count <= positions.get(scroll["to_ref"], -1):
                nonblank = bisect_left(messages, first + count) - bisect_left(messages, first)
            event = {"turn": scroll["turn"], "from": location(scroll["from_ref"]), "to": location(scroll["to_ref"]),
                     "records_removed": count, "nonblank_messages_removed": nonblank}
        data["last_batch_scroll"] = event
    text = ("Rolling window " + json.dumps(data, separators=(",", ":"))
            + "\nEarlier records remain available through history_search and history_open.")
    return text, data["starts_at"]


def _scaffold_message(item):
    # Native resume can regenerate message IDs for the exact same host
    # instructions. Authorize and emit the independently supplied role, text
    # and structure; the transient ID confers no authority.
    return {k: v for k, v in _wire_item(item).items() if k != "id"}


def _with_compaction_notices(groups, notices_after, image_tokens, sizer):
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
            cost = sum(sizer.item_cost(item, image_tokens) for item in before + after)
            group = replace(group, items=before + group.items + after, tokens=group.tokens + cost)
        yield group
        start = end


def prepare_rolling_request(prepared, native_input, sealed, current, *, mode, window_tokens,
                            batch_size=1, image_tokens=2048, previous_oldest=None,
                            previous_newest=None, refill=False, room_turn=None, turn_numbers=None, last_scroll=None,
                            trusted_scaffold=(), reviewed_calls=None,
                            image_loader=None, page_image_loader=None, image_by_digest=None, shared_image_loader=None, x_expand=None,
                            offered_tools=(), text_token_count=None, bytes_per_token=DEFAULT_BYTES_PER_TOKEN):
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

    sizer = RollingSizer(bytes_per_token, text_token_count)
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
    active_wire = [_wire_item(item) for item in current.model_items()]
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
    messages = []
    units = []
    for turn in turns:
        entries = []
        model_items = active_wire if turn is current else map(_wire_item, turn.model_items())
        for index, item in enumerate(model_items, 1):
            if turn is current and x_expand:
                item = x_expand(item)
            if item.get("type", "message") == "message" and item.get("role") not in ("user", "assistant"):
                raise RollingWindowError("Original history contains an unexpected message role.")
            ref = f"{turn.key}/{index}"
            positions[ref] = len(positions)
            if room_turn is not None and mode == "batched" and _nonblank_message(item):
                messages.append(positions[ref])
            entries.append((ref, item, sizer.item_cost(item, image_tokens)))
        groups = group_turn(turn.key, entries)
        units.extend(_with_compaction_notices(groups, turn.notices_after, image_tokens, sizer))
    if previous_newest is not None:
        if (previous_newest not in positions or previous_oldest not in positions
                or positions[previous_newest] < positions[previous_oldest]):
            raise RollingWindowError("The prior request range is absent or invalid in this snapshot.")

    host = _with_request_context([], offered_tools)[0]
    pinned = sizer.text_cost({**prepared, "input": []})
    pinned += sum(sizer.item_cost(item, image_tokens) for item in scaffold)

    def select(host_tokens):
        return select_window(units, mode=mode, window_tokens=window_tokens,
                             output_reserve=prepared["max_output_tokens"],
                             pinned_tokens=pinned + host_tokens,
                             previous_oldest=previous_oldest, batch_size=batch_size,
                             required_key=f"{current.key}/1", refill=refill)

    base_text = host["content"][0]["text"]
    selection = select(sizer.item_cost(host, image_tokens))
    available = window_tokens - prepared["max_output_tokens"] - pinned
    while True:
        oldest = selection.oldest_key
        start = positions[oldest]
        evicted = (None if previous_oldest is None else
                   max(0, min(start, positions[previous_newest] + 1) - positions[previous_oldest]))
        scroll = None
        room_boundary = None
        if room_turn is not None:
            if mode == "batched" and evicted and not refill:
                scroll = {"turn": room_turn, "from_ref": previous_oldest, "to_ref": oldest, "records": evicted}
            notice, room_boundary = _window_notice(oldest, scroll or last_scroll, mode=mode, room_turn=room_turn,
                                                   current_key=current.key, turn_numbers=turn_numbers or {},
                                                   positions=positions, messages=messages)
        else:
            notice = SCROLL_NOTICE if start > positions.get(previous_oldest, 0) else ""
        host["content"][0]["text"] = base_text + ("\n" + notice if notice else "")
        notice_tokens = sizer.item_cost(host, image_tokens)
        if selection.history_tokens + notice_tokens <= available:
            break
        # The notice describes this exact candidate and can change length at
        # the next boundary. Try the next legal opening without skipping one.
        selection = select(available - selection.history_tokens + 1)
    kept = [item for unit in selection.units for item in unit.items]
    newest_user = max(i for i, item in enumerate(kept) if item.get("role") == "user")
    items = scaffold + kept[:newest_user] + [host] + kept[newest_user:]
    names = {tool["name"] for tool in prepared["tools"]}
    wire = {**prepared, "input": _prepare_input(items, names, image_loader, page_image_loader,
                                                reviewed_calls, image_by_digest=image_by_digest,
                                                shared_image_loader=shared_image_loader)}
    cost = sizer.text_cost({**wire, "input": []}) + sum(sizer.item_cost(item, image_tokens) for item in wire["input"])
    if cost + prepared["max_output_tokens"] > window_tokens:
        raise RollingCapacityError(
            f"Rolling context limit reached. The prepared input is estimated at {cost:,} tokens. "
            f"{window_tokens - prepared['max_output_tokens']:,} are available in the {window_tokens:,}-token "
            f"window after reserving {prepared['max_output_tokens']:,} for output.")
    metadata = measure_context(wire, native_context_window=window_tokens)
    metadata.update(mode=mode, batch_size=batch_size if mode == "batched" else 1,
                    oldest_ref=selection.oldest_key, newest_ref=f"{current.key}/{len(active)}",
                    evicted_items=evicted, prepared_input_tokens_estimate=cost,
                    estimated_text_bytes_per_token=bytes_per_token if text_token_count is None else None,
                    estimated_opaque_bytes_per_token=OPAQUE_BYTES_PER_TOKEN)
    if room_boundary:
        metadata["room_boundary"] = room_boundary
    if scroll:
        metadata["batch_scroll"] = scroll
    return wire, metadata
