"""Find the last admitted batch scroll when a room changes speakers or restarts."""

from contextlib import ExitStack, closing
from pathlib import Path
import sqlite3


_ADMISSIONS = """FROM request_details d JOIN request_context c ON c.request_id=d.id
    WHERE d.thread=? AND c.trial_scope=? AND c.mode='batched' AND c.batch_size=?"""


def _read_only(path):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True))


def latest_batch_scroll(room_usage, cursor_db, thread, batch_size, scope):
    """Return the latest forward batch scroll across the speaker and observer ledgers.

    Each numbered room turn assigns the policy to exactly one ledger. Turn
    number orders admissions across the two ledgers and rowid orders them
    within a turn. Provider completion can happen much later.
    """
    cursor_db = Path(cursor_db)
    key = (thread, scope, batch_size)
    # Release the shared cursor database before opening a usage ledger.
    # A concurrent admission acquires both in the opposite order.
    legacy_id = ""
    if cursor_db.is_file():
        with _read_only(cursor_db) as cursor:
            if cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='refills'").fetchone():
                row = cursor.execute("""SELECT receipt_id FROM refills
                    WHERE thread=? AND scope=? AND policy='batched' AND batch=?""", key).fetchone()
                if row and row[0]:
                    legacy_id = row[0]

    with ExitStack() as stack:
        ledgers = []
        latest = None
        for path in (Path(room_usage), cursor_db.parent / "batched" / "usage.sqlite"):
            if not path.is_file():
                continue
            db = stack.enter_context(_read_only(path))
            db.execute("BEGIN")
            columns = {row[1] for row in db.execute("PRAGMA table_info(request_context)")}
            if "trial_scope" not in columns:
                continue
            ledgers.append(db)
            skip_refill = " AND COALESCE(c.rolling_refill,0)=0" if "rolling_refill" in columns else ""
            row = db.execute("SELECT d.batch_id,d.rowid,c.oldest_ref,c.evicted_items " + _ADMISSIONS
                             + " AND c.evicted_items>0 AND d.id<>?" + skip_refill
                             + " ORDER BY d.rowid DESC LIMIT 1", (*key, legacy_id)).fetchone()
            if row is not None and (latest is None or row[:2] > latest[:2]):
                latest = (*row, db)
        if latest is None:
            return None

        turn, sequence, to_ref, records, selected_db = latest
        previous = None
        for db in ledgers:
            # A refill can legitimately be the opening immediately *before*
            # this scroll. Include all previous admissions in the second query.
            if db is selected_db:
                before, cutoff = "d.rowid<?", sequence
            else:
                before, cutoff = "d.batch_id<?", turn
            row = db.execute("SELECT d.batch_id,d.rowid,c.oldest_ref " + _ADMISSIONS
                             + " AND " + before + " ORDER BY d.rowid DESC LIMIT 1", (*key, cutoff)).fetchone()
            if row is not None and (previous is None or row[:2] > previous[:2]):
                previous = row
        return {"turn": turn, "from_ref": previous[2] if previous else None, "to_ref": to_ref, "records": records}
