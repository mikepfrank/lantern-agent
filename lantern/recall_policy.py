"""Opening policy shared by the visible trial and historical comparisons."""

import re

from .recall_continuity import milestones, superseded
from .recall_cues import cues
from .recall_rank import rank, terms
from .recall_subject import repository_leads


_EXACT = {"url", "account", "account_prefix", "repository"}


def _linked(lead, cue):
    item = dict(lead, plan_ref=cue["ref"], plan_at=cue["at"], cue=cue["text"],
                plan_offset=cue["offset"], plan_length=cue["length"])
    if "source_version" in cue:
        item["plan_version"] = cue["source_version"]
    if cue.get("tentative"):
        item["tentative"] = True
    return item


def opening(rows, previous, trigger, query, cutoff, oldest, notes, *, diagnostics=None):
    """Prefer a direct resource, then the active plan and dated findings.

    Never backfill a suppressed plan with a list of looser matches to its slug.
    """
    direct = rank(query, rows)
    yield from (p for p in direct if p["reason"] in _EXACT)
    plans = cues(rows, previous, trigger, query, cutoff, notes)
    for cue in plans:
        if not cue.get("tentative"):
            hit = next((p for p in rank(cue["text"], rows, encounter=True)
                        if p["reason"] in _EXACT), None)
            if hit:
                yield _linked(hit, cue)
    if query:
        from .recall_match import opening_work, recalled
        diagnostics = diagnostics if diagnostics is not None else set()
        work = opening_work(query, rows, oldest, diagnostics)
        if work:
            for item in work:
                if recalled(item, rows, oldest):
                    diagnostics.add("visible_work")
                else:
                    yield item
            return
        if diagnostics.intersection({"visible_work", "correction"}):
            return
    findings = milestones(query, rows, oldest=oldest) if query else []
    yield from findings
    for cue in plans:
        for p in milestones(cue["text"], rows, oldest=oldest):
            yield _linked(p, cue)
    # Don't replace an already-visible or corrected answer with a weaker
    # match. A generic chat opener alone should not trigger this fallback.
    if not plans and not findings and direct and len(terms(query)) >= 2:
        best = direct[0]
        if best["reason"] in ("lexical", "semantic") and best["kind"] in ("report", "mark"):
            if (not any((r.get("turn") or 0) >= (oldest or 0) for r in direct)
                    and not superseded(query, rows, best)):
                yield best
            elif diagnostics is not None:
                diagnostics.add("visible_subject" if any((r.get("turn") or 0) >= (oldest or 0)
                                                         for r in direct) else "correction")


def buried_account(row, rows, request, query):
    """An older, repeated timeline success at the very edge of a verified window.

    The nickname is a lookup hint. A newer receipt, an explicit spelling or a
    bare topic similarity cannot make a visible lookup eligible again.
    """
    oldest = request.get("oldest")
    if (not request.get("request_id") or not oldest or row["kind"] != "account"
            or row["reason"] != "account_prefix" or row.get("turn") != oldest
            or not row.get("related_ref") or row.get("tentative")):
        return False
    key = row["key"]
    exact = re.compile(r"(?<!\w)" + re.escape(key) + r"(?!\w)", re.I)
    if exact.search(query):
        return False
    repeated = distant = False
    for prior in rows:
        turn = prior.get("turn")
        if turn is None:
            continue
        if prior["kind"] == "account" and prior["key"] == key:
            if turn > oldest:
                return False
            if turn < oldest and prior.get("related_ref"):
                repeated = True
        if turn >= oldest and prior["kind"] in ("report", "question", "mark"):
            if exact.search(prior["text"]):
                return False
            if turn >= oldest + 4 and prior["kind"] == "report":
                distant = True
    return repeated and distant


def encounter_leads(event, rows, first, oldest):
    if event["kind"] == "repository":
        if event.get("unscoped"):
            return []
        return repository_leads(event, rows, first=first, oldest=oldest)
    if event["kind"] in ("page", "post"):
        # Match only a complete URL in the agent's own earlier report.
        # Finding it after a read is never credited as prevention.
        if event["kind"] == "post":
            url = re.compile(r"https://(?:www\.)?(?:x|twitter)\.com/(?:\w+|i/web)/status/"
                             + re.escape(event["key"]) + r"(?=$|[\s?#/)\].,])", re.I)
        else:
            url = re.compile(r"(?<![\w/])" + re.escape(event["key"]) + r"(?=$|[\s)\]`])")
        for row in reversed(rows):
            if row["kind"] == "report" and (m := url.search(row["text"])):
                return [dict(row, reason=event["kind"] + "_reference", cue=m[0],
                             match=dict(cue_type=event["kind"], cue_offset=m.start(), cue_length=len(m[0])))]
    # A fresh handle or URL by itself isn't a reason to repeat it. Page
    # titles are untrusted and cannot establish a new project association.
    return []
