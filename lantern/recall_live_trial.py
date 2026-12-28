"""Operator-enabled reminder delivery. Never write to the silent observer's trial."""

from collections import Counter
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import sqlite3

from .recall_index import now
from .recall_diagnostics import explain, validated


_REF = re.compile(r"(?:room|annotation):[1-9][0-9]*|ruling:[1-9][0-9]*:[1-9][0-9]*|"
                  r"(?:call|result):[A-Za-z0-9_-]{1,512}")
_HASH = re.compile("[0-9a-f]{64}")
_LABELS = {
    "judge_reason": {"prior_work", "finding", "correction", "next_step"},
    "phase": {"opening", "encounter"},
    "signal": {"thought", "search", "page", "post", "repository", "account", "batch"},
    "kind": {"report", "mark", "question", "page", "account", "repository", "thread"},
    "reason": {"url", "account", "account_prefix", "repository", "identifier", "subject", "milestone",
               "lexical", "semantic", "prior_work", "post_reference", "page_reference", "pending"},
}

# Keep the original timing schema readable by the previous branch release.
# No free-form strings, identifiers, prompts or snippets enter this table.
_CODES = frozenset("""
    opening_excluded authority_language approval_notice encounter_only page_windows
    no_snapshot no_signal no_match no_subject restricted
    visible_subject visible_work correction known duplicate recent repeated_read visible unchanged
    no_evidence unsafe stale manual_lookup prior_work receipt semantic
    vector_offline vector_deadline vector_scored vector_empty
    large_ranked large_offline large_indexed judge_none judge_selected judge_deadline
    judge_offline judge_http judge_input judge_response judge_incomplete judge_quote
    paused repeated_cue resident_numpy resident_scalar
""".split())


def add_commands(commands):
    start = commands.add_parser("live-start", help="Enable model-visible history reminders (bounded by default)")
    start.add_argument("--turns", type=int, help="Reminder-bearing turns (default 20 for a local trial)")
    start.add_argument("--hours", type=int, help="Local trial up to 48 hours, hosted up to 168 hours")
    start.add_argument("--large", action="store_true", help="Opt in to hosted Large + Luna, including manual search")
    start.add_argument("--ongoing", action="store_true",
                       help="Start or continue --large until live-stop, retaining the daily spending limit")
    start.add_argument("--mid-turn", action="store_true",
                       help="Also allow one encounter reminder per turn in a new trial")
    start.add_argument("--plan-note", action="append", help="Optional designated notes/NAME.md for NEXT cues")
    commands.add_parser("live-stop", help="Disable live reminders without restarting the worker")
    status = commands.add_parser("live-status", help="Check live admissions and usable requests")
    status.add_argument("--trial", type=int)
    status.add_argument("--results", action="store_true", help="Include references and request IDs without text")
    status.add_argument("--show-matches", action="store_true",
                        help="Include results and private matched terms from verified historical sources")


def _setup(db):
    db.execute("""CREATE TABLE IF NOT EXISTS windows(
        id INTEGER PRIMARY KEY, thread TEXT NOT NULL, started_at TEXT NOT NULL, until_at TEXT NOT NULL,
        first_turn INTEGER NOT NULL, turn_limit INTEGER NOT NULL, notes TEXT NOT NULL, stopped_at TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS admissions(
        thread TEXT, turn INTEGER, trial INTEGER NOT NULL, at TEXT NOT NULL,
        items TEXT NOT NULL, estimated_tokens INTEGER NOT NULL,
        PRIMARY KEY(thread,turn)) WITHOUT ROWID""")
    db.execute("""CREATE TABLE IF NOT EXISTS attempts(
        request TEXT PRIMARY KEY, trial INTEGER NOT NULL, turn INTEGER NOT NULL,
        at TEXT NOT NULL, usable INTEGER NOT NULL) WITHOUT ROWID""")
    db.execute("""CREATE TABLE IF NOT EXISTS openings(
        trial INTEGER, turn INTEGER, result TEXT NOT NULL, elapsed_ms INTEGER NOT NULL,
        PRIMARY KEY(trial,turn)) WITHOUT ROWID""")
    # Only live-start can extend an existing ledger. Keep the original admission
    # and request keys intact for a rollback to an opening-only worker.
    if "mid_turn" not in {r["name"] for r in db.execute("PRAGMA table_info(windows)")}:
        db.execute("ALTER TABLE windows ADD COLUMN mid_turn INTEGER NOT NULL DEFAULT 0")
    if "large" not in {r["name"] for r in db.execute("PRAGMA table_info(windows)")}:
        db.execute("ALTER TABLE windows ADD COLUMN large INTEGER NOT NULL DEFAULT 0")
    if "ongoing_since" not in {r["name"] for r in db.execute("PRAGMA table_info(windows)")}:
        db.execute("ALTER TABLE windows ADD COLUMN ongoing_since TEXT")
    db.execute("CREATE INDEX IF NOT EXISTS admissions_by_turn ON admissions(trial,turn)")
    db.execute("CREATE INDEX IF NOT EXISTS attempts_by_turn ON attempts(trial,usable,turn)")
    db.execute("""CREATE TABLE IF NOT EXISTS encounters(
        trial INTEGER, turn INTEGER, at TEXT NOT NULL, items TEXT NOT NULL,
        estimated_tokens INTEGER NOT NULL, position INTEGER, PRIMARY KEY(trial,turn)) WITHOUT ROWID""")
    db.execute("""CREATE TABLE IF NOT EXISTS encounter_requests(request TEXT PRIMARY KEY) WITHOUT ROWID""")
    db.execute("""CREATE TABLE IF NOT EXISTS encounter_timings(
        id INTEGER PRIMARY KEY, trial INTEGER NOT NULL, turn INTEGER NOT NULL,
        result TEXT NOT NULL, elapsed_ms INTEGER NOT NULL, position INTEGER)""")


@contextmanager
def _ledger(state, thread, *, create=False, write=False):
    state = Path(state)
    directory = state / "recall"
    path = directory / "live-v1.sqlite"
    if not create and not path.exists():
        yield None
        return
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink() or path.is_symlink():
        raise ValueError("Live recall requires a private regular database.")
    if create:
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            pass
    if (not path.is_file() or path.stat().st_nlink != 1
            or os.name == "posix" and (directory.stat().st_mode | path.stat().st_mode) & 0o077):
        raise ValueError("Keep the live recall database private to the room account.")
    uri = path.resolve().as_uri() + ("?mode=rw" if write else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True, timeout=.25)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("ATTACH DATABASE ? AS chat", ((state / "chat.sqlite").resolve().as_uri() + "?mode=ro",))
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        if not thread or not db.execute("SELECT 1 FROM chat.room WHERE id=1 AND thread_id=?", (thread,)).fetchone():
            raise ValueError("Live recall requires the current room.")
        if create:
            _setup(db)
        yield db


def _window(db, thread, trial_id=None):
    row = db.execute("""SELECT * FROM windows WHERE thread=? AND (? IS NULL OR id=?) ORDER BY id DESC LIMIT 1""",
                      (thread, trial_id, trial_id)).fetchone()
    if row:
        window = dict(row)
        window["mid_turn"] = bool(window.get("mid_turn"))
        window["large"] = bool(window.get("large"))
        window["ongoing"] = window["large"] and bool(window.get("ongoing_since"))
        if window["ongoing"]:
            # Avoid counting the full ledger on each query once the cap is removed.
            window.update(until_at=None, turn_limit=None)
        else:
            window["admitted"] = db.execute("SELECT count(*) FROM admissions WHERE trial=?", (row["id"],)).fetchone()[0]
        return window


def _status(window, instant):
    if not window:
        return "inactive"
    if window["stopped_at"]:
        return "stopped"
    if window.get("ongoing"):
        return "open"
    if instant >= window["until_at"]:
        return "expired"
    if window["admitted"] >= window["turn_limit"]:
        return "filled"
    return "open"


def _eligible(db, thread, turn, *, phase, retry=False):
    if db is None or type(turn) is not int or turn < 1 or phase not in ("opening", "encounter"):
        return None
    window = _window(db, thread)
    status = _status(window, now())
    if status not in ("open", "filled") or turn < window["first_turn"]:
        return None
    if phase == "encounter" and not window["mid_turn"]:
        return None
    # Check again in the claim transaction and on retry. A steering message
    # can arrive after selection and invalidate the opening's research cue.
    if not db.execute("""SELECT 1 FROM chat.batches b WHERE b.id=? AND b.status='active'
            AND NOT EXISTS(SELECT 1 FROM chat.inbox i WHERE i.batch_id=b.id AND i.steered<>0)""",
                      (turn,)).fetchone():
        return None
    prior = db.execute("SELECT * FROM admissions WHERE thread=? AND turn=?", (thread, turn)).fetchone()
    if (prior and prior["trial"] != window["id"]) or (not prior and status == "filled"):
        return None
    opening = json.loads(prior["items"]) if prior else []
    window["remaining_items"] = (3 if window["large"] else 2) - len(opening)
    window["seen_refs"] = {item["ref"] for item in opening}
    window["seen"] = {item["fingerprint"] for item in opening}
    window["remaining_tokens"] = (420 if window["large"] else 250) - (prior["estimated_tokens"] if prior else 0)
    if phase == "opening":
        # A first admission during an encounter seals the empty opening too.
        if retry:
            return window if opening else None
        return None if prior else window
    claimed = db.execute("SELECT 1 FROM encounters WHERE trial=? AND turn=?", (window["id"], turn)).fetchone()
    if retry:
        return window if claimed else None
    return window if not claimed and window["remaining_tokens"] > 0 and (
        not window["large"] or window["remaining_items"] > 0) else None


def _attempt_phase(window):
    if not window["mid_turn"]:
        return "'opening'"
    return "CASE WHEN request IN (SELECT request FROM encounter_requests) THEN 'encounter' ELSE 'opening' END"


def _recent(db, window, turn):
    """Load only the usable phases of the last three turns with successful deliveries."""
    rows = db.execute(f"""SELECT DISTINCT turn, {_attempt_phase(window)} AS phase FROM attempts
        WHERE trial=:id AND usable=1 AND turn IN (
            SELECT DISTINCT turn FROM attempts WHERE trial=:id AND usable=1 AND turn<:turn
            ORDER BY turn DESC LIMIT 3)""", {"id": window["id"], "turn": turn})
    items = []
    for row in rows:
        table = "encounters" if row["phase"] == "encounter" else "admissions"
        receipt = db.execute(f"SELECT items FROM {table} WHERE trial=? AND turn=?",
                             (window["id"], row["turn"])).fetchone()
        if receipt:
            items.extend(json.loads(receipt["items"]))
    return items


def active(state, thread, turn, *, phase="opening"):
    """Read-only. A disabled or unavailable trial must never stop a regular request."""
    try:
        with _ledger(state, thread) as db:
            window = _eligible(db, thread, turn, phase=phase)
            if not window:
                return None
            recent = _recent(db, window, turn)
            return dict(id=window["id"], turn=turn, until_at=window["until_at"], plan_notes=json.loads(window["notes"]),
                        recent={i["fingerprint"] for i in recent} | window["seen"],
                        recent_refs={i["ref"] for i in recent}, seen_refs=window["seen_refs"],
                        mid_turn=window["mid_turn"], large=window["large"], remaining_items=window["remaining_items"],
                        remaining_tokens=window["remaining_tokens"])
    except (OSError, sqlite3.Error, ValueError):
        return None


def enabled(state, thread, turn, trial_id, *, phase="opening"):
    """Recheck an existing admission before retrying the same frozen reminder."""
    try:
        with _ledger(state, thread) as db:
            window = _eligible(db, thread, turn, phase=phase, retry=True)
            return bool(window and window["id"] == trial_id)
    except (OSError, sqlite3.Error, ValueError):
        return False


def _metadata(item):
    # Never serialize a candidate, preview, query, note or a provider response verbatim.
    if not isinstance(item, dict):
        raise ValueError("Expected a history reminder.")
    data = {}
    for k in ("ref", "related_ref", "plan_ref", "after"):
        if isinstance(item.get(k), str) and _REF.fullmatch(item[k]):
            data[k] = item[k]
    for k in ("fingerprint", "version", "source_version", "plan_version"):
        if isinstance(item.get(k), str) and _HASH.fullmatch(item[k]):
            data[k] = item[k]
    for k, labels in _LABELS.items():
        if isinstance(item.get(k), str) and item[k] in labels:
            data[k] = item[k]
    for k in ("turn", "oldest", "preview_offset", "preview_length", "plan_offset", "plan_length"):
        if type(item.get(k)) is int and 0 <= item[k] < 2**63:
            data[k] = item[k]
    for k in ("edge_lookup", "tentative", "pointer_only"):
        if item.get(k) is True:
            data[k] = True
    if match := validated(item.get("match")):
        data["match"] = match
    if "ref" not in data or "fingerprint" not in data:
        raise ValueError("Missing history reference or fingerprint.")
    return data


def _position(value):
    return value is None or (type(value) is int and 1 <= value < 2**63)


def claim(state, thread, turn, trial_id, items, estimated_tokens, *, phase="opening", position=None):
    """Each phase spends its full framed cost, both together consume one turn slot."""
    if (type(trial_id) is not int or type(estimated_tokens) is not int or not 1 <= estimated_tokens <= 420
            or not isinstance(items, (list, tuple)) or not 1 <= len(items) <= 3
            or not _position(position)):
        return False
    try:
        sources = [_metadata(item) for item in items]
        refs = {i["ref"] for i in sources}
        fingerprints = {i["fingerprint"] for i in sources}
        if len(refs) != len(items) or len(fingerprints) != len(items):
            return False
        with _ledger(state, thread, write=True) as db:
            window = _eligible(db, thread, turn, phase=phase)
            if (not window or window["id"] != trial_id or window["remaining_tokens"] < estimated_tokens
                    or (window["large"] and (len(items) > window["remaining_items"]
                                             or any("judge_reason" not in item for item in sources)))
                    or (not window["large"] and (len(items) > 2 or
                        (phase == "encounter" and len(items) > 1 and window["seen_refs"])))
                    or refs & window["seen_refs"] or fingerprints & window["seen"]):
                return False
            receipt = json.dumps([dict(i, phase=phase) for i in sources], separators=(",", ":"))
            at = now()
            if phase == "opening":
                db.execute("INSERT INTO admissions VALUES(?,?,?,?,?,?)",
                           (thread, turn, trial_id, at, receipt, estimated_tokens))
            else:
                # Retain one cap row per turn, including turns with no opening.
                db.execute("INSERT OR IGNORE INTO admissions VALUES(?,?,?,?,'[]',0)",
                           (thread, turn, trial_id, at))
                db.execute("INSERT INTO encounters VALUES(?,?,?,?,?,?)",
                           (trial_id, turn, at, receipt, estimated_tokens, position))
        return True
    except (OSError, sqlite3.Error, ValueError):
        return False


def outcome(state, thread, turn, trial_id, request_id, usable, *, phase="opening", repeat=False):
    """Settle each attempt once, even after stop. A later usable retry counts once per turn."""
    if (phase not in ("opening", "encounter") or type(usable) is not bool or type(repeat) is not bool
            or not isinstance(request_id, str)
            or not re.fullmatch("[0-9a-f]{32}", request_id)):
        return False
    try:
        with _ledger(state, thread, write=True) as db:
            if db is None:
                return False
            allowed = ("items<>'[]'" if phase == "opening" else
                       "EXISTS(SELECT 1 FROM encounters c WHERE c.trial=a.trial AND c.turn=a.turn)")
            if repeat:
                # A repeated reminder is neither a new admission nor a retry of the original delivery.
                db.execute("""CREATE TABLE IF NOT EXISTS repeat_requests(
                    request TEXT PRIMARY KEY, trial INTEGER NOT NULL, turn INTEGER NOT NULL,
                    phase TEXT NOT NULL, at TEXT NOT NULL, usable INTEGER NOT NULL) WITHOUT ROWID""")
                inserted = db.execute(f"""INSERT OR IGNORE INTO repeat_requests
                    SELECT ?,trial,turn,?,?,? FROM admissions a WHERE thread=? AND turn=? AND trial=? AND {allowed}""",
                                      (request_id, phase, now(), usable, thread, turn, trial_id))
                return bool(inserted.rowcount)
            inserted = db.execute(f"""INSERT OR IGNORE INTO attempts
                SELECT ?,trial,turn,?,? FROM admissions a WHERE thread=? AND turn=? AND trial=? AND {allowed}""",
                                  (request_id, now(), usable, thread, turn, trial_id))
            if not inserted.rowcount:
                return False
            if phase == "encounter":
                db.execute("INSERT INTO encounter_requests VALUES(?)", (request_id,))
            return True
    except (OSError, sqlite3.Error, ValueError):
        return False


def _timing(result, elapsed_ms):
    return (result in ("quiet", "capacity", "timeout", "error", "admitted", "withdrawn", "focus")
            and type(elapsed_ms) is int and 0 <= elapsed_ms < 2**63)


def _details(db, trial, turn, step, diagnostics):
    codes = sorted(_CODES.intersection(diagnostics))
    if codes:
        db.execute("""CREATE TABLE IF NOT EXISTS diagnostics(
            trial INTEGER, turn INTEGER, step INTEGER, codes TEXT NOT NULL,
            PRIMARY KEY(trial,turn,step)) WITHOUT ROWID""")
        db.execute("INSERT INTO diagnostics VALUES(?,?,?,?)", (trial, turn, step, " ".join(codes)))


def record_opening(state, thread, turn, trial_id, result, elapsed_ms, *, diagnostics=()):
    """Separate an intentionally quiet turn from degraded lookup without logging text."""
    if not _timing(result, elapsed_ms) or type(turn) is not int or type(trial_id) is not int:
        return
    with _ledger(state, thread, write=True) as db:
        if db is not None and _window(db, thread, trial_id):
            inserted = db.execute("INSERT OR IGNORE INTO openings VALUES(?,?,?,?)",
                                  (trial_id, turn, result, elapsed_ms))
            if inserted.rowcount:
                _details(db, trial_id, turn, 0, diagnostics)


def record_encounter(state, thread, turn, trial_id, result, elapsed_ms, *, position=None, diagnostics=()):
    """Keep each eligibility check distinct. Only one can admit a reminder."""
    if (not _timing(result, elapsed_ms) or not _position(position)
            or type(turn) is not int or type(trial_id) is not int):
        return
    with _ledger(state, thread, write=True) as db:
        window = _window(db, thread, trial_id) if db is not None else None
        if window and window["mid_turn"] and turn >= window["first_turn"]:
            step = db.execute("""INSERT INTO encounter_timings(trial,turn,result,elapsed_ms,position)
                VALUES(?,?,?,?,?)""", (trial_id, turn, result, elapsed_ms, position)).lastrowid
            _details(db, trial_id, turn, step, diagnostics)


def _receipts(db, window):
    """Group attempts by phase so one usable reply cannot give credit to both."""
    trial = window["id"]
    admissions = "SELECT turn,at,items,estimated_tokens,'opening' phase,NULL position FROM admissions WHERE trial=:id"
    phase = _attempt_phase(window)
    if window["mid_turn"]:
        admissions += """ UNION ALL SELECT turn,at,items,estimated_tokens,'encounter',position
            FROM encounters WHERE trial=:id"""
    attempts = {}
    for row in db.execute(f"SELECT request,turn,at,usable,{phase} phase FROM attempts WHERE trial=? ORDER BY at",
                          (trial,)):
        key = row["turn"], row["phase"]
        attempts.setdefault(key, []).append({k: row[k] for k in ("request", "at", "usable")})
    receipts = []
    for row in db.execute(admissions + " ORDER BY turn,phase DESC", {"id": trial}):
        items = json.loads(row["items"])
        if not items:
            continue
        results = attempts.get((row["turn"], row["phase"]), [])
        receipts.append({**row, "items": items, "attempts": results, "usable": any(a["usable"] for a in results)})
    return receipts


def _report(db, window, instant, results):
    if not window:
        return {"status": "inactive"}
    report = {k: window[k] for k in ("id", "first_turn", "started_at", "until_at", "turn_limit",
                                      "stopped_at", "mid_turn", "ongoing")}
    receipts = _receipts(db, window)
    report["admitted"] = len({r["turn"] for r in receipts})
    if window["ongoing"]:
        report["ongoing_since"] = window["ongoing_since"]
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='repeat_requests'").fetchone():
        report["repeat_requests"], report["usable_repeats"] = db.execute(
            "SELECT count(*),coalesce(sum(usable),0) FROM repeat_requests WHERE trial=?", (window["id"],)).fetchone()
    report.update(status=_status(window, instant), designated_notes=len(json.loads(window["notes"])),
                  usable_turns=len({r["turn"] for r in receipts if r["usable"]}),
                  usable_reminders=sum(len(r["items"]) for r in receipts if r["usable"]),
                  failed_attempts=sum(not a["usable"] for r in receipts for a in r["attempts"]),
                  unsettled_turns=len({r["turn"] for r in receipts if not r["attempts"]}))
    if window["large"]:
        from .recall_meter import report as usage
        report.update(large=True, hosted=usage(db, window))
    openings = [dict(row) for row in db.execute(
        "SELECT turn,result,elapsed_ms FROM openings WHERE trial=? ORDER BY turn", (window["id"],))]
    report["openings"] = dict(Counter(r["result"] for r in openings))
    details = {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='diagnostics'").fetchone():
        details = {(r["turn"], r["step"]): sorted(_CODES.intersection(r["codes"].split()))
                   for r in db.execute("SELECT * FROM diagnostics WHERE trial=?", (window["id"],))}
        report["diagnostics"] = dict(Counter(code for codes in details.values() for code in codes))
    if window["mid_turn"]:
        encounters = [dict(row) for row in db.execute(
            "SELECT id,turn,result,elapsed_ms,position FROM encounter_timings WHERE trial=? ORDER BY id", (window["id"],))]
        report["encounters"] = dict(Counter(r["result"] for r in encounters))
        if results:
            for row in encounters:
                if codes := details.get((row["turn"], row.pop("id"))):
                    row["diagnostics"] = codes
            report["encounter_timings"] = encounters
    if results:
        for row in openings:
            if codes := details.get((row["turn"], 0)):
                row["diagnostics"] = codes
        report["timings"] = openings
        report["receipts"] = receipts
    return report


def run(state, thread, args):
    operation = args.operation
    create = operation == "live-start"
    if create:
        from .recall_cues import _NOTE
        from .recall_sources import sensitive
        from .workspace import _parts

        large = getattr(args, "large", False)
        ongoing = getattr(args, "ongoing", False)
        if ongoing and (not large or args.hours is not None or args.turns is not None or args.plan_note):
            raise ValueError("Use --ongoing only with --large, without --hours, --turns or --plan-note.")
        hours = args.hours if args.hours is not None else (168 if large else 48)
        turns = args.turns if args.turns is not None else (10000 if large else 20)
        if large and (not 1 <= turns <= 10000 or not 1 <= hours <= 168 or args.plan_note):
            raise ValueError("Choose up to 168 hours of hosted recall without private plan notes.")
        if not large and (not 1 <= turns <= 20 or not 1 <= hours <= 48):
            raise ValueError("Choose 1 to 20 reminder-bearing turns and 1 to 48 hours.")
        notes = list(dict.fromkeys(args.plan_note or ()))
        if len(notes) > 8 or any(not _NOTE.fullmatch(n) or "heritage" in n.casefold() or sensitive(n) for n in notes):
            raise ValueError("Designate up to eight non-private notes directly under notes/.")
        for n in notes:
            _parts(n)
    with _ledger(state, thread, create=create, write=operation != "live-status") as db:
        trial_id = getattr(args, "trial", None)
        window = _window(db, thread, trial_id) if db is not None else None
        instant = now()
        if trial_id is not None and not window:
            raise ValueError("Unknown live trial for the current room.")
        if create:
            status = _status(window, instant)
            if status in ("open", "filled") and large != window["large"]:
                raise ValueError("Stop the previous window before changing the recall model.")
            if status not in ("open", "filled"):
                first = db.execute("SELECT coalesce(max(id),0)+1 FROM chat.batches").fetchone()[0]
                # Older workers see a new ongoing window as expired after a rollback.
                end = instant if ongoing else (datetime.fromisoformat(instant) + timedelta(hours=hours)).isoformat(
                    timespec="microseconds")
                db.execute("""INSERT INTO windows(
                    thread,started_at,until_at,first_turn,turn_limit,notes,mid_turn,large,ongoing_since)
                    VALUES(?,?,?,?,?,?,?,?,?)""",
                           (thread, instant, end, first, 0 if ongoing else turns, json.dumps(notes),
                            large or bool(args.mid_turn), large, instant if ongoing else None))
                window = _window(db, thread)
            elif window["ongoing"] and not ongoing:
                raise ValueError("Stop ongoing recall before starting a bounded trial.")
            elif ongoing and not window["ongoing"]:
                # Preserve the current ID, exclusions, usage and original bounds for rollback.
                db.execute("UPDATE windows SET ongoing_since=? WHERE id=?", (instant, window["id"]))
                window = _window(db, thread)
        elif operation == "live-stop":
            if _status(window, instant) in ("open", "filled"):
                db.execute("UPDATE windows SET stopped_at=? WHERE id=?", (instant, window["id"]))
                window = _window(db, thread)
        elif operation != "live-status":
            raise ValueError("Unknown live recall command.")
        show = operation == "live-status" and getattr(args, "show_matches", False)
        report = _report(db, window, instant, show or getattr(args, "results", False))
    if show:
        explain(state, thread, report.get("receipts", ()))
    return report
