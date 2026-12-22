"""Short-lived, local retrieval queries from dated plans. They never create tasks."""

from datetime import datetime, timedelta
import hashlib
import re

from .history_records import utc_stamp
from .history_selection import _mark_path
from .recall_rank import terms
from .recall_sources import _payload, sensitive
from .workspace import _parent, _parts, _read


_PLAN = re.compile(r"next (?:wake|beat|step|on (?:the|my) queue|in (?:the|my) queue|up)\b", re.I)
_STANDING = re.compile(r"\bis (?:the standing item|on (?:the|my) queue) for (?:the )?next (?:wake|beat)\b", re.I)
_VERIFICATION = re.compile(
    r"\b(?:(?:the )?verification (?:route|path) (?:is |remains )?open|"
    r"(?:still )?to verify|verification (?:needed|pending)|open verification question):", re.I)
_REPO = re.compile(r"(?<![\w/])([a-z0-9][a-z0-9-]*/[\w.-]+)(?![\w/])", re.I)
_PREFIX = re.compile(r"^(?:(?:[-*+]|\d+[.)]|#{1,6})\s+)?(?:\[\s\]\s+)?(?:\*\*|__)?")
_SKIP = re.compile(
    r"(?i)\b(?:blocked|defer(?:red)?|awaiting|waiting|cancel(?:led|ed)?|paused|pending approval|"
    r"done|completed?|finished|closed|resolved|postponed|skipped|example|quoted?|hypothetical|"
    r"if|unless|until|not|don['’]t|won['’]t|no longer|already|as before|on hold)\b"
    r"|^\s*(?:\[x\]|[>~“”‘’\"'])|~~")
_GENERIC = set("wake beat step queue tomorrow later tonight try again same rest plan continue nothing".split())
_INACTIVE = re.compile(r"(?i)\b(?:blocked|deferred|waiting|closed|cancelled|canceled|"
                       r"done|completed?|finished|resolved|paused|postponed|skipped|on hold)\b")
_NOTE = re.compile(r"notes/[A-Za-z0-9_-]{1,100}\.md")
_NEXT = re.compile(r"^(?:#{1,6}\s+)?(?:\*\*)?NEXT(?=\s*(?:\(|:|\*\*|$))")
_ITEM = re.compile(r"(?<!\S)\(\d{1,2}\)\s+|(?m:^[ ]{0,3}(?:[-*+]|\d{1,2}[.)])\s+)")


def _lines(body):
    """Yield source offsets and unquoted lines, excluding fenced and indented code."""
    start, fence = 0, None
    for line in body.splitlines(keepends=True):
        pos, start = start, start + len(line)
        content = line.strip()
        marker = re.match(r"^(?:\x60{3,}|~{3,})", content)
        if fence:
            if content.rstrip(fence[0]) == "" and len(content) >= len(fence):
                fence = None
        elif marker:
            fence = marker[0]
        elif content and not line.startswith(("    ", "\t")) and not content.startswith(">"):
            yield pos + len(line) - len(line.lstrip()), content


def _usable(line):
    return (len(line) <= 320 and not _SKIP.search(line) and not sensitive(line) and "?" not in line
            and bool(terms(line) - _GENERIC))


def _fresh(at, cutoff):
    age = datetime.fromisoformat(utc_stamp(cutoff)) - datetime.fromisoformat(utc_stamp(at))
    return timedelta(0) < age <= timedelta(days=1)


def _plain(text):
    return " ".join(text.replace("\x60", "").replace("**", "").split())


def _cue(ref, at, pos, raw, **extra):
    # Keep source coordinates even when a filename is split by Markdown.
    return dict(ref=ref, at=at, text=_plain(raw), offset=pos, length=len(raw), **extra)


def _verification(body, start, ref, at):
    """Use only one clearly identified repository in the same paragraph as a lead."""
    prefix = body[:start].replace("\r", " ")  # Keep character offsets stable.
    left = max((m.end() for m in re.finditer(r"\n[ \t]*\n", prefix)), default=0)
    paragraph = body[left:start]
    if (not re.search(r"\brepo(?:sitory)?\b", paragraph, re.I)
            or re.search(r'(?m)^\s*(?:>|“|"|\x60{3}|~{3})', paragraph)):
        return
    names = {s.rstrip(".") for s in _REPO.findall(_plain(paragraph))
             if re.search(r"\w[-_]\w", s.split("/")[1])}
    hint = re.split(r"\.\s+|\n", body[start:], maxsplit=1)[0]
    if len(names) == 1 and _usable(hint):
        # Keep a lookup cue only. A subsequent offer to do the work is not a plan.
        return dict(ref=ref, at=at, offset=left, length=start+len(hint)-left,
                    text=names.pop() + " " + _plain(hint), tentative=True)


def _report(rows, previous, trigger, query, cutoff):
    parts = sorted((r for r in rows if r["ref"] == previous
                    and (r["kind"] == "report" or r.get("is_report_chunk"))),
                   key=lambda r: r["offset"])
    if not parts or not _fresh(parts[0]["at"], cutoff):
        return
    end = 0
    for part in parts:
        if part["offset"] != end:
            return  # A gap could hide a quote delimiter or change the plan.
        end += len(part["text"])
    body = "".join(r["text"] for r in parts)
    if sensitive(body) or (trigger == "operator" and not terms(query) & terms(body)):
        return
    pending = None
    for pos, line in _lines(body):
        prefix = _PREFIX.match(line).end()
        marker = _PLAN.match(line, prefix)
        if marker and len(line) <= 320 and _usable(line[marker.end():].lstrip("*_: —–-")):
            yield _cue(previous, parts[0]["at"], pos, line)
        elif trigger == "heartbeat":
            standing = _STANDING.search(line)
            if standing:
                stop = standing.end()
                start = line.rfind(". ", 0, stop) + 2 if ". " in line[:stop] else 0
                if _usable(line[start:stop]):
                    yield _cue(previous, parts[0]["at"], pos + start, line[start:stop])
            # A verification question is a lookup hint only, never a commitment.
            if verification := _VERIFICATION.search(line):
                pending = _verification(body, pos + verification.start(), previous, parts[0]["at"])
    if pending:
        yield pending


def _next_items(body):
    """Parse only the last NEXT section, with wrapped times, bullets and (1) ... (2) ... ."""
    lines = list(_lines(body))
    latest = next((i for i in reversed(range(len(lines))) if _NEXT.match(lines[i][1])), None)
    if latest is None:
        return
    start, title = lines[latest]
    end = start + len(title)
    for pos, line in lines[latest+1:]:
        if body[end:pos].strip() or line.startswith("#") or re.match(r"^\*\*[A-Z ]{3,}:\*\*", line):
            break
        end = pos + len(line)
    section = body[start:end]
    heading = re.match(r"(?:#{1,6}\s+)?(?:\*\*)?NEXT(?:\s*\((?!\d{1,2}\))[^)]{1,128}\))?[*: ]*", section)
    section = section[heading.end():]
    if section.startswith("(") and not _ITEM.match(section):
        return
    start += heading.end()
    items = list(_ITEM.finditer(section))
    ranges = [(m.end(), items[i+1].start() if i+1 < len(items) else len(section))
              for i, m in enumerate(items)] or [(0, len(section))]
    for begin, stop in ranges:
        raw = section[begin:stop].rstrip()
        if len(raw) <= 400 and _usable(_plain(raw)):
            yield start + begin, raw


def note_plans(history, thread, cutoff, *, workspace=None, designated=("notes/handoff.md",)):
    """Read a designated NEXT section only when its exact revision exists at the cutoff.

    History intentionally omits workspace bodies. The room receipt supplies a digest,
    never consent to read an arbitrary path. An unavailable revision stays unavailable.
    """
    if workspace is None:
        return []
    allowed = set()
    for name in designated:
        if not isinstance(name, str) or not _NOTE.fullmatch(name) or "heritage" in name.casefold() or sensitive(name):
            raise ValueError("Use a designated non-private Markdown note directly inside notes/.")
        _parts(name)
        allowed.add(name)
    _mark_path(history, thread)  # Require the same bound room as the passage reader.
    if not history.execute("SELECT 1 FROM sqlite_temp_master WHERE name='native_turn_links'").fetchone():
        return []
    through = utc_stamp(cutoff)
    since = (datetime.fromisoformat(through) - timedelta(days=1)).isoformat(timespec="microseconds")
    writes = history.execute("""SELECT * FROM history WHERE source IN ('call','result')
        AND tool IN ('workspace_write','workspace_append','workspace_replace')
        AND at>=? AND at<? ORDER BY seq DESC""", (since, through))
    results = {}
    for call in writes:
        if call["source"] == "result":
            results[call["call_id"]] = call
            continue
        path = _payload(call).get("path")
        if not isinstance(path, str) or path not in allowed:
            continue
        result = results.get(call["call_id"])
        if (not result or call["turn"] is None or result["turn"] != call["turn"]
                or result["tool"] != call["tool"] or result["at"] < call["at"]):
            return []
        data = _payload(result)
        if data.get("path") != path or type(data.get("size_bytes")) is not int:
            return []
        batch = history.execute("""SELECT * FROM chat.batches WHERE id=? AND status='complete'
            AND stamp(finished_at)>=? AND stamp(finished_at)<?""", (call["turn"], result["at"], through)).fetchone()
        private = history.execute("""SELECT 1 FROM history WHERE source='call' AND tool='read_heritage'
            AND (turn=? OR (turn IS NULL AND at>=?)) AND at<?""", (call["turn"], since, through)).fetchone()
        if not batch or private:
            return []
        try:
            with _parent(workspace, ["notes"], preview=True) as parent:
                if parent is None:
                    return []
                raw = _read(parent, path.split("/")[1])
            if len(raw) != data["size_bytes"] or hashlib.sha256(raw).hexdigest() != data.get("sha256"):
                return []
            body = raw.decode("utf-8")
        except (OSError, ValueError):
            return []
        if sensitive(body):
            return []
        return [_cue(result["ref"], result["at"], pos, text, source_version=data["sha256"])
                for pos, text in _next_items(body)][:2]
    return []


def _stale_note(item, rows, cutoff):
    """Err on the side of silence if a newer report or operator message retires the subject."""
    words = terms(item["text"]) - _GENERIC
    for row in rows:
        if (row["kind"] not in ("question", "report") and not row.get("is_report_chunk")
                or not item["at"] <= row["at"] < cutoff or not _INACTIVE.search(row["text"])):
            continue
        for line in re.split(r"(?<=[.!?])\s+|\n", row["text"]):
            if _INACTIVE.search(line) and words & terms(line):
                return True
    return False


def cues(rows, previous, trigger, query, cutoff, notes=()):
    """Prioritize the immediately preceding report. Keep note cues on independent wakes."""
    if trigger not in ("operator", "heartbeat"):
        return []
    selected = []
    for item in _report(rows, previous, trigger, query, cutoff):
        if item["text"] not in {r["text"] for r in selected}:
            selected.append(item)
        if len(selected) == 2:
            return selected
    if trigger == "heartbeat" and not selected:
        for item in notes:
            if _fresh(item["at"], cutoff) and _usable(item["text"]) and not _stale_note(item, rows, cutoff):
                selected.append(item)
            if len(selected) == 2:
                break
    return selected
