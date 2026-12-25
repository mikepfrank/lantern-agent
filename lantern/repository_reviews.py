"""Attach private review history to one host-resolved repository approval."""

import json

from .operator_review import repository_key
from .resource_evidence import resource_evidence


def action_grant(facts, tool, args):
    """Only a pinned proposal or a delivered path in the action itself can select a grant."""
    grant = facts.get("repository_grant")
    if grant:
        return grant if repository_key(grant) else None
    if tool not in ("coding_run", "workspace_read", "workspace_list", "view_pdf_page", "view_image"):
        return None
    if tool == "view_image" and args.get("source") != "workspace":
        return None
    text = args.get("command" if tool == "coding_run" else "path")
    if not isinstance(text, str):
        return None
    evidence = facts.get("resource_evidence", {})
    if evidence.get("truncated"):
        return None
    grants = {}
    for lookup in evidence.get("lookups", []):
        if lookup["kind"] == "unresolved_path" and lookup["selector"] in text:
            return None
        if lookup["kind"] != "repository_path" or lookup["selector"] not in text:
            continue
        if lookup["status"] != "matched" or len(lookup["records"]) != 1:
            return None
        record, = lookup["records"]
        key = repository_key(record)
        if not key or not record.get("deliveries"):
            return None
        grants[key] = record
    return next(iter(grants.values())) if len(grants) == 1 else None


def record_call(db, thread, call_id, tool, grant):
    # Keep the host's pre-dispatch check, never the file list or arbitrary command text.
    receipt = {k: grant[k] for k in ("grant_id", "repository_id", "repository", "branch", "mode",
               "approved_commit", "decided_at", "target_commit", "scope", "file_count", "size_bytes",
               "selection_digest") if k in grant}
    receipt["tool"] = tool
    db.execute("INSERT INTO repository_call_scopes VALUES(?,?,?)", (thread, call_id, json.dumps(receipt)))


def recent_calls(db, thread, calls):
    """Use only actual, completed calls matching the original arguments, including rationale."""
    receipts = []
    for call_id, digest in calls:
        row = db.execute("""SELECT s.receipt,a.result FROM repository_call_scopes s
            JOIN actions a USING(thread,call_id) WHERE s.thread=? AND s.call_id=?
            AND a.digest=? AND a.result IS NOT NULL""", (thread, call_id, digest)).fetchone()
        if row:
            result = json.loads(row[1])
            receipts.append(dict(json.loads(row[0]), call_id=call_id,
                                 returned_error=isinstance(result, dict) and "error" in result))
    return receipts


def context_grant(state, facts, tools=None):
    """Recheck the current identity. Historical calls never attest present permission."""
    receipts = facts.get("recent_repository_calls", [])
    if tools is not None:
        receipts = [r for r in receipts if r["tool"] in tools]
    keys = {repository_key(r) for r in receipts}
    if len(keys) != 1 or None in keys:
        return None
    grant = receipts[0]
    evidence = resource_evidence(state, {"grant_id": grant["grant_id"]}, tool="repository_clone_status")
    for lookup in evidence.get("lookups", []):
        if lookup["kind"] == "repository_grant" and lookup["status"] == "matched":
            record, = lookup["records"]
            if repository_key(record) in keys:
                return record
    return None


def add_clarifications(facts, room, thread, batch_id, grant):
    if room and grant:
        answers = room.repository_clarifications(thread, batch_id, grant)
        if answers:
            facts["repository_clarifications"] = {
                "grant_id": grant["grant_id"], "repository": grant["repository"], "branch": grant["branch"],
                "operator_answers": answers,
            }
