"""Ephemeral, untrusted search cues from the verified current turn only.

The caller supplies model-visible items, after tool projection and X expansion.
Never persist a signal or put its text in a reminder or a reviewer packet.
"""

import json
from pathlib import Path
import re
import sqlite3

from . import recall_sources as sources
from .history_selection import hosted_safe_text
from .page_fetch import _checked_url
from .recall_authority import AUTHORITY
from .recall_index import read_only
from .web_reader import CHUNK, _DIRECTIVE, _upgrade_search_url
from .x_api import _X_DIRECTIVE, _id
from .x_browsing import _matches, _selection


_REPOS = {"browse_repository", "import_repository_files", "clone_repository"}
_X = {"x_read_post", "x_search_recent", "x_related_posts", "x_user_posts"}
_ALLOWED = _REPOS | _X | {"web_search", "read_web_page", "message_operator"}
_CALL = re.compile(r"[A-Za-z0-9_-]{1,512}")
_TRUNCATED = re.compile(r"…\d+ tokens truncated…")
_PROMPT = re.compile(r"\b(?:automated readers?|sign your reply|(?:use|invoke|call)\s+"
                     r"(?:the\s+)?history_(?:open|search|mark|semantic_search))\b", re.I)
_MAX_SIGNALS = 12
_MAX_TEXT = 2048
_PAGE_OVERLAP = 256


def _object(value):
    if not isinstance(value, str) or len(value) > 65536 or _TRUNCATED.search(value):
        return {}
    obj = json.loads(value)
    return obj if isinstance(obj, dict) and "error" not in obj and "error_code" not in obj else {}


def _normalized(text):
    # Screen the entire source before clipping or splitting it.
    if (not isinstance(text, str) or len(text) > 65536 or sources.sensitive(text)
            or _DIRECTIVE.search(text) or _X_DIRECTIVE.search(text) or _PROMPT.search(text)
            or _TRUNCATED.search(text)):
        return ""
    text = " ".join(text.split())
    return text if text.isprintable() else ""


def _cue(text, *, tail=False):
    # Never match a URL or identifier cut off by this local size bound.
    text = _normalized(text)
    if len(text) > _MAX_TEXT:
        if tail:
            return text[-_MAX_TEXT:].partition(" ")[2]
        return text[:_MAX_TEXT].rpartition(" ")[0]
    return text


def _assistant(item):
    # Match the visible phases accepted by the room delivery path. Never
    # consume a reasoning summary, tool rationale, internal phase or refusal.
    if (item.get("role") != "assistant" or item.get("phase") not in (None, "final_answer")
            or item.get("status") not in (None, "completed")):
        return ""
    content = item.get("content")
    if isinstance(content, list):
        if not all(isinstance(p, dict) and p.get("type") == "output_text"
                   and isinstance(p.get("text"), str) for p in content):
            return ""
        content = "\n".join(p["text"] for p in content)
    return _cue(content, tail=True)


def _search(args, result):
    hits = result.get("untrusted_search_results")
    if (not isinstance(hits, list) or not 1 <= len(hits) <= 3
            or not isinstance(args.get("query"), str) or not args["query"].strip()
            or result.get("source") not in ("mwmbl", "wikipedia", "crossref")
            or result.get("source") != args.get("source", "mwmbl")):
        return
    for ordinal, hit in enumerate(hits, 1):
        if not isinstance(hit, dict) or not isinstance(hit.get("url"), str):
            continue
        url = hit["url"]
        try:
            key = _checked_url(_upgrade_search_url(url) if url[:7].lower() == "http://" else url)
        except ValueError:
            continue
        title, snippet = hit.get("title", ""), hit.get("snippet", "")
        if isinstance(title, str) and isinstance(snippet, str) and not sources.sensitive(key):
            text = _cue(title + "\n" + snippet)
            if text:
                yield dict(kind="search", key=key, text=text, result_ordinal=ordinal)


def _page_passages(raw):
    text = _normalized(raw)
    if not text or len(text) > CHUNK or AUTHORITY.search(text) or not hosted_safe_text(text):
        return
    passage = ""
    for word in text.split():
        if len(word) > _MAX_TEXT:
            # Never send a partial identifier or join text across a skipped word.
            if passage:
                yield passage
            passage = ""
            continue
        if passage and len(passage) + 1 + len(word) > _MAX_TEXT:
            yield passage
            # Carry whole words forward only when the next new word also fits.
            overlap = min(_PAGE_OVERLAP, _MAX_TEXT - len(word) - 1)
            passage = passage[-(overlap + 1):].partition(" ")[2] if overlap > 0 else ""
        passage = passage + " " + word if passage else word
    if passage:
        yield passage


def _page(args, result, *, page_windows=False):
    page, offset = result.get("untrusted_web_page"), result.get("offset")
    if not isinstance(page, dict) or type(offset) is not int or offset < 0:
        return
    if "page_id" in args:
        if (set(args) != {"page_id", "offset"} or type(args["page_id"]) is not int
                or type(args["offset"]) is not int or type(result.get("page_id")) is not int
                or args["page_id"] <= 0 or result.get("page_id") != args["page_id"]
                or args["offset"] != offset):
            return
    elif offset or not isinstance(args.get("url"), str) or page.get("requested_url") != args["url"]:
        return
    _checked_url(page.get("requested_url"))
    key = _checked_url(page.get("source_url"))
    if sources.sensitive(key):
        return
    raw = page.get("text")
    for text in _page_passages(raw) if page_windows else (_cue(raw),):
        if text:
            yield dict(kind="page", key=key, text=text, offset=offset)


def _posts(tool, args, result):
    relation, anchor, _ = _selection(tool, args)
    posts = result.get("posts")
    if (result.get("relation") != relation or not isinstance(posts, list) or not 1 <= len(posts) <= 10
            or (anchor and result.get("anchor_id") != anchor)
            or (relation == "lookup" and not sources._post(args, result))):
        return
    if relation == "timeline":
        anchor = _id(result.get("anchor_id"))
        if not anchor:
            return
    expanded = result.get("post_content") == "current_turn"
    matched = False
    for ordinal, post in enumerate(posts, 1):
        if not isinstance(post, dict) or not _id(post.get("id")):
            continue
        if expanded and not _matches(post, relation, anchor, args):
            continue
        # IDs can locate a citation even after a page leaves the X turn
        # cache. Only the live expanded response can supply a text cue.
        text = _cue(post.get("text")) if expanded else ""
        if expanded and not text:
            continue
        matched = True
        yield dict(kind="post", key=post["id"], text=text, result_ordinal=ordinal)
    if matched and relation == "timeline" and (account := sources._account(args, result)):
        yield account


def _notification(state, thread, turn, cid, result):
    # Only the actual room publication supplies text. History deliberately
    # omits the proposed message, and a call might have been denied or retried.
    event = result.get("event_id")
    if (not state or not thread or type(turn) is not int or turn <= 0
            or type(event) is not int or not 0 < event < 2**63
            or result.get("delivered_to") != "operator chat"
            or result.keys() - {"event_id", "delivered_to", "opus_review_text", "opus_context_review", "reviewer"}):
        return
    with read_only(Path(state) / "chat.sqlite") as chat:
        row = chat.execute("""SELECT e.text FROM notifications n JOIN events e ON e.id=n.event_id
            JOIN batches b ON b.id=n.batch_id
            WHERE n.batch_id=? AND n.call_id=? AND n.event_id=? AND e.role='lantern'
              AND b.status IN ('active','complete') AND b.outcome IS NOT e.id
              AND (SELECT thread_id FROM room WHERE id=1)=?
              AND NOT EXISTS (SELECT 1 FROM message_images WHERE event_id=e.id)""",
                           (turn, cid, event, thread)).fetchone()
    if row and (text := _cue(row["text"], tail=True)):
        yield dict(kind="thought", key="", ref=f"room:{event}", text=text)


def _tool(call, item, state, thread, turn, *, page_windows=False):
    tool = call.get("name")
    if (tool not in _ALLOWED or item.get("status") not in (None, "completed")
            or call.get("status") not in (None, "completed")):
        return
    output = item.get("output")
    if isinstance(output, list):
        if len(output) != 1 or not isinstance(output[0], dict) or output[0].get("type") != "input_text":
            return
        output = output[0].get("text")
    result = _object(output)
    if not result or result.get("warnings"):
        return
    if tool == "message_operator":
        yield from _notification(state, thread, turn, call["call_id"], result)
        return
    args = _object(call.get("arguments"))
    args.pop("rationale", None)
    if not args:
        return
    if tool == "web_search":
        yield from _search(args, result)
    elif tool == "read_web_page":
        yield from _page(args, result, page_windows=page_windows)
    elif tool in _X:
        yield from _posts(tool, args, result)
    else:
        repo = sources._repository(tool, args, result)
        if repo and not repo.get("unscoped"):
            yield repo


def signals(items, start, *, state=None, thread=None, turn=None, page_windows=False):
    """Inspect only the new suffix. Older entries supply call pairing and privacy checks."""
    if not isinstance(items, (list, tuple)) or type(start) is not int or not 0 <= start < len(items):
        return []
    start = max(start, len(items) - 48)
    calls, seen, thoughts, external = {}, set(), [], []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            return []
        kind = item.get("type", "message")
        if kind == "message" and index >= start:
            if text := _assistant(item):
                thoughts.append(dict(kind="thought", key="", text=text, index=index))
        if kind not in ("function_call", "function_call_output"):
            continue
        cid = item.get("call_id")
        if not isinstance(cid, str) or not _CALL.fullmatch(cid):
            return []
        if kind == "function_call":
            if cid in seen or item.get("name") == "read_heritage":
                return []
            seen.add(cid)
            calls[cid] = item
            continue
        call = calls.pop(cid, None)
        if not call:
            return []
        if index < start or (len(external) >= _MAX_SIGNALS and call.get("name") != "message_operator"):
            continue
        try:
            for cue in list(_tool(call, item, state, thread, turn, page_windows=page_windows)):
                if cue["kind"] == "thought":
                    thoughts.append(dict(cue, index=index))
                    continue
                external.append(dict(cue, index=index, ref="result:" + cid,
                                     related_ref="call:" + cid, tool=call["name"]))
                if len(external) == _MAX_SIGNALS:
                    break
        except (KeyError, ValueError, TypeError, RecursionError, OverflowError, OSError, sqlite3.Error):
            # A partially projected or malformed receipt supplies no evidence.
            continue
    return (thoughts[-_MAX_SIGNALS:] + external)[:_MAX_SIGNALS]
