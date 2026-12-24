"""Private, local-only recall index. Originals stay in their existing stores."""

from collections import Counter
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import math
import os
from pathlib import Path
import sqlite3
import struct

from . import recall_threads
from .history_encoder_client import SocketEncoder
from .history_vectors import SemanticUnavailable, _encode, _local_model


def now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@contextmanager
def read_only(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        yield db


def bound_thread(state):
    with read_only(Path(state) / "chat.sqlite") as chat:
        row = chat.execute("SELECT thread_id FROM room WHERE id=1").fetchone()
    if not row or not row[0]:
        raise ValueError("Recall requires a bound private room.")
    return row[0]


@contextmanager
def _private(state, thread, filename):
    if bound_thread(state) != thread:
        raise ValueError("The room changed during recall.")
    directory = Path(state) / "recall"
    directory.mkdir(mode=0o700, exist_ok=True)
    path = directory / filename
    if directory.is_symlink() or path.is_symlink():
        raise ValueError("Recall requires a private directory and database.")
    try:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except FileExistsError:
        if not path.is_file() or path.is_symlink() or path.stat().st_nlink > 1:
            raise ValueError("Recall requires a private regular database file.")
    if os.name == "posix" and (directory.stat().st_mode | path.stat().st_mode) & 0o077:
        raise ValueError("The recall directory and database must be private to the operator account.")
    with closing(sqlite3.connect(path, timeout=3)) as db:
        db.row_factory = sqlite3.Row
        yield db


@contextmanager
def database(state, thread):
    with _private(state, thread, "pilot-v1.sqlite") as db:
        with db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS vectors(
                    thread TEXT, model TEXT, digest TEXT, data BLOB NOT NULL,
                    PRIMARY KEY(thread,model,digest)) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS indexed(
                    thread TEXT,ref TEXT,kind TEXT,at TEXT,turn INTEGER,offset INTEGER,digest TEXT);
                CREATE INDEX IF NOT EXISTS recall_ref ON indexed(thread,ref);
                CREATE TABLE IF NOT EXISTS trials(
                    id INTEGER PRIMARY KEY,thread TEXT NOT NULL,started_at TEXT NOT NULL,
                    first_turn INTEGER NOT NULL,turn_limit INTEGER NOT NULL,until_at TEXT NOT NULL,
                    stopped_at TEXT);
                CREATE TABLE IF NOT EXISTS observations(
                    trial INTEGER,turn INTEGER,receipt TEXT NOT NULL,PRIMARY KEY(trial,turn));
                CREATE TABLE IF NOT EXISTS plan_sources(
                    thread TEXT,topic TEXT,revision INTEGER,ref TEXT,digest TEXT,
                    PRIMARY KEY(thread,topic,revision)) WITHOUT ROWID;
            """)
            recall_threads.setup(db)
        yield db


def encoder():
    # Never enroll the implicit queries in a hosted history comparison.
    socket = os.environ.get("LANTERN_HISTORY_EMBEDDING_SOCKET")
    return SocketEncoder(socket) if socket else _local_model()


def _vector_text(passage):
    # Opaque handles and repository IDs use exact retrieval. X bodies are never supplied.
    return passage["text"] if passage["kind"] in ("mark", "report", "question", "page") else None


def _unit(data):
    if not isinstance(data, bytes) or not 4 <= len(data) <= 8192*4 or len(data) % 4:
        return None
    values = struct.unpack(f"<{len(data)//4}f", data)
    return values if math.isclose(math.hypot(*values), 1., abs_tol=1e-5) else None


def _fill(db, thread, model, texts):
    identity = model.identity
    cached = {key for key, data in db.execute("SELECT digest,data FROM vectors WHERE thread=? AND model=?",
                                             (thread, identity)) if key in texts and _unit(data)}
    pending = [key for key in texts if key not in cached]
    for start in range(0, len(pending), 16):
        keys = pending[start:start + 16]
        embeddings = _encode(model, [texts[k] for k in keys])
        # Commit per small batch. No chat/usage read transaction or write lock during inference.
        with db:
            db.executemany("INSERT OR REPLACE INTO vectors VALUES(?,?,?,?)",
                           ((thread, identity, key, struct.pack(f"<{len(vector)}f", *vector))
                            for key, vector in zip(keys, embeddings, strict=True)))
    return len(pending)


def prepare(db, thread, rows, *, publish=False, lexical=False, model=None):
    """The replay caller supplies only records eligible at the historical cutoff.

    Only a current, complete snapshot can replace the full manifest. The manifest and cache
    cannot introduce candidates, including when replaying older turns after a full backfill.
    """
    stats = {"passages": len(rows), "kinds": dict(Counter(p["kind"] for p in rows)),
             "mode": "lexical", "new_vectors": 0}
    if not lexical:
        try:
            model = model or encoder()
            texts = {digest(s): s for p in rows if (s := _vector_text(p))}
            count = _fill(db, thread, model, texts)
            stats.update(mode="local", new_vectors=count, unique_vectors=len(texts))
        except SemanticUnavailable:
            stats["mode"] = "lexical_fallback"
            model = None
    if publish:
        with db:
            db.execute("DELETE FROM indexed WHERE thread=?", (thread,))
            db.executemany("INSERT INTO indexed VALUES(?,?,?,?,?,?,?)",
                           ((thread, p["ref"], p["kind"], p["at"], p.get("turn"), p.get("offset"),
                             digest(p["text"])) for p in rows))
            db.execute("""DELETE FROM vectors WHERE thread=? AND digest NOT IN
                       (SELECT digest FROM indexed WHERE thread=?)""", (thread, thread))
    return stats, None if lexical else model


def similarities(db, thread, model, query, rows):
    """Score eligible passages against a local query without retaining the query."""
    if not model or not query.strip():
        return rows
    target, = _encode(model, [query])
    wanted = {digest(text) for p in rows if (text := _vector_text(p))}
    scores = {}
    for key, data in db.execute("SELECT digest,data FROM vectors WHERE thread=? AND model=?",
                                (thread, model.identity)):
        if key in wanted and (vector := _unit(data)) and len(vector) == len(target):
            value = math.fsum(a*b for a, b in zip(target, vector))
            if math.isfinite(value):
                scores[key] = max(-1.0, min(1.0, value))
    return [dict(p, similarity=scores[key]) if (text := _vector_text(p)) and (key := digest(text)) in scores
            else p for p in rows]
