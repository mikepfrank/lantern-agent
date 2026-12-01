"""Publish the visible speaker's rolling window to the private room."""

from contextlib import closing
from pathlib import Path
import sqlite3


SCHEMA = """
CREATE TABLE IF NOT EXISTS room_context_boundary (
    id INTEGER PRIMARY KEY CHECK(id=1), thread TEXT NOT NULL, request_id TEXT,
    turn INTEGER, record INTEGER,
    CHECK ((turn IS NULL) = (record IS NULL)), CHECK (turn > 0 AND record > 0));
"""


def record_boundary(db, *, thread, turn, record, request_id=None):
    """Update the display in the admitting transaction with chat.sqlite attached as room_chat."""
    if type(turn) is not int or turn <= 0 or type(record) is not int or record <= 0:
        turn = record = None
    db.execute("""INSERT INTO room_chat.room_context_boundary(id,thread,request_id,turn,record)
        SELECT 1,thread_id,?,?,? FROM room_chat.room WHERE id=1 AND thread_id=?
        ON CONFLICT(id) DO UPDATE SET thread=excluded.thread,request_id=excluded.request_id,
            turn=excluded.turn,record=excluded.record""", (request_id, turn, record, thread))


def read_boundary(chat_path):
    """Anchor the separator to the first opening input, including a scheduled Service wake."""
    with closing(sqlite3.connect(Path(chat_path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("""SELECT b.turn,b.record,
                (SELECT MIN(i.event_id) FROM inbox i WHERE i.batch_id=b.turn AND i.steered=0)
            FROM room_context_boundary b JOIN room r ON r.id=b.id AND r.thread_id=b.thread
            WHERE b.id=1 AND b.turn IS NOT NULL""").fetchone()
    return dict(zip(("turn", "record", "event_id"), row)) if row and row[2] is not None else None


def _last_admission(db, thread):
    return db.execute("""SELECT d.id,c.mode,c.oldest_ref FROM room_usage.request_details d
        LEFT JOIN room_usage.request_context c ON c.request_id=d.id
        WHERE d.thread=? AND d.batch_id>0 ORDER BY d.rowid DESC LIMIT 1""", (thread,)).fetchone()


def restore_boundary(state):
    """At worker startup, project the latest visible admission if it predates publication."""
    from .rolling_turn_numbers import room_turn_numbers

    usage = state / "usage.sqlite"
    if not usage.is_file():
        return
    with closing(sqlite3.connect(":memory:", uri=True)) as db:
        db.execute("ATTACH DATABASE ? AS room_chat", (str(state / "chat.sqlite"),))
        db.execute("ATTACH DATABASE ? AS room_usage", (usage.resolve().as_uri() + "?mode=ro",))
        thread = db.execute("SELECT thread_id FROM room_chat.room WHERE id=1").fetchone()[0]
        if not thread:
            return
        last = _last_admission(db, thread)
        previous = db.execute("SELECT request_id FROM room_chat.room_context_boundary WHERE id=1 AND thread=?",
                              (thread,)).fetchone()
        if last is None or (previous and previous[0] == last[0]):
            return
        request_id, mode, ref = last
        turn = record = None
        if mode in ("max_fit", "batched") and isinstance(ref, str):
            native, _, ordinal = ref.rpartition("/")
            if native and ordinal.isascii() and ordinal.isdecimal() and len(ordinal) <= 18:
                record = int(ordinal)
                turn = room_turn_numbers(state, usage, thread).get(native)
        # The history lookup uses separate connections. Verify the admission
        # is still current before publishing the recovered marker.
        with db:
            db.execute("BEGIN")
            if _last_admission(db, thread) == last:
                record_boundary(db, thread=thread, turn=turn, record=record, request_id=request_id)
