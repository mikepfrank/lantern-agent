"""Dated, citable projections of signed-in decisions from the file import ledger."""

import json

from .history_calls import _OMITTED


GRANT_RECORDS = """SELECT 'file-grant:' || id AS ref, at, 'file_grant' AS source,
    'operator' AS author, NULL AS tool, document AS text, NULL AS turn, NULL AS call_id,
    4 AS kind, id AS seq, NULL AS release_id, NULL AS release_at, NULL AS recorded_at,
    evidence AS grant_evidence FROM file_grant_records"""


def _approval_receipts(db, grants, through):
    """Link a historical scoped status only when it agrees with the original decision."""
    refs = {}
    rows = db.execute("""SELECT ref,at,text FROM native_records
        WHERE source='result' AND tool='file_import_status' AND at<=? ORDER BY at,seq,ref""", (through,))
    for row in rows:
        try:
            receipt = json.loads(row["text"].removesuffix("\n" + _OMITTED))
        except (ValueError, RecursionError):
            continue
        if not isinstance(receipt, dict) or receipt.get("status") != "approved":
            continue
        number = receipt.get("id")
        if type(number) is not int or number in refs or number not in grants:
            continue
        grant = grants[number]
        if row["at"] >= grant["at"] and all(receipt.get(k) == grant[k] for k in
                ("project", "collection", "files", "decided_at", "mode")):
            refs[number] = row["ref"]
    return refs


def prepare_file_grants(db, through, *, have_native):
    """Build a transient view from the read-only, room-owned ledger as of the search cutoff."""
    db.execute("""CREATE TEMP TABLE file_grant_records (
        id INTEGER PRIMARY KEY, at TEXT, document TEXT, evidence TEXT)""")
    grants = {}
    # A one-time grant is fulfilled on the last file's delivery, independently of its approval.
    rows = db.execute("""SELECT g.*,stamp(g.decided_at) AS at,
        CASE WHEN g.status='fulfilled' THEN (SELECT max(stamp(t.delivered_at))
            FROM file_imports.transfers t WHERE t.grant_id=g.id AND t.delivered_at IS NOT NULL)
        END AS fulfilled_at,
        CASE WHEN g.revoked_at IS NOT NULL AND stamp(g.revoked_at)<=?
            THEN g.revoked_at END AS known_revocation
        FROM file_imports.grants g WHERE g.status IN ('approved','revoked','fulfilled')
        AND g.mode IN ('once','standing') AND g.decided_at IS NOT NULL AND stamp(g.decided_at)<=?""",
        (through, through))
    for row in rows:
        grant = dict(row)
        grant["files"] = json.loads(grant["files"])
        grants[grant["id"]] = grant
    refs = _approval_receipts(db, grants, through) if grants and have_native else {}
    for number, grant in grants.items():
        filenames = [file["filename"] for file in grant["files"]]
        revoked_at = grant["known_revocation"]
        status = "approved"
        if revoked_at:
            status = "revoked"
        elif grant["fulfilled_at"] and grant["fulfilled_at"] <= through:
            status = "fulfilled"
        evidence = {"grant_id": number, "filenames": filenames, "mode": grant["mode"], "status": status,
                    "decided_at": grant["decided_at"], "revoked_at": revoked_at,
                    "provenance": "file_import_grant_ledger"}
        if number in refs:
            evidence["receipt_ref"] = refs[number]
        permission = "standing permission for repeat imports" if grant["mode"] == "standing" else "one delivery per file"
        summary = (f"File import approval #{number}: {permission}. Status: {status}.\n"
                   f"Project: {grant['project']}\nCollection: {grant['collection']}\n"
                   f"Files: {', '.join(filenames)}")
        # Only the short decision description goes to the encoder. Opening the citation
        # provides the exact approved URLs, redirects and digest constraints, even for large manifests.
        details = {"id": number, "project": grant["project"], "collection": grant["collection"], "files": grant["files"],
                   "mode": grant["mode"], "status": status, "requested_at": grant["requested_at"],
                   "decided_at": grant["decided_at"], "revoked_at": revoked_at}
        document = summary + "\n\n" + json.dumps(details, ensure_ascii=False)
        db.execute("INSERT INTO file_grant_records VALUES(?,?,?,?)",
                   (number, grant["at"], document, json.dumps(evidence, ensure_ascii=False)))
