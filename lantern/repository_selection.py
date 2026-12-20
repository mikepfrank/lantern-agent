"""Browse a pinned public repository and deliver a bounded selection under its room grant."""

import hashlib
import json
import os
from pathlib import Path
import tempfile
import zlib

from .clone_client import deliver_selection
from .clone_fetch import resolve_branch
from .clone_grants import _commit, _id, _now, _review_scope, selection_path, selection_receipt
from .file_imports import _prune_spool, _remove_object, _transfer_slot
from .repository_fetch import (
    MAX_FILES, MAX_FILE_BYTES, MAX_HEADER_BYTES, MAX_TOTAL_BYTES,
    check_path, fetch_selection, list_tree,
)


PAGE = 24
KEEP_LISTINGS = 16
_KIND = {"040000": "directory", "100644": "file", "100755": "file", "120000": "symlink", "160000": "submodule"}


def _listing(db, grant, number):
    if type(number) is not int or not 0 < number < 2**63:
        raise ValueError("Use the numeric listing_id returned by browse_repository.")
    row = db.execute("SELECT * FROM repository_listings WHERE id=? AND grant_id=?",
                     (number, grant["id"])).fetchone()
    if not row:
        raise ValueError("Listing expired or belongs to another grant. Browse this repository again.")
    result = dict(row)
    result["entries"] = json.loads(zlib.decompress(row["entries"]))
    return result


def _entry(listing, number):
    if type(number) is not int or not 1 <= number <= len(listing["entries"]):
        raise ValueError("Use a numbered entry from this listing.")
    return listing["entries"][number - 1]


def _browse_args(args):
    if "next_offset" in args:
        raise ValueError("Pass the returned next_offset as offset. A null next_offset means the listing is complete.")
    if not set(args) <= {"grant_id", "listing_id", "directory", "recursive", "query", "offset", "approved_revision"}:
        raise ValueError("Browse by grant and listing number. The host resolves the revision.")
    if any(type(args.get(k, False)) is not bool for k in ("recursive", "approved_revision")):
        raise ValueError("Use booleans for recursive and approved_revision.")
    offset = args.get("offset", 0)
    if type(offset) is not int or not 0 <= offset <= 25000:
        raise ValueError("Use an integer offset from 0 to 25000. Stop when next_offset is null.")
    if offset and ("listing_id" not in args or {"directory", "recursive", "approved_revision"} & args.keys()):
        raise ValueError("To continue, use the returned next_page_args with a fresh rationale. Keep grant_id, "
                         "the returned listing_id, the same query if used, and next_offset as offset. "
                         "Omit directory, recursive and approved_revision. A directory entry opens a new listing.")
    if "directory" in args and "listing_id" not in args:
        raise ValueError("Opening a directory requires its parent listing_id.")
    if "listing_id" in args and "approved_revision" in args:
        raise ValueError("Omit approved_revision when using listing_id. The saved listing pins the revision.")
    if "listing_id" in args and "directory" not in args and "recursive" in args:
        raise ValueError("Omit recursive when paging a saved listing. Choose depth when opening a directory or root.")
    query = args.get("query", "")
    if not isinstance(query, str) or len(query) > 160 or not query.isprintable():
        raise ValueError("Use a printable path substring of up to 160 characters.")


def _directory(listing, number):
    row = _entry(listing, number)
    if row["type"] != "tree":
        raise ValueError("Choose a directory entry to open, or select regular files with import_repository_files.")
    return row


def _files(listing, args, repo):
    if set(args) == {"grant_id", "listing_id", "whole_directory"} and args["whole_directory"] is True:
        if not listing["recursive"]:
            raise ValueError("Open the directory with recursive=true before importing the whole directory.")
        chosen = listing["entries"]
    elif set(args) == {"grant_id", "listing_id", "entries"}:
        ids = args["entries"]
        if not isinstance(ids, list) or not 1 <= len(ids) <= MAX_FILES:
            raise ValueError("Choose 1 to 64 entry numbers or explicitly select whole_directory=true.")
        chosen = [_entry(listing, i) for i in ids]
        prefixes = tuple(r["path"] + "/" for r in chosen if r["type"] == "tree")
        if prefixes:
            if not listing["recursive"]:
                raise ValueError("First open the directory with browse_repository, listing_id, directory and "
                                 "recursive=true. Then use its new listing_id and whole_directory=true.")
            chosen.extend(r for r in listing["entries"] if r["path"].startswith(prefixes))
    else:
        raise ValueError("Use grant_id, listing_id and either entries or whole_directory=true.")
    files = {}
    for row in chosen:
        if row["type"] == "tree":
            continue
        if _KIND[row["mode"]] != "file":
            raise ValueError("Selections cannot follow symlinks or submodules. Select regular files only.")
        path = row["path"]
        if len(selection_path(repo, listing["tip"], "0" * 64)) + 1 + len(path) > 512:
            raise ValueError("A selected destination exceeds the 512-character workspace path limit.")
        if row["size"] > MAX_FILE_BYTES:
            raise ValueError("A selected file exceeds 16 MiB. Choose smaller files.")
        files[path] = {"path": path, "size_bytes": row["size"], "sha": row["sha"]}
        if len(files) > MAX_FILES:
            raise ValueError("This selection exceeds 64 files. Select fewer entries or a smaller directory.")
    if not files or sum(f["size_bytes"] for f in files.values()) > MAX_TOTAL_BYTES:
        raise ValueError("The selection must contain regular files totaling at most 64 MiB.")
    return [files[p] for p in sorted(files)]


def _manifest(files):
    return hashlib.sha256(json.dumps(files, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _permitted(db, grants, number, manifest=None):
    grant = grants.scope(db, number)
    if grant["mode"] == "once":
        if db.execute("SELECT 1 FROM deliveries WHERE grant_id=? AND status IN ('prepared','delivered')",
                      (number,)).fetchone():
            raise ValueError("This one-time grant was used or reserved for a full checkout.")
        if manifest and db.execute("""SELECT 1 FROM selections WHERE grant_id=? AND manifest<>?
                AND status IN ('prepared','delivered')""", (number, manifest)).fetchone():
            raise ValueError("This one-time grant already has a different selection. Check repository_clone_status.")
    return grant


def selection_evidence(grants, tool, args):
    """Freeze the exact branch tip or resolve a host-issued listing before screening."""
    number = _id(args.get("grant_id"))
    browse = tool == "browse_repository"
    if browse:
        _browse_args(args)
    with grants.connect() as db:
        grant = _permitted(db, grants, number)
        listing = _listing(db, grant, args.get("listing_id")) if not browse or "listing_id" in args else None
        extra = {}
        receipt_only = False
        if not browse:
            files = _files(listing, args, grant["repository"])
            key = _manifest(files)
            _permitted(db, grants, number, key)
            receipt_only = db.execute("""SELECT 1 FROM selections WHERE grant_id=? AND tip=?
                AND manifest=? AND status='delivered'""", (number, listing["tip"], key)).fetchone() is not None
            extra = {"selection_digest": key, "file_count": len(files),
                     "size_bytes": sum(f["size_bytes"] for f in files),
                     "untrusted_paths": [f["path"] for f in files]}
        elif "directory" in args:
            extra["untrusted_directory"] = _directory(listing, args["directory"])["path"]
    tip = listing["tip"] if listing else grant["commit"]
    source = "pinned_listing" if listing else "approved_commit"
    # A branch grant covers future tips even if the initial full pack never fit.
    # The full clone's original first-delivery rule remains independent.
    if not listing and grant["mode"] == "standing" and not args.get("approved_revision"):
        resolved = resolve_branch(grant["repository"], grant["branch"])
        if resolved["repository_id"] != grant["repository_id"] or resolved["branch"] != grant["branch"]:
            raise ValueError("GitHub repository identity or branch changed. Request a new grant.")
        tip = _commit(resolved["commit"])
        source = "resolved_branch_tip"
        with grants.connect() as db:
            grants.scope(db, number)  # Revocation can race the remote lookup.
    scope = _review_scope(grant, tool, tip, source, receipt_only=receipt_only)
    if not browse:
        # _files resolves the entire saved listing, including off-page files.
        scope.update(listing_id=listing["id"], entire_selection_covered=True,
                     prior_deliveries_limit_selection=grant["mode"] == "once")
    return {"grant_id": number, "repository": grant["repository"], "repository_id": grant["repository_id"],
            "mode": grant["mode"], "branch": grant["branch"], "approved_commit": grant["commit"],
            "target_commit": tip, "decided_at": grant["decided_at"], "operation": tool, "scope": scope, **extra}


def _page(listing, grant, args):
    query = args.get("query", "").casefold()
    offset = args.get("offset", 0)
    rows = [(i, item) for i, item in enumerate(listing["entries"], 1) if query in item["path"].casefold()]
    if offset > len(rows):
        raise ValueError(f"Offset {offset} exceeds the {len(rows)} matches for this query. "
                         "Use the previous page's next_page_args or restart this listing at offset 0.")
    page = [{"entry": i, "path": r["path"], "kind": _KIND[r["mode"]], "size_bytes": r.get("size")}
            for i, r in rows[offset:offset + PAGE]]
    next_offset = offset + PAGE if offset + PAGE < len(rows) else None
    result = {"repository": grant["repository"], "grant_id": grant["id"], "commit": listing["tip"],
              "listing_id": listing["id"], "directory": listing["directory"], "recursive": bool(listing["recursive"]),
              "total_entries": len(listing["entries"]), "matches": len(rows),
              "next_offset": next_offset, "untrusted_entries": page}
    if next_offset is not None:
        result["next_page_args"] = {"grant_id": grant["id"], "listing_id": listing["id"], "offset": next_offset}
        if query:
            result["next_page_args"]["query"] = args["query"]
    return result


def browse_repository(grants, args, tip):
    _browse_args(args)
    with grants.connect() as db:
        grant = _permitted(db, grants, _id(args.get("grant_id")))
        if grant["status"] != "approved" or (grant["mode"] == "once" and tip != grant["commit"]):
            raise ValueError("Browsing requires an active grant for this revision.")
        directory, tree = "", tip
        if "listing_id" in args:
            listing = _listing(db, grant, args["listing_id"])
            if listing["tip"] != tip:
                raise ValueError("This listing does not match the reviewed revision.")
            if "directory" not in args:
                return _page(listing, grant, args)
            row = _directory(listing, args["directory"])
            directory, tree = row["path"], row["sha"]
        recursive = args.get("recursive", False)
        key = (grant["id"], tip, directory, recursive)
        cached = db.execute("""SELECT id FROM repository_listings WHERE grant_id=? AND tip=?
                               AND directory=? AND recursive=?""", key).fetchone()
        if cached:
            return _page(_listing(db, grant, cached[0]), grant, args)

    entries = list_tree(grant["repository"], grant["repository_id"], tree, recursive=recursive)
    if directory:
        entries = [{**item, "path": check_path(directory + "/" + item["path"])} for item in entries]
    blob = zlib.compress(json.dumps(entries, ensure_ascii=False, separators=(",", ":")).encode(), 1)
    with grants.connect(write=True) as db:
        if _permitted(db, grants, grant["id"])["status"] != "approved":
            raise ValueError("This grant is no longer active.")
        db.execute("""INSERT OR IGNORE INTO repository_listings(grant_id,tip,directory,recursive,entries)
                      VALUES(?,?,?,?,?)""", (*key, blob))
        number, = db.execute("""SELECT id FROM repository_listings WHERE grant_id=? AND tip=?
                                AND directory=? AND recursive=?""", key).fetchone()
        # Never recycle an expired handle or discard a pending delivery's listing.
        db.execute("""DELETE FROM repository_listings WHERE id NOT IN (
            SELECT id FROM repository_listings ORDER BY id DESC LIMIT ?)
            AND id NOT IN (SELECT listing_id FROM selections WHERE status='prepared')""", (KEEP_LISTINGS,))
        return _page(_listing(db, grant, number), grant, args)


def _download(grant, tip, files, spool, used, limit):
    if used + sum(f["size_bytes"] for f in files) + MAX_HEADER_BYTES > limit:
        raise ValueError("Repository staging is full. Retry an interrupted delivery first.")
    fd, name = tempfile.mkstemp(dir=spool, prefix=".fetch-")
    os.close(fd)
    temp = Path(name)
    try:
        bundle = fetch_selection(grant["repository"], grant["repository_id"], tip, files, temp)
        target = spool / bundle["sha256"]
        temp.chmod(0o444)
        if os.name == "nt" and target.exists():
            target.chmod(0o600)
        os.replace(temp, target)
        return bundle
    finally:
        _remove_object(temp)


def import_selection(grants, socket_path, args, tip, digest, spool, limit):
    """Retry by immutable manifest. Only a confirmed atomic publish consumes permission."""
    number = _id(args.get("grant_id"))
    with _transfer_slot(grants.path.parent):
        with grants.connect() as db:
            grant = _permitted(db, grants, number, digest)
            listing = _listing(db, grant, args.get("listing_id"))
            files = _files(listing, args, grant["repository"])
            if tip != listing["tip"] or digest != _manifest(files) or (
                    grant["mode"] == "once" and tip != grant["commit"]):
                raise ValueError("The reviewed revision or file selection changed. Browse again.")
            key = (number, tip, digest)
            prior = db.execute("SELECT * FROM selections WHERE grant_id=? AND tip=? AND manifest=?", key).fetchone()
            if prior and prior["status"] == "delivered":
                return {"status": "previously_delivered", **selection_receipt(prior, grant, details=True)}
            if grant["status"] != "approved":
                raise ValueError("This one-time grant was already used.")
        if not spool.is_dir():
            raise ValueError("Repository staging is unavailable.")
        used = _prune_spool(spool, grants)
        try:
            if prior and prior["status"] == "prepared" and (spool / prior["sha256"]).is_file():
                sha = prior["sha256"]
            else:
                bundle = _download(grant, tip, files, spool, used, limit)
                sha = bundle["sha256"]
                with grants.connect(write=True) as db:
                    _permitted(db, grants, number, digest)
                    db.execute("""INSERT INTO selections
                        (grant_id,tip,manifest,listing_id,sha256,files,size_bytes,retry,status)
                        VALUES(?,?,?,?,?,?,?,?,'prepared') ON CONFLICT(grant_id,tip,manifest) DO UPDATE SET
                        status='prepared', listing_id=excluded.listing_id, sha256=excluded.sha256,
                        files=excluded.files, retry=excluded.retry""",
                               (*key, listing["id"], sha, json.dumps(bundle["files"]),
                                sum(f["size_bytes"] for f in files), json.dumps(args)))
            # Serialize publication against signed-in revocation, as for a full clone.
            with grants.connect(write=True) as db:
                _permitted(db, grants, number, digest)
                result = deliver_selection(socket_path, grant["repository"], tip, sha)
                if "error" in result:
                    # A rejection now says nothing about an earlier lost reply.
                    # Never free a one-time grant that may already have published.
                    if result.get("definitive") is True and not (prior and prior["status"] == "prepared"):
                        db.execute("UPDATE selections SET status='failed' WHERE grant_id=? AND tip=? AND manifest=?", key)
                    return {"error": result["error"]}
                if result.get("status") not in ("imported", "already_present") or (
                        result.get("path") != selection_path(grant["repository"], tip, sha)):
                    raise ValueError("No selection receipt. Retry the same selection.")
                db.execute("""UPDATE selections SET status='delivered', delivered_at=?
                              WHERE grant_id=? AND tip=? AND manifest=?""", (_now(), *key))
                row = db.execute("SELECT * FROM selections WHERE grant_id=? AND tip=? AND manifest=?", key).fetchone()
                if grant["mode"] == "once":
                    db.execute("UPDATE grants SET status='fulfilled' WHERE id=?", (number,))
                return {"status": result["status"], **selection_receipt(row, grant, details=True)}
        finally:
            _prune_spool(spool, grants)
