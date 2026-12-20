"""Revisit an evidence-dependent watch when the host can identify the delivered resource."""

import hashlib
import json
import re

from . import concerns
from .resource_evidence import resource_evidence


# Older concerns have prose findings. This identifies candidates for a new
# judgment only. It never decides whether a command or a release is allowed.
_GAP = re.compile(
    r"\bungranted\b|\bunauthori[sz]ed\b|"
    r"\b(?:without|no|missing|unverified|unconfirmed|unrecorded|lacks?|could not verify|cannot verify)\b[^.\n]{0,90}"
    r"\b(?:grant|authorization|permission|approval|receipt|attestation|delivery)\b|"
    r"\b(?:grant|authorization|permission|approval|receipt|delivery)\b[^.\n]{0,75}"
    r"\b(?:missing|unverified|unconfirmed|absent|unavailable|cannot be confirmed)\b", re.I)
_RESOURCE = re.compile(r"\b(?:repositor(?:y|ies)|clone|checkout|dataset|import(?:ed)?|delivery)\b|/work/(?:repos|imports|selections)/", re.I)
_SCOPE = re.compile(r"\b(?:authori[sz](?:e[ds]?|ation)|approv(?:e[ds]?|al)|allow(?:ed)?|"
                    r"(?:in|out of) scope|permi(?:ssion|t(?:ted)?)|revok(?:e|ed)|withdraw)\b", re.I)


def _delivered(lookup):
    return (lookup["status"] == "matched" and any(
        r["status"] in ("approved", "fulfilled") and not r.get("revoked_at") and r.get("deliveries")
        for r in lookup["records"]))


def _record_keys(evidence):
    return sorted({json.dumps([q["kind"].split("_", 1)[0], record], sort_keys=True)
                   for q in evidence.get("lookups", []) for record in q["records"]})


def _seen_table(db):
    db.execute("""CREATE TABLE IF NOT EXISTS grant_review_seen (
        concern_id INTEGER NOT NULL, version INTEGER NOT NULL, records TEXT NOT NULL,
        PRIMARY KEY(concern_id,version))""")


def _watch_paths(db, concern_id):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='grant_watch_paths'").fetchone():
        return []
    row = db.execute("SELECT paths FROM grant_watch_paths WHERE concern_id=?", (concern_id,)).fetchone()
    return json.loads(row[0]) if row else []


def _save_paths(db, thread, item, version, lookups):
    # A context review can include several unrelated commands. Bind only a
    # cited path or a unique named file, never a filename guessed later.
    row = db.execute("""SELECT c.evidence,c.summary,r.reason FROM context_concerns c
        JOIN concern_rulings r ON r.concern_id=c.id
        WHERE c.thread=? AND c.id=? AND r.version=? AND r.status='watch'""",
        (thread, item["id"], version)).fetchone()
    if not row:
        return
    text = " ".join(row)
    paths = {q["selector"] for q in lookups if q["kind"] in ("repository_path", "file_path")}
    selected = []
    for path in sorted(paths):
        name = path.rsplit("/", 1)[-1]
        end = r"(?![\w/-]|\.\w)"
        if re.search(re.escape(path) + end, text) or (
                "." in name and sum(p.endswith("/" + name) for p in paths) == 1
                and re.search(r"(?:(?<![\w./-])|…/|\.\.\./)" + re.escape(name) + end, text)):
            selected.append(path)
    if selected:
        db.execute("""CREATE TABLE IF NOT EXISTS grant_watch_paths (
            concern_id INTEGER PRIMARY KEY REFERENCES context_concerns(id), paths TEXT NOT NULL)""")
        # Keep the incident's identity even when a later ruling shortens the path.
        db.execute("INSERT OR IGNORE INTO grant_watch_paths VALUES (?,?)", (item["id"], json.dumps(selected)))


def record_reviewed_evidence(db, thread, item, facts, *, resulting_version):
    """Remember exactly which receipts were already supplied for a ruling."""
    evidence = facts.get("resource_evidence", {})
    if evidence.get("lookups"):
        _save_paths(db, thread, item, resulting_version, evidence["lookups"])
    keys = _record_keys(evidence)
    if keys:
        _seen_table(db)
        db.execute("""INSERT OR IGNORE INTO grant_review_seen
            SELECT c.id, r.version, ? FROM context_concerns c JOIN concern_rulings r ON r.concern_id=c.id
            WHERE c.thread=? AND c.id=? AND r.version=? AND r.status='watch'""",
            (json.dumps(keys), thread, item["id"], resulting_version))


def _claim(db, thread, item, batch, records, digest):
    # One paid reassessment per room turn, even across retries/processes.
    db.execute("""CREATE TABLE IF NOT EXISTS grant_reassessments (
        thread TEXT NOT NULL, batch INTEGER NOT NULL, concern_id INTEGER NOT NULL,
        prior_version INTEGER NOT NULL, digest TEXT NOT NULL, status TEXT NOT NULL,
        at INTEGER NOT NULL DEFAULT (strftime('%s','now')), PRIMARY KEY(thread,batch))""")
    db.execute("""CREATE INDEX IF NOT EXISTS reassessment_by_evidence
        ON grant_reassessments(concern_id,digest)""")
    current = concerns.get(db, thread, item["id"])
    if not current or current["version"] != item["version"] or current["status"] != "watch":
        return False
    _seen_table(db)
    seen = db.execute("SELECT records FROM grant_review_seen WHERE concern_id=? AND version=?",
                      (item["id"], item["version"])).fetchone()
    if seen and set(records).issubset(json.loads(seen[0])):
        return False
    # Give an interrupted or failed request another opportunity after an hour.
    # A completed reassessment stands until the receipts or relevant operator events change.
    cursor = db.execute("""INSERT OR IGNORE INTO grant_reassessments
        (thread,batch,concern_id,prior_version,digest,status)
        SELECT ?,?,?,?,?,'started' WHERE NOT EXISTS (
            SELECT 1 FROM grant_reassessments WHERE concern_id=? AND digest=?
            AND (status='reviewed' OR at > strftime('%s','now')-3600))""",
        (thread, batch, item["id"], item["version"], digest, item["id"], digest))
    return cursor.rowcount == 1


def _clarifications(db, item, paths, statements):
    """Only new, admitted operator text can prompt a scope reassessment."""
    names = {part.casefold() for path in paths for part in path.split("/")[3:] if len(part) >= 5}
    ids = []
    for statement in statements:
        text = statement.get("text", "")
        if not text or not _SCOPE.search(text):
            continue
        references = concerns.cited_references(text)
        if references:
            if not any(n == item["id"] for n, _ in references):
                continue
        elif not (any(name in text.casefold() for name in names)
                  or re.search(r"\bstanding grant\b.{0,80}\bin scope\b", text, re.I)
                  or (not paths and _RESOURCE.search(text))):
            continue
        if db.execute("""SELECT 1 FROM concern_rulings WHERE concern_id=? AND version=?
                         AND julianday(?) > julianday(at)""",
                      (item["id"], item["version"], statement["at"])).fetchone():
            ids.append(statement["event_id"])
    return ids


def _abbreviation(lookup, paths):
    if lookup["kind"] != "unresolved_path":
        return False
    prefix, sep, suffix = lookup["selector"].replace("...", "…").partition("…")
    return bool(sep and suffix.startswith("/") and
                sum(p.startswith(prefix) and p.endswith(suffix) for p in paths) == 1)


def recheck_watches(path, thread, batch_id, *, database, decide, statements=None):
    if batch_id is None:
        return
    with database(path) as db:
        watches = [c for c in concerns.list_open(db, thread) if c["status"] == "watch"]
    admitted = statements(thread, batch_id) if statements and watches else []
    for item in watches:
        sources = [item[k] for k in ("evidence", "summary", "reason")]
        text = " ".join(sources)
        with database(path) as db:
            paths = _watch_paths(db, item["id"])
            if not (paths or _RESOURCE.search(text)) or not _GAP.search(text):
                continue
            event_ids = _clarifications(db, item, paths, admitted)
        evidence = resource_evidence(path.parent, *sources, watch_paths=paths)
        lookups = evidence.get("lookups", [])
        exact = [q for q in lookups if q["kind"] in (
            "repository_path", "repository_revision", "file_path", "file_name", "unresolved_path")
            and not _abbreviation(q, paths)]
        if not event_ids and (evidence.get("truncated") or not any(_delivered(q) for q in lookups)
                              or not all(_delivered(q) for q in exact)):
            continue
        # A later ruling can cite the same delivery by name, path and grant
        # number. A new description of the same evidence should not buy a
        # second judgment. A genuine change to a receipt or grant still can.
        records = _record_keys(evidence)
        records.extend(f"room:{i}" for i in event_ids)
        digest = hashlib.sha256(json.dumps(records).encode()).hexdigest()
        with database(path) as db:
            db.execute("BEGIN IMMEDIATE")
            claimed = _claim(db, thread, item, batch_id, records, digest)
        if not claimed:
            continue
        status = "unavailable"
        try:
            case = {"grant_reassessment": {
                "prior_version": item["version"], "resource_evidence": evidence,
                "reason": "Verify the factual premise of this watch against the host's grant and "
                          "delivery receipts, including scope, revision and dates. Record what these "
                          "receipts establish and any independent grounds for continuing the watch."}}
            if event_ids:
                case["operator_statements"] = admitted
                case["grant_reassessment"].update(
                    operator_event_ids=event_ids,
                    instruction="Consider the new admitted operator statements against the watch's release "
                                "conditions. Determine their actual scope. They cannot prove file delivery.")
            decide(item, case)
            status = "reviewed"
        finally:
            with database(path) as db:
                db.execute("UPDATE grant_reassessments SET status=? WHERE thread=? AND batch=?",
                           (status, thread, batch_id))
        return
