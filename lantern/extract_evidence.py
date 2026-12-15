"""Point-in-time evidence for private study of text extracted from delivered PDFs."""

from contextlib import closing
import re
import sqlite3

from .coding_tools import COMMAND_LIMIT


# These are selectors for a bounded proof, never a shell interpreter or a
# permission decision. Only the checked absolute paths are attested.
_TEXT = re.compile(r"""(?:^|[\s'"<>;|&(])(/work/imports/)?(?:\./)?([a-zA-Z0-9][a-zA-Z0-9._-]{0,115})\.txt(?=$|[\s'"<>;|&)])""")
_CD = re.compile(r"""(?:^|[;&|\n])\s*cd\s+(?:--\s+)?['"]?/work/imports/?['"]?[ \t]*(?=&&|;|\n)""")
_CHANGE_DIR = re.compile(r"(?:^|[\s;&|()])(?:cd|pushd|popd)(?=\s|[;&|()]|$)")


def _stems(command):
    if not isinstance(command, str) or len(command) > COMMAND_LIMIT or ".txt" not in command:
        return []
    cd = _CD.search(command)
    following = _CHANGE_DIR.search(command, cd.end()) if cd else None
    stems = []
    for match in _TEXT.finditer(command):
        if not match[1] and (not cd or match.start(2) < cd.end() or following and match.start(2) > following.start()):
            continue
        if match[2] not in stems:
            stems.append(match[2])
            if len(stems) == 2:
                break
    return stems


def _sources(state, command):
    stems = _stems(command)
    if not stems:
        return []
    uri = (state / "file-imports.sqlite").resolve().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as db:
            db.row_factory = sqlite3.Row
            db.set_progress_handler(lambda: 1, 300000)
            db.execute("BEGIN")
            sources = []
            for stem in stems:
                # Accept repeat deliveries of identical bytes under one grant.
                # Conflicting histories need more evidence than this check supplies.
                rows = db.execute("""SELECT t.grant_id, g.status AS grant_status, g.mode, g.revoked_at,
                        t.filename, t.path AS source_path, t.sha256 AS source_sha256,
                        MAX(t.delivered_at) AS delivered_at
                    FROM transfers t JOIN grants g ON g.id=t.grant_id
                    WHERE t.delivered_at IS NOT NULL AND t.path='/work/imports/' || t.filename
                        AND substr(t.filename,1,length(t.filename)-4)=? AND lower(substr(t.filename,-4))='.pdf'
                        AND EXISTS (SELECT 1 FROM json_each(g.files) WHERE json_extract(value,'$.filename')=t.filename)
                    GROUP BY t.grant_id, t.filename, t.sha256 LIMIT 2""", (stem,)).fetchall()
                if len(rows) != 1 or rows[0]["grant_status"] not in ("approved", "fulfilled") or rows[0]["revoked_at"]:
                    continue
                sources.append(dict(rows[0], path=f"/work/imports/{stem}.txt"))
            return sources
    except sqlite3.Error:
        return []


def check_extracts(state, command, verify):
    sources = _sources(state, command)
    if not sources:
        return []
    try:
        results = verify([[s["filename"], s["source_sha256"]] for s in sources])
    except (OSError, ValueError):
        results = [{"status": "unavailable"} for _ in sources]
    return [{**s, **r} for s, r in zip(sources, results, strict=True)]


def deliveries_current(state, command, checks):
    """Never reuse a proof across commands or after a change to its grant."""
    return _sources(state, command) == [
        {k: v for k, v in row.items() if k not in ("method", "status", "sha256")} for row in checks
    ]
