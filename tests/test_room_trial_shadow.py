from contextlib import closing, contextmanager
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier, Event
import unittest
from uuid import uuid4

from lantern.budget import Budget
from lantern.rolling_compare import compare_trial_receipts
from lantern.rolling_history import DispatchSources, RawTurn
from lantern.rolling_shadow import _RESERVATION
from lantern.rolling_trial import _message, _Stream, _TOOL
from lantern.room_trial_shadow import RoomTrialShadow
from lantern.transport import _prepare
from lantern.trial_identity import POLICIES, TrialIdentity


ARMS = ('max_fit', 'batched')  # The observers when compaction is speaking.


class RoomShadowTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.room = Budget(self.root / "control.sqlite", _RESERVATION)
        self.scope = uuid4().hex
        self.enabled = True
        self.captured = []
        self.reviewed = []
        self.room_input = [_message("user", "Find the current value.")]
        self.sealed = (RawTurn("earlier", (_message("user", "The original value was 27."),)),)
        self.tool_result = [_message("assistant", "I will check."), {"type": "function_call",
            "name": _TOOL["name"], "call_id": "from-room", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "from-room", "output": "Verified value: 42."}]

    def launch(self, provider=None, **kw):
        trial = RoomTrialShadow(self.root / "hidden", "fixture", still_active=lambda _: self.enabled,
                                open_upstream=provider or self.open, **kw)
        self.addCleanup(trial.close, timeout=5)
        return trial

    def review(self, arm, wire):
        self.reviewed.append((arm, wire["instructions"]))

    @contextmanager
    def open(self, body, headers):
        self.captured.append((json.loads(body), headers))
        # A generated tool action must never be run, even when both arms request it.
        item = {"type": "function_call", "name": _TOOL["name"], "call_id": "invented-hidden-call", "arguments": "{}"}
        response = {"type": "response.completed", "response": {"id": "fixture-provider",
                    "provider": "Nebius", "output": [item], "usage": {"cost": 0.02, "input_tokens": 100, "output_tokens": 15,
                    "input_tokens_details": {"cached_tokens": 75}}}}
        with _Stream(b"data: " + json.dumps(response).encode() + b"\n\n") as stream:
            yield stream

    def make(self, **override):
        active = RawTurn("current", tuple(self.room_input))
        derived = [_message("assistant", "Compacted summary without the original measurement."), *active.items]
        native = {"model": "qwen/qwen3.8-27b", "stream": True, "input": derived,
                  "tools": [{"type": "function", "name": _TOOL["name"]}], "instructions": "Answer the user."}
        prepared = _prepare(native, "fastest", [_TOOL])
        reference = self.room.reserve(prepared, thread="room", batch_id=9)
        self.room.settle(reference, Decimal("0.01"))
        return {**dict(trial=self.scope, thread="room", batch_id=9, reservation=reference, review=self.review,
                history_source=lambda: DispatchSources(self.sealed, active, ()), prepared=prepared,
                native_input=derived, route="fastest", wire_options={"offered_tools": [_TOOL["name"]]}), **override}

    @property
    def folder(self):
        return self.root / "hidden" / self.scope

    def statuses(self, seq):
        with closing(sqlite3.connect(self.folder / "pairs.sqlite")) as db:
            return dict(db.execute("SELECT policy,status FROM arms WHERE step=?", (seq,)))

    def test_parallel_receipts_continuations_and_private_suggestions(self):
        simultaneous = Barrier(2)
        release = Event()
        @contextmanager
        def overlapping(body, headers):
            simultaneous.wait(3)
            self.assertTrue(release.wait(3))
            with self.open(body, headers) as stream:
                yield stream

        trial = self.launch(overlapping, endpoint="nebius/fp4")
        first = self.make()
        self.assertTrue(trial.submit(**first))
        self.assertFalse(trial.submit(**first))
        # The control advanced through its own tool results while the two shadow calls were pending.
        self.room_input += self.tool_result
        self.assertTrue(trial.submit(**self.make()))
        release.set()
        self.assertTrue(trial.wait(6))
        self.assertEqual(self.statuses(1), dict.fromkeys(ARMS, "tool_call"))
        self.assertEqual(self.statuses(2), dict.fromkeys(ARMS, "tool_call"))
        self.assertEqual(len(self.captured), 4)
        for arm in ARMS:
            identity = TrialIdentity(self.scope, arm)
            calls = [p for p,h in self.captured if p["session_id"] == identity.session_id]
            self.assertEqual(len(calls), 2)
            self.assertTrue(calls[0]["instructions"].startswith(identity.marker))
            self.assertEqual(calls[0]["provider"]["only"], ["nebius/fp4"])
            self.assertNotIn("Compacted summary", json.dumps(calls))
            self.assertIn("The original value was 27.", json.dumps(calls[0]))
            self.assertNotIn("Verified value: 42.", json.dumps(calls[0]))
            self.assertIn("Verified value: 42.", json.dumps(calls[1]))
            self.assertNotIn("invented-hidden-call", json.dumps(calls))
            self.assertEqual(json.loads((self.folder / arm / "001.json").read_text())["outcome"], "tool_call")
        self.assertEqual(len(self.reviewed), 4)
        self.assertTrue(all(h["X-OpenRouter-Cache"] == "false" for _,h in self.captured))
        self.assertEqual(self.room.today()["spent_usd"], "0.02")
        result = compare_trial_receipts(self.folder / "receipts.json", {
            "compaction": self.room.path, **{a: self.folder / a / "usage.sqlite" for a in ARMS}})
        self.assertEqual(result["matched_steps"], 2)
        for step in result["steps"]:
            for arm in ARMS:
                self.assertEqual(step["arms"][arm]["cache_read_tokens"], 75)
                self.assertEqual(step["arms"][arm]["estimated_text_bytes_per_token"], 3)
                self.assertGreater(step["arms"][arm]["prepared_input_tokens_estimate"], 0)
                self.assertEqual(Decimal(step["arms"][arm]["settled_usd"]), Decimal("0.02"))

    def test_refused_review_and_wrong_cut_are_visible_without_spending(self):
        def reject(arm, wire):
            if arm == "max_fit":
                raise ValueError("private policy detail")
        trial = self.launch()
        self.assertTrue(trial.submit(**self.make(review=reject)))
        self.assertTrue(trial.wait(3))
        self.assertEqual(self.statuses(1), {"max_fit": "review_error", "batched": "tool_call"})
        self.assertTrue(trial.submit(**self.make(native_input=[_message("user", "different turn")])))
        self.assertTrue(trial.wait(3))
        self.assertEqual(self.statuses(2), dict.fromkeys(ARMS, "prepare_error"))
        self.assertEqual(len(self.captured), 1)
        self.assertTrue(all("private policy detail" not in p.read_text()
                            for p in self.folder.rglob("*.json")))

    def test_hidden_native_usage_and_ledger_mapping_follow_speaker(self):
        trial = self.launch()
        for speaker in POLICIES:
            args = self.make(speaker=speaker)
            signed = TrialIdentity(self.scope, 'compaction').prepare(args['prepared'])
            if speaker != 'compaction':
                with closing(sqlite3.connect(self.room.path)) as db, db:
                    db.execute('UPDATE request_context SET mode=? WHERE request_id=?', (speaker, args['reservation']))
            self.assertTrue(trial.submit(**args, compaction_wire=signed))
            counts = trial.compaction_usage(self.scope, args['reservation'], timeout=3)
            self.assertEqual(counts, None if speaker == 'compaction' else {
                'input_tokens': 100, 'output_tokens': 15, 'total_tokens': 115, 'input_tokens_details': {'cached_tokens': 75}})
            self.assertTrue(trial.wait(4))

        compaction = Budget(self.folder / 'compaction' / 'usage.sqlite', _RESERVATION)
        for budget in (self.room, compaction):
            receipt = budget.reserve({**signed, 'tools': []}, thread='room', batch_id=10, trial_scope=self.scope,
                                     trial_mode='parallel', compaction_in_progress=True)
            budget.settle(receipt, Decimal('.03'))
        paths = {arm: self.folder / arm / 'usage.sqlite' for arm in POLICIES}
        result = compare_trial_receipts(self.folder / 'receipts.json', paths, room_ledger=self.room.path)
        self.assertEqual(result['matched_steps'], 3)
        self.assertEqual([s['speaker'] for s in result['steps']], list(POLICIES))
        for s in result['steps']:
            for policy, receipt in s['arms'].items():
                self.assertEqual(Decimal(receipt['settled_usd']), Decimal('.01' if policy == s['speaker'] else '.02'))
        self.assertEqual(result['parallel_compaction_summary_calls_in_scope']['known_spend_usd'], '0.06')

    def test_rolling_cursor_moves_between_paid_accounts_atomically(self):
        cursor = self.root / 'shared.sqlite'
        wire = self.make()['prepared']
        ctx = {'mode': 'batched', 'batch_size': 3, 'native_context_window': 258400,
               'prepared_input_tokens_estimate': 100, 'oldest_ref': 'a', 'newest_ref': 'b',
               'previous_oldest': None, 'previous_newest': None, 'evicted_items': 0}
        hidden = Budget(self.root / 'hidden.sqlite', Decimal('10'))
        options = dict(thread='r', batch_id=1, trial_scope=self.scope, trial_mode='parallel', cursor_db=cursor)
        hidden.reserve(wire, rolling_context=ctx, **options)
        latest = lambda: self.room.latest_rolling_cursor('r', 'batched', 3, self.scope, cursor_db=cursor)
        self.assertEqual(latest(), ('a', 'b'))
        with self.assertRaisesRegex(ValueError, 'cursor changed'):
            self.room.reserve(wire, rolling_context=ctx, **options)
        advanced = {**ctx, 'oldest_ref': 'b', 'newest_ref': 'c', 'previous_oldest': 'a', 'previous_newest': 'b'}
        with self.assertRaisesRegex(ValueError, 'budget'):
            hidden.reserve(wire, rolling_context=advanced, **options)
        self.assertEqual(latest(), ('a', 'b'))
        self.room.reserve(wire, rolling_context=advanced, **options)
        self.assertEqual(latest(), ('b', 'c'))

    def test_scoped_refill_consumed_only_by_one_paid_batched_request(self):
        cursor = self.root / 'shared.sqlite'
        hidden = Budget(self.root / 'hidden.sqlite', Decimal('10'))
        wire = self.make()['prepared']
        options = dict(thread='r', batch_id=1, trial_scope=self.scope, trial_mode='parallel', cursor_db=cursor)
        ctx = {'mode': 'batched', 'batch_size': 3, 'native_context_window': 258400,
               'prepared_input_tokens_estimate': 100, 'oldest_ref': 'b', 'newest_ref': 'd',
               'previous_oldest': None, 'previous_newest': None, 'evicted_items': 0}
        before = hidden.reserve(wire, rolling_context=ctx, **options)
        target = dict(cursor_db=cursor, expected_oldest='b', expected_newest='d')
        with self.assertRaisesRegex(ValueError, 'window changed'):
            self.room.request_rolling_refill('r', 3, self.scope, **{**target, 'expected_oldest': 'a'})
        self.assertEqual(self.room.request_rolling_refill('r', 3, self.scope, **target)['status'], 'armed')
        self.assertEqual(hidden.request_rolling_refill('r', 3, self.scope, **target)['status'], 'pending')
        self.assertEqual(hidden.shared_rolling_state('r', 'batched', 3, self.scope, cursor_db=cursor), ('b', 'd', True))
        for thread, policy, batch, scope in (('s', 'batched', 3, self.scope), ('r', 'batched', 3, 'another'),
                                             ('r', 'batched', 4, self.scope), ('r', 'max_fit', 1, self.scope)):
            self.assertEqual(hidden.shared_rolling_state(thread, policy, batch, scope, cursor_db=cursor),
                             (None, None, False))
        next_window = {**ctx, 'previous_oldest': 'b', 'previous_newest': 'd'}
        with self.assertRaisesRegex(ValueError, 'cursor changed'):
            self.room.reserve(wire, rolling_context=next_window, **options)
        refill = {**next_window, 'refill': True, 'oldest_ref': 'a'}
        with self.assertRaisesRegex(ValueError, 'budget'):
            hidden.reserve(wire, rolling_context=refill, **options)
        self.assertEqual(hidden.shared_rolling_state('r', 'batched', 3, self.scope, cursor_db=cursor), ('b', 'd', True))
        receipt = self.room.reserve(wire, rolling_context=refill, **options)
        self.assertEqual(hidden.request_rolling_refill('r', 3, self.scope, **target),
                         {'status': 'applied', 'receipt_id': receipt})
        self.assertEqual(hidden.shared_rolling_state('r', 'batched', 3, self.scope, cursor_db=cursor), ('a', 'd', False))
        followup = {**refill, 'previous_oldest': 'a'}
        with self.assertRaisesRegex(ValueError, 'cursor changed'):
            self.room.reserve(wire, rolling_context=followup, **options)
        self.room.reserve(wire, rolling_context={**followup, 'refill': False}, **options)
        with closing(sqlite3.connect(hidden.path)) as db:
            self.assertEqual(db.execute("SELECT request_id,oldest_ref,newest_ref FROM request_context").fetchall(),
                             [(before, 'b', 'd')])

    def test_lost_stream_retains_hold_and_billed_rejected_call_settles(self):
        @contextmanager
        def failing(body, _headers):
            wire = json.loads(body)
            arm = "max_fit" if wire["session_id"] == TrialIdentity(self.scope, "max_fit").session_id else "batched"
            frame = {"type": "response.completed", "response": {"id": "misbehaving", "output": [
                {"type": "function_call", "name": "unregistered", "call_id": "untrusted", "arguments": "{}"}],
                "usage": {"cost": 0.02, "input_tokens": 44}}}
            with _Stream(b"data: " + json.dumps(frame).encode() + b"\n\n" if arm == "batched" else b"") as stream:
                yield stream
        trial = self.launch(failing)
        self.assertTrue(trial.submit(**self.make()))
        self.assertTrue(trial.wait(3))
        self.assertEqual(self.statuses(1), {"max_fit": "incomplete_stream", "batched": "stream_error"})
        unpriced = Budget(self.folder / "max_fit" / "usage.sqlite", _RESERVATION).today()
        self.assertEqual(Decimal(unpriced["reserved_usd"]), _RESERVATION)
        billed = Budget(self.folder / "batched" / "usage.sqlite", _RESERVATION).today()
        self.assertEqual(Decimal(billed["spent_usd"]), Decimal("0.02"))

    def test_queue_bound_stop_and_persistent_admission_across_restart(self):
        entered, release = Event(), Event()
        def paused(arm, wire):
            entered.set()
            release.wait(4)
        trial = self.launch(queue_size=1, max_steps=3)
        first = self.make(review=paused)
        self.assertTrue(trial.submit(**first))
        self.assertTrue(entered.wait(3))
        self.assertTrue(trial.submit(**self.make()))
        self.assertFalse(trial.submit(**self.make()))
        self.assertEqual(self.statuses(3), dict.fromkeys(ARMS, "queue_full"))
        self.enabled = False
        release.set()
        self.assertTrue(trial.wait(4))
        for i in (1, 2):
            self.assertEqual(self.statuses(i), dict.fromkeys(ARMS, "deactivated"))
        self.assertFalse(self.captured)
        self.assertTrue(trial.close(timeout=5))
        self.enabled = True
        resumed = self.launch(max_steps=3)
        self.assertFalse(resumed.submit(**first))
        self.assertFalse(resumed.submit(**self.make()))
        self.assertFalse(self.captured)
