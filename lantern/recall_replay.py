"""Simulate private recall at recorded request boundaries. No agent or model dispatch."""

from collections import Counter
from datetime import datetime, timedelta
import re
import time

from .history_records import history_records, utc_stamp
from .history_vectors import SemanticUnavailable
from . import recall_index as index
from . import recall_sources as sources
from . import recall_threads
from .recall_diagnostics import match_details
from .recall_rank import rank, terms


_PLAN = re.compile(r"(?im)^[ \t*#_-]*next (?:wake|beat|step)\b[^\n]{1,320}")
_STRONG = {"account", "account_prefix", "identifier", "repository", "url"}


def _opening(history, turn):
    batch = history.execute("SELECT status,finished_at FROM chat.batches WHERE id=?", (turn,)).fetchone()
    if not batch or batch["status"] != "complete" or not batch["finished_at"]:
        raise ValueError("Choose a completed room turn.")
    inputs = history.execute("""SELECT e.at,e.role,e.text FROM chat.events e JOIN chat.inbox i
        ON i.event_id=e.id WHERE i.batch_id=? AND i.steered=0 ORDER BY e.id""", (turn,)).fetchall()
    if not inputs:
        raise ValueError("The turn has no recorded opening.")
    questions = [r["text"] for r in inputs if r["role"] == "operator"]
    if questions:
        trigger = "operator"
    elif inputs[0]["text"].startswith("Scheduled heartbeat."):
        trigger = "heartbeat"
    elif inputs[0]["text"].startswith("Scheduled alarm #"):
        trigger = "alarm"
    else:
        trigger = "service"
    question = "\n".join(questions)
    return (trigger, "" if sources.sensitive(question) else question[-1600:],
            utc_stamp(inputs[-1]["at"]), utc_stamp(batch["finished_at"]))


def _plan(rows, previous, trigger, query, cutoff):
    """One-hop identifier cue from the last report. Never turn prose into work state."""
    if not previous or trigger not in ("operator", "heartbeat"):
        return []
    parts = sorted((r for r in rows if r["ref"] == previous and r["kind"] in ("report", "mark")),
                   key=lambda r: r["offset"])
    if not parts or datetime.fromisoformat(cutoff) - datetime.fromisoformat(parts[0]["at"]) > timedelta(days=1):
        return []
    body = "".join(r["text"] for r in parts if r["kind"] == "report" or r.get("is_report_chunk"))
    if not body or (trigger == "operator" and not terms(query) & terms(body)):
        return []
    lines = _PLAN.findall(body)
    if len(lines) != 1:
        return []
    return [dict(p, plan_ref=previous) for p in rank(lines[0], rows, encounter=True)
            if p["reason"] in _STRONG][:1]


def _fingerprint(row):
    if row["kind"] == "thread":
        value = (row["key"], row["owner"], row["next_step"], row["last_advanced"] or row["created_at"])
    elif row["kind"] == "account":
        value = (row["key"],)
    else:
        value = (row["key"], row["text"]) if row.get("key") else (" ".join(row["text"].casefold().split()),)
    return index.digest("\0".join(value))


def _preview(row, query):
    """Estimate the cost of a traceable historical lead, never a present-tense assertion."""
    label = {"report": "Lantern report", "question": "Mike's message", "thread": "plan",
             "account": "timeline read", "repository": "repository", "page": "external page",
             "mark": "marked " + row.get("author", "passage")}[row["kind"]]
    if row.get("revised_passage"):
        label += " (revised)"
    elif row["reason"] == "account_prefix":
        label += " (possible match)"
    elif row.get("tentative"):
        label += " (possible connection)"
    elif row["reason"] == "identifier" and row.get("landing"):
        label += " (possible project page)"
    refs = " ".join(row[k] for k in ("plan_ref", "related_ref", "ref") if row.get(k))
    body = row["text"]
    start, stop = 0, len(body)
    # Do not truncate a URL or other resource key and leave a misleading identifier.
    if row.get("anchor"):
        start = body.index(row["anchor"])
        stop = start + len(row["anchor"])
    elif not row.get("key") and len(body) > 142:
        words = terms(query)
        starts = {max(0, min(m.start() - 35, len(body) - 140))
                  for m in re.finditer(r"[^\W_]+", body) if terms(m[0]) & words}
        start = max(sorted(starts), default=0, key=lambda i: len(terms(body[i:i+140]) & words))
        stop = start + 140
    text = ("…" if start else "") + " ".join(body[start:stop].split()) + ("…" if stop < len(body) else "")
    return f"{row['at'][:10]} · {label} · {text} · {refs}", start, stop


def lead(row, query, oldest, *, event=None, edge=False):
    """Build an attributed candidate. Its receipt never needs the query or the trigger text."""
    line, start, stop = _preview(row, row.get("cue", query))
    estimate = 4 + (len(line.encode("utf-8")) + 2) // 3
    item = {k: row[k] for k in ("ref", "kind", "at", "source", "author", "turn", "reason",
                                "plan_ref", "offset", "related_ref", "revision", "source_version",
                                "plan_at", "plan_offset", "plan_length", "plan_version", "tentative") if k in row}
    if edge:
        item["edge_lookup"] = True
    if "offset" in row:
        item.update(preview_offset=row["offset"] + start, preview_length=stop-start)
    item.update(fingerprint=_fingerprint(row), version=index.digest(row["text"]), estimated_tokens=estimate,
                phase="encounter" if event else "opening", oldest=oldest, preview=line)
    if event and event.get("ref"):
        item["after"] = event["ref"]
    if details := match_details(row, event):
        item["match"] = details
    return item


def simulate(rows, *, trigger, query, previous, cutoff, requests, encounters, tasks,
             recent=(), focus=False, show_text=False, revised=False, notes=(), diagnostics=None):
    """Compute a dry run. Receipts contain no original text unless explicitly previewing."""
    selected, skipped = [], Counter()
    used = 0
    seen, refs = set(), set()
    first = requests[0] if requests else {}
    withheld = []
    if revised:
        from . import recall_policy as candidate

    def offer(row, request, event=None):
        nonlocal used
        why = None
        oldest = request.get("oldest")
        edge = revised and not event and candidate.buried_account(row, rows, request, query)
        item = lead(row, query, oldest, event=event, edge=edge)
        key, estimate = item["fingerprint"], item["estimated_tokens"]
        if revised and (not oldest or not request.get("request_id")):
            why = "no_boundary"
        elif row["ref"] in refs or key in seen:
            why = "duplicate"
        elif row.get("turn") is None and row["kind"] in ("account", "page", "repository"):
            why = "unlinked"
        elif not edge and oldest is not None and row.get("turn") is not None and row["turn"] >= oldest:
            why = "visible"
        elif oldest and row["kind"] == "account" and any(
                r["kind"] in ("report", "question", "mark") and (r.get("turn") or 0) >= oldest
                and re.search(r"(?<!\w)" + re.escape(row["key"]) + r"(?!\w)", r["text"], re.I)
                for r in rows):
            why = "visible"
        elif key in recent and trigger != "operator":
            why = "unchanged"
        elif event and event.get("key") == row.get("key") and event["kind"] == row["kind"]:
            why = "already_found"
        if why is None and used + estimate > 250:
            why = "budget"
        if why:
            skipped[why] += 1
            if len(withheld) < 12:
                withheld.append(dict(ref=row["ref"], why=why))
            return False
        used += estimate
        seen.add(key)
        refs.add(row["ref"])
        item.update(request=request.get("request_id"),
                    verified_boundary=bool(request.get("request_id") and oldest is not None))
        if not show_text:
            item.pop("preview")
        selected.append(item)
        return True

    if trigger in ("operator", "heartbeat"):
        for task in tasks[:1]:
            offer(dict(task, reason="pending"), first)
        if revised:
            leads = candidate.opening(rows, previous, trigger, query, cutoff, first.get("oldest"), notes,
                                      diagnostics=diagnostics)
        else:
            direct = rank(query, rows)
            planned = _plan(rows, previous, trigger, query, cutoff)
            leads = ([p for p in direct if p["reason"] in _STRONG] + planned
                     + [p for p in direct if p["reason"] not in _STRONG])
        for row in leads:
            if len(selected) >= 2:
                break
            offer(row, first)

    visited = set()
    repositories = set()
    for event in encounters:
        identity = event["kind"], event["key"]
        if revised and event["kind"] == "repository":
            identity += (event.get("directory"), tuple(event.get("paths", ())))
        if focus or trigger in ("alarm", "service"):
            skipped["quiet"] += 1
            continue
        if identity in visited:
            skipped["repeat_encounter"] += 1
            continue
        visited.add(identity)
        # No speculation about a trailing result with no subsequent usable request.
        following = next((b for b in requests[1:] if event["at"] < b["admitted_at"]), None)
        if not following or event["at"] <= cutoff:
            skipped["no_boundary"] += 1
            continue
        if revised:
            matches = candidate.encounter_leads(event, rows, event["key"] not in repositories,
                                                following.get("oldest"))
            if event["kind"] == "repository":
                repositories.add(event["key"])
        else:
            matches = (p for p in rank(event["text"], rows, encounter=True) if p["reason"] in _STRONG)
        if any(offer(p, following, event) for p in matches):
            break

    return dict(selected=selected, suppressed=dict(skipped), withheld=withheld, estimated_tokens=used)


def _tasks(db, history, thread, rows, cutoff, trigger, query, warnings):
    for task in recall_threads.candidates(db, thread, cutoff, trigger, query):
        # A later attempt must not refresh or silently replace a plan's original evidence.
        anchor = db.execute("""SELECT e.step_ref,s.digest FROM recall_thread_events e
            JOIN plan_sources s USING(thread,topic,revision)
            WHERE e.thread=? AND e.topic=? AND e.revision<=? AND e.at=e.step_at AND e.ref=e.step_ref
            ORDER BY e.revision DESC LIMIT 1""", (thread, task["key"], task["revision"])).fetchone()
        if (anchor and task["ref"] == anchor[0] and any(r["ref"] == task["ref"] for r in rows)
                and anchor[1] == sources.source_version(history, task["ref"])):
            yield dict(task, source_version=anchor[1])
        else:
            warnings.append("A research plan lacks unchanged evidence and was withheld.")


def inputs(history, db, thread, turn, requests, warnings, *, compare=False):
    """Freeze an eligible evidence set before evaluating either policy."""
    trigger, query, opening, finished = _opening(history, turn)
    requests = [r for r in requests if opening <= r["admitted_at"] <= r["at"] <= finished]
    cutoff = requests[0]["admitted_at"] if requests else opening
    if not requests or requests[0]["oldest"] is None:
        warnings.append("Opening visibility is unverified. Treat the replay as approximate.")
    # A subsequent lookup, correction, mark or rescue in this turn is never prior evidence.
    rows = [p for p in sources.passages(history, thread, cutoff)
            if (p["turn"] is None or p["turn"] < turn) and p["at"] < cutoff]
    events = list(sources.encounters(history, thread, turn, finished, include_posts=compare))
    previous = history.execute("""SELECT 'room:' || outcome FROM chat.batches WHERE id<?
        AND status='complete' AND outcome IS NOT NULL ORDER BY id DESC LIMIT 1""", (turn,)).fetchone()
    tasks = list(_tasks(db, history, thread, rows, cutoff, trigger, query, warnings))
    return dict(rows=rows, trigger=trigger, query=query, previous=previous[0] if previous else None,
                cutoff=cutoff, requests=requests, encounters=events, tasks=tasks)


def score(db, thread, snapshot, *, lexical=False, model=None):
    rows = snapshot["rows"]
    stats, model = index.prepare(db, thread, rows, lexical=lexical, model=model)
    try:
        rows = index.similarities(db, thread, model, snapshot["query"], rows)
    except SemanticUnavailable:
        stats["mode"] = "lexical_fallback"
    snapshot["rows"] = rows
    return stats, model


def replay(state, db, thread, turn, *, recent=(), lexical=False, focus=False, show_text=False, model=None):
    from .recall_boundaries import boundaries

    started = time.monotonic()
    requests = boundaries(state, thread, turn)
    with history_records(state, thread) as (history, warnings):
        snapshot = inputs(history, db, thread, turn, requests, warnings)
    stats, _ = score(db, thread, snapshot, lexical=lexical, model=model)
    result = simulate(**snapshot, recent=recent, focus=focus, show_text=show_text)
    requests = snapshot["requests"]
    return dict(turn=turn, trigger=snapshot["trigger"], cutoff=snapshot["cutoff"], focus=focus,
                index=stats, warnings=warnings, opening_oldest=requests[0]["oldest"] if requests else None,
                requests=len(requests), encounters=len(snapshot["encounters"]),
                elapsed_ms=round((time.monotonic()-started)*1000), **result)
