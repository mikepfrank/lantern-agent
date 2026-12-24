"""Incremental catalogue of completed reports for hosted automatic recall.

The private cache stores only offsets, kinds and source fingerprints. Read the
words and the eligibility evidence from the room every time. In particular,
a late tool link or a mark can affect a turn below the high-water mark.
"""

import json

from . import recall_index
from .history_records import history_records
from .history_selection import _marked_ranges, _mark_path, hosted_private_turns, hosted_safe_text
from .history_vectors import SemanticUnavailable
from .recall_sources import _prose


_FILE = "reports-v1.sqlite"


def _fingerprint(parts):
    return recall_index.digest(json.dumps(parts, ensure_ascii=False, separators=(",", ":")))


def _split(report, marks):
    return [(p["offset"], len(p["text"]), p["kind"], bool(p.get("is_report_chunk")))
            for p in _prose(report, marks) if hosted_safe_text(p["text"]) and p["text"].strip()]


def _expand(report, spans):
    for start, length, kind, marked_chunk in spans:
        row = {k: report[k] for k in ("ref", "turn", "at", "source", "author")}
        row.update(kind=kind, offset=start, text=report["text"][start:start+length])
        if marked_chunk:
            row["is_report_chunk"] = True
        yield row


def _reports(state, thread, turn, oldest, cutoff):
    # Refresh the same incremental native call checkpoint as history_open.
    # This needs neither a copy of the tool history nor a union of every
    # discussion, ruling and web result just to recover final answers.
    with history_records(state, thread) as (db, _):
        private = hosted_private_turns(db, cutoff)  # Fails closed without native links.
        marks = _marked_ranges(_mark_path(db, thread), thread, cutoff)
        prior = db.execute("""SELECT b.id AS turn, 'room:' || e.id AS ref, e.text,
                stamp(e.at) AS at, stamp(coalesce(b.finished_at,e.at)) AS finished,
                NOT EXISTS (SELECT 1 FROM chat.notifications n WHERE n.event_id=e.id) AS final,
                e.role AS source, e.role AS author
            FROM chat.batches b JOIN chat.events e ON e.id=b.outcome
            WHERE b.id<? AND b.status='complete' AND e.role='lantern'
              AND stamp(coalesce(b.finished_at,e.at))<?
            ORDER BY at,e.id""", (turn, cutoff)).fetchall()
        if not prior or (oldest != turn and not any(r["turn"] == oldest for r in prior)):
            raise SemanticUnavailable("No verified report snapshot.")
        return [r for r in prior if r["turn"] not in private and r["at"] <= r["finished"]], marks


def refresh(state, thread, turn, oldest, *, reconcile=False):
    """Recheck source revisions and privacy, re-splitting only affected reports."""
    cutoff = recall_index.now()
    reports, marks = _reports(state, thread, turn, oldest, cutoff)
    result = []
    with recall_index._private(state, thread, _FILE) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS reports(
            thread TEXT, turn INTEGER, ref TEXT, at TEXT, version TEXT, spans TEXT,
            PRIMARY KEY(thread,turn)) WITHOUT ROWID""")
        db.execute("BEGIN IMMEDIATE")
        cached = {row["turn"]: row for row in db.execute(
            "SELECT * FROM reports WHERE thread=?", (thread,))}
        for report in reports:
            ref, number = report["ref"], report["turn"]
            revision = (number, ref, report["at"], report["final"],
                        recall_index.digest(report["text"]), sorted(marks.get(ref, ())))
            old = cached.pop(number, None)
            if (not reconcile and old and old["version"] == _fingerprint((revision, old["spans"]))):
                spans = json.loads(old["spans"])
            else:
                spans = _split(report, marks)
                encoded = json.dumps(spans, separators=(",", ":"))
                version = _fingerprint((revision, encoded))
                if not old or (version, encoded) != (old["version"], old["spans"]):
                    db.execute("INSERT OR REPLACE INTO reports VALUES(?,?,?,?,?,?)",
                               (thread, number, ref, report["at"], version, encoded))
            result.extend(_expand(report, spans))
        db.executemany("DELETE FROM reports WHERE thread=? AND turn=?",
                       ((thread, number) for number in cached))
    return result
