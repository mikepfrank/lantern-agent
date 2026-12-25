"""Select dated, original passages from the private room for semantic retrieval."""

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3

from .history_calls import _OMITTED
from .history_records import record_metadata


MAX_PASSAGE = 1200
_GRANTS = frozenset({
    "request_file_import", "file_import_status", "import_file",
    "request_repository_clone", "repository_clone_status", "clone_repository",
})
# Successful readings, measurements and bulk output stay in exact lookup.
# Their discrete error messages can still be useful when investigating an incident.
_EXACT_RESULTS = frozenset({
    "budget_status", "provider_stats", "chess_analyze", "web_search", "read_web_page",
    "x_read_post", "x_search_recent", "x_user_posts", "x_related_posts", "x_view_image",
    "generate_image", "view_image", "share_image", "browse_repository", "import_repository_files",
    "workspace_list", "harness_logs", "read_heritage", "view_pdf_page", "coding_run",
})
_DIAGNOSTICS = frozenset({"error", "error_code", "judgment", "question", "review_id"})


def hosted_safe_text(text):
    from .recall_sources import sensitive
    return not sensitive(text) and "view_pdf_page" not in text.casefold()


def hosted_private_turns(db, through="9999"):
    """Locate private archive turns in the same snapshot used for passage selection."""
    from .history_vectors import SemanticUnavailable
    if not db.execute("SELECT 1 FROM sqlite_temp_master WHERE name='native_turn_links'").fetchone():
        raise SemanticUnavailable("Cannot check private sources without tool history. Use history_search.")
    # Use the next completed turn (or in live mode the current turn) for
    # unlinked archive calls only to exclude records, never for attribution.
    calls = db.execute("""SELECT h.source,h.tool,h.text,coalesce(h.turn, (SELECT b.id FROM chat.batches b
        LEFT JOIN chat.events e ON e.id=b.outcome
        WHERE coalesce(b.finished_at,e.at) IS NOT NULL AND stamp(coalesce(b.finished_at,e.at))>=h.at
        ORDER BY b.id LIMIT 1),
        (SELECT id FROM chat.batches WHERE status='active' AND ?='9999')) AS turn
        FROM history h WHERE h.source='call' AND h.tool IN ('read_heritage','view_pdf_page')
        AND h.at<=?""", (through, through))
    private = set()
    for row in calls:
        if row["tool"] == "view_pdf_page":
            # A public PDF need not exclude a whole turn. Treat missing source
            # paths conservatively. Decode JSON escapes before checking the path.
            try:
                path = json.loads(_visible_text(row))["path"]
            except (ValueError, TypeError, KeyError, RecursionError):
                path = None
            if isinstance(path, str) and path and "heritage" not in path.casefold():
                continue
        private.add(row["turn"])
    return private


def _hosted_record(row, private_turns):
    # Screen the whole source before applying offsets or splitting into passages.
    # An unlinked native call might belong to an archive turn. Keep its
    # diagnostics in exact lookup when we cannot prove the separation.
    if private_turns and row["turn"] is None and row["source"] in ("call", "result"):
        return False
    return (row["tool"] not in {"read_heritage", "view_pdf_page", "view_image"}
            and row["turn"] not in private_turns and hosted_safe_text(row["text"]))


def _mark_path(db, thread):
    binding = db.execute("SELECT thread_id FROM chat.room WHERE id=1").fetchone()
    if not thread or not binding or binding[0] != thread:
        raise ValueError("Passage selection is available only in the bound private room.")
    chat = next(row["file"] for row in db.execute("PRAGMA database_list") if row["name"] == "chat")
    # Keep authoritative picks outside the rebuildable native history and vector indexes.
    return Path(chat).parent / "history-selections" / "marks.sqlite"


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _visible_text(row):
    text = row["text"]
    if row["source"] in ("call", "result"):
        if text == _OMITTED:
            return ""
        return text.removesuffix("\n" + _OMITTED)
    return text


def _member_ranges(text, include, *, join_adjacent=False):
    """Locate selected members in a validated JSON object, preserving their original spelling."""
    decoder = json.JSONDecoder()
    pos = text.index("{") + 1
    ranges = []
    all_included = True
    previous_included = False
    while True:
        while text[pos] in " \t\r\n,":
            pos += 1
        if text[pos] == "}":
            break
        start = pos
        key, pos = decoder.raw_decode(text, pos)
        while text[pos] in " \t\r\n:":
            pos += 1
        value, pos = decoder.raw_decode(text, pos)
        included = include(key, value)
        if included:
            if join_adjacent and previous_included:
                ranges[-1] = (ranges[-1][0], pos)
            else:
                ranges.append((start, pos))
        else:
            all_included = False
        previous_included = included
    return [(0, len(text))] if all_included else ranges


def _result_ranges(row, text, manual):
    """Return character ranges in the original JSON; never rebuild or paraphrase a receipt."""
    try:
        receipt = json.loads(text)
    except (ValueError, RecursionError):
        return []
    if not isinstance(receipt, dict):
        return []
    if receipt.get("error"):
        # A tool may put output alongside its error. Only include top-level diagnostic
        # fields in that case. Escaped quotes and repeated values retain their true offsets.
        return _member_ranges(text, lambda key, value: key in _DIAGNOSTICS and isinstance(value, (str, int)))
    if row["tool"] == "coding_run" and (receipt.get("exit_code") or receipt.get("timed_out")):
        # History already removes the program's output, retaining only its status.
        return [(0, len(text))]
    if row["tool"] in _GRANTS:
        # Unfiltered status listings are snapshots that repeat many older grants.
        if "recent_requests" in receipt and not manual:
            return []
        # A scoped status can repeat up to 25 earlier deliveries. Keep adjacent
        # fields of the current decision together and cite each historical delivery at source.
        if (not manual and row["tool"] in ("file_import_status", "repository_clone_status")
                and "receipts" in receipt):
            return _member_ranges(text, lambda key, value: key != "receipts", join_adjacent=True)
        return [(0, len(text))]
    if manual and row["tool"] not in _EXACT_RESULTS:
        return [(0, len(text))]
    return []


def _eligible_ranges(row, *, manual):
    text = _visible_text(row)
    if not text.strip():
        return []
    if row["source"] == "result":
        return _result_ranges(row, text, manual)
    return [(0, len(text))]


def mark_passage(db, thread, args, cutoff, *, private_turns=None):
    """Store a span and its fingerprint. Retries return the original selection time."""
    if cutoff != "9999":
        return {"error": "Passages can only be marked in the current room history."}
    path = _mark_path(db, thread)
    row = db.execute("SELECT * FROM history WHERE ref=? AND at<=?", (args["ref"], cutoff)).fetchone()
    if row is None:
        return {"error": "This reference is missing. Open an original history record and retry."}
    if private_turns is not None and not _hosted_record(row, private_turns):
        return {"error": "This record is excluded from hosted semantic search. Use history_search or history_open."}
    offset = args.get("offset", 0)
    limit = args.get("length", MAX_PASSAGE)
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= MAX_PASSAGE:
        return {"error": f"Supply a nonnegative offset and a length from 1 to {MAX_PASSAGE}."}
    ranges = _eligible_ranges(row, manual=True)
    available = next((end - offset for start, end in ranges if start <= offset < end), 0)
    if not available:
        return {"error": "No eligible passage starts at that offset. Bulk results and omitted content are exact-lookup only."}
    if "length" in args and limit > available:
        return {"error": f"Only {available} eligible characters are available at that offset."}
    length = min(limit, available)
    text = row["text"][offset:offset + length]
    if not text.strip():
        return {"error": "The selected passage contains only whitespace."}
    key = (thread, row["ref"], offset, length, _digest(text))
    path.parent.mkdir(mode=0o700, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=10)) as marks, marks:
        marks.execute("BEGIN IMMEDIATE")
        marks.execute("""CREATE TABLE IF NOT EXISTS marks(
            thread TEXT NOT NULL, ref TEXT NOT NULL, offset INTEGER NOT NULL,
            length INTEGER NOT NULL, sha256 TEXT NOT NULL, marked_at TEXT NOT NULL,
            PRIMARY KEY(thread,ref,offset,length,sha256))""")
        marks.execute("INSERT OR IGNORE INTO marks VALUES(?,?,?,?,?,?)",
                      (*key, datetime.now(timezone.utc).isoformat(timespec="microseconds")))
        marked_at, = marks.execute("""SELECT marked_at FROM marks
            WHERE thread=? AND ref=? AND offset=? AND length=? AND sha256=?""", key).fetchone()
    return {"marked": True, "ref": row["ref"], "offset": offset, "length": length, "marked_at": marked_at}


def _marked_ranges(path, thread, cutoff):
    if not path.is_file():
        return {}
    selected = {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)) as marks:
        # Creation and the first insertion share a transaction in another process.
        if not marks.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='marks'").fetchone():
            return {}
        for ref, offset, length, digest in marks.execute(
                "SELECT ref,offset,length,sha256 FROM marks WHERE thread=? AND marked_at<=?", (thread, cutoff)):
            selected.setdefault(ref, []).append((offset, length, digest))
    return selected


def _passage(row, start, end):
    return {**record_metadata(row), "offset": start, "text": row["text"][start:end]}


def approved_file_import_passages(db, since, through):
    rows = db.execute("""SELECT * FROM history WHERE source='file_grant' AND at BETWEEN ? AND ?
                         ORDER BY at,seq""", (since, through))
    for row in rows:
        summary = row["text"].partition("\n\n")[0]
        # Twelve 120-character filenames and the two short scope labels fit in
        # one local encoder input. Search every filename, including the last.
        yield _passage(row, 0, len(summary))


def candidate_passages(db, thread, cutoff, *, include_messages=False, since="", until="9999", private_turns=None):
    """Filter by original event date. Historical replays also bound the date of the mark."""
    marked = _marked_ranges(_mark_path(db, thread), thread, cutoff)
    db.execute("CREATE TEMP TABLE IF NOT EXISTS selected_refs(ref TEXT PRIMARY KEY)")
    db.execute("DELETE FROM selected_refs")
    db.executemany("INSERT INTO selected_refs VALUES(?)", ((ref,) for ref in marked))
    grant_params = ",".join("?" for _ in _GRANTS)
    through = min(cutoff, until)
    automatic = f"""source='ruling'
        OR (source='result' AND (tool IN ({grant_params}) OR tool='coding_run' OR instr(text,'"error"')>0))
        OR (source IN ('operator','service') AND seq IN (
            SELECT command_event_id FROM releases UNION ALL SELECT source_event_id FROM releases
            UNION ALL SELECT receipt_event_id FROM releases))"""
    if db.execute("SELECT 1 FROM chat.sqlite_master WHERE type='table' AND name='import_approval_events'").fetchone():
        automatic += """ OR (kind=0 AND source='service' AND seq IN (
            SELECT event_id FROM chat.import_approval_events))"""
    # Older snapshots can predate operator questions. A final action notice has no stored
    # event ID, so match its entire room text to the adjudicated decision and reason.
    if db.execute("SELECT 1 FROM chat.sqlite_master WHERE type='table' AND name='operator_reviews'").fetchone():
        automatic += """ OR (source='service' AND seq IN (
            SELECT e.id FROM chat.operator_reviews q JOIN chat.events e ON e.role='system' AND e.id>q.wake_id
            CROSS JOIN (SELECT 'Opus' AS reviewer UNION ALL SELECT 'Sonnet') AS labels
            WHERE e.text='Review #' || q.id || '. ' || labels.reviewer || ' ' ||
                CASE q.final_decision WHEN 'allow' THEN 'allowed' WHEN 'deny' THEN 'denied' END ||
                ' the proposed action.' || char(10) || q.final_reason
            AND q.thread=(SELECT thread_id FROM chat.room WHERE id=1)
            AND q.status='answered' AND q.final_decision IN ('allow','deny')))"""
    if include_messages:
        # A notification can be the outcome of a turn with no final reply.
        automatic += """ OR source='operator' OR (source='lantern' AND seq IN (
            SELECT b.outcome FROM chat.batches b WHERE b.status='complete' AND b.outcome IS NOT NULL
            AND NOT EXISTS (SELECT 1 FROM chat.notifications n WHERE n.event_id=b.outcome)))"""
    sql = f"""WITH releases AS (SELECT command_event_id,source_event_id,receipt_event_id
        FROM chat.operator_concern_releases WHERE thread=? AND stamp(released_at)<=?)
        SELECT h.*, ({automatic}) AS auto_candidate FROM history h
        WHERE at BETWEEN ? AND ? AND (auto_candidate OR ref IN (SELECT ref FROM selected_refs))
        ORDER BY at,kind,seq,ref"""
    for row in db.execute(sql, (thread, through, *sorted(_GRANTS), since, through)):
        if private_turns is not None and not _hosted_record(row, private_turns):
            continue
        spans = set()
        if row["auto_candidate"]:
            for a, b in _eligible_ranges(row, manual=False):
                for start in range(a, b, MAX_PASSAGE):
                    spans.add((start, min(start + MAX_PASSAGE, b)))
        if row["ref"] in marked:
            allowed = _eligible_ranges(row, manual=True)
            for offset, length, digest in marked[row["ref"]]:
                end = offset + length
                if (any(a <= offset < end <= b for a, b in allowed)
                        and _digest(row["text"][offset:end]) == digest):
                    spans.add((offset, end))
        for start, end in sorted(spans):
            if row["text"][start:end].strip():
                yield _passage(row, start, end)
