"""Bounded, operator-enabled delivery. Never write to the silent observer's trial."""

from contextlib import closing, contextmanager
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import sqlite3

from .recall_index import now


_REF = re.compile(r"(?:room|annotation):[1-9][0-9]*|ruling:[1-9][0-9]*:[1-9][0-9]*|"
                  r"(?:call|result):[A-Za-z0-9_-]{1,512}")
_HASH = re.compile("[0-9a-f]{64}")
_LABELS = {
    "phase": {"opening", "encounter"},
    "kind": {"report", "mark", "question", "page", "account", "repository", "thread"},
    "reason": {"url", "account", "account_prefix", "repository", "identifier", "subject", "milestone",
               "lexical", "semantic", "post_reference", "page_reference", "pending"},
}


def add_commands(commands):
    start = commands.add_parser("live-start", help="Enable a bounded trial of model-visible history reminders")
    start.add_argument("--turns", type=int, default=20, help="At most 20 reminder-bearing turns")
    start.add_argument("--hours", type=int, default=48, help="At most 48 hours")
    start.add_argument("--plan-note", action="append", help="Optional designated notes/NAME.md for NEXT cues")
    commands.add_parser("live-stop", help="Disable live reminders without restarting the worker")
    status = commands.add_parser("live-status", help="Check live admissions and usable requests")
    status.add_argument("--trial", type=int)
    status.add_argument("--results", action="store_true", help="Include references and request IDs without text")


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
    return db.execute("""SELECT w.*, (SELECT count(*) FROM admissions WHERE trial=w.id) AS admitted
        FROM windows w WHERE thread=? AND (? IS NULL OR id=?) ORDER BY id DESC LIMIT 1""",
                      (thread, trial_id, trial_id)).fetchone()


def _status(window, instant):
    if not window:
        return "inactive"
    if window["stopped_at"]:
        return "stopped"
    if instant >= window["until_at"]:
        return "expired"
    if window["admitted"] >= window["turn_limit"]:
        return "filled"
    return "open"


def _eligible(db, thread, turn, *, retry=False):
    if db is None or type(turn) is not int or turn < 1:
        return None
    window = _window(db, thread)
    status = _status(window, now())
    if (status != "open" and not (retry and status == "filled")) or turn < window["first_turn"]:
        return None
    # Check again in the claim transaction and on retry. A steering message
    # can arrive after selection and invalidate the opening's research cue.
    if not db.execute("""SELECT 1 FROM chat.batches b WHERE b.id=? AND b.status='active'
            AND NOT EXISTS(SELECT 1 FROM chat.inbox i WHERE i.batch_id=b.id AND i.steered<>0)""",
                      (turn,)).fetchone():
        return None
    prior = db.execute("SELECT trial FROM admissions WHERE thread=? AND turn=?", (thread, turn)).fetchone()
    if retry:
        return window if prior and prior[0] == window["id"] else None
    return None if prior else window


def active(state, thread, turn):
    """Read-only. A disabled or unavailable trial must never stop a regular request."""
    try:
        with _ledger(state, thread) as db:
            window = _eligible(db, thread, turn)
            if not window:
                return None
            previous = db.execute("""SELECT items FROM admissions a WHERE trial=? AND turn<?
                AND EXISTS(SELECT 1 FROM attempts r WHERE r.trial=a.trial AND r.turn=a.turn AND r.usable=1)
                ORDER BY turn DESC LIMIT 3""", (window["id"], turn))
            return dict(id=window["id"], until_at=window["until_at"], plan_notes=json.loads(window["notes"]),
                        recent={item["fingerprint"] for row in previous for item in json.loads(row[0])})
    except (OSError, sqlite3.Error, ValueError):
        return None


def enabled(state, thread, turn, trial_id):
    """Recheck an existing admission before retrying the same frozen reminder."""
    try:
        with _ledger(state, thread) as db:
            window = _eligible(db, thread, turn, retry=True)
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
    for k in ("edge_lookup", "tentative"):
        if item.get(k) is True:
            data[k] = True
    if "ref" not in data or "fingerprint" not in data:
        raise ValueError("Missing history reference or fingerprint.")
    return data


def claim(state, thread, turn, trial_id, items, estimated_tokens):
    """Spend one slot before reservation, even if reservation or the provider later fails."""
    if (type(trial_id) is not int or type(estimated_tokens) is not int or not 1 <= estimated_tokens <= 250
            or not isinstance(items, (list, tuple)) or not 1 <= len(items) <= 3):
        return False
    try:
        receipt = json.dumps([_metadata(item) for item in items], separators=(",", ":"))
        with _ledger(state, thread, write=True) as db:
            window = _eligible(db, thread, turn)
            if not window or window["id"] != trial_id:
                return False
            db.execute("INSERT INTO admissions VALUES(?,?,?,?,?,?)",
                       (thread, turn, trial_id, now(), receipt, estimated_tokens))
        return True
    except (OSError, sqlite3.Error, ValueError):
        return False


def outcome(state, thread, turn, trial_id, request_id, usable):
    """Settle each attempt once, even after stop. A later usable retry counts once per turn."""
    if (type(usable) is not bool or not isinstance(request_id, str)
            or not re.fullmatch("[0-9a-f]{32}", request_id)):
        return False
    try:
        with _ledger(state, thread, write=True) as db:
            if db is None:
                return False
            inserted = db.execute("""INSERT OR IGNORE INTO attempts
                SELECT ?,trial,turn,?,? FROM admissions WHERE thread=? AND turn=? AND trial=?""",
                                  (request_id, now(), usable, thread, turn, trial_id))
            return inserted.rowcount == 1
    except (OSError, sqlite3.Error, ValueError):
        return False


def record_opening(state, thread, turn, trial_id, result, elapsed_ms):
    """Separate an intentionally quiet turn from degraded lookup without logging text."""
    if result not in {"quiet", "capacity", "timeout", "error", "admitted", "withdrawn"}:
        return
    with _ledger(state, thread, write=True) as db:
        if db is not None and _window(db, thread, trial_id):
            db.execute("INSERT OR IGNORE INTO openings VALUES(?,?,?,?)", (trial_id, turn, result, elapsed_ms))


def _report(db, window, instant, results):
    if not window:
        return {"status": "inactive"}
    report = {k: window[k] for k in ("id", "first_turn", "started_at", "until_at", "turn_limit",
                                      "admitted", "stopped_at")}
    receipts = []
    for row in db.execute("SELECT * FROM admissions WHERE trial=? ORDER BY turn", (window["id"],)):
        attempts = [dict(r) for r in db.execute("""SELECT request,at,usable FROM attempts
            WHERE trial=? AND turn=? ORDER BY at""", (window["id"], row["turn"]))]
        receipts.append(dict(turn=row["turn"], at=row["at"], estimated_tokens=row["estimated_tokens"],
                             items=json.loads(row["items"]), attempts=attempts,
                             usable=any(a["usable"] for a in attempts)))
    report.update(status=_status(window, instant), designated_notes=len(json.loads(window["notes"])),
                  usable_turns=sum(r["usable"] for r in receipts),
                  usable_reminders=sum(len(r["items"]) for r in receipts if r["usable"]),
                  failed_attempts=sum(not a["usable"] for r in receipts for a in r["attempts"]),
                  unsettled_turns=sum(not r["attempts"] for r in receipts))
    openings = [dict(row) for row in db.execute(
        "SELECT turn,result,elapsed_ms FROM openings WHERE trial=? ORDER BY turn", (window["id"],))]
    report["openings"] = {k: sum(r["result"] == k for r in openings)
                          for k in sorted({r["result"] for r in openings})}
    if results:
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

        if not 1 <= args.turns <= 20 or not 1 <= args.hours <= 48:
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
            if _status(window, instant) not in ("open", "filled"):
                first = db.execute("SELECT coalesce(max(id),0)+1 FROM chat.batches").fetchone()[0]
                end = (datetime.fromisoformat(instant) + timedelta(hours=args.hours)).isoformat(timespec="microseconds")
                db.execute("""INSERT INTO windows(thread,started_at,until_at,first_turn,turn_limit,notes)
                            VALUES(?,?,?,?,?,?)""", (thread, instant, end, first, args.turns, json.dumps(notes)))
                window = _window(db, thread)
        elif operation == "live-stop":
            if _status(window, instant) in ("open", "filled"):
                db.execute("UPDATE windows SET stopped_at=? WHERE id=?", (instant, window["id"]))
                window = _window(db, thread)
        elif operation != "live-status":
            raise ValueError("Unknown live recall command.")
        return _report(db, window, instant, getattr(args, "results", False))
