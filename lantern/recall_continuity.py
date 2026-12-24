"""Recover a short chronology from already eligible, time-bounded room prose."""

from dataclasses import dataclass
import re
import unicodedata

from .recall_rank import _fold, terms, word_match


_GENERIC = frozenset("""
    agent answer announcement back beat browse catch change changes compare conclude concluded
    connection continue current data details different earlier evidence explore final finish
    follow found further get give going happened history idea investigate keep known lantern
    later lean link list made main mapping material math mike more morning notes only original
    other plan possible progress proof proofs question queue reader report reported results
    return revisit say says scan since start statement statements step still study summary
    summarize take task theorem theorems thread through time try use using wake want
""".split())
_REPOSITORY = re.compile(r"(?<![\w./-])(?:https?://github\.com/)?([\w.-]+/[\w.-]+)/?(?![\w./-])", re.I)
_STAGE = re.compile(r"\b(?:verif\w+|mapped|mapping|proofs?|statements?|theorems?|benchmark\w*|"
                    r"hosted|released|published|reproduced|authorship|attribution)\b", re.I)
_FILE = re.compile(r"(?<![\w./-])([^\W_]{6,})\.(?:lean|tex|py|pdf|csv)\b", re.I)
_NAMED = re.compile(r"\b([^\W_]{4,})(?:['’]s)?\s+(hypothesis|conjecture|theorem|lemma|inequality)\b", re.I)
_QUALIFIERS = frozenset("strong weak full partial conditional unconditional".split())
_WORD = re.compile(r"[^\W_]+")
_REVISION = re.compile(r"\b(?:correction|corrected|supersede[ds]|revised|retracted|mistaken|wrong)\b", re.I)
_OPEN = re.compile(r"\b(?:remains? open|unresolved|outstanding|unknown|still (?:open|unclear)|next step)\b", re.I)
_FINDING = re.compile(
    r"\b(?:prove[ds]|verified|confirmed|established|mapped|found|identified|shows?|contains?|"
    r"discovered|completed|resolved|requires?|depends|passed|failed|reduced|concluded|"
    r"hosted|released|published|replicated|reproduced|"
    r"\d+ (?:statements?|theorems?|proofs?|modules?|results?|cases?|checks?))\b", re.I)


@dataclass
class _Evidence:
    row: dict
    excerpt: str
    tokens: set
    corrected: bool
    pending: bool
    coverage: int
    project: tuple = ()

    @property
    def priority(self):
        return self.corrected, self.coverage, self.pending, -(self.row.get("offset") or 0)

    def repeats(self, other):
        # Retain differing counts, negatives and corrections even for close wording.
        return (self.corrected == other.corrected and self.pending == other.pending
                and not any(w.isdigit() or w in ("not", "no") for w in self.tokens ^ other.tokens)
                and len(self.tokens & other.tokens) >= .75 * len(self.tokens | other.tokens))


def _subject(query):
    query = unicodedata.normalize("NFC", query)
    repos = {_fold(m[1]).rstrip(".").removesuffix(".git") for m in _REPOSITORY.finditer(query)}
    if len(repos) > 1:
        return
    repo = next(iter(repos), "")
    plain = _REPOSITORY.sub(" ", query)
    # Require an actual research question or named subject in addition to a
    # repository. A browse operation, owner or shared URL is not a finding.
    if re.search(r"https?://|@\w", plain):
        return
    words = terms(plain) - _GENERIC
    names = {_fold(w) for w in _WORD.findall(plain)
             if w[0].isupper() or any(c.isdigit() for c in w)} & words
    symbols = {_fold(w) for w in _WORD.findall(plain)
               if len(w) >= 6 and re.search("[a-z][A-Z]", w)} & names
    symbols.update(_fold(m[1]) for m in _FILE.finditer(plain) if _fold(m[1]) in words)
    named = {(_fold(m[1]), _fold(m[2])) for m in _NAMED.finditer(plain) if _fold(m[1]) in words}
    names.update(symbols | (words & _QUALIFIERS))
    if repo:
        # A host or author named again in prose does not narrow this project.
        names -= {w for w in names if w in repo}
        if not names and not _STAGE.search(plain):
            return
    elif not symbols and not named and (len(words) < 2 or not names and len(words) < 3):
        return
    return repo, words, names, symbols, named


def _finding(row, subject, *, slug=None):
    repo, words, names, symbols, named = subject
    body = row["text"]
    folded = _fold(body)
    if repo and not slug:
        scoped = re.compile(r"(?<![\w.-])" + re.escape(repo) + r"(?:\.git)?(?=[^\w.-]|\.(?:\s|$)|$)")
        if repo not in folded or not scoped.search(folded):
            return
    if not all(w in folded for w in names) or not (repo or any(w in folded for w in words)):
        return
    # Choose one compact piece of evidence. Distant mentions in a long report
    # about different subjects cannot combine to satisfy a query.
    best = None
    for part in re.split(r"\n\s*\n", body):
        if repo and not slug and not scoped.search(_fold(part)):
            continue
        if not (_FINDING.search(part) or _REVISION.search(part) or _OPEN.search(part)):
            continue
        seen = set()
        for match in _WORD.finditer(part):
            key = _fold(match[0])
            if key not in (names or words) and not (repo and _STAGE.fullmatch(key)):
                continue
            start = min(max(0, match.start() - 48), max(0, len(part) - 138))
            if repo and not slug:
                # Include the project itself even when it follows a finding.
                # Never join snippets or span two distant subjects.
                location = scoped.search(_fold(part))
                if location.end() > start + 138:
                    start = min(match.start(), location.end() - 138)
            excerpt = part[start:start+138]
            if excerpt in seen:
                continue
            seen.add(excerpt)
            # The preview locates the literal excerpt in the original chunk.
            # Reject ambiguous coordinates or an inferred link off-screen.
            if body.find(excerpt) != body.rfind(excerpt) or slug and not slug.search(_fold(excerpt)):
                continue
            hit = terms(excerpt)
            if not names <= hit:
                continue
            if named and not named.issubset(_NAMED.findall(_fold(excerpt))):
                continue
            overlap = hit & words
            if repo:
                if not slug and not scoped.search(_fold(excerpt)):
                    continue
                if any(_fold(m[1]).rstrip(".").removesuffix(".git") != repo
                       for m in _REPOSITORY.finditer(excerpt)):
                    continue
                if not names and not _STAGE.search(excerpt):
                    continue
            elif not symbols and not named and (len(overlap) < 2 or len(overlap) * 2 < len(words)):
                continue
            corrected = bool(_REVISION.search(excerpt))
            pending = bool(_OPEN.search(excerpt))
            if not corrected and not pending and not _FINDING.search(excerpt):
                continue
            hit.update(re.findall(r"\b(?:\d+|no)\b", _fold(excerpt)))
            evidence = _Evidence(row, excerpt, hit, corrected, pending, len(overlap))
            if not best or evidence.priority > best.priority:
                if repo:
                    evidence.project = (slug or scoped).search(_fold(excerpt)).span()
                best = evidence
    return best


def _bridged(rows, subject):
    """A matching title can stand in for a missing owner only with a paired result."""
    repo = subject[0]
    title = repo.split("/")[1]
    if len(terms(title) - _GENERIC) < 2:
        return
    slug = re.compile(r"(?<!\w)" + r"[\W_]+".join(map(re.escape, _WORD.findall(title))) + r"(?!\w)")
    operations, ambiguous = {}, set()
    for row in rows:
        turn = row.get("turn")
        if row["kind"] == "repository":
            key = row["key"]
            if key != repo and key.partition("/")[2] == title:
                return  # The title is also used by another owner.
            if key != repo or turn in operations:
                ambiguous.add(turn)
            else:
                operations[turn] = row
        elif row["kind"] in ("report", "mark") and _REPOSITORY.search(row["text"]):
            ambiguous.add(turn)
    for row in rows:
        turn = row.get("turn")
        op = operations.get(turn)
        if (not op or turn in ambiguous or row["kind"] != "report"
                or op.get("source") != "result" or op.get("author") != "tool"
                or not op["ref"].startswith("result:") or not op.get("related_ref")
                or op["at"] >= row["at"]):
            continue
        if hit := _finding(dict(row, related_ref=op["ref"]), subject, slug=slug):
            yield hit


def milestones(query, rows, *, oldest):
    """Return up to two dated leads, never a synthesized conclusion.

    Supply the same pre-request snapshot as ranking, with one room's approved
    sources only. The literal anchors are transient preview hints.
    """
    subject = _subject(query)
    if not subject or type(oldest) is not int or oldest < 1:
        return []
    rows = list(rows)
    eligible = []
    for row in rows:
        author = row.get("author")
        if not (row["kind"] == "report" and author == "lantern"
                or row["kind"] == "question" and author == "operator" and _REVISION.search(row["text"])
                or row["kind"] == "mark" and author in ("lantern", "operator")):
            continue
        if (row["source"] != author or not row["ref"].startswith("room:")
                or not row.get("at") or not row.get("turn")):
            continue
        eligible.append(row)
    findings = [hit for row in eligible if (hit := _finding(row, subject))
                and (row["kind"] != "question" or hit.corrected)]
    if not findings and subject[0]:
        findings = _bridged(eligible + [r for r in rows if r["kind"] == "repository"], subject)
    prior, visible = {}, []
    for hit in findings:
        row = hit.row
        if row["turn"] >= oldest:
            if hit.corrected:  # Never revive a claim over a visible correction.
                return []
            visible.append(hit)
        else:
            key = row["turn"]
            if key not in prior or hit.priority > prior[key].priority:
                prior[key] = hit
    selected = []
    # The newest evidence wins ties. Stop at a correction rather than
    # presenting a superseded passage alone if the digest runs out of space.
    for turn in sorted(prior, reverse=True):
        hit = prior[turn]
        if hit.row["kind"] == "question":
            break  # An unmarked operator correction can retire, never promote, a claim.
        if not any(hit.repeats(other) for other in visible):
            trace = word_match(hit.excerpt, subject[1], subject[2])
            if hit.project:
                start, stop = hit.project
                trace.update(cue_type="project", cue_offset=start, cue_length=stop-start)
            selected.append(dict(hit.row, reason="milestone", anchor=hit.excerpt, match=trace))
            visible.append(hit)
        if hit.corrected or len(selected) == 2:
            break
    return selected[::-1]


def superseded(query, rows, candidate):
    """An empty chronology can mean a correction vetoed the older passage."""
    subject = _subject(query)
    if not subject:
        return False
    return any(r["kind"] in ("report", "mark", "question")
               and (r.get("turn") or 0) > (candidate.get("turn") or 0)
               and _REVISION.search(r["text"])
               and (hit := _finding(r, subject)) and hit.corrected for r in rows)
