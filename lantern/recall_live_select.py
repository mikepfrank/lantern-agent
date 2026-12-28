"""Read-only opening hints from the bound room and its local recall index."""

from pathlib import Path
import re
import sqlite3

from . import recall_sources as sources
from .history_records import history_records
from .history_selection import hosted_safe_text
from .recall_authority import AUTHORITY as _AUTHORITY, restricted
from .recall_cues import note_plans
from .recall_index import now, read_only
from .recall_replay import simulate


_HEARTBEAT = "Scheduled heartbeat. You may pursue your own priorities or finish this wake without acting."
_RESULT = re.compile(r"result:([A-Za-z0-9_-]{1,512})")


def _opening(state, thread, turn, diagnostics=None, *, encounters=False):
    """Only the hosted encounter path can accept a redacted, cue-free opening."""
    with read_only(state / "chat.sqlite") as chat:
        events = chat.execute("""SELECT e.id,e.role,e.text,i.steered,a.event_id AS approval
            FROM inbox i JOIN events e ON i.event_id=e.id
            JOIN batches b ON b.id=i.batch_id
            LEFT JOIN import_approval_events a ON a.event_id=e.id
            WHERE b.id=? AND b.status='active'
            AND (SELECT thread_id FROM room WHERE id=1)=? ORDER BY e.id""", (turn, thread)).fetchall()
    if not events or any(e["steered"] for e in events):
        return
    if any(e["approval"] is not None for e in events):
        if encounters and len(events) == 1 and events[0]["role"] == "system":
            if diagnostics is not None:
                diagnostics.add("approval_notice")
            return "encounter_only", "", (events[0]["id"],)
        return
    if all(e["role"] == "operator" for e in events):
        body = "\n".join(e["text"] for e in events)
        if sources.sensitive(body) or encounters and not hosted_safe_text(body):
            return
        if restricted(body):
            if diagnostics is not None:
                diagnostics.add("authority_language")
            if encounters:
                return "encounter_only", "", tuple(e["id"] for e in events)
            return
        if body.strip():
            return "operator", body[-1600:], tuple(e["id"] for e in events)
    elif len(events) == 1 and events[0]["role"] == "system" and events[0]["text"] == _HEARTBEAT:
        return "heartbeat", "", (events[0]["id"],)


def _eligible(row, prior, private):
    turn = row["turn"]
    if turn not in prior or turn in private or row["at"] > prior[turn]["finished"]:
        return False
    if row["source"] == row["author"] == "lantern":
        return row["kind"] in ("report", "mark") and row["ref"] == prior[turn]["ref"]
    if row["source"] == row["author"] == "operator":
        # Questions can disambiguate or supersede earlier reports. They are
        # never evidence of a completed lookup or a current authorization.
        return row["kind"] in ("question", "mark") and bool(re.fullmatch(r"room:[1-9]\d*", row["ref"]))
    # passages() already verified the same-turn call/result pair and success.
    match = _RESULT.fullmatch(row["ref"])
    return (row["source"] == "result" and row["author"] == "tool" and match is not None
            and row.get("related_ref") == "call:" + match[1]
            and row["kind"] in ("account", "repository", "page", "import") and not row.get("unscoped"))


def _evidence(history, state, thread, turn, oldest, cutoff, plan_notes):
    prior = {b["id"]: b for b in history.execute("""SELECT id,'room:' || outcome AS ref,
        stamp(finished_at) AS finished FROM chat.batches WHERE id<? AND status='complete'
        AND outcome IS NOT NULL AND finished_at IS NOT NULL AND stamp(finished_at)<?
        ORDER BY id DESC""", (turn, cutoff))}
    if not prior or (oldest != turn and oldest not in prior):
        return
    # Extend the passage reader's prose exclusion to resource metadata. An
    # inferred turn can only exclude sources, never establish their origin.
    private = {r[0] for r in history.execute("""SELECT DISTINCT coalesce(h.turn,
        (SELECT b.id FROM chat.batches b WHERE b.finished_at IS NOT NULL
        AND stamp(b.finished_at)>=h.at ORDER BY b.id LIMIT 1))
        FROM history h WHERE h.source='call' AND h.tool='read_heritage' AND h.at<?""", (cutoff,))}
    rows = []
    imports = {}
    for row in sources.passages(history, thread, cutoff, include_imports=True):
        if _eligible(row, prior, private):
            if row["kind"] == "import":
                imports.setdefault(row["turn"], []).append(row["key"])
                continue
            if row["kind"] == "page":
                row["text"] = row["key"]  # Never echo an external page heading.
            if row["author"] == "lantern" and row["turn"] in imports:
                # A paired, successful import can corroborate a dated account.
                # Its filename is never a standalone candidate or a search cue.
                row["import_names"] = tuple(imports[row["turn"]])
            rows.append(row)
    notes = []
    if plan_notes:
        for note in note_plans(history, thread, cutoff, workspace=state / "workspace" / "files",
                               designated=plan_notes):
            if _RESULT.fullmatch(note["ref"]) and not _AUTHORITY.search(note["text"]):
                linked = history.execute("SELECT turn FROM history WHERE ref=? AND source='result'",
                                         (note["ref"],)).fetchone()
                if linked and linked[0] in prior and linked[0] not in private:
                    notes.append(note)
    return rows, next(iter(prior.values()))["ref"], notes


def _safe(item, rows, previous):
    text = item["preview"]
    if (not text.isprintable() or sources.sensitive(text) or _AUTHORITY.search(text)
            or item["kind"] == "question"):
        return False
    # Do not let truncation turn an old operator permission into a neutral hint.
    if item["author"] == "operator" and any(
            _AUTHORITY.search(row["text"]) for row in rows if row["ref"] == item["ref"]):
        return False
    if item.get("plan_ref") == previous:
        # The cue isn't displayed, but it must not suggest a permission either.
        parts = sorted((r for r in rows if r["ref"] == previous
                        and (r["kind"] == "report" or r.get("is_report_chunk"))),
                       key=lambda r: r["offset"])
        start = item["plan_offset"]
        cue = "".join(r["text"] for r in parts)[start:start + item["plan_length"]]
        if not cue or _AUTHORITY.search(cue):
            return False
    return True


def select(state, thread, turn, oldest, recent, plan_notes, *, capture=None, diagnostics=None,
           deadline=None, recent_refs=()):
    """Called only at the first verified rolling request, before its admission."""
    if (not thread or type(turn) is not int or type(oldest) is not int or not 0 < oldest <= turn):
        return []
    diagnostics = diagnostics if diagnostics is not None else set()
    try:
        state = Path(state)
        opening = _opening(state, thread, turn, diagnostics)
        if not opening:
            diagnostics.add("opening_excluded")
            return []
        trigger, query, _ = opening
        cutoff = now()
        with history_records(state, thread, snapshot=True) as (history, _):
            evidence = _evidence(history, state, thread, turn, oldest, cutoff,
                                 plan_notes if trigger == "heartbeat" else ())
        if not evidence:
            diagnostics.add("no_snapshot")
            return []
        rows, previous, notes = evidence
        # Reuse replay's boundary and duplicate checks. The real admission
        # id is assigned later, so keep the local batch key internal.
        ranked = simulate(rows, trigger=trigger, query=query, previous=previous, cutoff=cutoff,
                          requests=[dict(request_id=turn, oldest=oldest)], encounters=[], tasks=[],
                          recent=recent, revised=True, show_text=True, notes=notes,
                          diagnostics=diagnostics)
        diagnostics.update(set(ranked["suppressed"]) & {"duplicate", "visible", "unchanged"})
        safe = []
        for item in ranked["selected"]:
            if not _safe(item, rows, previous):
                diagnostics.add("unsafe")
                continue
            if item["ref"] in recent_refs or item["fingerprint"] in recent:
                diagnostics.add("recent")
                continue
            item.pop("request", None)
            safe.append(item)
        weak = len(safe) == 1 and safe[0]["reason"] == "lexical"
        if (query and (weak or not ranked["selected"]) and not ranked["suppressed"]
                and not diagnostics.intersection({"correction", "known", "visible_work"})):
            from .recall_hybrid import related
            from .recall_replay import lead
            if row := related(state, thread, query, rows, oldest, diagnostics, deadline):
                item = lead(row, query, oldest)
                if item["ref"] in recent_refs or item["fingerprint"] in recent:
                    diagnostics.add("recent")
                elif _safe(item, rows, previous):
                    safe = [item]
                else:
                    diagnostics.add("unsafe")
        if not safe:
            diagnostics.add("no_match" if query else "no_signal")
        if _opening(state, thread, turn) != opening:
            return []
        if capture is not None:
            # Frozen, pre-turn records only. Later lookups must not index this
            # turn's questions or let a new result corroborate itself.
            capture.extend(rows)
        return safe
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
        diagnostics.add("no_snapshot")
        return []
