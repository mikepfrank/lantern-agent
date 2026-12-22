"""Reconstruct usable Qwen dispatches from room receipts without reading prompts.

Admission precedes dispatch and is the conservative history cutoff. A later
dispatch is an opportunity to show a reminder, not evidence of what Qwen read
or which prior result caused the request. Compaction has no contiguous
historical turn range. Rolling coverage is only precise to a room turn, and
requires an unambiguous native anchor. No inference from adjacent turns.
"""

from contextlib import closing
from pathlib import Path
import sqlite3

from .budget import dispatch_utc
from .history_records import utc_stamp
from .rolling_turn_numbers import room_turn_numbers


def _oldest(ref, numbers, turn):
    if not isinstance(ref, str):
        return None
    native, _, ordinal = ref.rpartition("/")
    if not native or "/" in native or not ordinal.isascii() or not ordinal.isdecimal() or len(ordinal) > 18:
        return None
    number = numbers.get(native)
    if int(ordinal) > 0 and type(number) is int and 0 < number <= turn:
        return number
    return None


def boundaries(state, thread, turn, *, numbers=None):
    """Return chronological active-speaker receipts, or [] without usable telemetry.

    Run before opening another history snapshot. The shared anchor resolver
    refreshes the local history index. Both uses of the usage ledger are read-only.
    """
    if not thread or type(turn) is not int or turn < 1:
        return []
    state = Path(state)
    usage = state / "usage.sqlite"
    try:
        with closing(sqlite3.connect(usage.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            db.execute("ATTACH DATABASE ? AS chat", ((state / "chat.sqlite").resolve().as_uri() + "?mode=ro",))
            # Parallel trials put the visible speaker here and shadow arms
            # elsewhere. Filter by the actual room triggers, not trial_mode.
            rows = db.execute("""SELECT d.id,d.at,m.dispatch_at,c.mode,c.oldest_ref
                FROM request_details d JOIN request_context c ON c.request_id=d.id
                JOIN request_metrics m ON m.request_id=d.id
                JOIN chat.room r ON r.id=1 AND r.thread_id=d.thread
                WHERE d.thread=? AND d.batch_id=? AND d.status='completed'
                AND d.trigger IN ('operator','heartbeat','alarm','continuation','import_approval')
                AND c.request_kind='tool_enabled' AND m.request_outcome='usable'
                AND c.mode IN ('max_fit','batched','compaction')
                ORDER BY d.rowid""", (thread, turn)).fetchall()
        if numbers is None:
            numbers = room_turn_numbers(state, usage, thread) if any(r[3] != "compaction" for r in rows) else {}
    except (sqlite3.Error, OSError, ValueError, OverflowError):
        return []
    result = []
    for request_id, admitted, dispatched, mode, ref in rows:
        start, sent = dispatch_utc(admitted), dispatch_utc(dispatched)
        if not start or not sent or not isinstance(request_id, str) or not request_id:
            continue
        admitted_at, at = utc_stamp(start), utc_stamp(sent)
        if admitted_at > at:
            continue
        oldest = _oldest(ref, numbers, turn) if mode != "compaction" else None
        result.append({"request_id": request_id, "at": at, "admitted_at": admitted_at,
                       "mode": mode, "oldest": oldest})
    return sorted(result, key=lambda row: row["at"])
