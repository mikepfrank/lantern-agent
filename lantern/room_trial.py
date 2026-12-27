"""Wire an operator-selected room policy to the visible request and its optional observers."""

from dataclasses import dataclass
from functools import partial
import os

from . import concerns
from .budget import Budget, MODEL_CONTEXT_TOKENS
from .compaction_annotations import room_compaction_notices
from .luna import Luna
from .review_vendors import ReviewerVendors
from .rolling_catalog import CARRIER_EFFECTIVE_WINDOW
from .rolling_gateway import NativeTrialHistory, RollingArm, TurnHistory
from .rolling_notice import latest_batch_scroll
from .rolling_sizing import DEFAULT_BYTES_PER_TOKEN
from .rolling_turn_numbers import room_turn_numbers
from .room_trial_shadow import RoomTrialShadow
from .rolling_shadow import _RESERVATION
from .supervision import database, recent_messages, visible_context
from .transport import MAX_OUTPUT_TOKENS
from .trial_identity import TrialIdentity


@dataclass(frozen=True)
class TrialTurn:
    identity: TrialIdentity
    history: NativeTrialHistory
    rolling: RollingArm | None
    turn_numbers: dict


class RoomPolicyTrial:
    def __init__(self, state, store, key):
        self.root = state / "rolling-trials"
        self.store, self.key = store, key
        self.pool = None
        self.previous = None

    def still_parallel(self, scope):
        selected = self.store.context_trial()
        return selected.mode == "parallel" and selected.scope == scope

    def start_turn(self, selection, codex_home, persona, thread, ledger, batch_id=None, *, fresh=False):
        if self.pool and self.previous != selection and not self.pool.wait(600):
            raise RuntimeError("The preceding context comparison has not finished switching speakers.")
        self.previous = selection
        if selection is None or selection.mode == "off":
            return None
        endpoint = os.environ.get("LANTERN_TRIAL_PROVIDER") or None
        policy = selection.speaker
        identity = TrialIdentity(selection.scope, policy, endpoint)
        expected_window = CARRIER_EFFECTIVE_WINDOW if selection.mode in ("max_fit", "batched") else None
        if fresh:
            if not thread or not batch_id or expected_window is None:
                raise ValueError("Fresh native sessions require a pinned rolling room.")
            history = TurnHistory(codex_home, persona, self.store, thread, batch_id, expected_window=expected_window)
        else:
            history = NativeTrialHistory(codex_home, persona,
                                         notice_source=partial(room_compaction_notices, self.store.path),
                                         expected_window=expected_window)
        window = int(os.environ.get("LANTERN_TRIAL_WINDOW_TOKENS", "258400"))
        batch_size = int(os.environ.get("LANTERN_TRIAL_BATCH_SIZE", "4"))
        bytes_per_token = float(os.environ.get("LANTERN_TRIAL_BYTES_PER_TOKEN", DEFAULT_BYTES_PER_TOKEN))
        if not (MAX_OUTPUT_TOKENS < window <= MODEL_CONTEXT_TOKENS and 1 <= batch_size <= 256
                and 1 <= bytes_per_token <= 8):
            raise ValueError("Invalid context trial window, batch size or text sizing estimate.")
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        (self.root / selection.scope).mkdir(mode=0o700, exist_ok=True)
        numbers = (room_turn_numbers(self.root.parent, ledger.path, thread)
                   if policy != "compaction" or selection.mode == "parallel" else {})
        if selection.mode == "parallel" and self.pool is None:
            self.pool = RoomTrialShadow(self.root, self.key, still_active=self.still_parallel,
                window_tokens=window, batch_size=batch_size, bytes_per_token=bytes_per_token,
                max_steps=int(os.environ.get("LANTERN_TRIAL_SHADOW_STEPS", "32")), endpoint=endpoint,
                room_usage=ledger.path)
        rolling = None
        if policy in ("max_fit", "batched"):
            size = batch_size if policy == "batched" else 1
            oldest, newest, refill = ledger.shared_rolling_state(thread, policy, size, selection.scope,
                                                                 cursor_db=self.cursor_db(selection))
            rolling = RollingArm(history_source=history, mode=policy, window_tokens=window,
                batch_size=size, previous_oldest=oldest, previous_newest=newest,
                bytes_per_token=bytes_per_token, refill=refill, room_turn=batch_id, turn_numbers=numbers,
                last_scroll=(latest_batch_scroll(ledger.path, self.cursor_db(selection), thread, size, selection.scope)
                             if policy == "batched" else None))
        return TrialTurn(identity, history, rolling, numbers)

    def cursor_db(self, selection):
        return self.root / selection.scope / "rolling-cursors.sqlite"

    def review_hidden(self, selection, control, batch_id, context, review_limit, arm, wire):
        with database(control.path) as db:
            standing = concerns.list_open(db, control.thread)
        vendors = ReviewerVendors(self.root / selection.scope / arm, review_limit)
        call = partial(vendors.call, thread_id=control.thread, batch_id=batch_id)
        screen = Luna(call, operator_context=context)
        context_view = visible_context(wire)
        packet = {"kind": "context", "context": context_view, "room_standing_rulings": standing}
        facts = control.context_review_facts(standing, recent_messages(context_view), context_view)
        if facts:
            packet["host_facts"] = facts
        decision = screen.screen(packet)
        if decision.get("escalate") is not False:
            raise ValueError("Hidden context requires adjudication. This comparison was skipped.")

    def compare(self, selection, trial, control, batch_id, review, *, visible_policy, **sample):
        admitted = self.pool.submit(trial=selection.scope, thread=control.thread, batch_id=batch_id,
                                    history_source=trial.history, turn_numbers=trial.turn_numbers,
                                    review=review, speaker=visible_policy, **sample)
        if admitted and visible_policy != "compaction":
            return partial(self.pool.compaction_usage, selection.scope, sample["reservation"], timeout=30)
        return None

    def compaction_hooks(self, selection, trial, control, batch_id, native_windows, review):
        # Native Codex maintains a checkpoint of the canonical conversation throughout
        # parallel mode. A summary generated while a rolling policy speaks is billed
        # to the compaction observer; its text is excluded from rolling projections.
        folder = self.root / selection.scope / "compaction"
        ledger = Budget(folder / "usage.sqlite", _RESERVATION)
        def reserve(wire):
            return ledger.reserve(wire, thread=control.thread, batch_id=batch_id, trigger="room_parallel",
                                  trial_scope=selection.scope, trial_mode="parallel", compaction_in_progress=True,
                                  native_context_window=native_windows.get(control.thread))
        return {"identity": TrialIdentity(selection.scope, "compaction", trial.identity.endpoint),
                "reserve": reserve, "settle": ledger.settle, "finish": ledger.finish,
                "observe": partial(review, "compaction")}

    def close(self):
        if self.pool is not None:
            self.pool.close()
