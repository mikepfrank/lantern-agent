"""One optional, worker-owned report matrix. No separate live trial or budget."""

from pathlib import Path
import sys
from threading import RLock, Thread
from time import monotonic

from . import recall_catalog, recall_index, recall_large, recall_meter, recall_semantic
from .history_vectors import SemanticUnavailable
from .recall_matrix import Matrix


_RECONCILE_TURNS = 64


class ResidentIndex:
    def __init__(self, state):
        self.state = Path(state)
        self._lock = RLock()
        self._job = None
        self._reset()

    def _reset(self):
        self._matrix = None
        self._thread = self._epoch = self._reconciled = None

    @property
    def backend(self):
        return self._matrix.backend

    def prepare(self, thread, turn, oldest, deadline):
        """Only a successful refresh may issue a ranker for this turn."""
        if not self._lock.acquire(timeout=max(0., deadline - monotonic())):
            raise SemanticUnavailable("Recall cache is still refreshing.")
        try:
            self._epoch = None
            if not recall_meter.enabled(self.state, thread):
                raise SemanticUnavailable("No active hosted trial.")
            check = (self._reconciled is None or self._thread != thread or turn < self._reconciled
                     or turn - self._reconciled >= _RECONCILE_TURNS)
            rows = recall_catalog.refresh(self.state, thread, turn, oldest, reconcile=check)
            if check:
                if rows != recall_semantic._snapshot(self.state, thread, turn, oldest):
                    raise SemanticUnavailable("Report catalogue differs from the original history.")
                self._matrix = Matrix()
                self._thread, self._reconciled = thread, turn
            self._matrix.retain(r["text"] for r in rows)
            encoder = recall_large.LargeEncoder(self.state, thread, purpose="index", deadline=deadline)
            added, _ = recall_semantic._vectors(self.state, thread, rows, encoder, resident=self._matrix)
            self._matrix.update(added)
            epoch = self._epoch = object()
        except Exception:
            self._reset()
            raise
        finally:
            self._lock.release()

        def rank(eligible, target):
            # A timed-out request can outlive its turn. Never use a newer
            # snapshot for that request, even if the room is still the same.
            with self._lock:
                if self._epoch is not epoch:
                    raise SemanticUnavailable("The recall snapshot expired.")
                return self._matrix.rank(eligible, target)
        return rows, rank

    def idle(self):
        # The gateway can stop waiting before a foreground refresh exits.
        if self._job is not None and self._job.is_alive():
            return False
        if not self._lock.acquire(blocking=False):
            return False
        self._lock.release()
        return True

    def schedule(self, store):
        """Called by the queue owner once at the start of an idle interval."""
        if not self.idle():
            return
        self._job = Thread(target=self._warm, args=(store,), name="recall-index", daemon=True)
        try:
            self._job.start()
        except RuntimeError:
            self._job = None  # Foreground refresh remains available.

    def _warm(self, store):
        # A prompt can arrive before this thread even starts. Check queue
        # state inside the same lock as prepare so an idle refresh can never
        # displace an active turn's ranker.
        if not self._lock.acquire(blocking=False):
            return
        try:
            with recall_index.read_only(self.state / "chat.sqlite") as db:
                room = db.execute("""SELECT thread_id, (SELECT coalesce(max(id),0)+1 FROM batches)
                    FROM room WHERE id=1 AND NOT EXISTS (SELECT 1 FROM batches WHERE status='active')
                    AND NOT EXISTS (SELECT 1 FROM inbox WHERE batch_id IS NULL)""").fetchone()
            if room is None:
                return
            thread, turn = room
            if (not thread or store.context_trial().mode not in ("max_fit", "batched")
                    or not recall_meter.enabled(self.state, thread)):
                self._reset()
                return
            self.prepare(thread, turn, turn, monotonic() + 10.)
        except Exception as exc:
            # This is optional. Keep details of reports and failures out of logs.
            print(f"Recall warm-up unavailable ({type(exc).__name__}).", file=sys.stderr, flush=True)
        finally:
            self._lock.release()
