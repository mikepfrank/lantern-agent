"""Opt-in Large + Luna trial. No lexical or local fallback on a hosted miss."""

from array import array
import json
import math
from pathlib import Path
import sqlite3
import sys
from time import monotonic

from . import recall_index, recall_judge, recall_large, recall_live_select, recall_meter, recall_signals
from .history_records import history_records
from .history_selection import hosted_safe_text
from .history_vectors import SemanticUnavailable
from .recall_authority import AUTHORITY
from .recall_encounter import current_report
from .recall_replay import lead
from .recall_sources import passages


def _snapshot(state, thread, turn=None, oldest=None):
    cutoff = recall_index.now()
    with history_records(state, thread, snapshot=True) as (history, _):
        if turn is None:
            turn, = history.execute("SELECT coalesce(max(id),0)+1 FROM chat.batches").fetchone()
            oldest = turn
        # Legacy batches predate finished_at. Only a recorded completed
        # outcome with its own timestamp can substitute for that field.
        prior = {b["id"]: b for b in history.execute("""SELECT b.id,'room:' || e.id AS ref,
            stamp(coalesce(b.finished_at,e.at)) AS finished FROM chat.batches b
            JOIN chat.events e ON e.id=b.outcome WHERE b.id<? AND b.status='complete'
            AND e.role='lantern' AND stamp(coalesce(b.finished_at,e.at))<?""", (turn, cutoff))}
        if not prior or (oldest != turn and oldest not in prior):
            raise SemanticUnavailable("No verified report snapshot.")
        # passages already excludes private turns and private source records.
        return [r for r in passages(history, thread, cutoff)
                if r["source"] == r["author"] == "lantern" and r["kind"] in ("report", "mark")
                and r["turn"] in prior and r["ref"] == prior[r["turn"]]["ref"]
                and r["at"] <= prior[r["turn"]]["finished"] and hosted_safe_text(r["text"]) and r["text"].strip()]


def _pack(vector):
    data = array("f", vector)
    if sys.byteorder != "little":
        data.byteswap()
    return data.tobytes()


def _cached(db, thread, model, keys):
    if keys is None:
        yield from db.execute("SELECT digest,data FROM vectors WHERE thread=? AND model=?", (thread, model))
    else:
        for key in keys:
            yield from db.execute("SELECT digest,data FROM vectors WHERE thread=? AND model=? AND digest=?",
                                  (thread, model, key))


def _vectors(state, thread, rows, encoder, *, warming=False, resident=None):
    # Only the current verified manifest supplies candidates. A cached vector
    # can never make an edited, retired or cross-room report eligible.
    texts = {recall_index.digest(r["text"]): r["text"] for r in rows
             if resident is None or r["text"] not in resident}
    if not texts:
        return {}, 0
    vectors = {}
    with recall_index._private(state, thread, "large-v1.sqlite") as db:
        db.execute("""CREATE TABLE IF NOT EXISTS vectors(
            thread TEXT, model TEXT, digest TEXT, data BLOB NOT NULL,
            PRIMARY KEY(thread,model,digest)) WITHOUT ROWID""")
        for key, data in _cached(db, thread, encoder.identity, texts if resident else None):
            if key not in texts or not isinstance(data, bytes) or len(data) != 4 * recall_large.DIMENSIONS:
                continue
            vector = array("f", data)
            if sys.byteorder != "little":
                vector.byteswap()
            if math.isclose(math.hypot(*vector), 1., abs_tol=1e-5):
                vectors[texts[key]] = vector
        pending = [key for key, text in texts.items() if text not in vectors]
        if not warming and len(pending) > 128:
            raise SemanticUnavailable("Warm the hosted index before admitting cues.")
        for pos in range(0, len(pending), 128):
            keys = pending[pos:pos+128]
            batch = encoder.encode([texts[k] for k in keys])
            # Never hold a write transaction during an API request.
            with db:
                db.executemany("INSERT OR REPLACE INTO vectors VALUES(?,?,?,?)",
                               ((thread, encoder.identity, key, _pack(v))
                                for key, v in zip(keys, batch, strict=True)))
            vectors.update((texts[k], v) for k, v in zip(keys, batch, strict=True))
    return vectors, len(pending)


def warm(state, thread):
    if not recall_meter.enabled(state, thread):
        raise ValueError("Start an authorized Large trial before indexing reports.")
    rows = _snapshot(Path(state), thread)
    encoder = recall_large.LargeEncoder(state, thread, purpose="index", deadline=monotonic()+480)
    vectors, added = _vectors(state, thread, rows, encoder, warming=True)
    return dict(model=encoder.identity, reports=len({r["ref"] for r in rows}), passages=len(rows),
                unique_vectors=len(vectors), new_vectors=added)


def _context(rows, oldest):
    # A little recent context helps distinguish a passing mention from a
    # conclusion just reached. Never include bulk tool results or hidden items.
    recent = {}
    for row in rows:
        if row["turn"] >= oldest and not AUTHORITY.search(row["text"]):
            recent[row["turn"]] = row["text"][-700:]
    return "\n".join(f"Lantern, turn {t}: {recent[t]}" for t in sorted(recent)[-3:])


class SemanticIndex:
    def __init__(self, rows, rank, trigger):
        self.rows, self.rank, self.trigger = rows, rank, trigger
        self.seen = set()
        self.checks = 0

    def select(self, state, thread, query, oldest, window, *, event=None, purpose="automatic"):
        diagnostics = window["diagnostics"]
        exclude = window["seen_refs"] | window["recent_refs"]
        eligible = [r for r in self.rows if r["turn"] < oldest and r["ref"] not in exclude]
        if not eligible:
            diagnostics.add("no_evidence")
            return []
        try:
            model = recall_large.LargeEncoder(state, thread, purpose=purpose, deadline=window["deadline"])
            target, = model.encode([query])
            ranked = self.rank(eligible, target)
            diagnostics.add("large_ranked")
            for rank, row in enumerate(ranked, 1):
                row["match"] = dict(rank=rank, pool=len(ranked))
            context = _context(self.rows, oldest)
            if event and self.trigger[1]:
                context += "\nCurrent operator message: " + self.trigger[1]
            selected = recall_judge.choose(state, thread, query, context, ranked,
                                           limit=window["remaining_items"], deadline=window["deadline"],
                                           purpose=purpose)
        except recall_judge.JudgeUnavailable as exc:
            diagnostics.add(exc.code)
            return []
        except (SemanticUnavailable, OSError, sqlite3.Error):
            diagnostics.add("large_offline")
            return []
        diagnostics.add("judge_selected" if selected else "judge_none")
        items = []
        for row in selected:
            item = lead(dict(row, reason="semantic", tentative=True), query, oldest, event=event)
            if item["fingerprint"] in window["recent"]:
                diagnostics.add("recent")
                continue
            if not recall_live_select._safe(item, self.rows, ""):
                diagnostics.add("unsafe")
                continue
            if not current_report(state, thread, row):
                diagnostics.add("stale")
                continue
            if event:
                item["signal"] = event["kind"]
            items.append(dict(item, judge_reason=row["judge_reason"]))
        return items

    def check(self, state, thread, active, start, oldest, window):
        diagnostics = window["diagnostics"]
        # Bound added latency on a long autonomous turn. One admission still
        # seals the encounter phase, even when Luna supplied only one lead.
        if self.checks >= 5:
            diagnostics.add("paused")
            return [], None
        for i, item in enumerate(active):
            if item.get("type") != "function_call":
                continue
            name = item.get("name", "")
            if name == "view_pdf_page":
                try:
                    path = json.loads(item["arguments"])["path"]
                    if not isinstance(path, str) or not path or "heritage" in path.casefold():
                        raise ValueError
                except (ValueError, TypeError, KeyError, RecursionError):
                    diagnostics.add("restricted")
                    return [], None
            if i >= start and name.startswith("history_"):
                diagnostics.add("manual_lookup")
                return [], None
        signals = recall_signals.signals(active, start, state=state, thread=thread, turn=window["turn"])
        cues = []
        for s in signals:
            text = s["text"]
            if (s["kind"] not in ("thought", "search", "post", "page") or not text
                    or AUTHORITY.search(text) or not hosted_safe_text(text)):
                continue
            key = recall_index.digest(text)
            if key in self.seen:
                diagnostics.add("repeated_cue")
                continue
            self.seen.add(key)
            cues.append(s)
        if not cues:
            diagnostics.add("no_signal")
            return [], None
        # One request per new batch, with visible progress first. Spread the
        # available text across search hits instead of always taking hit #1.
        self.checks += 1
        width = 4000 // len(cues)
        query = "\n".join(s["text"][:width] for s in cues).encode()[:8192].decode(errors="ignore")
        event = cues[0] if len(cues) == 1 else {"kind": "batch"}
        selected = self.select(state, thread, query, oldest, window, event=event)
        return selected, max(s["index"] for s in cues) + 1


def opening(state, thread, turn, oldest, window, *, resident=None):
    state = Path(state)
    diagnostics = window["diagnostics"]
    trigger = recall_live_select._opening(state, thread, turn, diagnostics)
    if not trigger or not hosted_safe_text(trigger[1]):
        diagnostics.add("opening_excluded")
        return [], None
    try:
        if resident is None:
            rows = _snapshot(state, thread, turn, oldest)
            encoder = recall_large.LargeEncoder(state, thread, purpose="index", deadline=window["deadline"])
            vectors, _ = _vectors(state, thread, rows, encoder)

            def rank(eligible, target):
                return recall_large.rank(eligible, vectors, target)
        else:
            rows, rank = resident.prepare(thread, turn, oldest, window["deadline"])
            diagnostics.add("resident_" + resident.backend)
    except (ValueError, OSError, sqlite3.Error):
        diagnostics.add("large_offline")
        return [], None
    diagnostics.add("large_indexed")
    index = SemanticIndex(rows, rank, trigger)
    if trigger[1]:
        selected = index.select(state, thread, trigger[1], oldest, window)
    else:
        diagnostics.add("no_signal")
        selected = []
    if recall_live_select._opening(state, thread, turn) != trigger:
        return [], None
    return selected, index
