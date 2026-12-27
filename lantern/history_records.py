"""Read the bound room's original records and incrementally index eligible native tool events."""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3

from .compaction_annotations import annotation_text
from .history_calls import call_event_stream
from .history_file_grants import GRANT_RECORDS, prepare_file_grants


def utc_stamp(value):
    instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    # Supervision's SQLite timestamps use UTC without an offset.
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    return instant.astimezone(timezone.utc).isoformat(timespec="microseconds")


def record_metadata(row):
    metadata = {k: row[k] for k in ("ref", "at", "source", "author", "turn", "tool") if row[k] is not None}
    if row["recorded_at"] is not None:
        metadata.update(provenance="retrospective_checkpoint_annotation", recorded_at=row["recorded_at"])
    if row["source"] == "file_grant":
        metadata.update(json.loads(row["grant_evidence"]))
    return metadata


def _attach(db, path, alias):
    db.execute(f"ATTACH DATABASE ? AS {alias}", (path.resolve().as_uri() + "?mode=ro",))


def _index_stream(db, stream, position, native_turn, *, base=0, expected=None):
    """Use byte positions in the logical concatenation so same-time ties retain their order."""
    def lookup_tool(call_id):
        row = db.execute("SELECT tool,native_turn FROM native_records WHERE ref=?", ("call:" + call_id,)).fetchone()
        if expected and row and row["native_turn"] != expected:
            raise ValueError("A tool result cannot refer to a call in a different segment.")
        return row["tool"] if row else None

    for position, event in stream.read(position, lookup_tool, native_turn, expected_turn=expected):
        if event is None:
            continue
        if event["source"] == "anchor":
            # Native message IDs are scoped to a batch. Only the original
            # multi-turn thread needs to infer turns from these anchors.
            if expected is None:
                db.execute("INSERT OR IGNORE INTO message_anchors VALUES(?,?)",
                           (event["native_turn"], event["item_id"]))
        else:
            # Public references are call:<id> / result:<id>. Never silently
            # merge two distinct calls sharing the same ID across threads.
            db.execute("""INSERT INTO native_records(ref,at,source,tool,text,call_id,seq,native_turn)
                VALUES (?,?,?,?,?,?,?,?)""", (event["ref"], utc_stamp(event["at"]), event["source"],
                    event["tool"], event["text"], event["call_id"], base + position, event["native_turn"]))
    return position


def _refresh_segments(db, home, room, base):
    from .turn_threads import history_segments

    # Only the last file can still grow. Reopen it and any new segments,
    # never enumerate unrelated Codex threads or walk the sessions tree.
    tail = db.execute("SELECT * FROM segment_checkpoint ORDER BY batch DESC LIMIT 1").fetchone()
    entries = history_segments(home, room, after_batch=tail["batch"] - 1 if tail else 0)
    if tail and (not entries or entries[0] != (tail["batch"], tail["thread"], tail["turn"])):
        # A room restored to an earlier point must not retain future evidence.
        db.execute("DELETE FROM native_records WHERE seq>?", (base,))
        db.execute("DELETE FROM segment_checkpoint")
        entries = history_segments(home, room)
        tail = None
    for index, (batch, thread, turn) in enumerate(entries):
        if not turn or not thread or thread == room:
            raise ValueError("A history segment needs a distinct bound native thread and turn.")
        position, current = 0, None
        with call_event_stream(home, thread) as stream:
            if tail and index == 0:
                base = tail["base"]
                if (tail["identity"] == stream.identity and tail["position"] <= stream.size
                        and (tail["position"] != stream.size or tail["modified"] == stream.modified)):
                    position = tail["position"]
                    current = turn if tail["active"] else None
                else:
                    db.execute("DELETE FROM native_records WHERE seq>?", (base,))
            if not position and (db.execute("SELECT 1 FROM native_records WHERE native_turn=?", (turn,)).fetchone()
                    or db.execute("SELECT 1 FROM message_anchors WHERE native_turn=?", (turn,)).fetchone()):
                raise ValueError("A native history turn cannot belong to multiple segments.")
            position = _index_stream(db, stream, position, current, base=base, expected=turn)
            if index + 1 < len(entries) and (stream.native_turn or position < stream.size):
                raise ValueError("Incomplete earlier native history segment.")
            db.execute("""INSERT INTO segment_checkpoint VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(batch) DO UPDATE SET identity=excluded.identity,position=excluded.position,
                    modified=excluded.modified,active=excluded.active""",
                (batch, thread, turn, stream.identity, base, position, stream.modified, bool(stream.native_turn)))
            base += position


def _refresh_calls(db, state, thread):
    db.execute("""CREATE TABLE IF NOT EXISTS native_records (
        ref TEXT PRIMARY KEY, at TEXT NOT NULL, source TEXT NOT NULL, tool TEXT NOT NULL,
        text TEXT NOT NULL, call_id TEXT NOT NULL, seq INTEGER NOT NULL, native_turn TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS message_anchors (
        native_turn TEXT NOT NULL, item_id TEXT NOT NULL, PRIMARY KEY(native_turn,item_id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS checkpoint (
        id INTEGER PRIMARY KEY CHECK(id=1), thread TEXT, identity TEXT, position INTEGER, native_turn TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS segment_checkpoint (
        batch INTEGER PRIMARY KEY, thread TEXT NOT NULL UNIQUE, turn TEXT NOT NULL UNIQUE,
        identity TEXT NOT NULL, base INTEGER NOT NULL, position INTEGER NOT NULL,
        modified INTEGER NOT NULL, active INTEGER NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS by_native_turn ON native_records(native_turn)")
    db.execute("BEGIN IMMEDIATE")
    with call_event_stream(state / "codex", thread) as stream:
        previous = db.execute("SELECT thread,identity,position,native_turn FROM checkpoint").fetchone()
        position = 0
        native_turn = None
        segmented = db.execute("SELECT 1 FROM segment_checkpoint LIMIT 1").fetchone()
        if (previous and previous["thread"] == thread and previous["identity"] == stream.identity
                and previous["position"] <= stream.size and (not segmented or previous["position"] == stream.size)):
            position = previous["position"]
            native_turn = previous["native_turn"]
        else:
            db.execute("DELETE FROM native_records")
            db.execute("DELETE FROM message_anchors")
            db.execute("DELETE FROM segment_checkpoint")
        position = _index_stream(db, stream, position, native_turn)
        db.execute("INSERT OR REPLACE INTO checkpoint VALUES(1,?,?,?,?)",
                   (thread, stream.identity, position, stream.native_turn))
        _refresh_segments(db, state / "codex", thread, position)
        if (position < stream.size or stream.native_turn) and db.execute(
                "SELECT 1 FROM segment_checkpoint LIMIT 1").fetchone():
            raise ValueError("Incomplete original history before registered segments.")
    db.commit()


_ROOM = """SELECT 'room:' || e.id AS ref, stamp(e.at) AS at,
    CASE WHEN e.role='system' THEN 'service' ELSE e.role END AS source,
    CASE WHEN e.role='system' THEN 'service' ELSE e.role END AS author, NULL AS tool, e.text AS text,
    COALESCE(i.batch_id,b.id,rb.batch_id,n.batch_id,compact.batch_id) AS turn,
    n.call_id AS call_id, 0 AS kind, e.id AS seq,
    release.concern_id AS release_id, release.released_at AS release_at
    FROM chat.events e LEFT JOIN chat.inbox i ON i.event_id=e.id
    LEFT JOIN chat.batches b ON b.outcome=e.id
    LEFT JOIN chat.reply_blocks rb ON rb.event_id=e.id
    LEFT JOIN chat.notifications n ON n.event_id=e.id
    LEFT JOIN room_compactions compact ON compact.event_id=e.id
    LEFT JOIN chat.operator_concern_releases release ON
        (release.command_event_id=e.id OR release.receipt_event_id=e.id) AND
        release.thread=(SELECT thread_id FROM chat.room WHERE id=1)
    WHERE e.role IN ('operator','lantern','system') AND (i.event_id IS NULL OR i.batch_id IS NOT NULL)"""

_RULINGS = """SELECT 'ruling:' || c.id || ':' || r.version, stamp(r.at), 'ruling',
    CASE WHEN r.status='retired' AND receipt.text LIKE 'Mike retired context concern #' || c.id || '. %'
         THEN 'operator' WHEN recovery.version IS NOT NULL THEN 'service' ELSE 'reviewer' END,
    a.tool, 'Concern #' || c.id || ' v' || r.version || ' (' || r.status || ')' || char(10) ||
        r.reason || char(10) || 'Recorded tools: ' || r.tools ||
        CASE WHEN a.decision IS NULL THEN '' ELSE char(10) || 'Decision on ' || a.tool || ': ' ||
            a.decision || char(10) || a.reason END,
    a.turn, a.call_id, 1, r.rowid, release.concern_id, release.released_at
    FROM supervision.concern_rulings r JOIN supervision.context_concerns c ON c.id=r.concern_id
    LEFT JOIN supervision.concern_ruling_actions a ON a.concern_id=c.id AND a.version=r.version
    LEFT JOIN supervision.recovered_concern_questions recovery ON recovery.concern_id=c.id AND recovery.version=r.version
    LEFT JOIN chat.operator_concern_releases release ON release.concern_id=c.id AND release.thread=c.thread
        AND r.status='retired'
    LEFT JOIN chat.events receipt ON receipt.id=release.receipt_event_id AND receipt.role='system'
    WHERE c.thread=(SELECT thread_id FROM chat.room WHERE id=1)"""

_CALLS = """SELECT n.ref,n.at,n.source,CASE n.source WHEN 'call' THEN 'lantern' ELSE 'tool' END,
    n.tool,n.text,COALESCE(segment.batch,links.turn,group_links.turn),n.call_id,2,n.seq,NULL,NULL
    FROM native_records n LEFT JOIN turn_links links ON links.call_id=n.call_id
        AND links.turn NOT IN (SELECT batch FROM registered_batches)
    LEFT JOIN native_turn_links group_links ON group_links.native_turn=n.native_turn
    LEFT JOIN segment_checkpoint segment ON segment.turn=n.native_turn
    WHERE (SELECT thread FROM checkpoint WHERE id=1)=(SELECT thread_id FROM chat.room WHERE id=1)"""

_ANNOTATIONS = """SELECT 'annotation:' || a.id,stamp(a.occurred_at),'service','service',NULL,
    annotation_text(a.occurred_at),NULL,NULL,3,a.id,NULL,NULL,stamp(a.recorded_at)
    FROM chat.compaction_annotations a WHERE a.thread_id=(SELECT thread_id FROM chat.room WHERE id=1)
    AND stamp(a.recorded_at)<=annotation_cutoff()"""


def _same_segments(db, thread):
    """Match the catalogue to the same room snapshot as the operator messages."""
    if not db.execute("SELECT 1 FROM chat.sqlite_master WHERE type='table' AND name='room_native_turns'").fetchone():
        return not db.execute("SELECT 1 FROM segment_checkpoint LIMIT 1").fetchone()
    return not db.execute("""SELECT 1 FROM segment_checkpoint s
        LEFT JOIN chat.room_native_turns r ON r.batch_id=s.batch AND r.room_thread=? AND r.excluded=0
            AND r.native_thread=s.thread AND r.native_turn=s.turn
        WHERE r.batch_id IS NULL
        UNION ALL SELECT 1 FROM chat.room_native_turns r
        LEFT JOIN segment_checkpoint s ON s.batch=r.batch_id
        WHERE r.room_thread=? AND r.excluded=0 AND r.native_turn IS NOT NULL AND s.batch IS NULL LIMIT 1""",
        (thread, thread)).fetchone()


@contextmanager
def history_records(state, thread, index_dir=None, *, annotation_cutoff="9999", include_file_grants=False,
                    snapshot=False):
    state = Path(state)
    chat = state / "chat.sqlite"
    # Check the room before opening or populating a private index.
    with closing(sqlite3.connect(chat.resolve().as_uri() + "?mode=ro", uri=True)) as room:
        binding = room.execute("SELECT thread_id FROM room WHERE id=1").fetchone()
    if not thread or not binding or binding[0] != thread:
        raise ValueError("History is available only in its bound private room.")

    directory = Path(index_dir) if index_dir is not None else state / "history-index"
    path = directory / "calls-v1.sqlite"
    if not snapshot:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(":memory:" if snapshot else path, uri=True, timeout=10)) as db:
        db.row_factory = sqlite3.Row
        db.create_function("stamp", 1, utc_stamp, deterministic=True)
        warnings = []
        sources = [_ROOM]
        if snapshot:
            # Refresh only an isolated copy. Even a new heartbeat can append
            # records between an observer poll and a retrospective comparison.
            if path.is_file():
                with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as cache:
                    cache.backup(db)
            _refresh_calls(db, state, thread)
            sources.append(_CALLS)
        else:
            try:
                _refresh_calls(db, state, thread)
            except (ValueError, OSError, sqlite3.Error):
                db.rollback()
                warnings.append("Native tool history is unavailable for this lookup.")
            else:
                sources.append(_CALLS)
        _attach(db, chat, "chat")
        # Make the room binding check, all records and their references agree on one snapshot.
        db.execute("BEGIN")
        if db.execute("SELECT thread_id FROM chat.room WHERE id=1").fetchone()[0] != thread:
            raise ValueError("The private room changed during lookup. Retry in the current room.")
        if _CALLS in sources and not _same_segments(db, thread):
            if snapshot:
                raise ValueError("Native history registrations changed during lookup.")
            sources.remove(_CALLS)
            warnings.append("Native tool history changed during lookup. Retry the lookup.")
        # Allow exact lookup on read-only room snapshots from before Service recorded compactions.
        has_compactions = db.execute("SELECT 1 FROM chat.sqlite_master WHERE type='table' AND name='compaction_items'").fetchone()
        if has_compactions:
            db.execute("""CREATE TEMP VIEW room_compactions AS SELECT event_id,batch_id FROM chat.compaction_items
                WHERE thread_id=(SELECT thread_id FROM chat.room WHERE id=1) AND event_id IS NOT NULL""")
        else:
            db.execute("CREATE TEMP VIEW room_compactions(event_id,batch_id) AS SELECT NULL,NULL WHERE 0")
        links = ["SELECT call_id,batch_id FROM chat.notifications"]
        if (state / "supervision.sqlite").is_file():
            _attach(db, state / "supervision.sqlite", "supervision")
            sources.append(_RULINGS)
            links.append("""SELECT call_id,batch_id FROM supervision.luna_flags
                WHERE thread=(SELECT thread_id FROM chat.room WHERE id=1)""")
        else:
            warnings.append("The concern ruling ledger is unavailable for this lookup.")
        if (state / "review-costs.sqlite").is_file():
            _attach(db, state / "review-costs.sqlite", "review")
            if {"thread_id", "tool_call_id", "batch_id"} <= {
                    row["name"] for row in db.execute("PRAGMA review.table_info(calls)")}:
                links.append("""SELECT tool_call_id,batch_id FROM review.calls
                    WHERE thread_id=(SELECT thread_id FROM chat.room WHERE id=1)""")
        db.execute("""CREATE TEMP TABLE turn_links(call_id TEXT PRIMARY KEY, turn INTEGER NOT NULL)""")
        db.execute(f"""INSERT INTO turn_links SELECT call_id,min(batch_id) FROM ({" UNION ALL ".join(links)})
            WHERE call_id IS NOT NULL AND batch_id IS NOT NULL GROUP BY call_id
            HAVING count(DISTINCT batch_id)=1""")
        if _CALLS in sources:
            # Legacy ID-only joins must not claim newer batches, even if an
            # unstarted or excluded registration has an overlapping receipt.
            db.execute("CREATE TEMP TABLE registered_batches(batch INTEGER PRIMARY KEY)")
            if db.execute("SELECT 1 FROM chat.sqlite_master WHERE type='table' AND name='room_native_turns'").fetchone():
                db.execute("INSERT INTO registered_batches SELECT batch_id FROM chat.room_native_turns")
            db.execute("""CREATE TEMP TABLE native_turn_links(native_turn TEXT PRIMARY KEY,turn INTEGER)""")
            db.execute("INSERT INTO native_turn_links SELECT turn,batch FROM segment_checkpoint")
            db.execute("""INSERT INTO native_turn_links SELECT native_turn,min(turn) FROM (
                SELECT n.native_turn,l.turn FROM native_records n JOIN turn_links l USING(call_id)
                    WHERE n.native_turn NOT IN (SELECT turn FROM segment_checkpoint)
                    AND l.turn NOT IN (SELECT batch FROM registered_batches)
                UNION ALL SELECT m.native_turn,r.batch_id FROM message_anchors m
                    JOIN chat.reply_blocks r ON r.item_id=m.item_id
                    WHERE r.batch_id NOT IN (SELECT batch FROM registered_batches))
                WHERE native_turn IS NOT NULL GROUP BY native_turn HAVING count(DISTINCT turn)=1""")
        originals = " UNION ALL ".join(sources)
        records = f"SELECT *,NULL AS recorded_at FROM ({originals})"
        if db.execute("SELECT 1 FROM chat.sqlite_master WHERE type='table' AND name='compaction_annotations'").fetchone():
            db.create_function("annotation_text", 1, annotation_text, deterministic=True)
            db.create_function("annotation_cutoff", 0, lambda: annotation_cutoff, deterministic=True)
            records += " UNION ALL " + _ANNOTATIONS
        if include_file_grants and (state / "file-imports.sqlite").is_file():
            _attach(db, state / "file-imports.sqlite", "file_imports")
            prepare_file_grants(db, annotation_cutoff, have_native=_CALLS in sources)
            records = f"SELECT *,NULL AS grant_evidence FROM ({records}) UNION ALL " + GRANT_RECORDS
        db.execute("CREATE TEMP VIEW history AS " + records)
        yield db, warnings
