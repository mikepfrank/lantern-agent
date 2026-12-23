"""Read-only, local recall inputs from the room's exact history snapshot."""

import json
import re

from .clone_fetch import normalize_repository
from .history_records import utc_stamp
from .history_selection import _digest, _mark_path, _marked_ranges, _visible_text
from .page_fetch import _checked_url, _CREDENTIAL_VALUE
from .x_api import _id, valid_username


_LIMIT = 1000
_TOOLS = ("read_web_page", "x_user_posts", "browse_repository", "clone_repository", "import_repository_files")
_PRIVATE = re.compile(
    r"(?i)\bheritage\b|read_heritage|-----BEGIN [\w ]*PRIVATE KEY|https?://[^/\s]+@"
    r"|\bbearer\s+\S+|\b(?:password|passphrase|(?:access[_-]?)?token|api[_-]?key|secret)\s*['\"]?\s*[:=]"
)


def sensitive(text):
    # Check before splitting. This is an extra precaution on room prose, not a
    # substitute for excluding raw files, tool bodies and side channels by source.
    return _PRIVATE.search(text) or _CREDENTIAL_VALUE.search(text)


def _spans(text, start, end):
    """Keep exact coordinates for history_open. Prefer paragraph breaks near the limit."""
    while start < end:
        stop = min(end, start + _LIMIT)
        if stop < end:
            for boundary in ("\n\n", "\n", " "):
                split = text.rfind(boundary, start + _LIMIT // 2, stop)
                if split >= 0:
                    stop = split + len(boundary)
                    break
        if text[start:stop].strip():
            yield start, stop
        start = stop


def _prose(row, marks):
    text = row["text"]
    if row["source"] != "operator" and not row["final"] and row["ref"] not in marks:
        return
    if not text or sensitive(text):
        return
    # An explicit selection can include a service notice or ruling. It cannot
    # promote a tool argument, diagnostic, omitted content or bulk result.
    spans = {}
    if row["source"] == "operator" and row["turn"] is not None:
        spans.update(dict.fromkeys(_spans(text, 0, len(text)), "question"))
    elif row["source"] == "lantern" and row["final"]:
        spans.update(dict.fromkeys(_spans(text, 0, len(text)), "report"))
    report_chunks = set(spans) if row["final"] else set()
    for offset, length, digest in marks.get(row["ref"], ()):
        end = offset + length
        if 0 <= offset < end <= len(text) and _digest(text[offset:end]) == digest:
            spans.update(dict.fromkeys(_spans(text, offset, end), "mark"))
    for (start, stop), kind in sorted(spans.items()):
        item = {"kind": kind, "text": text[start:stop], "offset": start}
        if kind == "mark" and (start, stop) in report_chunks:
            item["is_report_chunk"] = True
        yield item


def _payload(row):
    try:
        obj = json.loads(_visible_text(row))
    except (ValueError, RecursionError):
        return {}
    return obj if isinstance(obj, dict) and "error" not in obj and "error_code" not in obj else {}


def _page(args, result):
    page = result.get("untrusted_web_page")
    if ("page_id" in args or result.get("offset") != 0 or not isinstance(page, dict)
            or not isinstance(args.get("url"), str) or args["url"] != page.get("requested_url")):
        return
    try:
        key = _checked_url(page.get("source_url"))
    except ValueError:
        return
    if len(key) > _LIMIT or sensitive(key):
        return
    # read_web_page flattens headings into plain lines. Keep at most the
    # initial short line as an untrusted search hint, never a verified title.
    text = key
    body = page.get("text")
    if isinstance(body, str) and not result.get("warnings"):
        first, newline, _ = body[:162].partition("\n")
        if (newline and 1 <= len(first) <= 160 and len(first) + 1 + len(key) <= _LIMIT
                and first.isprintable() and not first.endswith((".", "?", "!", ":")) and not sensitive(first)):
            text += "\n" + first
    return {"kind": "page", "key": key, "text": text}


def _account(args, result):
    # A cursor reuses a previous user ID. It doesn't re-resolve the handle.
    username = args.get("username")
    if not isinstance(username, str) or "cursor" in args:
        return
    name = valid_username(username.removeprefix("@"))
    posts = result.get("posts")
    if (name and result.get("relation") == "timeline" and _id(result.get("anchor_id"))
            and isinstance(posts, list) and any(isinstance(p, dict) and _id(p.get("id")) for p in posts)):
        return {"kind": "account", "key": name.lower(), "text": "@" + name}


def _safe_path(path):
    return (isinstance(path, str) and 0 < len(path) <= 512 and path.isprintable()
            and "\\" not in path and not sensitive(path)
            and all(s not in ("", ".", "..") for s in path.split("/")))


def _file_import(args, result, at):
    """Private ranking metadata for a delivered file. No claim about current availability."""
    from .import_fetch import MAX_BYTES, checked_import_url, valid_filename

    grant, name = args.get("grant_id"), args.get("filename")
    size, digest, delivered = result.get("size_bytes"), result.get("sha256"), result.get("delivered_at")
    if (result.get("status") not in ("imported", "already_present", "previously_delivered")
            or type(grant) is not int or not 0 < grant < 2**63
            or type(result.get("grant_id")) is not int or result["grant_id"] != grant
            or not valid_filename(name) or sensitive(name) or result.get("filename") != name
            or result.get("path") != "/work/imports/" + name
            or type(size) is not int or not 0 < size <= MAX_BYTES
            or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
            or not isinstance(delivered, str) or "T" not in delivered):
        return
    try:
        if utc_stamp(delivered) > at:
            return
        for field in ("url", "final_url"):
            if sensitive(checked_import_url(result.get(field))):
                return
    except (ValueError, OverflowError):
        return
    return {"kind": "import", "key": name, "text": name}


def _repository(tool, args, result):
    grant = args.get("grant_id")
    commit = result.get("commit")
    if (type(grant) is not int or grant <= 0 or grant != result.get("grant_id")
            or not isinstance(commit, str) or not re.fullmatch("[0-9a-f]{40}", commit)):
        return
    if tool == "browse_repository":
        if args.get("offset", 0) != 0 or type(result.get("listing_id")) is not int:
            return
    else:
        status = "cloned" if tool == "clone_repository" else "imported"
        if result.get("status") not in (status, "already_present", "previously_delivered"):
            return
    try:
        key = normalize_repository(result.get("repository"))
    except ValueError:
        return
    if sensitive(key):
        return
    # Keep the original identity for the baseline. Scope comes only from a
    # successful response, never the requested path or a suggested filename.
    row = {"kind": "repository", "key": key, "text": f"{key} @ {commit}"}
    if tool == "browse_repository":
        directory = result.get("directory")
        if directory == "" or _safe_path(directory):
            row["directory"] = directory
        else:
            row["unscoped"] = True
    elif tool == "import_repository_files":
        files = result.get("files")
        if (isinstance(files, list) and 0 < len(files) <= 100 and len(files) == result.get("file_count")
                and all(isinstance(f, dict) and _safe_path(f.get("path")) for f in files)):
            row["paths"] = [f["path"] for f in files]
        else:
            row["unscoped"] = True
    return row


def _post(args, result):
    """Only a successful, matching lookup may supply an in-turn post ID."""
    from .x_browsing import _post_id

    try:
        key = _post_id(args.get("post"))
    except ValueError:
        return
    posts = result.get("posts")
    if (result.get("relation") == "lookup" and result.get("anchor_id") == key
            and isinstance(posts, list) and len(posts) == 1 and isinstance(posts[0], dict)
            and posts[0].get("id") == key):
        return {"kind": "post", "key": key, "text": key}


def _observation(row, call):
    if (call is None or call["tool"] != row["tool"] or call["seq"] >= row["seq"]
            or call["turn"] != row["turn"]):
        return
    args, result = _payload(call), _payload(row)
    if row["tool"] == "read_web_page":
        item = _page(args, result)
    elif row["tool"] == "x_user_posts":
        item = _account(args, result)
    elif row["tool"] == "x_read_post":
        item = _post(args, result)
    elif row["tool"] == "import_file":
        item = _file_import(args, result, row["at"])
    else:
        item = _repository(row["tool"], args, result)
    if item:
        yield {**item, "tool": row["tool"], "related_ref": call["ref"]}


def _read(db, thread, cutoff, turn, *, include_posts=False, include_imports=False):
    through = utc_stamp(cutoff) if cutoff != "9999" else cutoff
    path = _mark_path(db, thread)  # Also verifies the room binding.
    # history_records normally degrades to room-only search on a missing native
    # log. Here that would hide the evidence needed to filter archive turns.
    if not db.execute("SELECT 1 FROM sqlite_temp_master WHERE name='native_turn_links'").fetchone():
        raise ValueError("Recall requires the original tool history to check private sources.")
    marks = _marked_ranges(path, thread, through) if turn is None else {}
    # Source context is stronger than keyword matching. Reports about a
    # private archive read need not contain the word "heritage".
    private_turns = set()
    if turn is None:
        # For an old call without a turn join, conservatively exclude the next
        # completed batch by time. Never use this inference to *attribute* a fact.
        private = db.execute("""SELECT DISTINCT coalesce(h.turn, (SELECT b.id FROM chat.batches b
            WHERE b.finished_at IS NOT NULL AND stamp(b.finished_at)>=h.at
            ORDER BY b.id LIMIT 1)) FROM history h
            WHERE h.source='call' AND h.tool='read_heritage' AND h.at<=?""", (through,))
        private_turns = {r[0] for r in private}
    names = _TOOLS + (("x_read_post",) if include_posts and turn is not None else ())
    if include_imports and turn is None:
        names += ("import_file",)
    tools = ",".join("?" for _ in names)
    sql = f"""SELECT h.*, (h.source='lantern' AND h.seq IN (
                SELECT b.outcome FROM chat.batches b WHERE b.status='complete'
                AND b.outcome IS NOT NULL AND (b.finished_at IS NULL OR stamp(b.finished_at)<=?)
                AND NOT EXISTS (SELECT 1 FROM chat.notifications n WHERE n.event_id=b.outcome)
              )) AS final
              FROM history h WHERE h.at<=? AND (h.recorded_at IS NULL OR h.recorded_at<=?)
              AND ((h.source IN ('call','result') AND h.tool IN ({tools}) AND (? IS NULL OR h.turn=?))
                   OR (? IS NULL AND h.source IN ('operator','lantern','ruling','service')))
              ORDER BY h.at,h.kind,h.seq,h.ref"""
    calls = {}
    for row in db.execute(sql, (through, through, through, *names, turn, turn, turn)):
        if row["source"] == "call":
            calls[row["call_id"]] = row
            continue
        if row["source"] == "result":
            if row["tool"] == "import_file" and (not row["turn"] or row["turn"] in private_turns):
                continue
            items = _observation(row, calls.pop(row["call_id"], None))
        elif row["turn"] is not None and row["turn"] in private_turns:
            continue
        else:
            items = _prose(row, marks)
        for item in items:
            item.update((k, row[k]) for k in ("ref", "at", "turn", "source", "author"))
            yield item


def source_version(db, ref):
    """Version of the original evidence, independent of passage splitting and manual marks."""
    row = db.execute("SELECT source,author,at,text FROM history WHERE ref=?", (ref,)).fetchone()
    return _digest(json.dumps(tuple(row), ensure_ascii=False)) if row else None


def passages(db, thread, cutoff="9999", *, include_imports=False):
    """Rebuild at the replay cutoff. Opt-in file names are for ranking only."""
    yield from _read(db, thread, cutoff, None, include_imports=include_imports)


def encounters(db, thread, turn, cutoff="9999", *, include_posts=False):
    """First-page successes with a definite association to this room turn."""
    if type(turn) is not int or turn < 1:
        raise ValueError("Supply a positive room turn number.")
    yield from _read(db, thread, cutoff, turn, include_posts=include_posts)
