"""Bind physical Codex sessions to one durable room without changing its identity."""

from contextlib import closing, contextmanager
import sqlite3
from uuid import UUID


SCHEMA = """
CREATE TABLE IF NOT EXISTS room_native_archive (
    id INTEGER PRIMARY KEY CHECK(id=1), room_thread TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS room_native_turns (
    batch_id INTEGER PRIMARY KEY REFERENCES batches(id),
    room_thread TEXT NOT NULL, native_thread TEXT NOT NULL UNIQUE,
    native_turn TEXT UNIQUE, excluded INTEGER NOT NULL DEFAULT 0 CHECK(excluded IN (0,1)),
    CHECK(room_thread<>native_thread));
"""
PINNED = ("max_fit", "batched")


def _uuid(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError("Invalid native identity.")
    return value


def _has_manifest(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='room_native_turns'").fetchone()


def segmented(db):
    if not _has_manifest(db):
        return False
    binding = db.execute("SELECT room_thread FROM room_native_archive WHERE id=1").fetchone()
    if binding:
        if db.execute("SELECT thread_id FROM room WHERE id=1").fetchone()[0] != binding[0]:
            raise ValueError("Cannot rebind the archived room.")
        return True
    return bool(db.execute("SELECT 1 FROM room_native_turns LIMIT 1").fetchone())


def seal_room(store, room):
    """Freeze the successfully validated root before processing queued mode changes."""
    with store._connect(write=True) as db:
        if not room or db.execute("SELECT thread_id FROM room WHERE id=1").fetchone()[0] != room:
            raise ValueError("The room changed during archive preparation.")
        if not segmented(db):
            db.execute("INSERT INTO room_native_archive VALUES(1,?)", (room,))


def _reader(home):
    return sqlite3.connect((home.parent / "chat.sqlite").resolve().as_uri() + "?mode=ro", uri=True, timeout=10)


def history_segments(codex_home, room, *, after_batch=0):
    """Ordered, authenticated starts. An unstarted child contains no room input.

    Failed and interrupted turns retain their original evidence. Only a first
    reservation rejected before dispatch may be excluded when its inbox rows
    have been returned to the queue.
    """
    if not (codex_home.parent / "chat.sqlite").is_file():
        return ()
    with closing(_reader(codex_home)) as db:
        db.execute("BEGIN")
        if not segmented(db):
            return ()
        if db.execute("SELECT thread_id FROM room WHERE id=1").fetchone() != (room,):
            raise ValueError("The native archive belongs to another room.")
        rows = db.execute("""SELECT batch_id,room_thread,native_thread,native_turn
            FROM room_native_turns WHERE batch_id>? AND native_turn IS NOT NULL AND excluded=0
            ORDER BY batch_id""", (after_batch,))
        result = []
        for batch, logical, child, turn in rows:
            if logical != room or child == room:
                raise ValueError("Invalid native room mapping.")
            result.append((batch, _uuid(child), _uuid(turn)))
        return tuple(result)


def protect_resume(codex_home, thread):
    """A standalone CLI call must never append to a room archive segment."""
    if not thread or not (codex_home.parent / "chat.sqlite").is_file():
        return
    with closing(_reader(codex_home)) as db:
        if not segmented(db):
            return
        try:
            thread = str(UUID(thread))
        except ValueError:
            pass
        if db.execute("""SELECT 1 FROM room WHERE thread_id=? UNION ALL
                SELECT 1 FROM room_native_turns WHERE native_thread=? LIMIT 1""", (thread, thread)).fetchone():
            raise ValueError("This thread is part of the segmented room archive. Use the room inbox.")


@contextmanager
def _binding(store, room, batch, child):
    _uuid(child)
    try:
        with store._connect(write=True) as db:
            store._active(db, batch)
            if not room or db.execute("SELECT thread_id FROM room WHERE id=1").fetchone()[0] != room or room == child:
                raise ValueError("Invalid logical room binding.")
            yield db
    except sqlite3.Error as exc:
        raise ValueError("Could not bind a unique native session to this room turn.") from exc


def register(store, room, batch, child):
    """Bind before turn/start. Do not use the child for permissions or budgets."""
    with _binding(store, room, batch, child) as db:
        if db.execute("SELECT 1 FROM room_native_turns WHERE batch_id>=?", (batch,)).fetchone():
            raise ValueError("A native session is already registered for this or a later turn.")
        db.execute("INSERT INTO room_native_turns(batch_id,room_thread,native_thread) VALUES(?,?,?)",
                   (batch, room, child))


def started(store, room, batch, child, turn):
    """Only signal readiness to the HTTP handler after the mapping commits."""
    _uuid(turn)
    with _binding(store, room, batch, child) as db:
        if db.execute("""UPDATE room_native_turns SET native_turn=? WHERE batch_id=?
                AND room_thread=? AND native_thread=? AND (native_turn IS NULL OR native_turn=?)""",
                (turn, batch, room, child, turn)).rowcount != 1:
            raise ValueError("Native start does not match the registered room turn.")


def uses_segments(store, room, batch, selection, enabled):
    """After startup validation or the first binding, the old root is archival."""
    if store is None or batch is None or not room:
        return False
    with store._connect() as db:
        existing = segmented(db)
    if not selection or selection.mode not in PINNED or selection.speaker != selection.mode:
        if existing:
            raise ValueError("Cannot resume a stale native session after a segmented rolling turn.")
        return False
    return existing or enabled
