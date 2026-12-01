"""Run matched frozen-text dispatches in a new private directory, without a room or tool executor."""

from contextlib import closing
from decimal import Decimal, InvalidOperation
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit
from uuid import uuid4

from .budget import Budget, MODEL_CONTEXT_TOKENS
from .digest_prefix import normalize_digest_prefix
from .rolling_gateway import RollingArm
from .rolling_history import RawTurn
from .rolling_sizing import DEFAULT_BYTES_PER_TOKEN, OPAQUE_BYTES_PER_TOKEN
from .rolling_trial import _Provider, _message
from .rolling_window import group_turn
from .routing import validate_route
from .transport import (MAX_COMPLETION_PRICE, MAX_OUTPUT_TOKENS, MAX_PROMPT_PRICE, MAX_REQUEST_BYTES, MODEL,
                        UPSTREAM_DEADLINE_SECONDS, OpenRouterGateway, _frames)
from .trial_identity import POLICIES, TrialIdentity


ARMS = POLICIES
_TOOL = {"name": "trial_lookup", "description": "Return the observation recorded for this fixture.",
         "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}}
_RESERVATION = Decimal(MODEL_CONTEXT_TOKENS * MAX_PROMPT_PRICE + MAX_OUTPUT_TOKENS * MAX_COMPLETION_PRICE) / 1_000_000


def _identifier(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", value)


def _text_items(items):
    if not isinstance(items, list) or len(items) > 1024:
        raise ValueError("Supply at most 1024 text items per fixture turn or prefix.")
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("A fixture item must be an object.")
        kind = item.get("type")
        if kind == "message" and set(item) == {"type", "role", "content"}:
            if item["role"] in ("user", "assistant") and isinstance(item["content"], str):
                continue
        if kind == "function_call" and set(item) == {"type", "name", "arguments", "call_id"}:
            if item["name"] == _TOOL["name"] and item["arguments"] == "{}" and _identifier(item["call_id"]):
                continue
        if kind == "function_call_output" and set(item) == {"type", "call_id", "output"}:
            if isinstance(item["output"], str) and _identifier(item["call_id"]):
                continue
        raise ValueError("Expected a text message, a trial_lookup call with '{}' arguments, or its recorded text result.")
    return tuple(items)


def _groups(turn):
    group_turn(turn.key, ((f"{turn.key}/{n}", item, 1) for n, item in enumerate(turn.items, 1)))


def _load(path):
    with Path(path).open("rb") as source:
        raw = source.read(2 * 1024 * 1024 + 1)
    if len(raw) > 2 * 1024 * 1024:
        raise ValueError("Frozen cases exceed 2 MiB.")
    doc = json.loads(raw)
    if (not isinstance(doc, dict) or set(doc) != {"turns", "steps"}
            or not isinstance(doc["turns"], list) or not 1 <= len(doc["turns"]) <= 256
            or not isinstance(doc["steps"], list) or not 1 <= len(doc["steps"]) <= 32):
        raise ValueError("Supply 1–256 chronological turns and 1–32 named steps.")
    turns, indexes, call_ids = [], {}, set()
    for entry in doc["turns"]:
        if (not isinstance(entry, dict) or set(entry) != {"id", "items"} or not _identifier(entry["id"])
                or entry["id"] in indexes):
            raise ValueError("Each turn needs a unique identifier and original items.")
        turn = RawTurn(entry["id"], _text_items(entry["items"]))
        if not turn.items or turn.items[0].get("role") != "user":
            raise ValueError("Each original turn must start with user input.")
        _groups(turn)
        for item in turn.items:
            if item["type"] == "function_call":
                if item["call_id"] in call_ids:
                    raise ValueError("Recorded tool IDs must be unique across the fixture.")
                call_ids.add(item["call_id"])
        indexes[turn.key] = len(turns)
        turns.append(turn)
    cases, steps = [], set()
    last = (-1, 0)
    for entry in doc["steps"]:
        if (not isinstance(entry, dict) or set(entry) != {"step", "turn", "through", "compacted_prefix"}
                or not _identifier(entry["step"]) or entry["step"] in steps
                or not _identifier(entry["turn"]) or entry["turn"] not in indexes):
            raise ValueError("Each step needs a unique ID, a known turn, an item cutoff and a frozen control prefix.")
        key, index, cut = entry["step"], indexes[entry["turn"]], entry["through"]
        full = turns[index]
        if type(cut) is not int or not 1 <= cut <= len(full.items) or (index, cut) <= last:
            raise ValueError("Dispatch cutoffs must advance strictly in original chronological order.")
        active = RawTurn(full.key, full.items[:cut])
        final = active.items[-1]
        if final.get("role") != "user" and final["type"] != "function_call_output":
            raise ValueError("The active cutoff must end on user input or a recorded tool result.")
        _groups(active)
        prefix = _text_items(entry["compacted_prefix"])
        _groups(RawTurn("control", prefix + active.items))
        cases.append((key, tuple(turns[:index]), active, prefix))
        steps.add(key)
        last = (index, cut)
    return hashlib.sha256(raw).hexdigest(), cases


def _write(path, obj):
    # Private parent created by this invocation. Replace atomically so a
    # partial run still has the refs from previously admitted requests.
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=True, allow_nan=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _dispatch(gateway, items, *, instructions="Answer the recorded task from the supplied evidence."):
    body = json.dumps({"model": MODEL, "stream": True, "tools": [{"type": "function", "name": _TOOL["name"]}],
                       "input": items, "instructions": instructions})
    if len(body.encode()) > MAX_REQUEST_BYTES:
        raise ValueError("The frozen request exceeds the gateway limit.")
    with closing(HTTPConnection("127.0.0.1", urlsplit(gateway.base_url).port,
                                timeout=UPSTREAM_DEADLINE_SECONDS + 15)) as conn:
        conn.request("POST", "/v1/responses", body,
                     {"Authorization": "Bearer " + gateway.token, "Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            return {"outcome": "http_error", "status": response.status}
        byte_count = 0
        for frame, event in _frames(response):
            byte_count += len(frame)
            if byte_count > 16 * 1024 * 1024:
                raise ValueError("The frozen trial response exceeded 16 MiB.")
            if event.get("type") == "response.completed":
                output = (event.get("response") or {}).get("output") or []
                calls = sum(item.get("type") == "function_call" for item in output)
                fragments = [part["text"] for item in output if item.get("type") == "message"
                             and item.get("role") == "assistant"
                             for part in item.get("content", []) if part.get("type") == "output_text"
                             and isinstance(part.get("text"), str)]
                text = "\n".join(fragments)
                return {"outcome": "tool_call" if calls else ("answer" if text.strip() else "empty"),
                        "tool_calls": calls, "visible_text": text[:131072], "truncated": len(text) > 131072}
        return {"outcome": "no_completed_response"}


def validate_trial_limits(mode, attempts, max_requests, max_usd, api_key):
    if mode not in ("offline", "openrouter"):
        raise ValueError("Choose an offline or OpenRouter trial.")
    if max_requests is None and mode == "offline":
        max_requests = attempts
    if type(max_requests) is not int or not attempts <= max_requests <= 96:
        raise ValueError("The admission cap must cover every arm and be at most 96.")
    try:
        ceiling = Decimal(str(max_usd)) if max_usd is not None else None
    except InvalidOperation:
        raise ValueError("Supply a finite nonnegative dollar cap.") from None
    if ceiling is not None and (not ceiling.is_finite() or ceiling < 0):
        raise ValueError("Supply a finite nonnegative dollar cap.")
    if mode == "openrouter":
        if not isinstance(api_key, str) or not api_key.strip() or ceiling is None:
            raise ValueError("Paid dispatch requires an explicit USD cap, request cap and provider key.")
        if _RESERVATION * attempts > ceiling:
            raise ValueError(f"The full trial could reserve {_RESERVATION * attempts} USD, above the supplied cap.")
    return max_requests


def run_frozen_trial(cases_path, output_dir, *, mode="offline", route="fastest", window_tokens=258400,
                     batch_size=4, bytes_per_token=DEFAULT_BYTES_PER_TOKEN, max_requests=None, max_usd=None,
                     expected_sha256=None, api_key=None, endpoint=None):
    """Replay at most 32 matched text steps. A fresh directory is a single run; never retry it.

    All arms receive the same verified active suffix, tool registry, output reserve and route.
    The operator supplies the control prefix and is responsible for its provenance. Each
    arm sees the same recorded tool results even if its own response would have differed.
    Local answer files are for subsequent scoring; model calls are never executed.
    """
    digest, cases = _load(cases_path)
    validate_route(route)
    scope = uuid4().hex
    identities = {arm: TrialIdentity(scope, arm, endpoint) for arm in ARMS}
    if type(bytes_per_token) not in (int, float) or not 1 <= bytes_per_token <= 8:
        raise ValueError("Supply a text-size estimate between 1 and 8 UTF-8 bytes per token.")

    if (type(window_tokens) is not int
            or not MAX_OUTPUT_TOKENS < window_tokens <= MODEL_CONTEXT_TOKENS
            or type(batch_size) is not int or not 1 <= batch_size <= 256):
        raise ValueError("Invalid trial mode, context window, or batch size.")
    if expected_sha256 is not None and not digest.startswith(normalize_digest_prefix(expected_sha256)):
        raise ValueError("Frozen case digest does not match.")
    attempts = len(ARMS) * len(cases)
    if mode == "openrouter" and not expected_sha256:
        raise ValueError("Paid dispatch requires the reviewed fixture's digest.")
    max_requests = validate_trial_limits(mode, attempts, max_requests, max_usd, api_key)

    destination = Path(output_dir)
    # Refuse old or concurrent runs even if their comparison manifest is incomplete.
    # This prevents a lost stream, existing hold or process crash from being auto-replayed.
    destination.mkdir(mode=0o700, exist_ok=False)
    ledgers = {arm: Budget(destination / arm / "usage.sqlite", _RESERVATION) for arm in ARMS}
    _write(destination / "run.json", {"mode": mode, "model": MODEL, "route": route, "cases_sha256": digest,
           "trial_scope": scope, "endpoint": endpoint,
           "window_tokens": window_tokens, "batch_size": batch_size, "output_reserve": MAX_OUTPUT_TOKENS,
           "estimated_text_bytes_per_token": bytes_per_token, "estimated_opaque_bytes_per_token": OPAQUE_BYTES_PER_TOKEN,
           "steps": len(cases), "admission_cap": max_requests,
           "maximum_at_risk_usd": str(_RESERVATION * attempts) if mode == "openrouter" else "0"})
    source = "offline_fixture" if mode == "offline" else "openrouter"
    manifest = {"source": source, "steps": [{"step": key, **dict.fromkeys(ARMS)} for key, *_ in cases]}
    refs = destination / "receipts.json"
    _write(refs, manifest)
    admissions = 0
    outcomes = {arm: [] for arm in ARMS}
    for n, (key, sealed, active, prefix) in enumerate(cases):
        order = ARMS[n % len(ARMS):] + ARMS[:n % len(ARMS)]
        for arm in order:
            ledger = ledgers[arm]
            policy = None
            if arm != "compaction":
                batch = batch_size if arm == "batched" else 1
                oldest, newest = ledger.latest_rolling_cursor(digest, arm, batch)
                policy = RollingArm(history_source=lambda: (sealed, active), mode=arm, window_tokens=window_tokens,
                                    batch_size=batch, previous_oldest=oldest, previous_newest=newest,
                                    bytes_per_token=bytes_per_token)

            def reserve(payload, **kwargs):
                nonlocal admissions
                if admissions >= max_requests or manifest["steps"][n][arm] is not None:
                    raise ValueError("Trial admission limit reached or dispatch already recorded.")
                admitted = ledger.reserve(payload, thread=digest, batch_id=n + 1, trigger="frozen_trial",
                                          native_context_window=window_tokens, **kwargs)
                admissions += 1
                manifest["steps"][n][arm] = admitted
                _write(refs, manifest)
                return admitted

            upstream = None
            if mode == "offline":
                fixture = _Provider()
                fixture.output = _message("assistant", "Offline fixture response.")
                upstream = fixture.open
            with OpenRouterGateway(api_key if mode == "openrouter" else "fixture", route=route, tools=[_TOOL],
                                   reserve=reserve, settle=ledger.settle, finish=ledger.finish,
                                   observe=lambda _: None, unregistered=lambda *_: None,
                                   managed_registry=True, resuming=True, trial_rolling=policy,
                                   trial_identity=identities[arm], open_upstream=upstream) as gateway:
                result = _dispatch(gateway, [*prefix, *active.items])
            _write(destination / arm / f"{n + 1:03}.json", {"step": key, **result})
            outcomes[arm].append(result["outcome"])
    return {"mode": mode, "cases_sha256": digest, "sha256_prefix": digest[:12], "steps": len(cases),
            "admitted_requests": admissions, "admission_cap": max_requests,
            "maximum_at_risk_usd": str(_RESERVATION * attempts) if mode == "openrouter" else "0",
            "receipt_manifest": str(refs), "outcomes": outcomes}
