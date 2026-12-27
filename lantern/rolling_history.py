"""Read original conversation items from Lantern's native rollout for rolling trials."""

from dataclasses import dataclass, field
from hashlib import sha256
import os
from pathlib import Path

from .codex_session import BASE_INSTRUCTIONS
from .compaction_annotations import checkpoint_key
from .history_calls import MAX_LINE, _record
from .native_tool_projection import project_tool_result
from .rolling_window import RollingNativeWindowError


# The production thread was created with the base shipped in 515ce88.
# On resume the native runtime receives today's base from run_turn.
_ROOM_BASE_515CE88 = "8408a95c652c14deee9f7186c7c202ee505febd71ae41cdcf6ae88457b6ea403"


@dataclass(frozen=True)
class RawTurn:
    key: str
    items: tuple[dict, ...]
    # Room notices sit between originals. Keep them out of the native request
    # authentication and out of event numbering used by saved rolling cursors.
    notices_after: dict[int, tuple[str, ...]] = field(default_factory=dict)
    # Native rollout metadata, keyed by the one-based ordinal in items.
    tool_output_limits: dict[int, int] = field(default_factory=dict)

    def model_items(self):
        for ordinal, item in enumerate(self.items, 1):
            limit = self.tool_output_limits.get(ordinal)
            yield item if limit is None else project_tool_result(item, limit)


@dataclass(frozen=True)
class DispatchSources:
    sealed: tuple[RawTurn, ...]
    current: RawTurn
    trusted_scaffold: tuple[dict, ...]


def without_environment(turn: RawTurn) -> RawTurn:
    """Remove a fresh session's setup item after authenticating its *full* input.

    Codex gives this item a user role. Only native, part-level harness provenance
    can identify it. An operator can legitimately type the same text. Preserve
    all other original items, including user messages added while steering.
    """
    if not turn.items:
        return turn
    item = turn.items[0]
    meta = item.get("internal_chat_message_metadata_passthrough")
    if not isinstance(meta, dict) or meta.get("content_item_kinds") != ["environments.environment_context"]:
        return turn
    parts = item.get("content")
    tags = meta.get("content_item_metadata")
    origin = (tags[0].get("provenance") if isinstance(tags, list) and len(tags) == 1
              and isinstance(tags[0], dict) else None)
    if not (item.get("type") == "message" and item.get("role") == "user"
            and isinstance(origin, dict) and origin.get("type") == "harness"
            and not origin.get("hook") and not origin.get("from_additional_requirements")
            and isinstance(parts, list) and len(parts) == 1 and isinstance(parts[0], dict)
            and set(parts[0]) == {"type", "text"} and parts[0]["type"] == "input_text"
            and isinstance(parts[0]["text"], str)):
        raise ValueError("Unknown provenance for native environment setup.")
    notices = {}
    for offset, texts in turn.notices_after.items():
        shifted = max(0, offset - 1)
        notices[shifted] = (*notices.get(shifted, ()), *texts)
    return RawTurn(turn.key, turn.items[1:], notices, {i - 1: n for i, n in turn.tool_output_limits.items()})


@dataclass(frozen=True)
class SealedRange:
    """An original turn and its exact range in an immutable native log."""
    turn: RawTurn
    start: int
    end: int
    digest: bytes


def sealed_ranges(path, thread_id, *, start_at=None, only_turn=None, notices=()):
    """Read a closed archive or a known tail, checking each complete range.

    The initial offset is taken only from the private index. A standalone
    compaction before an original turn belongs to that turn's byte range.
    A per-turn log must have exactly its registered native turn.
    """
    yield from _read_turns(path, thread_id, sealed=True, start_at=start_at, only_turn=only_turn, notices=notices)


def iter_rollout_turns(path: Path, thread_id: str):
    """Yield only original conversation items, grouped by verified native turn boundaries.

    Read a snapshot of the file length. An incomplete final line and an open last
    turn have no authoritative end, so neither is exposed. Consume the iterator to
    exhaustion before publishing a report: a later rollback invalidates a replay.
    This reader does not reconstruct system/developer instructions or serialize an
    upstream request. The caller must budget the current harness separately.
    """
    yield from _read_turns(path, thread_id)


def read_dispatch_history(path: Path, thread_id: str, turn_id: str) -> tuple[tuple[RawTurn, ...], RawTurn]:
    """Return sealed history and the current input from a stable, complete snapshot.

    An active turn can have multiple dispatches. The caller must also match the
    returned current input against the request for this particular dispatch.
    """
    sources = _read_dispatch(path, thread_id, turn_id)
    return sources.sealed, sources.current


def read_dispatch_sources(path: Path, thread_id: str, turn_id: str, *, persona: str, notices=(),
                          expected_window=None) -> DispatchSources:
    """Bind trial instructions and raw history to the same authenticated native snapshot."""
    if not isinstance(persona, str) or not persona:
        raise ValueError("The configured trial persona is required.")
    return _read_dispatch(path, thread_id, turn_id, persona, notices, expected_window)


def _read_dispatch(path, thread_id, turn_id, persona=None, notices=(), expected_window=None):
    if not isinstance(turn_id, str) or not turn_id:
        raise ValueError("An expected active native turn ID is required.")
    scaffold = []
    turns = list(_read_turns(path, thread_id, dispatch_turn=turn_id, persona=persona, scaffold=scaffold,
                             notices=notices, expected_window=expected_window))
    current = turns.pop()
    return DispatchSources(tuple(turns), current, tuple(scaffold))


def _instruction_item(item, persona, *, delta=False):
    if not item or item.get("role") != "developer" or not isinstance(item.get("id"), str) or not item["id"]:
        raise ValueError("Missing the native trial persona instructions.")
    parts = item.get("content")
    meta = item.get("internal_chat_message_metadata_passthrough") or {}
    if not isinstance(meta, dict):
        raise ValueError("Missing native instruction provenance.")
    kinds = meta.get("content_item_kinds")
    provenance = meta.get("content_item_metadata")
    if not (isinstance(parts, list) and parts and all(isinstance(v, dict) for v in parts)
            and isinstance(kinds, list)
            and isinstance(provenance, list) and len(parts) == len(kinds) == len(provenance)
            and all(isinstance(k, str) for k in kinds)
            and len(kinds) == len(set(kinds))):
        raise ValueError("Native developer instructions do not match the configured trial persona.")
    if delta:
        if "generic.developer_instructions" in kinds:
            raise ValueError("Unexpected persona change in a native instruction update.")
    elif kinds[0] != "generic.developer_instructions" or parts[0] != {"type": "input_text", "text": persona}:
        raise ValueError("Native developer instructions do not match the configured trial persona.")
    origins = {"generic.developer_instructions": "developer_instructions",
               "host_skills.instructions": "skills", "permissions.instructions": "harness"}
    for part, kind, metadata in zip(parts, kinds, provenance):
        source = metadata.get("provenance", {}) if isinstance(metadata, dict) else {}
        if (kind not in origins or not isinstance(source, dict) or source.get("type") != origins[kind]
                or source.get("hook") or source.get("from_additional_requirements")
                or set(part) != {"type", "text"} or part["type"] != "input_text" or not isinstance(part["text"], str)):
            raise ValueError("Unknown privileged content in the native trial instructions.")
    return {"type": "message", "role": "developer", "id": item["id"], "content": parts}


def _discard_checkpoint_output(items, payload, receipt, visible_messages, notices_after):
    # Some native versions persist the checkpoint model's reasoning and answer
    # immediately before the marker, in addition to its synthetic replacement_history.
    if not items or (items[-1].get("role") != "assistant" and items[-1]["type"] != "reasoning"):
        return
    response_id = payload.get("compaction_response_id") if isinstance(payload, dict) else None
    if not receipt or not response_id or receipt[0] != response_id or receipt[2] != len(items):
        raise ValueError("Cannot isolate checkpoint output from original native history.")
    start = receipt[1]
    group = items[start:]
    if not group or any(v.get("id") in visible_messages or (v.get("role") != "assistant" and v["type"] != "reasoning")
                        for v in group):
        raise ValueError("Checkpoint receipt does not identify a model-only output group.")
    # No tool result is removed, so its original ordinal and limit stay valid.
    del items[start:]
    # A completion notification may arrive before the runtime seals its
    # checkpoint. Keep it at the surviving boundary when the summary is removed.
    for offset in tuple(notices_after):
        if offset > start:
            notices_after[start] = (*notices_after.get(start, ()), *notices_after.pop(offset))


def _read_turns(path, thread_id, *, dispatch_turn=None, persona=None, scaffold=None, notices=(), expected_window=None,
                sealed=False, start_at=None, only_turn=None):
    if not isinstance(thread_id, str) or not thread_id:
        raise ValueError("An expected native thread ID is required.")
    with path.open("rb") as stream:
        snapshot = os.fstat(stream.fileno())
        size = snapshot.st_size
        header = stream.readline(min(MAX_LINE + 1, size))
        if not header.endswith(b"\n") or len(header) > MAX_LINE:
            raise ValueError("Invalid native history header.")
        record = _record(header)
        if record["type"] != "session_meta" or record["payload"].get("id") != thread_id:
            raise ValueError("Native history belongs to a different thread.")
        if sealed:
            if start_at is not None:
                if not len(header) <= start_at < size:
                    raise ValueError("Invalid archived turn offset.")
                stream.seek(start_at)
            start, digest, buffered = stream.tell(), sha256(), None
        if persona is not None:
            base = record["payload"].get("base_instructions")
            saved = base.get("text") if isinstance(base, dict) else None
            if (not isinstance(saved, str) or (saved != BASE_INSTRUCTIONS
                    and sha256(saved.encode("utf-8")).hexdigest() != _ROOM_BASE_515CE88)):
                raise ValueError("Native trial base instructions do not match the harness.")
            scaffold.append({"type": "message", "role": "developer",
                             "content": [{"type": "input_text", "text": BASE_INSTRUCTIONS}]})

        key = None
        seen_turns, seen_calls, pending = set(), set(), set()
        items = []
        historical = {n.checkpoint_key: n for n in notices if n.checkpoint_key is not None}
        live = {n.item_id: n for n in notices if n.item_id is not None}
        notices_after = {}
        tool_output_limits = {}
        visible_messages = set()
        host_items = []
        output_start = 0
        receipt = None
        while stream.tell() < size:
            line = stream.readline(min(MAX_LINE + 1, size - stream.tell()))
            if len(line) > MAX_LINE:
                raise ValueError("Native history contains an oversized record.")
            if not line.endswith(b"\n"):
                if dispatch_turn is not None or sealed:
                    raise ValueError("Native dispatch history ends in an incomplete record.")
                break
            if sealed:
                digest.update(line)
            record = _record(line)
            kind, payload = record["type"], record.get("payload")
            if kind == "session_meta":
                raise ValueError("Unexpected second thread header.")
            if kind == "compacted":
                if only_turn is not None:
                    raise ValueError("Unexpected compaction in a single rolling turn.")
                _discard_checkpoint_output(items, payload, receipt, visible_messages, notices_after)
                if historical:
                    if not isinstance(payload, dict):
                        raise ValueError("Malformed native compaction checkpoint.")
                    notice = historical.pop(checkpoint_key(payload, record.get("timestamp")), None)
                    if notice is not None:
                        _add_notice(notices_after, len(items), notice)
                output_start, receipt = len(items), None
                continue
            if kind == "token_usage_record" and isinstance(payload, dict):
                if key and payload.get("turn_id") == key and payload.get("thread_id") == thread_id:
                    receipt = (payload.get("response_id"), output_start, len(items))
                    output_start = len(items)
                continue
            if kind == "event_msg":
                event = payload.get("type")
                if payload.get("thread_id") not in (None, thread_id):
                    raise ValueError("Native event belongs to a different thread.")
                if event == "thread_rolled_back":
                    raise ValueError("Native history contains a rollback; replay requires its effective history.")
                item = payload.get("item")
                if (live and event == "item_completed" and isinstance(item, dict)
                        and item.get("type") == "ContextCompaction" and isinstance(item.get("id"), str)
                        and payload.get("turn_id") == key):
                    notice = live.pop(item.get("id"), None)
                    if notice is not None:
                        _add_notice(notices_after, len(items), notice)
                if (event == "item_completed" and isinstance(item, dict) and item.get("type") == "AgentMessage"
                        and isinstance(item.get("id"), str) and payload.get("turn_id") == key):
                    visible_messages.add(item["id"])
                if event == "task_started":
                    turn_id = payload.get("turn_id")
                    if only_turn is not None and turn_id != only_turn:
                        raise ValueError("Native turn differs from the registered room turn.")
                    if key is not None or not isinstance(turn_id, str) or not turn_id or turn_id in seen_turns:
                        raise ValueError("Missing, duplicate, or overlapping native turn boundary.")
                    if turn_id == dispatch_turn and expected_window is not None:
                        actual = payload.get("model_context_window")
                        if type(actual) is not int or actual != expected_window:
                            observed = f"{actual:,} tokens" if type(actual) is int else "no valid window size"
                            raise RollingNativeWindowError(
                                f"Codex started this pinned rolling turn with {observed}. "
                                f"The configured native window is {expected_window:,} tokens.")
                    seen_turns.add(turn_id)
                    key = turn_id
                elif event in ("task_complete", "turn_aborted"):
                    if key is None or key != payload.get("turn_id"):
                        raise ValueError("Native turn ended without a matching start.")
                    if pending:
                        raise ValueError("Sealed native turn has an unmatched tool call.")
                    if items:
                        turn = RawTurn(key, tuple(items), notices_after, tool_output_limits)
                        if sealed:
                            if buffered is not None:
                                yield buffered
                            buffered = SealedRange(turn, start, stream.tell(), digest.digest())
                            start, digest = stream.tell(), sha256()
                        else:
                            yield turn
                        notices_after = {}
                    # A standalone checkpoint can have no original items. Its
                    # room marker remains immediately before the next original.
                    key, items, tool_output_limits = None, [], {}
                    output_start, receipt = 0, None
                    visible_messages.clear()
                continue
            if kind == "turn_context":
                if key != payload.get("turn_id") or key is None:
                    raise ValueError("Native turn context has no matching open turn.")
                continue
            if kind != "response_item":
                continue

            item_type = payload.get("type")
            if item_type == "message":
                if payload.get("role") in ("system", "developer"):
                    if persona is not None:
                        meta = payload.get("internal_chat_message_metadata_passthrough")
                        kinds = meta.get("content_item_kinds") if isinstance(meta, dict) else None
                        if isinstance(kinds, list) and "generic.developer_instructions" in kinds:
                            host_items.clear()
                        host_items.append(payload)
                    continue
                if payload.get("role") not in ("user", "assistant"):
                    raise ValueError("Unsupported message role in native history.")
            elif item_type not in ("function_call", "function_call_output", "reasoning"):
                raise ValueError("Unsupported response item in native history.")
            if key is None:
                raise ValueError("Native response item has no open turn.")
            if item_type in ("function_call", "function_call_output"):
                call_id = payload.get("call_id")
                if not isinstance(call_id, str) or not call_id:
                    raise ValueError("Missing native tool call ID.")
                if item_type == "function_call":
                    if call_id in seen_calls:
                        raise ValueError("Duplicate native tool call ID.")
                    seen_calls.add(call_id)
                    pending.add(call_id)
                elif call_id not in pending:
                    raise ValueError("Native tool result has no matching open call.")
                else:
                    pending.remove(call_id)
                    limit = _tool_output_limit(record)
                    if limit is not None:
                        tool_output_limits[len(items) + 1] = limit
            items.append(payload)
            if item_type == "function_call_output" or payload.get("role") == "user":
                output_start = len(items)

        if sealed:
            if key is not None:
                raise ValueError("Archived native history ends in an open turn. Check its receipts before recovery.")
            latest = path.stat()
            if (not os.path.samestat(snapshot, latest) or latest.st_size != size
                    or latest.st_mtime_ns != snapshot.st_mtime_ns):
                raise ValueError("Archived native history changed during indexing.")
            if buffered is not None:
                # Place a trailing standalone Service checkpoint after the
                # last original when there is no next turn in this file.
                if notices_after:
                    t = buffered.turn
                    t.notices_after[len(t.items)] = (*t.notices_after.get(len(t.items), ()), *notices_after[0])
                yield buffered
            elif only_turn is not None or notices_after:
                raise ValueError("Registered native history contains no completed original turn.")
        if dispatch_turn is not None:
            if key != dispatch_turn:
                raise ValueError("Native history does not end in the expected open turn.")
            if pending:
                raise ValueError("The current turn still has an unmatched tool call.")
            if not items or not (items[-1].get("role") == "user" and items[-1]["type"] == "message"
                                 or items[-1]["type"] == "function_call_output"):
                raise ValueError("Native dispatch history must end in user input or a tool result.")
            latest = path.stat()
            if (not os.path.samestat(snapshot, latest) or latest.st_size != size
                    or latest.st_mtime_ns != snapshot.st_mtime_ns):
                raise ValueError("Native history changed while reading the dispatch cutoff.")
            if persona is not None:
                if not host_items:
                    raise ValueError("Missing the native trial persona instructions.")
                # On resume the runtime may append a skills/permissions refresh after
                # the complete persona. Retain its own wire item and check its origin.
                scaffold.extend(_instruction_item(item, persona, delta=index > 0)
                                for index, item in enumerate(host_items))
            yield RawTurn(key, tuple(items), notices_after, tool_output_limits)


def _tool_output_limit(record):
    metadata = record.get("metadata")
    if metadata is None:
        return None
    if not isinstance(metadata, dict):
        raise ValueError("Malformed native tool result metadata.")
    limit = metadata.get("fallback_token_limit_override")
    if limit is not None and (type(limit) is not int or not 0 <= limit < 2**64):
        raise ValueError("Malformed native tool result token limit.")
    return limit


def _add_notice(notices_after, offset, notice):
    text = f"[{notice.label}, {notice.ref}] {notice.text}"
    notices_after[offset] = (*notices_after.get(offset, ()), text)
