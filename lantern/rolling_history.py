"""Read original, sealed turns from a copy of Lantern's native rollout for offline trials."""

from dataclasses import dataclass
import os
from pathlib import Path

from .history_calls import MAX_LINE, _record


@dataclass(frozen=True)
class RawTurn:
    key: str
    items: tuple[dict, ...]


def iter_rollout_turns(path: Path, thread_id: str):
    """Yield only original conversation items, grouped by verified native turn boundaries.

    Read a snapshot of the file length. An incomplete final line and an open last
    turn have no authoritative end, so neither is exposed. Consume the iterator to
    exhaustion before publishing a report: a later rollback invalidates a replay.
    This reader does not reconstruct system/developer instructions or serialize an
    upstream request. The caller must budget the current harness separately.
    """
    if not isinstance(thread_id, str) or not thread_id:
        raise ValueError("An expected native thread ID is required.")
    with path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        header = stream.readline(MAX_LINE + 1)
        if not header.endswith(b"\n") or len(header) > MAX_LINE:
            raise ValueError("Invalid native history header.")
        record = _record(header)
        if record["type"] != "session_meta" or record["payload"].get("id") != thread_id:
            raise ValueError("Native history belongs to a different thread.")

        key = None
        seen_turns, seen_calls, pending = set(), set(), set()
        items = []
        while stream.tell() < size:
            line = stream.readline(min(MAX_LINE + 1, size - stream.tell()))
            if len(line) > MAX_LINE:
                raise ValueError("Native history contains an oversized record.")
            if not line.endswith(b"\n"):
                break
            record = _record(line)
            kind, payload = record["type"], record.get("payload")
            if kind == "session_meta":
                raise ValueError("Unexpected second thread header.")
            if kind == "compacted":
                # replacement_history repeats prior input and can insert a synthetic
                # user message containing the summary. It supplies zero source items.
                continue
            if kind == "event_msg":
                event = payload.get("type")
                if payload.get("thread_id") not in (None, thread_id):
                    raise ValueError("Native event belongs to a different thread.")
                if event == "thread_rolled_back":
                    raise ValueError("Native history contains a rollback; replay requires its effective history.")
                if event == "task_started":
                    turn_id = payload.get("turn_id")
                    if key is not None or not isinstance(turn_id, str) or not turn_id or turn_id in seen_turns:
                        raise ValueError("Missing, duplicate, or overlapping native turn boundary.")
                    seen_turns.add(turn_id)
                    key = turn_id
                elif event in ("task_complete", "turn_aborted"):
                    if key is None or key != payload.get("turn_id"):
                        raise ValueError("Native turn ended without a matching start.")
                    if pending:
                        raise ValueError("Sealed native turn has an unmatched tool call.")
                    if items:
                        yield RawTurn(key, tuple(items))
                    key, items = None, []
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
            items.append(payload)
