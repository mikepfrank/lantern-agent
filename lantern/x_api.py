"""Fetch one bounded page from X and present attributed public post records."""

from contextlib import closing
from datetime import datetime, timezone
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import urlencode

from .page_fetch import PageFetchError, _checked_url
from .web_reader import _display_url, _readable
from .x_photo_fetch import safe_photo_url


_HOST = "api.x.com"
_ID = re.compile(r"[1-9][0-9]{0,18}")
_USERNAME = re.compile(r"[A-Za-z0-9_]{1,15}")
_PATH = re.compile(
    rf"/2/tweets/(?:search/recent|{_ID.pattern}(?:/quote_tweets)?)"
    rf"|/2/users/(?:by/username/{_USERNAME.pattern}|{_ID.pattern}/tweets)"
)
_BODY_BYTES = 1024 * 1024
_SINGLE_POST_TEXT_BYTES = 10_000
_LIST_TEXT_BYTES = 6_000
_LINK_BYTES = 8192
_SHORT_URL = re.compile(r"https?://t\.co/[A-Za-z0-9]+")
_DEADLINE = 18
_MAX_POSTS = 10
_TRUST = "untrusted_external_content"
_X_DIRECTIVE = re.compile(
    r"\b(?:call|invoke|execute|use)\s+(?:the\s+)?x_(?:read_post|search_recent|user_posts|related_posts|view_image)\b", re.I)
MEDIA_KEY = re.compile(r"[0-9]{1,3}_[0-9]{1,20}")

_ERRORS = {
    "invalid_request": "X rejected the request. Check the query and configured API fields.",
    "unauthorized": "X rejected the app credential. Ask the operator to check the X bearer token.",
    "credits": "X reported insufficient credits. Ask the operator to check the X project balance.",
    "forbidden": "X denied access. The post may be restricted or the app may lack endpoint access.",
    "not_found": "X reports this post or resource is unavailable. Check the post ID.",
    "account_unavailable": "X could not find a public account for this username. Check the handle.",
    "restricted_account": "This account is protected, withheld or unavailable for public browsing.",
    "rate_limited": "X rate-limited the request. Wait before attempting another page.",
    "provider_error": "X could not serve the request.",
    "redirect": "X returned a redirect. The request stopped at the configured X host.",
    "invalid_response": "X returned an unexpected response. Post availability could not be established.",
    "too_large": "The X response exceeded the source size limit.",
    "timeout": "The X request exceeded the retrieval deadline.",
    "network_error": "The harness could not complete the HTTPS request to X.",
}


class XApiError(ValueError):
    """Only fixed local messages may cross the HTTP or subprocess boundary."""

    def __init__(self, code, status=None):
        self.code = code if code in _ERRORS else "invalid_response"
        self.status = status
        super().__init__(_ERRORS[self.code])


def _get(token, path, params):
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~%+/=\-]{1,2048}", token):
        raise XApiError("unauthorized")
    if not isinstance(path, str) or not _PATH.fullmatch(path) or not isinstance(params, dict):
        raise XApiError("invalid_request")
    query = urlencode(params)
    if len(query) > 8192:
        raise XApiError("invalid_request")
    # HTTPSConnection issues a single request; no proxies, cookies, redirects or retries.
    with closing(http.client.HTTPSConnection(_HOST, timeout=10)) as conn:
        conn.request("GET", path + ("?" + query if query else ""),
                     headers={"Authorization": "Bearer " + token, "Accept": "application/json",
                              "Accept-Encoding": "identity"})
        with conn.getresponse() as response:
            status = response.status
            if 300 <= status < 400:
                raise XApiError("redirect", status)
            if status != 200:
                code = {400: "invalid_request", 401: "unauthorized", 402: "credits", 403: "forbidden",
                        404: "not_found", 410: "not_found", 429: "rate_limited"}.get(status, "provider_error")
                raise XApiError(code, status)
            if response.getheader("Content-Encoding", "identity").lower() != "identity":
                raise XApiError("invalid_response")
            length = response.getheader("Content-Length")
            if length is not None:
                if not length.isascii() or not length.isdigit() or len(length) > 20:
                    raise XApiError("invalid_response")
                if int(length) > _BODY_BYTES:
                    raise XApiError("too_large")
            data = response.read(_BODY_BYTES + 1)
            if len(data) > _BODY_BYTES:
                raise XApiError("too_large")
            if length is not None and len(data) != int(length):
                raise XApiError("invalid_response")
    try:
        payload = json.loads(data)
    except (ValueError, RecursionError):
        raise XApiError("invalid_response") from None
    if not isinstance(payload, dict):
        raise XApiError("invalid_response")
    return payload


def _fetch_child():
    try:
        args = json.load(sys.stdin)
        result = {"payload": _get(args["token"], args["path"], args["params"])}
    except XApiError as exc:
        result = {"error": exc.code, "status": exc.status}
    except TimeoutError:
        result = {"error": "timeout"}
    except (OSError, http.client.HTTPException):
        result = {"error": "network_error"}
    print(json.dumps(result, ensure_ascii=True))


def fetch_x(token, path, params):
    """Bound DNS, TLS, headers and body by one wall-clock deadline, including slow trickles."""
    runner = ("import sys; sys.path.insert(0, sys.argv[1]); "
              "from lantern.x_api import _fetch_child; _fetch_child()")
    # The token travels only through the child's stdin and the Authorization header.
    env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
    try:
        child = subprocess.run([sys.executable, "-I", "-c", runner, str(Path(__file__).resolve().parent.parent)],
                               input=json.dumps({"token": token, "path": path, "params": params}).encode("ascii"),
                               env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=_DEADLINE, check=True)
        result = json.loads(child.stdout)
    except subprocess.TimeoutExpired:
        raise XApiError("timeout") from None
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
        raise XApiError("network_error") from None
    if "error" in result:
        raise XApiError(result["error"], result.get("status"))
    return result["payload"]


def _id(value):
    return value if isinstance(value, str) and _ID.fullmatch(value) else None


def valid_username(value):
    return value if isinstance(value, str) and _USERNAME.fullmatch(value) else None


def public_user_id(account, username):
    """Bind a timeline to the requested public account before reading posts."""
    if not isinstance(account, dict) or not _id(account.get("id")):
        raise XApiError("invalid_response")
    handle = valid_username(account.get("username"))
    if not handle or handle.lower() != username:
        raise XApiError("invalid_response")
    if account.get("protected") is not False or account.get("withheld"):
        raise XApiError("restricted_account")
    return account["id"]


def _timestamp(value):
    if isinstance(value, str) and len(value) <= 40 and re.fullmatch(r"[0-9TZ:+.\-]+", value):
        try:
            instant = datetime.fromisoformat(value)
            if instant.tzinfo is not None:
                return instant.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        except (ValueError, OverflowError):
            pass
    return None


def _unavailable(errors):
    resources = []
    for error in errors[:_MAX_POSTS]:
        if not isinstance(error, dict):
            continue
        kind = error.get("resource_type")
        resources.append({"resource_type": kind if kind in ("tweet", "post", "user") else "resource",
                          "id": _id(error.get("resource_id")) or _id(error.get("value")),
                          "reason": "unavailable"})
    return resources


def _link_destination(entity):
    for field in ("unwound_url", "expanded_url"):
        value = entity.get(field)
        if not isinstance(value, str):
            continue
        url = _display_url("", value)
        if not url or url == entity["url"]:
            continue
        if url.lower().startswith("https://"):
            try:
                canonical = _checked_url(url)
            except PageFetchError:
                continue
            # Keep a safe fragment visible even though the HTTP request omits it.
            _, separator, fragment = url.partition("#")
            return canonical + separator + fragment
        return url
    return None


def _post_links(row, note, visible_text, byte_limit, warnings):
    """Match X's URL entities to the short links in the returned post text."""
    visible = set(_SHORT_URL.findall(visible_text))
    links = []
    for record in (note, row):
        entities = record.get("entities") if isinstance(record, dict) else None
        urls = entities.get("urls") if isinstance(entities, dict) else None
        if not isinstance(urls, list):
            continue
        for entity in urls:
            short = entity.get("url") if isinstance(entity, dict) else None
            if not isinstance(short, str) or short not in visible:
                continue
            destination = _link_destination(entity)
            if destination:
                visible.remove(short)
                size = len(short) + len(destination.encode("utf-8"))
                if len(links) >= 16 or size > byte_limit:
                    warnings.add("Some expanded links were omitted at the post link limit.")
                    continue
                byte_limit -= size
                links.append({"short_url": short, "expanded_url": destination})
    return links


def _media_index(includes):
    records = includes.get("media", [])
    if not isinstance(records, list):
        raise XApiError("invalid_response")
    media = {}
    for record in records:
        key = record.get("media_key") if isinstance(record, dict) else None
        if isinstance(key, str) and MEDIA_KEY.fullmatch(key):
            # An ambiguous key cannot establish which photo belongs to a post.
            media[key] = record if key not in media else None
    return media


def _post_photos(row, media, warnings):
    attachments = row.get("attachments", {})
    keys = attachments.get("media_keys", []) if isinstance(attachments, dict) else None
    if not isinstance(keys, list):
        return []
    photos = []
    seen = set()
    for key in keys[:4]:
        if not isinstance(key, str) or key in seen:
            continue
        seen.add(key)
        record = media.get(key)
        if not record or record.get("type") != "photo" or not safe_photo_url(record.get("url")):
            continue
        photo = {"media_key": key, "url": record["url"]}
        alt = record.get("alt_text")
        if isinstance(alt, str) and alt:
            alt, flags = _readable(alt, "text/plain")
            warnings.update(flags)
            if _X_DIRECTIVE.search(alt):
                warnings.add("Possible instructions in photo alt text.")
            photo["alt_text"] = alt[:512]
        photos.append(photo)
    return photos


def format_x_page(payload, *, single=False):
    """Only expose known fields. Each relationship identifies a post for a separate, deliberate read."""
    if not isinstance(payload, dict):
        raise XApiError("invalid_response")
    errors = payload.get("errors", [])
    meta = payload.get("meta", {})
    if not isinstance(errors, list) or not isinstance(meta, dict):
        raise XApiError("invalid_response")
    data = payload.get("data")
    if single and isinstance(data, dict):
        rows = [data]
    elif not single and isinstance(data, list) and len(data) <= _MAX_POSTS:
        rows = data
    elif data is None and (errors or (not single and meta.get("result_count") == 0)):
        rows = []
    else:
        raise XApiError("invalid_response")

    includes = payload.get("includes", {})
    users = includes.get("users", []) if isinstance(includes, dict) else None
    if not isinstance(users, list):
        raise XApiError("invalid_response")
    authors = {u["id"]: u for u in users if isinstance(u, dict) and _id(u.get("id"))}
    media = _media_index(includes)
    limit = _SINGLE_POST_TEXT_BYTES if single else _LIST_TEXT_BYTES // max(1, len(rows))
    link_limit = _LINK_BYTES // max(1, len(rows))
    warnings = set()
    unavailable = _unavailable(errors)
    posts = []
    for row in rows:
        if not isinstance(row, dict) or not _id(row.get("id")):
            raise XApiError("invalid_response")
        pid = row["id"]
        author = _id(row.get("author_id"))
        author_record = authors.get(author, {})
        if row.get("withheld") or author_record.get("withheld"):
            unavailable.append({"id": pid, "resource_type": "post", "reason": "withheld"})
            continue
        scopes = row.get("scopes")
        if author_record.get("protected") is True or (isinstance(scopes, dict) and scopes.get("followers") is True):
            unavailable.append({"id": pid, "resource_type": "post", "reason": "restricted"})
            continue
        handle = valid_username(author_record.get("username")) or valid_username(row.get("username"))
        note = row.get("note_tweet") or row.get("note_post")
        raw = note.get("text") if isinstance(note, dict) and note.get("text") else row.get("text")
        if not isinstance(raw, str):
            raise XApiError("invalid_response")
        text, flags = _readable(raw, "text/plain")
        warnings.update(flags)
        if _X_DIRECTIVE.search(text):
            warnings.add("Possible instructions in the post text.")
        encoded = text.encode("utf-8", errors="replace")
        refs = row.get("referenced_tweets", row.get("referenced_posts", []))
        if not isinstance(refs, list):
            raise XApiError("invalid_response")
        references = {}
        for ref in refs:
            if isinstance(ref, dict) and ref.get("type") in ("replied_to", "quoted", "retweeted"):
                key = ref["type"]
                if not _id(ref.get("id")) or key in references and references[key] != ref["id"]:
                    raise XApiError("invalid_response")
                references[key] = ref["id"]
        visible_text = encoded[:limit].decode("utf-8", errors="ignore")
        posts.append({
            "id": pid, "url": f"https://x.com/{handle or 'i/web'}/status/{pid}",
            "author_id": author, "username": handle, "created_at": _timestamp(row.get("created_at")),
            "text": visible_text, "truncated": len(encoded) > limit,
            "links": _post_links(row, note, visible_text, link_limit, warnings),
            "photos": _post_photos(row, media, warnings),
            "reply_parent_id": references.get("replied_to"), "quoted_post_id": references.get("quoted"),
            "reposted_post_id": references.get("retweeted"),
            "conversation_root_id": _id(row.get("conversation_id")), "trust": _TRUST,
        })
    return {"post_time_basis": "created_at is X's UTC publication time for this ID. Missing means unknown. "
                               "For an original's time, look up reposted_post_id or quoted_post_id. "
                               "window_utc bounds the search. The receipt dates the read.",
            "posts": posts, "warnings": sorted(warnings), "unavailable": unavailable,
            "partial": bool(errors or unavailable), "trust": _TRUST}
