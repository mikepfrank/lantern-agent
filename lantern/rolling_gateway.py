"""Admission state for a single isolated rolling comparison arm."""

import json
from threading import Event, Lock

from .attachments import MAX_IMAGE_BASE64, MAX_TURN_IMAGES
from .rolling_history import DispatchSources
from .rolling_sizing import DEFAULT_BYTES_PER_TOKEN
from .rolling_window import RollingToolFreeError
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
