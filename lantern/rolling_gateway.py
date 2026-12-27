"""Admission state for a single isolated rolling comparison arm."""

import json
import sqlite3
from threading import Event, Lock

from .attachments import MAX_IMAGE_BASE64, MAX_TURN_IMAGES
from .rolling_history import DispatchSources
from .rolling_sizing import DEFAULT_BYTES_PER_TOKEN
from .rolling_window import RollingArchiveError, RollingNativeWindowError, RollingToolFreeError
from .transport import MAX_REQUEST_BYTES, ProtocolError


class NativeTrialHistory:
    """Bind one trial turn to the thread and turn IDs reported by its own app-server."""

    def __init__(self, codex_home, persona, notice_source=None, *, expected_window=None):
        self.home = codex_home
        self.persona = persona
        self.notice_source = notice_source
        self.expected_window = expected_window
        self._bound = Event()
        self._identity = None

    def on_turn_started(self, thread, turn):
        if self._identity is not None and self._identity != (thread, turn):
            raise ValueError("Create a fresh native history binding for each trial turn.")
        self._identity = (thread, turn)
        self._bound.set()

    def __call__(self):
        from .rolling_history import read_dispatch_sources
        from .thread_upgrade import _room_rollout

        # The RPC reader and the loopback HTTP handler run on different threads.
        if not self._bound.wait(timeout=5):
            raise ProtocolError("The trial has no authenticated native turn ID.")
        thread, turn = self._identity
        notices = self.notice_source(thread) if self.notice_source is not None else ()
        return read_dispatch_sources(_room_rollout(self.home, thread), thread, turn,
                                     persona=self.persona, notices=notices, expected_window=self.expected_window)


class TurnHistory(NativeTrialHistory):
    """Read only the active child from Codex. History belongs to its room."""

    def __init__(self, home, persona, store, room, batch, *, expected_window):
        super().__init__(home, persona, expected_window=expected_window)
        self.store, self.room, self.batch = store, room, batch

    def on_turn_started(self, thread, turn):
        from .turn_threads import started
        started(self.store, self.room, self.batch, thread, turn)
        super().on_turn_started(thread, turn)

    def for_rolling(self, native_input, arm):
        try:
            return self._verified_sources(native_input, arm)
        except RollingNativeWindowError:
            raise
        except (ValueError, OSError, sqlite3.Error, TypeError, KeyError, StopIteration) as exc:
            raise RollingArchiveError("Rolling history validation failed. Check the native session logs "
                                      "and their room bindings before resuming.") from exc

    def _verified_sources(self, native_input, arm):
        from .compaction_annotations import room_compaction_notices
        from .rolling_history import without_environment
        from .rolling_request import _host_item, _wire_item
        from .turn_index import indexed_prior
        from .rolling_window import RollingWindowError

        live = self()
        # Authenticate the whole exchange *before* projecting Codex's initial
        # environment item away. Keep the independent scaffold check below.
        raw = [_wire_item(i) for i in native_input if not _host_item(i)]
        if live.sealed or raw != [_wire_item(i) for i in live.current.model_items()]:
            raise RollingWindowError("The new native thread must contain only the authenticated current turn.")
        current = without_environment(live.current)
        if len(current.items) != len(live.current.items):
            native_input = list(native_input)
            del native_input[next(i for i, item in enumerate(native_input) if not _host_item(item))]
        prior = indexed_prior(self.home, self.room, before_batch=self.batch, current=current,
                              notices=room_compaction_notices(self.store.path, self.room),
                              window_tokens=arm.window_tokens, previous_oldest=arm.cursor[0],
                              previous_newest=arm.cursor[1], last_scroll=arm.last_scroll,
                              image_tokens=arm.image_tokens, bytes_per_token=arm.bytes_per_token)
        return DispatchSources(prior, current, live.trusted_scaffold), native_input


class RollingArm:
    def __init__(self, *, history_source, mode, window_tokens, batch_size=1, image_tokens=2048,
                 trusted_scaffold=(), previous_oldest=None, previous_newest=None, text_token_count=None,
                 bytes_per_token=DEFAULT_BYTES_PER_TOKEN, refill=False, room_turn=None,
                 turn_numbers=None, last_scroll=None):
        self.history_source = history_source
        self.mode = mode
        self.window_tokens = window_tokens
        self.batch_size = batch_size
        self.image_tokens = image_tokens
        self.trusted_scaffold = tuple(trusted_scaffold)
        self.text_token_count = text_token_count
        self.bytes_per_token = bytes_per_token
        self.cursor = (previous_oldest, previous_newest)
        self.refill = refill
        self.room_turn = room_turn
        self.turn_numbers = turn_numbers
        self.last_scroll = last_scroll
        self.recall = None
        self._lock = Lock()

    def admit(self, prepared, native_input, *, reserve, **wire_options):
        from .rolling_request import prepare_rolling_request

        if not prepared["tools"]:
            raise RollingToolFreeError("Rolling context blocked an unexpected tool-free request from Codex. "
                                       "Check the native compaction settings.")
        with self._lock:
            if isinstance(self.history_source, TurnHistory):
                snapshot, native_input = self.history_source.for_rolling(native_input, self)
            else:
                snapshot = self.history_source()
            if isinstance(snapshot, DispatchSources):
                sealed, current, scaffold = snapshot.sealed, snapshot.current, snapshot.trusted_scaffold
            else:
                sealed, current = snapshot
                scaffold = self.trusted_scaffold
            oldest, newest = self.cursor
            wire, selection = prepare_rolling_request(
                prepared, native_input, sealed, current, mode=self.mode, window_tokens=self.window_tokens,
                batch_size=self.batch_size, image_tokens=self.image_tokens, trusted_scaffold=scaffold,
                previous_oldest=oldest, previous_newest=newest, text_token_count=self.text_token_count,
                bytes_per_token=self.bytes_per_token, refill=self.refill, room_turn=self.room_turn,
                turn_numbers=self.turn_numbers, last_scroll=self.last_scroll, **wire_options)
            body = json.dumps(wire, allow_nan=False, separators=(",", ":")).encode()
            # The usual inbound cap covers short authenticated image references.
            # Preparing the wire body can expand up to four of them into PNGs.
            byte_limit = MAX_REQUEST_BYTES + MAX_TURN_IMAGES * MAX_IMAGE_BASE64
            if len(body) > byte_limit:
                raise ProtocolError("The prepared rolling request exceeds the gateway byte limit.")
            phase = None
            if self.recall is not None:
                original = wire
                phase = "encounter" if self.recall.attempted else "opening"
                wire, body, selection = self.recall.prepare(self, current, wire, body, selection, byte_limit)
                if wire is original:
                    phase = None
            next_cursor = (selection["oldest_ref"], selection["newest_ref"])
            selection = {**selection, "previous_oldest": oldest, "previous_newest": newest, "refill": self.refill}
            reservation = reserve(wire, rolling_context=selection)
            if phase:
                self.recall.reserved(reservation, phase)
            self.cursor = next_cursor
            if selection.get("batch_scroll"):
                self.last_scroll = selection["batch_scroll"]
            self.refill = False
            return wire, body, reservation
