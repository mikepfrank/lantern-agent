"""Rehearse encounter matching from verified request times without live delivery."""

from pathlib import Path

from .history_records import history_records
from .history_selection import _visible_text
from .recall_authority import restricted
from .recall_boundaries import boundaries
from .recall_encounter import EncounterIndex
from .recall_live_select import _HEARTBEAT, _evidence
from .recall_live_trial import _metadata
from .recall_signals import _ALLOWED
from .recall_sources import sensitive
from .rolling_turn_numbers import room_turn_numbers


def _trigger(history, turn):
    inputs = history.execute("""SELECT e.role, e.text, i.steered, a.event_id AS approval, stamp(e.at) AS at
        FROM chat.inbox i JOIN chat.events e ON i.event_id=e.id
        LEFT JOIN chat.import_approval_events a ON a.event_id=e.id
        WHERE i.batch_id=? ORDER BY e.id""", (turn,)).fetchall()
    if any(r["steered"] for r in inputs):
        return "steered", None
    if not inputs or any(r["approval"] is not None for r in inputs):
        return "service", None
    if all(r["role"] == "operator" for r in inputs):
        text = "\n".join(r["text"] for r in inputs)
        if not text.strip() or sensitive(text) or restricted(text):
            return "private_or_restricted", None
        return "operator", inputs[-1]["at"]
    if len(inputs) == 1 and inputs[0]["role"] == "system" and inputs[0]["text"] == _HEARTBEAT:
        return "heartbeat", inputs[0]["at"]
    return "service", None


def _events(history, turn):
    # A notification needs a paired tool receipt and a publication before
    # the next request. Never treat an unpaired delivery as a reply block.
    tools = (*_ALLOWED, "read_heritage", "recall_focus")
    binds = ",".join("?" for _ in tools)
    return history.execute(f"""SELECT h.at,h.source,h.ref,h.text,h.tool,h.call_id,
        CASE WHEN h.tool='message_operator' AND h.source='result' THEN (
            SELECT stamp(e.at) FROM chat.notifications n JOIN chat.events e ON e.id=n.event_id
            WHERE n.batch_id=h.turn AND n.call_id=h.call_id
        ) ELSE h.at END AS published_at
        FROM history h WHERE h.turn=? AND ((h.source IN ('call','result') AND h.tool IN ({binds})) OR
            (h.source='lantern' AND EXISTS(
                SELECT 1 FROM chat.reply_blocks r JOIN chat.batches b ON b.id=r.batch_id
                WHERE r.event_id=h.seq AND b.id=h.turn AND r.event_id<>b.outcome)
             AND NOT EXISTS(SELECT 1 FROM chat.notifications n WHERE n.event_id=h.seq)))
        ORDER BY h.at,h.kind,h.seq""", (turn, *tools)).fetchall()


def _interval(rows):
    # A tool can only contribute a cue if both sides have a verified room
    # association and precede the next admission, in their original order.
    calls = {}
    paired = set()
    for r in rows:
        if r["source"] == "call":
            calls[r["call_id"]] = r["tool"]
        elif r["source"] == "result" and calls.pop(r["call_id"], None) == r["tool"]:
            paired.add(r["call_id"])
    for r in rows:
        if r["source"] == "lantern":
            yield r["ref"], dict(type="message", role="assistant", content=r["text"])
        elif r["call_id"] in paired:
            if r["source"] == "call":
                yield r["ref"], dict(type="function_call", call_id=r["call_id"],
                                     name=r["tool"], arguments=_visible_text(r))
            else:
                yield r["ref"], dict(type="function_call_output", call_id=r["call_id"], output=_visible_text(r))


def _rehearse(state, thread, history, numbers, turn, show_text):
    batch = history.execute("SELECT status, stamp(finished_at) FROM chat.batches WHERE id=? AND finished_at IS NOT NULL",
                            (turn,)).fetchone()
    if not batch or batch[0] != "complete":
        raise ValueError("Choose completed room turns.")
    trigger, opening = _trigger(history, turn)
    requests = [r for r in boundaries(state, thread, turn, numbers=numbers)
                if (not opening or opening <= r["admitted_at"]) and r["at"] <= batch[1]]
    result = dict(turn=turn, trigger=trigger, eligible=False, requests=len(requests), checked_boundaries=0, match=None)
    if not opening:
        return dict(result, reason=trigger)
    if len(requests) < 2:
        return dict(result, reason="no_continuation")
    first = requests[0]
    if not first["oldest"]:
        return dict(result, reason="unknown_opening_boundary")
    events = _events(history, turn)
    if any(r["tool"] == "read_heritage" for r in events):
        return dict(result, reason="private")
    focus = next((r["at"] for r in events if r["tool"] == "recall_focus"), None)
    evidence = _evidence(history, state, thread, turn, first["oldest"], first["admitted_at"], ())
    if not evidence:
        return dict(result, reason="unverified_history")
    index = EncounterIndex(evidence[0])
    window = dict(turn=turn, recent=set(), seen_refs=set(), recent_refs=set(), remaining_tokens=250)
    active, refs = [], []
    for ordinal, (prev, req) in enumerate(zip(requests, requests[1:]), 2):
        if focus and focus <= req["admitted_at"]:
            return dict(result, reason="focus")
        if not req["oldest"] or prev["at"] > req["admitted_at"]:
            continue
        result["eligible"] = True
        start = len(active)
        interval = [r for r in events if prev["at"] <= r["at"] < req["admitted_at"]
                    and r["published_at"] and prev["at"] <= r["published_at"] < req["admitted_at"]]
        for ref, item in _interval(interval):
            active.append(item)
            refs.append(ref)
        if start == len(active):
            continue
        result["checked_boundaries"] += 1
        items, position = index.check(state, thread, active, start, req["oldest"], window)
        if items:
            hit = items[0]
            match = dict(_metadata(hit), request_ordinal=ordinal, oldest=req["oldest"], trigger_ref=refs[position - 1])
            if show_text:
                match["preview"] = hit["preview"]
            if len(items) == 2:
                match["companion"] = _metadata(items[1])
                if show_text:
                    match["companion"]["preview"] = items[1]["preview"]
            return dict(result, reason="candidate", match=match)
    return dict(result, reason="quiet" if result["eligible"] else "unverified_continuations")


def run(state, thread, args):
    turns = args.turn
    if (not 1 <= len(turns) <= 20 or any(type(t) is not int or not 0 < t < 2**63 for t in turns)
            or turns != sorted(set(turns))):
        raise ValueError("Choose one to 20 distinct positive turn numbers in increasing order.")
    state = Path(state)
    results, warnings = [], []
    for turn in turns:
        # Release the shared lock on the room and usage logs between turns.
        with history_records(state, thread, snapshot=True) as (history, notes):
            numbers = room_turn_numbers(state, state / "usage.sqlite", thread, history=history)
            results.append(_rehearse(state, thread, history, numbers, turn, args.show_text))
            warnings.extend(note for note in notes if note not in warnings)
    return dict(mode="retrospective_candidates", warnings=warnings, turns=results,
                limitations=["A candidate at a later request cannot establish prevention, delivery or attention.",
                             "Each turn is independent. No opening spend, cooldown, timing or wire-cap checks.",
                             "Published blocks and archived tool pairs only. Transient X bodies and history lookups "
                             "are unavailable."])
