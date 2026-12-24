"""Bounded paraphrase fallback. Cosine finds reports, literal evidence qualifies them."""

import re

from . import recall_similar
from .recall_authority import AUTHORITY
from .recall_continuity import _FINDING, _GENERIC, _REVISION
from .recall_match import _ACQUIRED, _ACTIVITY_ERROR, _KNOWN, _STUDY, _UNCERTAIN, _about_lantern, _subjects, recalled
from .recall_rank import _fold, terms, word_match
from .recall_sources import sensitive


_WORDS = re.compile(r"[^\W_]+")
_SPLIT = re.compile(r"(?<=[.!?])\s+|(?<=[.!?]\*\*)\s+|\n+")
_VAGUE = _GENERIC.union("""
    about again already before checked currently details different discovered earlier ever
    examined interesting investigated learn learned learning looking maybe might previously
    remember remembered something surprising think thought wondering wonder worked
""".split())


def _words(text):
    return terms(text) - _VAGUE


def _revises(body, shared):
    # A technical use of "correction" far into a long discussion can be
    # unrelated to its heading. Check the nearby words in the same paragraph.
    needed = 2 if len(shared) >= 3 else 1
    for part in body.split("\n\n"):
        for pattern in (_REVISION, _ACTIVITY_ERROR):
            for match in pattern.finditer(part):
                nearby = part[max(0, match.start()-160):match.end()+160]
                if len(shared & terms(nearby)) >= needed:
                    return True
    return False


def _conflict(rows, candidate, shared, oldest, diagnostics):
    # Even a very close vector cannot take precedence over a correction,
    # a later retraction of the activity or a currently visible account of it.
    for row in rows:
        if row["turn"] <= candidate["turn"] or row["kind"] not in ("mark", "question", "report"):
            continue
        body = row["text"]
        if not (_REVISION.search(body) or _ACTIVITY_ERROR.search(body)
                or row["turn"] >= oldest and _about_lantern(row, body)):
            continue
        if _revises(body, shared):
            diagnostics.add("correction")
            return True
        if row["turn"] >= oldest:
            for sentence in _SPLIT.split(body):
                if (shared & terms(sentence) and _about_lantern(row, sentence)
                        and not _UNCERTAIN.search(sentence)):
                    diagnostics.add("visible_work")
                    return True
    return False


def related(state, thread, query, rows, oldest, diagnostics, deadline):
    """Try one local query for a descriptive cue without an exact resource or subject."""
    if (not query or not oldest or sensitive(query) or AUTHORITY.search(query) or _KNOWN.search(query)
            or _REVISION.search(query) or "@" in query or "/" in query or next(_subjects(query), None)):
        return
    words = _words(query)
    if len(words) < 2:
        return
    # Retain explicit names, numbers and modifiers. Similarity must never
    # turn an inquiry about a different version or account into a match.
    required = {_fold(m[0]) for m in _WORDS.finditer(query)
                if any(c.isdigit() for c in m[0]) or len(m[0]) > 1 and m[0].isupper()
                or (m.start() and m[0][0].isupper() and _fold(m[0]) in words)}
    eligible = (r for r in rows if r.get("turn") and r["turn"] < oldest
                and r["kind"] in ("report", "mark") and r["source"] == r["author"] == "lantern"
                and r["ref"].startswith("room:"))
    # Only the query is encoded. Historical text is matched by digest to
    # existing vectors. Screen the short list before inspecting its phrases.
    candidates = recall_similar.candidates(state, thread, query, eligible, deadline=deadline,
                                           diagnostics=diagnostics)
    best, priority = None, ()
    for row in candidates:
        if row["similarity"] < .48 or AUTHORITY.search(row["text"]) or sensitive(row["text"]):
            continue
        for sentence in _SPLIT.split(row["text"]):
            if (not sentence or len(sentence) > 138 or _UNCERTAIN.search(sentence)
                    or row["text"].count(sentence) != 1 or _ACTIVITY_ERROR.search(sentence)):
                continue
            studied = bool(_STUDY.search(sentence))
            tokens = set(_WORDS.findall(_fold(sentence)))
            shared = words & tokens
            if (not required <= tokens or not any(len(w) >= 5 for w in shared)
                    or len(shared) < 2 and row["similarity"] < .72
                    or ({"strong", "weak", "generalized"} & (words ^ tokens))):
                continue
            acquired = bool(_ACQUIRED.search(sentence))
            # A long report's most relevant section may be several chunks
            # after the import. Quote only its distinctive section heading,
            # never join it to a distant sentence or infer that it was read.
            if not studied and not acquired:
                if (not row.get("import_names") or row["similarity"] < .55 or len(shared) < 3
                        or not sentence.startswith(("**", "#")) or _FINDING.search(sentence)
                        or sentence.startswith("**") and not sentence.endswith("**")
                        or not row["text"].startswith(sentence)):
                    continue
            if _revises(row["text"], shared):
                diagnostics.add("correction")
                continue
            score = studied, acquired, len(shared), row["similarity"], row["turn"]
            if score > priority and not _conflict(rows, row, shared, oldest, diagnostics):
                priority = score
                best = dict(row, reason="semantic", tentative=True, anchor=sentence)
    if best and recalled(best, rows, oldest):
        diagnostics.add("visible_work")
        return
    if best:
        best["match"] = word_match(best["anchor"], words, required)
        diagnostics.add("semantic")
    return best
