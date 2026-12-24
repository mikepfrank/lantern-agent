"""Conservative links from a repository operation to an earlier subject or source."""

from collections import defaultdict
import re

from .recall_rank import _fold, _identifiers, _url_key, terms


_BOILERPLATE = frozenset("""
    changelog code common contributing core data default docs documentation examples
    files helpers index init internal library license main modules packages projects
    proofs readme results scripts source src statements test tests tools utilities utils
""".split())


def _paths(row):
    if row.get("paths"):
        return row["paths"]
    return [row["directory"]] if row.get("directory") else []


def _name(path, directory):
    # Match the leaf, never a shared ancestor. A numbered project directory can
    # refer to a named theorem. Preserve numbers in filenames and version names.
    leaf = path.rsplit("/", 1)[-1]
    return re.sub(r"^\d+[-_]", "", leaf) if directory else leaf.rsplit(".", 1)[0]


def _subject(name):
    words = re.findall(r"[^\W_]+", _fold(re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name)))
    if len(name) < 6 or not any(w.isalpha() and w not in _BOILERPLATE for w in terms(" ".join(words))):
        return None
    phrase = " ".join(words)
    spelling = re.escape(_fold(name))
    expanded = r"[ _–—-]+".join(map(re.escape, words))
    return name + " " + phrase, re.compile(rf"(?<!\w)(?:{spelling}|{expanded})(?!\w)")


def _page_match(row, key, subjects, landing, unique):
    url = _url_key(row["key"])
    if not url or url[3]:
        return False
    _, host, path, _ = url
    parts = path.strip("/").split("/")
    owner, slug = key.split("/")
    if host in ("github.com", "www.github.com", "raw.githubusercontent.com"):
        if [p.casefold() for p in parts[:2]] != [owner, slug]:
            return False
        if host == "raw.githubusercontent.com":
            return "/".join(parts[3:]) in subjects
        if len(parts) == 2:
            return landing
        return parts[2] in ("tree", "blob") and "/".join(parts[4:]) in subjects
    if not landing or not unique:
        return False
    # A project homepage on another site is only a possible match. Require a
    # distinctive multiword slug at the root of that project, never a subpage.
    if parts[-1] in ("index.htm", "index.html"):
        parts.pop()
    if host.endswith(".github.io") and host != owner + ".github.io":
        return False
    if len(parts) == 2 and (parts[0].startswith("~") or parts[0] in (owner, "project", "projects")):
        parts = parts[1:]
    return len(parts) == 1 and bool(_identifiers(slug) & _identifiers(parts[0]))


def repository_leads(event, rows, *, first=True, oldest=None):
    """Return at most one original passage from the eligible pre-turn snapshot.

    The caller applies the visibility, budget and repeat checks to this one
    choice. A suppressed match must not reveal a less relevant alternative.
    """
    key = event["key"]
    paths = _paths(event)
    subjects = {p: s for p in paths if (s := _subject(_name(p, not event.get("paths"))))}
    rows = list(rows)
    if subjects and oldest:
        # The actor may be continuing work under a different spelling, e.g.
        # a numbered directory vs a theorem name containing an en dash.
        visible = [_fold(r["text"]) for r in rows if (r.get("turn") or 0) >= oldest
                   and r["kind"] in ("report", "question", "mark")]
        subjects = {p: s for p, s in subjects.items() if not any(s[1].search(v) for v in visible)}
    if paths and not subjects:
        return []
    repos = [r for r in rows if r["kind"] == "repository"]
    landing = first and not paths and not any(r["key"] == key for r in repos)
    if not subjects and not landing:
        return []
    unique = not any(r["key"] != key and r["key"].split("/")[1] == key.split("/")[1] for r in repos)

    # An old operation alone does not establish a finding. Pair it with an
    # actual report that names the subject, excluding turns spanning owners.
    other = {r["turn"] for r in repos if r["key"] != key}
    prior = defaultdict(dict)
    for r in repos:
        if r["key"] == key and r["turn"] not in other:
            for path in _paths(r):
                prior[r["turn"]][path] = r

    # Two projects can share a module name. Don't infer which one the
    # report discussed when the same turn looked at both.
    matches = defaultdict(list)
    for turn, evidence in prior.items():
        for path, row in evidence.items():
            if path not in subjects:
                continue
            cue, pattern = subjects[path]
            if not any(pattern.fullmatch(_fold(_name(p, not r.get("paths"))))
                       for p, r in evidence.items() if p != path):
                matches[turn].append((row, cue, pattern))

    hits = []
    for r in rows:
        if r.get("turn") is None:
            continue
        if r["kind"] == "page" and _page_match(r, key, subjects, landing, unique):
            hits.append(dict(r, reason="identifier" if landing else "subject", landing=landing))
        elif r["kind"] == "report" or r.get("is_report_chunk"):
            for evidence, cue, pattern in matches.get(r["turn"], ()):
                if m := pattern.search(_fold(r["text"])):
                    hits.append(dict(r, reason="subject", related_ref=evidence["ref"], cue=cue,
                                     match=dict(cue_type="path", cue_offset=m.start(), cue_length=len(m[0]))))
                    break
    # A real finding is preferable to a page link. Within each class prefer
    # the most recent record, even when that choice will be suppressed.
    hits.sort(key=lambda r: (r["kind"] != "page", r["at"], r["ref"]), reverse=True)
    return hits[:1]
