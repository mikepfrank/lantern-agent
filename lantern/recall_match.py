"""Conservative links from a transient encounter to an earlier local finding.

Build one short-lived index from the same filtered snapshot as opening recall.
No signal text is added to the index or used as the text of a reminder.
"""

from collections import defaultdict
from dataclasses import dataclass
import re

from .recall_continuity import _FINDING, _OPEN, _REVISION
from .recall_authority import AUTHORITY
from .recall_policy import encounter_leads
from .recall_rank import _fold, _url_key, rank
from .recall_sources import sensitive


# Match names, not general similarity. Keep the mathematical object, modifier,
# version, and repository owner. A surname alone is inadequate evidence.
_NAME = r"[^\W\d_]{3,40}"
_OBJECT = r"conjecture|hypothesis|theorem|problem|lemma|inequality|identity|bound"
_GAP = r"[\s_–—-]+"
_SUBJECT = re.compile(
    r"(?P<url>https?://[^\s<>\"'\x60]+)"
    r"|(?<![\w./-])(?P<repo>[\w.-]+/[\w.-]+)(?![\w./-])"
    r"|\b(?i:arxiv)\s*:\s*(?P<paper>\d{4}\.\d{4,5}(?:v\d+)?)\b"
    rf"|\b(?P<bsd>(?i:birch{_GAP}(?:and\s+)?swinnerton{_GAP}dyer))\b"
    rf"|\b(?P<flt>(?i:fermat(?:['’]s)?{_GAP}last{_GAP}theorem))\b"
    rf"|\b(?P<pnt>(?i:prime{_GAP}number{_GAP}theorem))\b"
    rf"|\b(?P<twin>(?i:twin{_GAP}prime{_GAP}conjecture))\b"
    rf"|\b(?P<eth>(?i:exponential{_GAP}time{_GAP}hypothesis)|ETH)\b"
    rf"|\b(?P<matmul>(?i:(?:matrix{_GAP}multiplication|matmul){_GAP}exponent|"
    rf"exponent of (?:square )?matrix{_GAP}multiplication))\b"
    r"|\b(?P<omega>ω|omega)\s*=\s*(?P<value>\d{1,3}\s*/\s*\d{1,3})(?![\w/])"
    r"|\b(?P<short>GRH|RH|BSD|FLT|PNT)\b"
    rf"|\b(?!(?i:the|this|that)\b)(?P<named>{_NAME})(?:['’]s)?{_GAP}(?P<kind>(?i:{_OBJECT}))\b"
    rf"|\b(?P<reverse>(?i:{_OBJECT})) of (?P<who>{_NAME})\b"
    rf"|\b(?P<pair>{_NAME})\s*[–—-]\s*(?P<other>{_NAME})\b"
    r"|\b(?P<symbol>[A-Za-z][A-Za-z0-9]{5,70})\b"
)
_QUALIFIER = re.compile(r"\b(strong|weak|partial|generalized|generalised|extended)"
                        r"(?:\s+(?:form|version)\s+of)?(?:\s+the)?[\s_–—-]+$", re.I)
_MATH = re.compile(r"\b(?:proofs?|proved?|solved?|conjecture|hypothesis|theorem|lean|weak|strong|"
                   r"riemann|zeta|zeros|curve|rank|math|verification|verified)\b", re.I)
_COMPLEXITY = re.compile(r"\b(?:complexity|subexponential|(?:[k3]-)?sat|refut\w+|disprov\w*|"
                         r"disproof|false|hypothesis|exponential|contraction|lower bound)\b", re.I)
_OTHER_ETH = re.compile(r"\b(?:ethereum|wallet|blockchain|tokens?|gwei|price|trading|eth\s+z[uü]rich)\b", re.I)
_PHYSICS = re.compile(r"\b(?:oscillators?|frequency|radians?|hz|rad/s|angular|velocity|period)\b", re.I)
_EXPONENT = re.compile(r"\b(?:matmul|matrix.multipl\w*|tensors?|(?:upper|lower)[- ]bound)\b", re.I)
_ALIASES = {"GRH": "generalized riemann hypothesis", "RH": "riemann hypothesis",
            "BSD": "bsd", "FLT": "flt", "PNT": "pnt"}
_GENERIC = frozenset("""
    another basic central classical common current different elementary famous final first
    formal fundamental general great interesting known last latest leading little major
    mathematical minor more next open original other previous related second similar
    specific standard strong their there these third this unresolved various weak which
    complete full main number prime real simple that twin usual the and new old all
    high low level top down openai code lean math mathlib read only same upper lower
    existence structure uniqueness key auxiliary optimal core challenge proof computer
    initial previous fixed related external individual title source direct extended
""".split())
_NO_SYMBOL = {"openai", "github", "chatgpt", "openrouter", "youtube", "arxiv", "macos", "codex",
              "mathlib", "wikipedia", "deepmind", "deepseek", "latex", "google", "stackoverflow"}
_POST = re.compile(r"https://(?:www\.)?(?:x|twitter)\.com/(?:\w+|i/web)/status/(\d+)(?=$|[?#/])", re.I)
_STUDY = re.compile(r"\b(?:I(?:['’]ve| have)? (?:previously |already |also )?(?:studied|examined|analy[sz]ed|reviewed|"
                    r"inspected|checked|traced|compared|investigated|read|worked through)|"
                    r"(?:paper|core|proof) (?:is|was) read)\b", re.I)
_ACQUIRED = re.compile(r"\bI(?:['’]ve| have)? (?:already |successfully )?(?:imported|downloaded|cloned|obtained)\b", re.I)
_REMINDED = re.compile(r"\byou (?:have |had )?(?:already |previously |successfully )*"
                        r"(?:read|studied|reviewed|analy[sz]ed|imported|worked through)\b", re.I)
_UNCERTAIN = re.compile(r"\b(?:if|whether|never|not|didn['’]t|haven['’]t|unable|failed|couldn['’]t|"
                        r"before I|when I|should I|have I|did I|suppose|plan to|wish|might|would)\b|\?", re.I)
_ACTIVITY_ERROR = re.compile(r"\b(?:misread|mistook|misidentified|wrong (?:paper|file|version)|"
                             r"(?:never|not|didn['’]t|haven['’]t)\s+(?:actually |yet |previously )?"
                             r"(?:read|study|studied|import|imported|obtain|obtained|review|download))\b", re.I)
_RESULT_EDIT = re.compile(r"\b(?:refut\w+|disprov\w*|proved|proof|is false|bound|conclusion|"
                          r"claim|theorem|ledger|statement|settled)\b", re.I)
_ACTION_ONLY = re.compile(
    r"(?:the subject (?:paper|preprint|article) (?:is in and the core )?is read"
    r"|I(?:['’]ve| have)? (?:previously |already |successfully )?"
    r"(?:read|studied|reviewed|examined|imported|downloaded|obtained|worked through) "
    r"(?:the )?(?:(?:paper|preprint|article) (?:on|about) )?subject(?: paper| preprint| article)?)\.?", re.I)
_REVERSAL = re.compile(r"\b(?:refutes?|refuted|disproved|is false|invalidated|withdrawn)\b", re.I)
_RESULT = re.compile(r"\b(?:exact value|is closed|settled|resolved)\b", re.I)
_KNOWN = re.compile(r"(?:^|[.!?:]\s+)(?:I(?:['’]ve| have)? (?:already|previously) (?:read|studied|checked|verified|"
                    r"examined|reviewed)|as I (?:noted|found|reported) (?:earlier|before)|"
                    r"(?:I(?:['’]ve| have)? )?found it\b.{0,45}\b(?:handle|username|account) is|"
                    r"(?:resuming|continuing)\b.{0,80}\b(?:from (?:the |my )?(?:queue|reading list)|"
                    r"where I left off))\b", re.I)
_QUESTION = re.compile(r"\?(?:\s|$)|\bI wonder\b", re.I)


def _link(url):
    if post := _POST.match(url):
        return "post", post[1]
    return "page", _url_key(url)


def _subjects(text):
    for m in _SUBJECT.finditer(text):
        value = m[0]
        if m["url"]:
            value = value.rstrip(".,;)]")
            key = _link(value)
            if key[1]:
                yield key, m.start(), value
                if key[0] == "page" and key[1][1] == "github.com":
                    path = key[1][2].strip("/")
                    if path.count("/") == 1:
                        yield ("repo", path.casefold().removesuffix(".git")), m.start(), value
                elif match := re.fullmatch(r"https?://arxiv\.org/(?:abs|pdf)/(\d{4}\.\d{4,5}(?:v\d+)?)(?:\.pdf)?", value):
                    yield ("paper", match[1]), m.start(), value
            continue
        if m["repo"]:
            repo = value.casefold().rstrip(".").removesuffix(".git")
            if "." not in repo.split("/")[0] and any(c.isalpha() for c in repo):
                yield ("repo", repo), m.start(), value
            continue
        if m["paper"]:
            yield ("paper", m["paper"]), m.start(), value
            continue
        if m["symbol"]:
            if (re.search(r"[a-z][A-Z]", value) and value.casefold() not in _NO_SYMBOL
                    and not re.fullmatch(r"(?:Mc|Mac|De|La|Le|Van)[A-Z][a-z]+", value)
                    and re.search(r"[A-Z][a-z]{2}", value)):
                yield ("symbol", value), m.start(), value
            continue

        # Keep common abbreviations scoped. A stand-alone RH in a weather
        # report or BSD in a software list is not a mathematics subject.
        if m["eth"]:
            vicinity = text[max(0, m.start()-90):m.end()+90]
            if value == "ETH" and (not _COMPLEXITY.search(vicinity) or _OTHER_ETH.search(vicinity)):
                continue
            name = "exponential time hypothesis"
        elif m["matmul"]:
            name = "matrix multiplication exponent"
        elif m["omega"]:
            # The earlier report must also establish an exponent context.
            if _PHYSICS.search(text[max(0, m.start()-90):m.end()+90]):
                continue
            name = "omega=" + re.sub(r"\s+", "", m["value"])
        elif m["short"]:
            if not _MATH.search(text[max(0, m.start()-65):m.end()+65]):
                continue
            name = _ALIASES[value]
        elif m.lastgroup in {"bsd", "flt", "pnt", "twin"}:
            name = m.lastgroup
        elif m["named"] or m["who"]:
            spelling = m["named"] or m["who"]
            who = _fold(spelling)
            if who in _GENERIC or not spelling[0].isupper() and who != "riemann":
                continue
            name = who + " " + _fold(m["kind"] or m["reverse"])
        else:
            pair = (m["pair"], m["other"])
            if any(not word[0].isupper() or _fold(word) in _GENERIC for word in pair):
                continue
            name = " ".join(map(_fold, pair))
        if modifier := _QUALIFIER.search(text[max(0, m.start()-40):m.start()]):
            name = modifier[1].lower().replace("generalised", "generalized") + " " + name
        yield ("subject", name), m.start(), value


@dataclass
class _Record:
    row: dict
    cue: str
    position: int
    anchor: str
    correction: bool
    sentence: str


@dataclass
class _Index:
    rows: list
    records: dict


def _excerpt(body, pos, cue, length=112):
    # Quote just one local passage. A name in a heading and an unrelated
    # finding several paragraphs away cannot jointly supply a reminder.
    paragraph = body.rfind("\n\n", 0, pos)
    end = body.find("\n\n", pos)
    length = max(length, min(len(cue), 138))
    near = min(pos - 32, (end if end >= 0 else len(body)) - length)
    left = max(0 if paragraph < 0 else paragraph + 2, near, pos + len(cue) - length)
    if left > 0 and not body[left-1].isspace() and 0 <= body.find(" ", left, pos) < pos:
        left = body.find(" ", left, pos) + 1
    anchor = body[left:left+length].partition("\n\n")[0]
    right = left + len(anchor)
    if right < len(body) and not body[right].isspace() and " " in body[pos+len(cue):right]:
        anchor = anchor.rpartition(" ")[0]
    return anchor if cue in anchor and body.find(anchor) == body.rfind(anchor) else ""


def _sentence(text, pos, cue):
    # Match a completed action and its subject in the same sentence. Never
    # join an unrelated heading, nearby paper or concluding paragraph to it.
    left = max(text.rfind(sep, 0, pos) + len(sep) if sep in text[:pos] else 0
               for sep in ("\n", ". ", "! ", "? ", "; "))
    end = re.search(r"[.!?;](?=\s|$)|\n", text[pos + len(cue):])
    return text[left:pos + len(cue) + end.end() if end else None].strip()


def prepare(rows):
    """Index the verified prior snapshot once per turn, never the active signals."""
    rows = list(rows)
    records = defaultdict(list)
    for row in rows:
        if (row["kind"] not in ("report", "mark", "question")
                or row["source"] != row["author"] or row["author"] not in ("lantern", "operator")
                or not row["ref"].startswith("room:") or not row.get("turn") or not row.get("at")):
            continue
        body = row["text"]
        for key, pos, cue in _subjects(body):
            excerpt = _excerpt(body, pos, cue)
            start = body.rfind("\n\n", 0, pos)
            paragraph = body[start+2 if start >= 0 else 0:].partition("\n\n")[0]
            revision = bool(_REVISION.search(paragraph))
            if revision and not _REVISION.search(excerpt):
                # In a revised list the heading can be well outside the
                # excerpt. Quote only a self-contained result within one
                # list item, label the revision and never revive older text.
                entry = body[max(body.rfind(";", 0, pos), body.rfind("\n", 0, pos))+1:]
                entry = entry.partition(";")[0].partition("\n")[0].strip()
                excerpt = (entry if cue in entry and len(entry) <= 112 and body.count(entry) == 1
                           and (_REVERSAL.search(entry) or _RESULT.search(entry)) else "")
            if key[0] == "subject" and key[1].startswith("omega=") and not _EXPONENT.search(paragraph):
                excerpt = ""
            records[key].append(_Record(row, cue, pos, excerpt, revision, _sentence(body, pos, cue)))
    return _Index(rows, records)


def _about_lantern(row, text):
    if row["author"] == "operator":
        return _REMINDED.search(text)
    return _STUDY.search(text) or _ACQUIRED.search(text)


def recalled(row, rows, oldest):
    """An explicit reference or the same delivered file can resolve an alias.

    Check only for suppression. A later operator message may mention a file
    permission or use an ambiguous abbreviation without becoming evidence.
    """
    ref = re.compile(r"(?<!\w)(?:" + re.escape(row["ref"]) + r"|turn\s*#?\s*"
                     + str(row["turn"]) + r")\b", re.I)
    paths = [re.compile(re.escape("/work/imports/" + name) + r"(?![\w-]|\.[\w.-])")
             for name in row.get("import_names", ())]
    for other in reversed(rows):
        if (other.get("turn") or 0) < oldest or other["kind"] not in ("report", "mark", "question"):
            continue
        body = other["text"]
        if (any(path.search(body) for path in paths)
                or ref.search(body) and (_about_lantern(other, body) or _REVISION.search(body))):
            return True
    return False


def _prior_work(key, hits, oldest, diagnostics):
    """Keep the dated action distinct from claims about the result."""
    if key[0] not in ("subject", "paper", "symbol"):
        return
    best, priority = None, ()
    revised = False
    for h in sorted(hits, key=lambda x: (x.row["turn"], x.correction), reverse=True):
        row, sentence = h.row, h.sentence
        reported = _STUDY.search(sentence) or _ACQUIRED.search(sentence)
        if row["turn"] >= oldest and _about_lantern(row, sentence) and not _UNCERTAIN.search(sentence):
            diagnostics.add("visible_work")
            return
        if _ACTIVITY_ERROR.search(sentence) or h.correction:
            # A newer factual correction must never resurrect the old conclusion.
            # Only a separate, literal account of reading can survive it.
            if (row["author"] != "lantern" or _ACTIVITY_ERROR.search(sentence) or reported
                    or not _RESULT_EDIT.search(sentence)):
                if not best or best["turn"] == row["turn"]:
                    diagnostics.add("correction")
                    return
                break
            revised = True
            continue
        if _REVERSAL.search(sentence):
            revised = True
        if (not reported or row["author"] != "lantern" or row["turn"] >= oldest
                or not h.anchor or len(sentence) > 138 or row["text"].count(sentence) != 1
                or _UNCERTAIN.search(sentence) or AUTHORITY.search(row["text"]) or sensitive(row["text"])):
            continue
        # No cross-link to a different object or a revoked resource via a
        # second identifier. Leave compound claims to the normal revision rules.
        if any(other != key for other, _, _ in _subjects(sentence)):
            continue
        if revised and not _ACTION_ONLY.fullmatch(sentence.replace(h.cue, "subject", 1)):
            if not best:
                diagnostics.add("correction")
            continue
        receipt = any(name.casefold() in sentence.casefold()
                      or re.search(r"(?<![a-z0-9])" + re.escape(h.cue) + r"(?![a-z0-9])", name, re.I)
                      for name in row.get("import_names", ()))
        score = (bool(_STUDY.search(sentence)), receipt, row["turn"])
        if score > priority:
            priority = score
            best = dict(row, reason="prior_work", cue=h.cue, anchor=sentence,
                        match=dict(cue_type=key[0], cue_offset=h.position, cue_length=len(h.cue)))
    if best:
        diagnostics.add("prior_work")
        if priority[1]:
            diagnostics.add("receipt")
    return best


def opening_work(query, rows, oldest, diagnostics):
    """Check only named activity at opening, without indexing every subject."""
    keys = {k for k, _, _ in _subjects(query) if k[0] in ("subject", "paper", "symbol")}
    if not keys or not oldest or len(keys) > 3:
        return []
    # Prune the expensive name scan using at least one necessary spelling
    # per subject, including aliases. Never prune on similarity or recency.
    words = set()
    for _, name in keys:
        words.add(_fold(name.split()[-1].split("=")[0]))
        words.update(alias.lower() for alias, full in _ALIASES.items() if name.endswith(full))
        if name.endswith("exponential time hypothesis"):
            words.add("eth")
        if name.endswith("bsd"):
            words.add("birch")
        if name.endswith("flt"):
            words.add("fermat")
        if name.endswith("pnt"):
            words.add("prime")
        if name.startswith("omega="):
            words.add("ω")
    if _REMINDED.search(query) and not _QUESTION.search(query):
        diagnostics.add("visible_work")
        return []

    def relevant():
        for row in rows:
            text = row["text"].casefold()
            if any(w in text for w in words) or not text.isascii() and any(w in _fold(text) for w in words):
                yield row

    index = prepare(relevant())
    return [hit for k in sorted(keys)
            if (hit := _prior_work(k, index.records.get(k, ()), oldest, diagnostics))]


def _best(key, records, oldest, diagnostics):
    hits = records.get(key, ())
    if hit := _prior_work(key, hits, oldest, diagnostics):
        return hit
    if not hits:
        return
    if any(h.row["turn"] >= oldest for h in hits):
        diagnostics.add("visible_subject")
        return
    # Use the latest finding and never fall back past a correction, including
    # an operator correction which itself cannot become a displayed lead.
    recent, reversed_claim = None, False
    for hit in sorted(hits, key=lambda h: (h.row["turn"], h.correction), reverse=True):
        if _ACTIVITY_ERROR.search(hit.sentence) or hit.correction and not hit.anchor:
            diagnostics.add("correction")
            break
        if hit.row["author"] != "lantern":
            if hit.correction or _REVERSAL.search(hit.anchor):
                break
            continue
        reversal = _REVERSAL.search(hit.anchor)
        if hit.anchor and not (_STUDY.search(hit.anchor) and _UNCERTAIN.search(hit.sentence)) and (
                           hit.correction or _FINDING.search(hit.anchor) or _OPEN.search(hit.anchor)
                           or _STUDY.search(hit.anchor) or _RESULT.search(hit.anchor) or reversal):
            # A correction might name the theorem but omit the old link, or
            # vice versa. Never resurrect the passage via its other key.
            related = {other for other, _, _ in _subjects(hit.anchor)}
            if key[0] == "subject" and key[1].startswith("omega="):
                related.add(("subject", "matrix multiplication exponent"))
            if any(later.correction and later.row["turn"] > hit.row["turn"]
                   for other in related for later in records.get(other, ())):
                break
            reason = {"post": "post_reference", "page": "page_reference"}.get(key[0], "subject")
            lead = dict(hit.row, reason=reason, cue=hit.cue, anchor=hit.anchor, revised_passage=hit.correction,
                        match=dict(cue_type=key[0], cue_offset=hit.position, cue_length=len(hit.cue)))
            if hit.correction or _OPEN.search(hit.anchor):
                return recent or lead
            if reversed_claim and (_FINDING.search(hit.anchor) or _RESULT.search(hit.anchor)):
                return recent
            if key[0] != "subject" or _STUDY.search(hit.anchor):
                return lead
            recent = recent or lead
            reversed_claim |= bool(reversal)
    return recent


def matches(signal, rows, oldest, *, diagnostics=None):
    """Return one strong historical lead or abstain. A direct citation wins."""
    if type(oldest) is not int or oldest < 1:
        return []
    index = rows if isinstance(rows, _Index) else prepare(rows)
    diagnostics = diagnostics if diagnostics is not None else set()
    kind, key, text = signal["kind"], signal.get("key"), signal.get("text", "")
    if kind == "repository":
        hits = encounter_leads(signal, index.rows, first=signal.get("first", True), oldest=oldest)
        return [h for h in hits if h.get("turn") and h["turn"] < oldest]
    if kind == "thought" and _KNOWN.search(text) and not _QUESTION.search(text):
        diagnostics.add("known")
        return []
    if kind not in {"thought", "search", "post", "page"} or sensitive(text) or signal.get("offset"):
        return []
    keys = {}
    if key and kind != "thought":
        direct = [("post", key)] if kind == "post" else [k for k, _, _ in _subjects(key)]
        for k in direct:
            if k in index.records:
                hit = _best(k, index.records, oldest, diagnostics)
                return [dict(hit, direct_key=True)] if hit else []
    # A slash in prose might denote a relative path, unit or ratio. Require a
    # confirmed repository identity before promoting such a string to a cue.
    for k, _, _ in _subjects(text):
        if k[0] != "repo" or any(p["kind"] == "repository" and p.get("key") == k[1] for p in index.rows):
            keys[k] = None
    # A progress update can name yesterday's work before wondering about
    # something else. Prefer the last subject there and the headline on a page.
    if kind == "thought":
        # Two distinct named subjects in one observation can share a single
        # reminder. Prefer the actual results to a common repository or host.
        leads = {}
        for k in reversed(keys):
            if k[0] == "subject" and (hit := _best(k, index.records, oldest, diagnostics)):
                leads.setdefault(hit["ref"], hit)
                if len(leads) == 2:
                    break
        if leads:
            return list(leads.values())
    for subject in (reversed(keys) if kind == "thought" else keys):
        if hit := _best(subject, index.records, oldest, diagnostics):
            return [hit]
    # Only Lantern's own public intent may ask for an exact resource previously
    # visited. Never let an arbitrary link on a page redisplay an old tool receipt.
    if kind == "thought" and not any(k in index.records for k in keys) and (
            "@" in text or "/" in text or re.search(r"\b(?:timeline|posts|account)\b", text, re.I)):
        resources = (r for r in index.rows if r["kind"] in ("account", "page", "repository"))
        for hit in rank(text, resources, encounter=True):
            if hit["reason"] in ("account", "account_prefix", "url", "repository"):
                if hit["kind"] == "account":
                    spelling = re.compile(r"(?<!\w)" + re.escape(hit["key"]) + r"(?!\w)", re.I)
                    if any((r.get("turn") or 0) >= oldest and spelling.search(r["text"]) for r in index.rows):
                        return []
                return [hit] if hit.get("turn") and hit["turn"] < oldest else []
    diagnostics.add("no_evidence" if keys else "no_subject")
    return []
