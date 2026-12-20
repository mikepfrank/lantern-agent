"""Resolve resource mentions against the private room's grant and delivery ledgers."""

from contextlib import ExitStack, closing
from itertools import islice
from pathlib import Path
import json
import re
import sqlite3

from .clone_fetch import normalize_repository
from .clone_grants import checkout_path, selection_path
from .import_fetch import valid_filename


_MAX_TEXT = 32768
_MAX_CANDIDATES = 24
_MAX_LOOKUPS = 6
_MAX_RECORDS = 3
_MAX_RECEIPTS = 3
_PATH = re.compile(r"""(?<![\w./-])(?:(['"`])(/work/selections/[^\r\n]*?)\1|"""
                   r"""(/work/(?:repos|imports|selections)/[^\s'"`;,|&()<>\[\]{}]+))""")
_SELECTION = re.compile(r"/work/selections/([\w-]+/[\w.-]+)/([0-9a-f]{40})/([0-9a-f]{64})(?:/(.*))?", re.ASCII)
_CHECKOUT_PARENT = re.compile(r"/work/repos/[a-zA-Z0-9-]{1,39}(?:/[\w-][\w.-]{0,99})?/?", re.ASCII)
_TYPED = re.compile(r"(?i)\b(repository|repo|clone|file)(?:[-_ ]+(?:clone|import))?[-_ ]+grant\s*[:# ]\s*#?([1-9]\d{0,18})\b")
_SLUG = re.compile(r"(?<![\w./-])(?:https://github\.com/)?([\w-]{1,39}/[\w.-]{1,100})(?![\w.-])", re.ASCII | re.I)
_REV = re.compile(r"(?:\s*@\s*|\s+at\s+(?:commit\s+)?)([0-9a-f]{7,40})(?![\w])", re.I)
_FILE_NAME = re.compile(r"(?<![\w./-])([a-zA-Z0-9][a-zA-Z0-9._-]{0,119})(?![\w./-])")
_DATABASE = {"repository": "repository-clones.sqlite", "file": "file-imports.sqlite"}


def _fragments(sources):
    pending = [sources]
    for _ in range(384):
        if not pending:
            return
        value = pending.pop()
        if isinstance(value, str):
            yield value
        elif isinstance(value, (dict, list, tuple)):
            children = value.values() if isinstance(value, dict) else value
            pending.extend(reversed(list(islice(children, 64))))
            if len(value) > 64:
                yield None
    if pending:
        yield None


def _selection_key(path):
    # A partial delivery attests only the paths listed in its manifest.
    if (len(path) <= 512 and _SELECTION.fullmatch(path) and path.isprintable() and "\\" not in path
            and not any(p in ("", ".", "..") for p in path.removesuffix("/").split("/")[3:])):
        return "repository_path", path, True
    return "unresolved_path", path[:240], True


def _mentions(text, *, exact_path=False):
    if exact_path and text.startswith("/work/selections/"):
        yield _selection_key(text)
        return
    for m in _PATH.finditer(text):
        path = m[2] or m[3]
        if path.startswith("/work/selections/"):
            yield _selection_key(path)
        elif path.startswith("/work/repos/"):
            parts = path.split("/")
            if len(parts) >= 6 and re.fullmatch(r"[0-9a-f]{40}", parts[5]) and ".." not in parts[6:]:
                yield "repository_path", "/".join(parts[:6]), True
            else:
                yield "unresolved_path", path[:240], True
        else:
            name = path.removeprefix("/work/imports/")
            if valid_filename(name):
                yield "file_path", path, True
            else:
                yield "unresolved_path", path[:240], True
    for m in _TYPED.finditer(text):
        number = int(m[2])
        if number < 2**63:
            yield ("file_grant" if m[1].lower() == "file" else "repository_grant"), number, True
    for m in _SLUG.finditer(text):
        try:
            slug = normalize_repository(m[1].rstrip("."))
        except ValueError:
            continue
        revision = _REV.match(text, m.end())
        if revision:
            yield "repository_revision", slug + "@" + revision[1].lower(), True
        else:
            qualified = m[0].lower().startswith("https://github.com/") or re.search(
                r"""(?i)\b(?:repo(?:sitory)?|checkout)\s+[`'"]?$""", text[max(0, m.start()-18):m.start()])
            yield "repository_name", slug, bool(qualified)
    for m in _FILE_NAME.finditer(text):
        if "." in m[1] and valid_filename(m[1].rstrip(".")):
            yield "file_name", m[1].rstrip("."), False


def _candidates(sources, tool, watch_paths=()):
    candidates = {}
    # Replay exact selectors from the original review as paths, never as
    # shell syntax or reconstructed prose. Check the live ledgers again.
    for path in islice(watch_paths, _MAX_LOOKUPS):
        for kind, value, explicit in _mentions(path, exact_path=True):
            if kind in ("repository_path", "file_path") and value == path:
                candidates[kind, value] = True
    args = sources[0] if sources and isinstance(sources[0], dict) else {}
    number = args.get("grant_id", args.get("request_id"))
    if type(number) is int and 0 < number < 2**63:
        if tool in ("repository_clone_status", "clone_repository", "browse_repository", "import_repository_files"):
            candidates["repository_grant", number] = True
        if tool in ("file_import_status", "import_file"):
            candidates["file_grant", number] = True
    remaining = _MAX_TEXT
    truncated = False
    for part in _fragments(sources):
        if part is None:
            truncated = True
            continue
        if remaining <= 0:
            truncated = True
            break
        text = part[:remaining]
        remaining -= len(text)
        truncated |= len(text) < len(part)
        for kind, value, explicit in _mentions(text, exact_path=part == args.get("path")):
            key = (kind, value)
            if key in candidates:
                candidates[key] |= explicit
            elif len(candidates) < _MAX_CANDIDATES:
                candidates[key] = explicit
            elif explicit:
                # An explicit path or grant takes precedence over prose guesses.
                victim = next((k for k, v in reversed(candidates.items()) if not v), None)
                if victim is not None:
                    del candidates[victim]
                    candidates[key] = True
                truncated = True
            else:
                truncated = True
    return sorted(candidates.items(), key=lambda item: not item[1]), truncated


def _delivery(repo, row, relative):
    receipt = {k: row[k] for k in ("commit", "delivered_at", "sha256")}
    if row["files"] is None:
        return dict(receipt, path=checkout_path(repo, row["commit"]))
    files = json.loads(row["files"])
    receipt.update(delivery_kind="selected_files", file_count=len(files),
                   path=selection_path(repo, row["commit"], row["sha256"]))
    if relative:
        file = next((f for f in files if f["path"] == relative), None)
        if file:
            receipt["selected_file"] = {k: file[k] for k in ("path", "size_bytes", "sha", "sha256")}
        else:
            receipt["selected_directory"] = relative.removesuffix("/")
    return receipt


def _repository(db, kind, value):
    # Older ledgers contain only full clones. Never count a partial import
    # as evidence for a path under /work/repos, or the converse.
    selection = _SELECTION.fullmatch(value) if kind == "repository_path" else None
    has_selections = (kind != "repository_path" or selection) and db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='selections'").fetchone()
    received = """SELECT id, grant_id, tip, delivered_at, sha256, NULL AS files
                  FROM deliveries WHERE status='delivered'"""
    params = []
    pin = None
    relative = None
    if selection:
        if not has_selections:
            return [], False, False
        slug, pin, digest, relative = selection.groups()
        received = """SELECT id, grant_id, tip, delivered_at, sha256, files FROM selections
                      WHERE status='delivered' AND tip=? AND sha256=?"""
        params.extend((pin, digest))
        if relative:
            # Compare literal file and ancestor names, including any % and _
            # in a Git path. A similar prefix is insufficient.
            prefix = relative.removesuffix("/") + "/"
            received += """ AND EXISTS (SELECT 1 FROM json_each(files)
                WHERE json_extract(value, '$.path')=?
                   OR substr(json_extract(value, '$.path'),1,length(?))=?)"""
            params.extend((relative, prefix, prefix))
        predicate = "repository=? AND EXISTS (SELECT 1 FROM received WHERE grant_id=grants.id)"
        query = [slug]
    elif kind == "repository_grant":
        predicate, query = "id=?", [value]
    else:
        if kind == "repository_path":
            _, _, _, owner, repo, pin = value.split("/")
            slug = owner + "/" + repo
        elif kind == "repository_revision":
            slug, pin = value.split("@")
        else:
            slug = value
        predicate, query = "repository=?", [slug]
        if pin:
            predicate += """ AND (tip LIKE ? OR EXISTS (SELECT 1 FROM received d WHERE
                d.grant_id=grants.id AND d.tip LIKE ?))"""
            query += [pin + "%", pin + "%"]
    if has_selections and not selection:
        received += """ UNION ALL SELECT id, grant_id, tip, delivered_at, sha256, files
                        FROM selections WHERE status='delivered'"""
    rows = db.execute(f"""WITH received AS ({received})
        SELECT id AS grant_id, repository, repository_id, branch,
        tip AS approved_commit, purpose AS requested_purpose, status, mode, decided_at, revoked_at
        FROM grants WHERE {predicate} ORDER BY id DESC LIMIT ?""", (*params, *query, _MAX_RECORDS + 1)).fetchall()
    records, ambiguous_pin = [], False
    for row in rows[:_MAX_RECORDS]:
        record = dict(row)
        receipts = db.execute(f"""WITH received AS ({received})
            SELECT tip AS 'commit', delivered_at, sha256, files FROM received
            WHERE grant_id=? AND (? IS NULL OR tip LIKE ?) ORDER BY delivered_at DESC, id DESC LIMIT ?""",
            (*params, row["grant_id"], pin, pin + "%" if pin else None, _MAX_RECEIPTS + 1)).fetchall()
        record["deliveries"] = [_delivery(row["repository"], r, relative) for r in receipts[:_MAX_RECEIPTS]]
        record["more_deliveries"] = len(receipts) > _MAX_RECEIPTS
        if pin and len(pin) < 40:
            tips = {r["commit"] for r in receipts}
            if row["approved_commit"].startswith(pin):
                tips.add(row["approved_commit"])
            ambiguous_pin |= len(tips) > 1 or record["more_deliveries"]
        records.append(record)
    return records, len(rows) > _MAX_RECORDS, ambiguous_pin


def _file(db, kind, value):
    name = None if kind == "file_grant" else value.removeprefix("/work/imports/")
    if name is None:
        predicate, params = "id=?", (value,)
    else:
        predicate = "EXISTS (SELECT 1 FROM json_each(files) WHERE json_extract(value,'$.filename')=?)"
        params = (name,)
    rows = db.execute(f"""SELECT id AS grant_id, project, collection, files, status, mode, decided_at, revoked_at
        FROM grants WHERE {predicate} ORDER BY id DESC LIMIT ?""", (*params, _MAX_RECORDS + 1)).fetchall()
    records = []
    for row in rows[:_MAX_RECORDS]:
        record = dict(row)
        files = [f for f in json.loads(record.pop("files")) if name is None or f["filename"] == name]
        record["filenames"] = [f["filename"] for f in files]
        if len(files) == 1:
            record["approved_url"] = files[0]["url"]
        receipts = db.execute("""SELECT filename, path, sha256, delivered_at FROM transfers
            WHERE grant_id=? AND delivered_at IS NOT NULL AND (? IS NULL OR filename=?)
            AND path='/work/imports/' || filename ORDER BY id DESC LIMIT ?""",
            (row["grant_id"], name, name, _MAX_RECEIPTS + 1)).fetchall()
        record["deliveries"] = [dict(r) for r in receipts[:_MAX_RECEIPTS]]
        record["more_deliveries"] = len(receipts) > _MAX_RECEIPTS
        records.append(record)
    return records, len(rows) > _MAX_RECORDS, False


def resource_evidence(state: Path, *sources, tool=None, watch_paths=()):
    """Text selects records. Every reported fact comes from a current host ledger.

    A mentioned checkout or filename is a lookup key, never an attestation of the
    effects of a shell command, present filesystem contents, or new permissions.
    """
    candidates, truncated = _candidates(sources, tool, watch_paths)
    lookups = []
    packet_chars = 0
    with ExitStack() as stack:
        dbs = {}
        for (kind, value), explicit in candidates:
            if len(lookups) == _MAX_LOOKUPS:
                truncated = True
                break
            if kind == "unresolved_path":
                item = {"kind": kind, "selector": value, "status": "unavailable", "records": []}
                if _CHECKOUT_PARENT.fullmatch(value):
                    item.update(status="checkout_required", guidance=(
                        "This path does not identify a single checkout. Narrow the command to the "
                        "delivered repository and revision. No grant lookup was made for this path."
                    ))
                lookups.append(item)
                continue
            ledger = kind.split("_", 1)[0]
            try:
                if ledger not in dbs:
                    uri = (Path(state) / _DATABASE[ledger]).resolve().as_uri() + "?mode=ro"
                    db = stack.enter_context(closing(sqlite3.connect(uri, uri=True, timeout=0.25)))
                    db.row_factory = sqlite3.Row
                    db.execute("BEGIN")
                    dbs[ledger] = db
                db = dbs[ledger]
                # Bound the cost of non-indexed filename and repository lookups.
                db.set_progress_handler(lambda: 1, 300000)
                lookup = _repository if ledger == "repository" else _file
                records, more, ambiguous = lookup(db, kind, value)
                if not records and not explicit:
                    continue
                status = "ambiguous" if ambiguous or len(records) > 1 else ("matched" if records else "no_record")
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
                if not explicit:
                    continue
                records, more, status = [], False, "unavailable"
            item = {"kind": kind, "selector": value, "status": status, "records": records, "more_records": more}
            if ledger == "repository" and records:
                item["requested_purpose_source"] = "Lantern's clone request"
            packet_chars += len(json.dumps(item, ensure_ascii=False))
            if packet_chars > 12000:
                lookups.append({"kind": kind, "selector": value, "status": "unavailable", "records": []})
                truncated = True
                break
            lookups.append(item)
    if not lookups:
        return {}
    return {"source": "host_grant_and_delivery_ledgers", "lookups": lookups, "truncated": truncated}
