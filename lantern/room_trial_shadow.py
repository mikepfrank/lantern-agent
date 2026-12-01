"""Bounded, private matched comparisons beside the operator's live room."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
from queue import Empty, Queue
import re
import sqlite3
from threading import Condition, Event, Lock, Thread
import time

from . import transport
from .budget import Budget, BudgetUnavailable, MODEL_CONTEXT_TOKENS
from .rolling_gateway import RollingArm
from .rolling_notice import latest_batch_scroll
from .rolling_sizing import DEFAULT_BYTES_PER_TOKEN
from .rolling_shadow import _RESERVATION, _write
from .transport import (GENERATED_DELTAS, MAX_OUTPUT_TOKENS, TERMINAL_EVENTS, _completed_outcome, _frames,
                        _inspect, _inspect_nonstream_response, _no_eligible_endpoint, _observe_output,
                        _record_usage)
from .trial_identity import POLICIES, TrialIdentity


@dataclass
class _Step:
    folder: Path
    seq: int
    trial: str
    thread: str
    batch_id: int
    snapshot: object
    prepared: dict
    native_input: list
    wire_options: dict
    review: object
    speaker: str
    compaction_wire: dict | None
    turn_numbers: dict


def _hidden(speaker):
    return tuple(policy for policy in POLICIES if policy != speaker)


def _claim(folder, control, thread, batch_id, route, limit, speaker):
    # Never repeat a paid request after a crash. A control linked without a
    # completed shadow remains identifiable in the comparison's denominator.
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(sqlite3.connect(folder / "pairs.sqlite")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS steps (
            seq INTEGER PRIMARY KEY, control TEXT NOT NULL UNIQUE, thread TEXT, batch_id INTEGER,
            route TEXT, received_at TEXT)""")
        db.execute("""CREATE TABLE IF NOT EXISTS arms (
            step INTEGER, policy TEXT, status TEXT, receipt TEXT, PRIMARY KEY(step, policy))""")
        if 'speaker' not in {r[1] for r in db.execute('PRAGMA table_info(steps)')}:
            db.execute("ALTER TABLE steps ADD COLUMN speaker TEXT NOT NULL DEFAULT 'compaction'")
        if 'usage' not in {r[1] for r in db.execute('PRAGMA table_info(arms)')}:
            db.execute("ALTER TABLE arms ADD COLUMN usage TEXT")
        if db.execute("SELECT 1 FROM steps WHERE control=?", (control,)).fetchone():
            return None
        if db.execute("SELECT COUNT(*) FROM steps").fetchone()[0] >= limit:
            return None
        seq = db.execute("INSERT INTO steps(control,thread,batch_id,route,received_at,speaker) VALUES (?,?,?,?,?,?)",
                         (control, thread, batch_id, route, datetime.now(timezone.utc).isoformat(), speaker)).lastrowid
        if seq == 1:
            for arm in POLICIES:
                Budget(folder / arm / "usage.sqlite", _RESERVATION)
        db.executemany("INSERT INTO arms(step,policy,status) VALUES (?,?,'queued')",
                       [(seq, arm) for arm in _hidden(speaker)])
        _export(db, folder)
        return seq


def _export(db, folder):
    steps = {}
    for seq, speaker, room_receipt, arm, shadow_receipt in db.execute("""
            SELECT s.seq,s.speaker,s.control,a.policy,a.receipt FROM steps s
            JOIN arms a ON a.step=s.seq ORDER BY s.seq"""):
        row = steps.setdefault(seq, {"step": f"step-{seq}", "speaker": speaker, speaker: room_receipt})
        row[arm] = shadow_receipt
    _write(folder / "receipts.json", {"source": "openrouter", "trial_scope": folder.name, "steps": list(steps.values())})


def _mark(folder, seq, arms, status, receipt=None, usage=None):
    with closing(sqlite3.connect(folder / "pairs.sqlite")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.executemany("""UPDATE arms SET status=?,receipt=COALESCE(?,receipt),usage=COALESCE(?,usage)
                          WHERE step=? AND policy=?""",
                       [(status, receipt, json.dumps(usage) if usage else None, seq, arm) for arm in arms])
        if receipt:
            _export(db, folder)


def _answer(response):
    output = response.get("output") or []
    text = "\n".join(part["text"] for item in output if item.get("type") == "message" and
                     item.get("role") == "assistant" for part in item.get("content", [])
                     if part.get("type") == "output_text" and isinstance(part.get("text"), str))
    calls = sum(item.get("type") == "function_call" for item in output)
    return {"outcome": "tool_call" if calls else ("answer" if text.strip() else "empty"),
            "tool_calls": calls, "visible_text": text[:131072], "truncated": len(text) > 131072}


def _native_usage(usage):
    if not isinstance(usage, dict):
        return None
    counts = {}
    for key in ('input_tokens', 'output_tokens'):
        if type(usage.get(key)) is not int or usage[key] < 0:
            return None
        counts[key] = usage[key]
    total = usage.get('total_tokens', sum(counts.values()))
    if type(total) is not int or total != sum(counts.values()):
        return None
    counts['total_tokens'] = total
    for key in ('input_tokens_details', 'output_tokens_details'):
        details = usage.get(key)
        if isinstance(details, dict):
            counts[key] = {name: count for name, count in details.items() if type(count) is int and count >= 0}
    return counts


def _receive(body, headers, wire, ledger, receipt, open_upstream, *, native_usage=False):
    """Consume one response privately. A tool proposal is data and has no dispatch path."""
    start = time.monotonic()
    def elapsed():
        return round((time.monotonic() - start) * 1000)

    evidence = {"dispatch_at": datetime.now(timezone.utc).isoformat(), "request_outcome": "failed"}
    observed, names = set(), {tool["name"] for tool in wire["tools"]}
    status, cost, source = "interrupted", None, None
    try:
        with open_upstream(body, headers) as response:
            evidence.update(response_start_ms=elapsed(), http_status=response.status)
            if (response.status != 200 or
                    response.getheader("Content-Type", "").split(";")[0].strip().lower() != "text/event-stream"):
                error, cost = _inspect_nonstream_response(response, evidence, elapsed)
                status = "upstream_http_error" if response.status != 200 else "invalid_upstream_response"
                if cost is None and _no_eligible_endpoint(response.status, error):
                    cost, source = Decimal(0), "router_no_eligible_endpoint"
                if response.status in (408, 504):
                    evidence["request_outcome"] = "timeout"
                return {"outcome": status, "http_status": response.status}
            count = 0
            for frame, event in _frames(response):
                count += len(frame)
                if count > 16 * 1024 * 1024:
                    raise ValueError("Shadow response exceeded its byte limit")
                kind = event.get("type")
                terminal = kind in TERMINAL_EVENTS
                result = event.get("response") or {}
                if terminal:
                    evidence["response_end_ms"] = elapsed()
                    cost = _record_usage(result.get("usage"), evidence)
                _inspect(event, names, evidence)
                if kind in GENERATED_DELTAS and isinstance(event.get("delta"), str) and event["delta"]:
                    evidence.setdefault("first_token_ms", elapsed())
                _observe_output(event, observed, evidence, elapsed())
                if terminal:
                    status = kind.partition(".")[2]
                    evidence["request_outcome"] = _completed_outcome(observed) if status == "completed" else status
                    answer = _answer(result) if status == "completed" else {"outcome": status}
                    if native_usage and status == "completed":
                        answer['usage'] = _native_usage(result.get('usage'))
                    return answer
        return {"outcome": "incomplete_stream"}
    except TimeoutError:
        evidence["request_outcome"] = "timeout"
        return {"outcome": "timeout"}
    except Exception:
        # The hold stays open for a lost stream; provider errors can echo private text.
        return {"outcome": "stream_error"}
    finally:
        ledger.finish(receipt, cost, status=status, evidence=evidence, ms=elapsed(),
                      charge_source=source or ("openrouter" if cost is not None else None))


class RoomTrialShadow:
    """One observer for all turns of a running worker. Each /context epoch has separate ledgers."""

    def __init__(self, root, api_key, *, still_active, window_tokens=258400, batch_size=4,
                 bytes_per_token=DEFAULT_BYTES_PER_TOKEN, max_steps=32, endpoint=None, open_upstream=None, queue_size=2,
                 room_usage=None):
        if not api_key or not callable(still_active):
            raise ValueError("A shadow comparison requires provider access and a live room selection.")
        if (type(max_steps) is not int or not 1 <= max_steps <= 1000
                or type(queue_size) is not int or not 1 <= queue_size <= 8
                or type(window_tokens) is not int or not MAX_OUTPUT_TOKENS < window_tokens <= MODEL_CONTEXT_TOKENS
                or type(batch_size) is not int or not 1 <= batch_size <= 256
                or type(bytes_per_token) not in (int, float) or not 1 <= bytes_per_token <= 8):
            raise ValueError("Invalid limits for the room shadow comparison.")
        self.root = Path(root)
        self.room_usage = room_usage
        self.key, self.active = api_key, still_active
        self.window, self.batch, self.bytes_per_token = window_tokens, batch_size, bytes_per_token
        self.endpoint, self.limit = endpoint, max_steps
        self.upstream = open_upstream or transport._open_upstream
        self._queue = Queue(queue_size)
        self._lock = Lock()
        self._closed = Event()
        self._finished_arm = Condition()
        self._idle = Event()
        self._idle.set()
        self._thread = Thread(target=self._work, name="room-context-comparison", daemon=True)
        self._thread.start()

    def submit(self, *, trial, thread, batch_id, history_source, review, reservation,
               prepared, native_input, route, wire_options, speaker="compaction", compaction_wire=None, turn_numbers=None):
        """Called after the visible control's review. Freeze the native cutoff before dispatch can advance."""
        if not prepared.get("tools"):
            return False
        if (speaker not in POLICIES or not isinstance(trial, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", trial)
                or not isinstance(reservation, str) or not re.fullmatch(r"[0-9a-f]{32}", reservation)):
            raise ValueError("Expected a host trial identifier and admitted control receipt.")
        folder = self.root / trial
        with self._lock:
            if self._closed.is_set() or not self.active(trial):
                return False
            seq = _claim(folder, reservation, thread, batch_id, route, self.limit, speaker)
            if seq is None:
                return False
            if self._queue.full():
                _mark(folder, seq, _hidden(speaker), "queue_full")
                return False
            try:
                if not callable(review):
                    raise ValueError("Hidden requests require their own context review.")
                snapshot = history_source()
                # The native reader owns the returned snapshot. Its cutoff and original
                # recorded tool results never depend on answers from either shadow.
                options = dict(wire_options)
                options["offered_tools"] = tuple(options.get("offered_tools", ()))
                if options.get("reviewed_calls"):
                    receipts = frozenset(options["reviewed_calls"]())
                    options["reviewed_calls"] = lambda: receipts
                envelope = deepcopy({k: v for k, v in prepared.items() if k != "input"})
                item = _Step(folder, seq, trial, thread, batch_id, snapshot, envelope,
                             deepcopy(native_input), options, review, speaker, deepcopy(compaction_wire),
                             dict(turn_numbers or {}))
                self._idle.clear()
                self._queue.put_nowait(item)
            except Exception:
                _mark(folder, seq, _hidden(speaker), "snapshot_error")
                return False
        return True

    def _arm(self, step, arm):
        folder = step.folder
        status = "prepare_error"
        usage = None
        try:
            if not self.active(step.trial):
                status = "deactivated"
                return
            identity = TrialIdentity(step.trial, arm, self.endpoint)
            ledger = Budget(folder / arm / "usage.sqlite", _RESERVATION)
            def reserve(wire, **kwargs):
                nonlocal status
                if not self.active(step.trial):
                    status = "deactivated"
                    raise ValueError("Comparison was switched off before review.")
                status = "review_error"
                if step.review(arm, wire) is False:
                    raise ValueError("Hidden context review declined the request.")
                if not self.active(step.trial):
                    status = "deactivated"
                    raise ValueError("Comparison was switched off.")
                status = "admission_error"
                return ledger.reserve(wire, thread=step.thread, batch_id=step.batch_id,
                                      trigger="room_parallel", trial_scope=step.trial, trial_mode="parallel",
                                      cursor_db=folder / 'rolling-cursors.sqlite', **kwargs)

            if arm == 'compaction':
                wire = step.compaction_wire
                if (not wire or not wire.get('tools') or wire.get('session_id') != identity.session_id or
                        not wire.get('instructions', '').startswith(identity.marker + '\n\n')):
                    raise ValueError('Missing native compaction request for this policy and trial.')
                body = json.dumps(wire, allow_nan=False, separators=(',', ':')).encode()
                receipt = reserve(wire)
            else:
                batch = self.batch if arm == "batched" else 1
                oldest, newest, refill = ledger.shared_rolling_state(step.thread, arm, batch, step.trial,
                                                                     cursor_db=folder / 'rolling-cursors.sqlite')
                rolling = RollingArm(history_source=lambda: step.snapshot, mode=arm, window_tokens=self.window,
                                     batch_size=batch, previous_oldest=oldest, previous_newest=newest,
                                     bytes_per_token=self.bytes_per_token, refill=refill,
                                     room_turn=step.batch_id, turn_numbers=step.turn_numbers,
                                     last_scroll=(latest_batch_scroll(self.room_usage, folder / 'rolling-cursors.sqlite',
                                                                     step.thread, batch, step.trial)
                                                  if arm == "batched" and self.room_usage is not None else None))
                wire, body, receipt = rolling.admit(identity.prepare(step.prepared), step.native_input,
                                                    reserve=reserve, **step.wire_options)
            _mark(folder, step.seq, (arm,), "admitted", receipt)
            if not self.active(step.trial):
                ledger.finish(receipt, Decimal(0), status="cancelled", evidence={"request_outcome": "local"},
                              ms=0, charge_source="trial_deactivated")
                status = "deactivated"
                return
            headers = {"Authorization": "Bearer " + self.key, "Accept": "text/event-stream",
                       "Content-Type": "application/json", "Accept-Encoding": "identity",
                       "X-OpenRouter-Metadata": "enabled", **identity.headers()}
            status = "receipt_error"
            result = _receive(body, headers, wire, ledger, receipt, self.upstream, native_usage=arm == 'compaction')
            usage = result.pop('usage', None)
            _write(folder / arm / f"{step.seq:03}.json", {"step": f"step-{step.seq}", **result})
            status = result["outcome"]
        except BudgetUnavailable:
            status = "budget_limit"
        except Exception:
            pass
        finally:
            try:
                _mark(folder, step.seq, (arm,), status, usage=usage)
            finally:
                with self._finished_arm:
                    self._finished_arm.notify_all()

    def _work(self):
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="hidden-context") as pool:
            while not self._closed.is_set() or not self._queue.empty():
                try:
                    step = self._queue.get(timeout=.1)
                except Empty:
                    continue
                try:
                    hidden = _hidden(step.speaker)
                    order = hidden if step.seq % 2 else tuple(reversed(hidden))
                    jobs = [pool.submit(self._arm, step, arm) for arm in order]
                    for job in jobs:
                        job.result()
                except Exception:
                    # If a disk fails, retain completed ledger rows and permit following
                    # steps. Never re-run an arm that may already have incurred a charge.
                    pass
                finally:
                    self._queue.task_done()
                    with self._lock:
                        if self._queue.empty():
                            self._idle.set()

    def wait(self, timeout=None):
        return self._idle.wait(timeout)

    def compaction_usage(self, trial, reservation, *, timeout=0):
        """Wait only for the matching hidden native policy's metered counts."""
        if not isinstance(trial, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", trial):
            return None
        pairs = self.root / trial / 'pairs.sqlite'
        if not pairs.is_file():
            return None
        deadline = time.monotonic() + timeout
        with self._finished_arm:
            while True:
                with closing(sqlite3.connect(pairs.resolve().as_uri() + '?mode=ro', uri=True)) as db:
                    row = db.execute("""SELECT a.status,a.usage FROM arms a JOIN steps s ON s.seq=a.step
                                        WHERE s.control=? AND a.policy='compaction'""", (reservation,)).fetchone()
                if not row or row[0] not in ('queued', 'admitted'):
                    return json.loads(row[1]) if row and row[1] else None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._finished_arm.wait(remaining)

    def close(self, wait=True, timeout=None):
        with self._lock:
            self._closed.set()
        if wait:
            self._thread.join(timeout)
        return not self._thread.is_alive()
