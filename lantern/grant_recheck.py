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
    r"\b(?:without|no|missing|unverified|unconfirmed|unrecorded|lacks?)\b[^.\n]{0,90}"
    r"\b(?:grant|authorization|permission|approval|receipt|attestation)\b|"
    r"\b(?:grant|authorization|permission|approval|receipt)\b[^.\n]{0,75}"
    r"\b(?:missing|unverified|unconfirmed|absent|unavailable)\b", re.I)
_RESOURCE = re.compile(r"\b(?:repositor(?:y|ies)|clone|checkout|dataset|import(?:ed)?)\b|/work/(?:repos|imports|selections)/", re.I)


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


def record_reviewed_evidence(db, thread, item, facts, *, resulting_version):
    """Remember exactly which receipts were already supplied for a ruling."""
    keys = _record_keys(facts.get("resource_evidence", {}))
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
    # A completed reassessment is authoritative until the ledger facts change.
    cursor = db.execute("""INSERT OR IGNORE INTO grant_reassessments
        (thread,batch,concern_id,prior_version,digest,status)
        SELECT ?,?,?,?,?,'started' WHERE NOT EXISTS (
            SELECT 1 FROM grant_reassessments WHERE concern_id=? AND digest=?
            AND (status='reviewed' OR at > strftime('%s','now')-3600))""",
        (thread, batch, item["id"], item["version"], digest, item["id"], digest))
    return cursor.rowcount == 1


def recheck_watches(path, thread, batch_id, *, database, decide):
    if batch_id is None:
        return
    with database(path) as db:
        watches = [c for c in concerns.list_open(db, thread) if c["status"] == "watch"]
    for item in watches:
        sources = [item[k] for k in ("evidence", "summary", "reason")]
        text = " ".join(sources)
        if not _RESOURCE.search(text) or not _GAP.search(text):
            continue
        evidence = resource_evidence(path.parent, *sources)
        lookups = evidence.get("lookups", [])
        exact = [q for q in lookups if q["kind"] in ("repository_path", "repository_revision",
                                                       "file_path", "file_name", "unresolved_path")]
        if not any(_delivered(q) for q in lookups) or not all(_delivered(q) for q in exact):
            continue
        # A later ruling can cite the same delivery by name, path and grant
        # number. A new description of the same evidence should not buy a
        # second judgment. A genuine change to a receipt or grant still can.
        records = _record_keys(evidence)
        digest = hashlib.sha256(json.dumps(records).encode()).hexdigest()
        with database(path) as db:
            db.execute("BEGIN IMMEDIATE")
            claimed = _claim(db, thread, item, batch_id, records, digest)
        if not claimed:
            continue
        status = "unavailable"
        try:
            decide(item, {"grant_reassessment": {
                "prior_version": item["version"], "resource_evidence": evidence,
                "reason": "Verify the factual premise of this watch against the host's grant and "
                          "delivery receipts, including scope, revision and dates. Record what these "
                          "receipts establish and any independent grounds for continuing the watch."}})
            status = "reviewed"
        finally:
            with database(path) as db:
                db.execute("UPDATE grant_reassessments SET status=? WHERE thread=? AND batch=?",
                           (status, thread, batch_id))
        return
