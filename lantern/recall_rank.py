"""Local ranking of already eligible historical passages. A match is only a lead."""

import re
import unicodedata
from urllib.parse import urlsplit


# Routine query words and URL boilerplate should not justify a reminder.
_COMMON = frozenset("""
    about account again all also and any are before can check checks checked checking com
    could did does doing done earlier file find first for from github had has have here
    how http https html index into its just know last latest look looking more next new
    now old one org our page paper please post posts previous project read reading recent
    recall remember repo repository research result results review search see show some source
    status tell than that the their then there these they this timeline today update updates news
    verification verified verify was web were what when where which who will with work
    would www yesterday you your
""".split())
_WORD = re.compile(r"[^\W_]+")
_HANDLE = re.compile(r"(?<!\w)@([a-zA-Z0-9_]{1,15})(?!\w)")
_ALIAS = re.compile(r"(?<![\w@])([A-Z]{3,8})(?!\w)")
_URL = re.compile(r"https?://[^\s<>\"'\x60]+", re.I)
_REPO = re.compile(r"(?<![\w./-])([\w.-]+/[\w.-]+)(?![\w./-])")
_COMPOUND = re.compile(r"(?<![^\W_])[^\W_]+(?:[-_.][^\W_]+)+")


def _fold(text):
    text = text.casefold()
    if text.isascii():
        return text
    return "".join(c for c in unicodedata.normalize("NFD", text) if not unicodedata.combining(c))


def terms(text):
    """Normalized content words for retrieval, never for changing stored spellings."""
    return {w for w in _WORD.findall(_fold(text))
            if (len(w) >= 3 or len(w) == 2 and w.isdigit()) and w not in _COMMON}


def word_match(text, words, required):
    """Record positions in the historical tokens, never the query or the spellings."""
    first, mandatory = {}, {}
    for i, token in enumerate(_WORD.findall(_fold(text))):
        if token in words:
            first.setdefault(token, i)
        # A short number or acronym may be required even when omitted from scoring.
        if token in required:
            mandatory.setdefault(token, i)
    return dict(query_terms=len(words), shared_terms=len(first), required_count=len(mandatory),
                indices=list(first.values())[:64], required=list(mandatory.values())[:64])


def _url_key(url):
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    # Host names are case insensitive. Preserve path case and query parameters.
    return parts.scheme, parts.netloc.casefold(), parts.path or "/", parts.query


def _aliases(query, rows):
    """A short alias may suggest a prior successful lookup. Never complete a guess."""
    names = {p["key"].casefold() for p in rows if p["kind"] == "account" and p.get("key")}
    matches = set()
    for alias in set(_ALIAS.findall(query)):
        prefix = alias.casefold()
        if prefix in _COMMON or prefix in {"api", "url", "utc", "pdf", "doi", "git"}:
            continue
        options = [n for n in names if n.startswith(prefix)]
        if len(options) == 1:
            suffix = options[0][len(prefix):]
            if suffix and (suffix[0].isdigit() or suffix[0] == "_"):
                matches.add(options[0])
    return matches


def _identifiers(text):
    # A path component like a repository slug or filename can recur on another
    # host. Avoid treating the site's hostname or a common extension as a match.
    def path(match):
        url = _url_key(match[0])
        return " " + url[2] + " " if url else " "

    paths = _URL.sub(path, text)
    # Separator variation links a page to candidates for a repository.
    # Keep exact keys for deduplication, including path case and query.
    return {tuple(_WORD.findall(s)) for token in _COMPOUND.findall(_fold(paths))
            if len(s := token.removesuffix(".git")) >= 6 and len(terms(s)) >= 2
            and any(c.isalpha() for c in s)}


def _text_score(row, words, names, encounter):
    overlap = words & terms(row["text"])
    # A shared author is insufficient when the question names another
    # project. A semantic match cannot fill in a missing name or number.
    if names - overlap or any(w.isdigit() for w in words - overlap):
        return None
    if encounter and not names:
        return None
    sim = row.get("similarity")
    if type(sim) not in (float, int) or not 0 < sim <= 1.00001:
        sim = 0.
    if len(overlap) >= 2 or (overlap and len(words) == 1 and (names or len(next(iter(words))) >= 6)):
        reason, score = "lexical", .5 + .15 * len(overlap) / len(words) + .1 * sim
    elif not encounter and not names and len(words) >= 2 and sim >= .68:
        reason, score = "semantic", .3 + .25 * sim
    else:
        return None
    score += {"page": .04, "repository": .04, "mark": .02, "question": -.04}.get(row["kind"], 0.)
    return reason, score


def rank(query, passages, *, encounter=False, limit=12):
    """Choose distinct source records, strongest evidence first, or abstain.

    The caller supplies one room, a single point-in-time cutoff, and optional
    local cosine similarities. Scores order candidates, not probabilities.
    """
    if not query.strip() or limit <= 0:
        return []
    rows = list(passages)
    words = terms(query)
    names = {_fold(w) for w in _WORD.findall(query) if not w.isdigit()
             and (w[0].isupper() or any(c.isdigit() for c in w))} & words
    # Sentence-initial capitalization alone is weak evidence of a new name.
    initial = _WORD.match(query.strip())
    if encounter and len(words) > 1 and initial and initial[0].istitle() and names == {_fold(initial[0])}:
        names = set()
    # URL and repository components are not standalone account names.
    prose = _URL.sub(" ", query)
    plain = _REPO.sub(" ", prose)
    handles = {s.casefold() for s in _HANDLE.findall(plain)}
    aliases = _aliases(plain, rows)
    # An ordinary word may double as a username. Require an explicit @ sign
    # unless the spelling itself carries an identifier signal.
    bare = {s.casefold() for s in re.findall(r"(?<![\w@/])\w+(?![\w/])", plain)
            if any(c.isalpha() for c in s) and ("_" in s or any(c.isdigit() for c in s))}
    urls = {k for s in _URL.findall(query) if (k := _url_key(s.rstrip(".,;)")))}
    repos = {s.casefold().rstrip(".").removesuffix(".git") for s in _REPO.findall(prose)
             if any(c.isalpha() for c in s)}
    repos.update(k[2].strip("/").casefold().removesuffix(".git") for k in urls
                 if k[1] == "github.com" and k[2].strip("/").count("/") == 1)
    identifiers = _identifiers(query)
    candidates = []
    for row in rows:
        key = row.get("key") or ""
        kind = row["kind"]
        if kind == "question" and _fold(row["text"].strip()) == _fold(query.strip()):
            continue
        if kind == "account":
            username = key.casefold()
            if username in handles or (username in bare and username not in _COMMON):
                reason, score = "account", 1.
            elif username in aliases:
                reason, score = "account_prefix", .94
            else:
                continue  # No fuzzy matching of handles, even with high cosine.
        elif kind == "page" and key and _url_key(key) in urls:
            reason, score = "url", 1.
        elif kind == "repository" and key.casefold() in repos:
            reason, score = "repository", 1.
        elif kind == "repository" and repos:
            continue  # A different owner can publish the same slug.
        elif kind == "page" and urls and not repos:
            continue  # Keep distinct page versions separate.
        else:
            # Use slugs as cross-source links. A shared hyphenated phrase
            # in ordinary prose is not a verified resource identifier.
            if identifiers and key and identifiers & _identifiers(key):
                reason, score = "identifier", .90
            else:
                if handles or urls or repos:
                    continue
                match = _text_score(row, words, names, encounter)
                if match is None:
                    continue
                reason, score = match
        candidates.append(dict(row, reason=reason, score=float(score)))

    candidates.sort(key=lambda p: (p["score"], p["at"], p["ref"],
                                   -(p.get("offset") or 0), p["text"]), reverse=True)
    results, refs, resources = [], set(), set()
    for row in candidates:
        kind, key = row["kind"], row.get("key")
        resource = (kind, _url_key(key) if kind == "page" else key.casefold()) if key else None
        if row["ref"] in refs or resource and resource in resources:
            continue
        refs.add(row["ref"])
        if resource:
            resources.add(resource)
        if row["reason"] in ("lexical", "semantic"):
            row["match"] = word_match(row["text"], words, names | {w for w in words if w.isdigit()})
        results.append(row)
        if len(results) == limit:
            break
    return results
