"""Loopback rehearsal of matched dispatches against a synthetic, checkpointed room."""

from contextlib import closing, contextmanager
from decimal import Decimal
from http.client import HTTPConnection
from io import BytesIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from .budget import Budget
from .context_measurement import measure_context
from .rolling_gateway import RollingArm
from .rolling_history import read_dispatch_history
from .rolling_request import SCROLL_NOTICE
from .transport import MAX_OUTPUT_TOKENS, MODEL, OpenRouterGateway


_THREAD = "fixture-thread"
_TOOL = {"name": "fixture_lookup", "description": "Look up the synthetic reading.",
         "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}}
_SUMMARY = "Synthetic checkpoint, distinct from every original event."
# Keep the fixture small enough to exercise multiple real scrolls.
_WINDOW = MAX_OUTPUT_TOKENS + 2350


def _message(role, text):
    return {"type": "message", "role": role, "content": [
        {"type": "output_text" if role == "assistant" else "input_text", "text": text}]}


def _append(path, kind, payload):
    with path.open("a", encoding="utf-8") as source:
        source.write(json.dumps({"type": kind, "payload": payload}) + "\n")


def _event(path, kind, turn):
    _append(path, "event_msg", {"type": kind, "turn_id": turn})


class _Stream(BytesIO):
    status = 200

    def getheader(self, key, default=None):
        return "text/event-stream" if key == "Content-Type" else default


class _Provider:
    """Capture actual serialized requests in memory and replay predetermined outputs."""

    def __init__(self):
        self.requests = []
        self.output = None

    @contextmanager
    def open(self, body, headers):
        self.requests.append(json.loads(body))
        frame = {"type": "response.completed", "response": {
            "id": f"fixture-{len(self.requests)}", "output": [self.output], "usage": {"cost": 0}}}
        with _Stream(b"data: " + json.dumps(frame).encode() + b"\n\n") as stream:
            yield stream


def _send(gateway, items):
    body = {"model": MODEL, "stream": True, "instructions": "Use the synthetic readings.",
            "tools": [{"type": "function", "name": _TOOL["name"]}], "input": items}
    with closing(HTTPConnection("127.0.0.1", urlsplit(gateway.base_url).port, timeout=10)) as conn:
        conn.request("POST", "/v1/responses", json.dumps(body),
                     {"Authorization": "Bearer " + gateway.token, "Content-Type": "application/json"})
        response = conn.getresponse()
        response.read()
        return response.status


def _check(condition, message):
    if not condition:
        raise RuntimeError("Rolling rehearsal failed: " + message)


def _seed(path):
    _append(path, "session_meta", {"id": _THREAD})
    for n in range(8):
        turn = f"seed-{n}"
        _event(path, "task_started", turn)
        _append(path, "response_item", _message("user", f"Fixture reading {n}?"))
        _append(path, "response_item", _message("assistant", f"Seed {n}. " + "sample " * 200))
        _event(path, "task_complete", turn)
    _append(path, "compacted", {"replacement_history": [_message("user", _SUMMARY)]})


def _arm_run(scratch, mode):
    path = scratch / "rollout.jsonl"
    _seed(path)
    ledger = Budget(scratch / "usage.sqlite", Decimal("0.10"))
    provider = _Provider()
    compacted = [_message("user", _SUMMARY)]
    recovered = rejected = 0
    for n in range(5):
        turn = f"trial-{n}"
        _event(path, "task_started", turn)
        operator = _message("user", f"Retrieve fixture reading {n}.")
        _append(path, "response_item", operator)
        compacted.append(operator)
        # The final opening reuses this arm's accumulated transcript under the
        # normal compaction gateway. A separate native-runtime test exercises
        # the runtime's actual threshold and checkpoint generation.
        rolling = mode != "compaction" and n < 4
        arm = None
        if rolling:
            batch_size = 2 if mode == "batched" else 1
            oldest, newest = ledger.latest_rolling_cursor(_THREAD, mode, batch_size)
            if n:
                _check(oldest is not None and newest is not None, "missing restart cursor")
                recovered += 1
            arm = RollingArm(history_source=lambda: read_dispatch_history(path, _THREAD, turn),
                             mode=mode, window_tokens=_WINDOW, batch_size=batch_size,
                             previous_oldest=oldest, previous_newest=newest)

        def reserve(payload, **kwargs):
            return ledger.reserve(payload, thread=_THREAD, batch_id=n + 1, trigger="fixture",
                                  native_context_window=_WINDOW, **kwargs)

        with OpenRouterGateway("fixture", route="fastest", tools=[_TOOL], reserve=reserve,
                               settle=ledger.settle, finish=ledger.finish, observe=lambda _: None,
                               unregistered=lambda *_: None, managed_registry=True, resuming=True,
                               trial_rolling=arm, open_upstream=provider.open) as gateway:
            if rolling and n == 1:
                sent = len(provider.requests)
                with closing(sqlite3.connect(ledger.path)) as db:
                    before = db.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
                status = _send(gateway, compacted[:-1] + [_message("user", "Unrecorded input")])
                with closing(sqlite3.connect(ledger.path)) as db:
                    after = db.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
                _check(status == 400 and len(provider.requests) == sent and after == before,
                       "a mismatched input reached admission or upstream")
                rejected += 1

            call_id = f"call_{n:016x}"
            call = {"type": "function_call", "name": _TOOL["name"], "arguments": "{}", "call_id": call_id}
            receipt = {"type": "function_call_output", "call_id": call_id, "output": f"Reading {n}."}
            answer = _message("assistant", f"Fixture final {n}. " + "history " * 200)
            provider.output = call
            _check(_send(gateway, compacted) == 200, f"{mode} opening {n}")
            opening = provider.requests[-1]
            _check((_SUMMARY in json.dumps(opening["input"])) == (not rolling), "checkpoint at wrong opening")
            _check(operator in opening["input"], "missing active operator input")
            _check(opening["tools"][0]["name"] == _TOOL["name"], "missing supervised tool")
            for item in (call, receipt):
                _append(path, "response_item", item)
                compacted.append(item)
            provider.output = answer
            _check(_send(gateway, compacted) == 200, f"{mode} tool continuation {n}")
            continuation = provider.requests[-1]["input"]
            _check((_SUMMARY in json.dumps(continuation)) == (not rolling), "checkpoint at wrong continuation")
            _check(continuation[-2:] == [call, receipt], "incomplete active tool exchange")
            _append(path, "response_item", answer)
            compacted.append(answer)
            _event(path, "task_complete", turn)

    with closing(sqlite3.connect(ledger.path)) as db:
        rows = db.execute("""SELECT x.mode, x.history_items, x.evicted_items, d.status, m.request_outcome,
                                    x.history_bytes, x.oldest_fingerprint
                             FROM requests r JOIN request_context x ON x.request_id=r.id
                             JOIN request_details d ON d.id=r.id JOIN request_metrics m ON m.request_id=r.id
                             WHERE r.actual=0 ORDER BY r.rowid""").fetchall()
    _check(len(rows) == len(provider.requests) == 10, "missing or extra dispatch receipts")
    _check(all(row[3:5] == ("completed", "usable") for row in rows), "incomplete fixture response")
    _check([row[0] for row in rows] == [mode] * 8 + ["compaction"] * 2, "incorrect receipt modes")
    notices = 0
    prior = set()
    for request, (kind, count, evicted, _, _, size, fingerprint) in zip(provider.requests, rows):
        measured = measure_context(request, native_context_window=_WINDOW)
        _check((count, size, fingerprint) == (measured["history_items"], measured["history_bytes"],
                                              measured["oldest_fingerprint"]), "receipt differs from wire request")
        items = request["input"]
        visible = {json.dumps(i, sort_keys=True) for i in items if i.get("role") not in ("developer", "system")}
        has_notice = any(i.get("role") == "developer" and SCROLL_NOTICE in json.dumps(i) for i in items)
        if kind != "compaction" and prior:
            _check(evicted == len(prior - visible), "evicted count differs from previously visible items")
            _check(has_notice == bool(evicted), "scroll notice differs from actual eviction")
        if kind == "compaction":
            _check(not has_notice, "compaction control emitted a rolling notice")
        notices += has_notice
        prior = visible
    return {"matched_requests": 8, "post_resume_control_requests": 2, "settled_fixture_receipts": len(rows),
            "retained_items_by_dispatch": [r[1] for r in rows],
            "evicted_items_by_dispatch": [r[2] for r in rows],
            "scroll_notices": notices, "cursor_restores": recovered, "mismatched_inputs_rejected": rejected}


def run_rehearsal():
    """Compare three isolated arms on identical synthetic evidence, using no provider credentials."""
    arms = {}
    with TemporaryDirectory(prefix="lantern-rolling-trial-") as tmp:
        for mode in ("compaction", "max_fit", "batched"):
            scratch = Path(tmp) / mode
            scratch.mkdir()
            arms[mode] = _arm_run(scratch, mode)
    return {"scope": "Synthetic native records and a loopback gateway with a fixed in-process responder.",
            "provider_requests": 0, "actual_cost_usd": "0", "cache_reads": None,
            "window_tokens": _WINDOW, "reserved_output_tokens": MAX_OUTPUT_TOKENS, "arms": arms}
