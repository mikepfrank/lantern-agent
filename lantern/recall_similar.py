"""Optional live cosine retrieval over the silent pilot's local vector cache."""

from collections import deque
import math
from operator import mul
import os
from pathlib import Path
import sqlite3
from time import monotonic

from .history_encoder_client import SocketEncoder, _DIMENSIONS
from .history_vectors import _encode
from .recall_index import digest, read_only, _unit
from .recall_sources import sensitive


_BUDGET = .4
_MAX_ROWS = 4096
_LIMIT = 12


def _cached(path, thread, model, keys, deadline):
    """Read only exact matches for current, eligible text. Never fill a missing vector."""
    vectors = {}
    with read_only(path) as db:
        db.execute("PRAGMA busy_timeout=0")
        db.set_progress_handler(lambda: int(monotonic() >= deadline), 1000)
        for start in range(0, len(keys), 256):
            batch = keys[start:start + 256]
            binds = ",".join("?" for _ in batch)
            vectors.update(db.execute(f"""SELECT digest,data FROM vectors WHERE thread=? AND model=?
                AND length(data)=? AND digest IN ({binds})""", (thread, model, _DIMENSIONS * 4, *batch)))
    return vectors


def _score(state, thread, query, rows, deadline):
    socket = os.environ.get("LANTERN_HISTORY_EMBEDDING_SOCKET")
    if not socket:
        raise ValueError("No local encoder socket.")
    if not thread or not isinstance(query, str) or len(query) > 2048 or not query.strip() or sensitive(query):
        return []
    # The caller has already excluded private turns and restricted cues. Bound
    # memory even on long-running rooms, keeping the latest eligible passages.
    reports = deque((r for r in rows if r["kind"] in ("report", "mark")
                     and r["author"] == r["source"] == "lantern"), maxlen=_MAX_ROWS)
    if not reports or monotonic() >= deadline:
        return []
    path = state / "recall" / "pilot-v1.sqlite"
    if (path.parent.is_symlink() or path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1
            or os.name == "posix" and (path.parent.stat().st_mode | path.stat().st_mode) & 0o077):
        raise ValueError("Private recall cache unavailable.")
    with read_only(state / "chat.sqlite") as chat:
        chat.execute("PRAGMA busy_timeout=0")
        if not chat.execute("SELECT 1 FROM room WHERE id=1 AND thread_id=?", (thread,)).fetchone():
            return []
    model = SocketEncoder(socket, deadline=deadline)
    keyed = [(digest(row["text"]), row) for row in reports]
    vectors = _cached(path, thread, model.identity, list(dict.fromkeys(k for k, _ in keyed)), deadline)
    if not vectors or monotonic() >= deadline:
        return []
    # Never hold the database open across inference. Only the cue goes to
    # the Unix socket, outside both the hosted pilot and the history tools.
    target, = _encode(model, [query], dimensions=_DIMENSIONS)
    scores = {}
    for key, data in vectors.items():
        if monotonic() >= deadline:
            return []
        if vector := _unit(data):
            score = math.fsum(map(mul, target, vector))
            scores[key] = max(-1., min(1., score))
    ranked = sorted(((scores[k], row) for k, row in reversed(keyed) if k in scores),
                    key=lambda pair: pair[0], reverse=True)
    return [dict(row, similarity=score) for score, row in ranked[:_LIMIT] if not sensitive(row["text"])]


def candidates(state, thread, query, rows, *, deadline=None, diagnostics=None):
    """Rank a verified snapshot. A cache miss or stalled encoder leaves exact retrieval intact."""
    stop = monotonic() + _BUDGET
    if deadline is not None:
        stop = min(stop, deadline)
    try:
        result = _score(Path(state), thread, query, rows, stop) if monotonic() < stop else []
        status = "vector_scored" if result else "vector_empty"
    except (OSError, sqlite3.Error, ValueError, OverflowError):
        result, status = [], "vector_offline"
    if monotonic() >= stop:
        result, status = [], "vector_deadline"
    if diagnostics is not None:
        diagnostics.add(status)
    return result
