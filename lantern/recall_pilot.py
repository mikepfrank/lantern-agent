"""Operator controls for replay, silent observation and opt-in live reminders."""

from datetime import datetime, timedelta
import json
import sqlite3
import sys
import time


def add_commands(parser):
    from . import recall_live_trial
    commands = parser.add_subparsers(dest="operation", required=True)
    recall_live_trial.add_commands(commands)
    commands.add_parser("large-index", help="Cache eligible reports during an authorized Large trial")
    build = commands.add_parser("index", help="Build local vectors and source manifest from eligible history")
    replay = commands.add_parser("replay", help="Reconstruct one completed room turn privately")
    replay.add_argument("--turn", required=True, type=int)
    replay.add_argument("--show-text", action="store_true", help="Print private historical lead previews")
    replay.add_argument("--focus", action="store_true", help="Simulate quiet mode after the opening")
    compare = commands.add_parser("compare", help="Compare baseline and revised recall on a read-only snapshot")
    compare.add_argument("--turn", required=True, action="append", type=int, help="Repeat in increasing order")
    compare.add_argument("--plan-note", action="append", help="Designate a notes/NAME.md file for NEXT cues")
    compare.add_argument("--show-text", action="store_true", help="Print private historical lead previews")
    compare.add_argument("--focus", action="store_true", help="Simulate quiet mode after the opening")
    encounters = commands.add_parser("encounter-replay", help="Check potential mid-turn reminders on completed turns")
    encounters.add_argument("--turn", required=True, action="append", type=int, help="Repeat in increasing order")
    encounters.add_argument("--show-text", action="store_true", help="Print private historical lead previews")
    start = commands.add_parser("start", help="Open a bounded silent window starting with the next room turn")
    start.add_argument("--turns", type=int, default=20)
    start.add_argument("--hours", type=int, default=48)
    commands.add_parser("stop", help="Stop collecting for the current window")
    collect = commands.add_parser("collect", help="Record silent replays of newly completed turns")
    collect.add_argument("--limit", default=2, type=int, help="At most this many new turns (1 to 20)")
    for command in (build, replay, collect, compare):
        command.add_argument("--lexical-only", action="store_true", help="Skip all local encoder calls")
    report = commands.add_parser("report", help="Summarize observations without message text")
    report.add_argument("--trial", type=int)
    report.add_argument("--results", action="store_true")
    commands.add_parser("record", help="Record an explicit research plan event from a private JSON object on stdin")
    commands.add_parser("threads", help="List current private research plans and revision numbers")


def _trial(db, thread, trial_id=None):
    return db.execute("""SELECT * FROM trials WHERE thread=? AND (? IS NULL OR id=?)
                         ORDER BY id DESC LIMIT 1""", (thread, trial_id, trial_id)).fetchone()


def _receipts(db, trial):
    return [json.loads(r[0]) for r in db.execute(
        "SELECT receipt FROM observations WHERE trial=? ORDER BY turn", (trial["id"],))]


def _status(db, trial, now):
    if not trial:
        return "inactive"
    if trial["stopped_at"]:
        return "stopped"
    if trial["until_at"] <= now:
        return "expired"
    count = db.execute("SELECT count(*) FROM observations WHERE trial=?", (trial["id"],)).fetchone()[0]
    return "filled" if count >= trial["turn_limit"] else "open"


def _report(db, trial, now, results=False):
    status = _status(db, trial, now)
    if not trial:
        return {"status": status}
    receipts = _receipts(db, trial)
    report = {k: trial[k] for k in ("id", "first_turn", "started_at", "until_at", "turn_limit", "stopped_at")}
    report.update(status=status, observed=len(receipts), silent=True,
                  with_candidates=sum(bool(r["selected"]) for r in receipts),
                  candidates=sum(len(r["selected"]) for r in receipts),
                  candidates_at_verified_boundaries=sum(p["verified_boundary"] for r in receipts for p in r["selected"]),
                  unverified_openings=sum(r["opening_oldest"] is None for r in receipts),
                  lexical_fallbacks=sum(r["index"]["mode"] == "lexical_fallback" for r in receipts),
                  estimated_tokens_if_shown=sum(r["estimated_tokens"] for r in receipts))
    if results:
        report["receipts"] = receipts
    return report


def _control(state, db, thread, args):
    from . import recall_index as index

    with db:
        db.execute("BEGIN IMMEDIATE")
        trial = _trial(db, thread)
        now = index.now()
        if args.operation == "start":
            if not 1 <= args.turns <= 100 or not 1 <= args.hours <= 168:
                raise ValueError("Choose 1 to 100 turns and 1 to 168 hours.")
            if _status(db, trial, now) != "open":
                with index.read_only(state / "chat.sqlite") as chat:
                    first = chat.execute("SELECT coalesce(max(id),0)+1 FROM batches").fetchone()[0]
                end = (datetime.fromisoformat(now) + timedelta(hours=args.hours)).isoformat(timespec="microseconds")
                db.execute("INSERT INTO trials(thread,started_at,first_turn,turn_limit,until_at) VALUES(?,?,?,?,?)",
                           (thread, now, first, args.turns, end))
        elif _status(db, trial, now) == "open":
            db.execute("UPDATE trials SET stopped_at=? WHERE id=?", (now, trial["id"]))
        return _report(db, _trial(db, thread), now)


def _collect(state, db, thread, args):
    from . import recall_index as index
    from .recall_replay import replay

    if not 1 <= args.limit <= 20:
        raise ValueError("Choose a collection size from 1 to 20.")
    trial = _trial(db, thread)
    if not trial:
        return {"status": "inactive", "added": 0}
    added = 0
    for _ in range(args.limit):
        if _status(db, trial, index.now()) != "open":
            break
        receipts = _receipts(db, trial)
        first = receipts[-1]["turn"] + 1 if receipts else trial["first_turn"]
        with index.read_only(state / "chat.sqlite") as chat:
            row = chat.execute("""SELECT id,status FROM batches WHERE id>=?
                AND status IN ('active','complete') ORDER BY id LIMIT 1""", (first,)).fetchone()
        if not row or row["status"] != "complete":
            break
        # Short cooldown across consecutive wakes, including an intervening silent wake.
        recent = {p["fingerprint"] for r in receipts[-3:] for p in r["selected"] if p["verified_boundary"]}
        receipt = replay(state, db, thread, row["id"], recent=recent, lexical=args.lexical_only)
        with db:
            db.execute("BEGIN IMMEDIATE")
            current = _trial(db, thread)
            if (current["id"] != trial["id"] or _status(db, current, index.now()) != "open"
                    or index.bound_thread(state) != thread):
                break
            # Concurrent collectors of the same turn must agree on the preceding receipt.
            inserted = db.execute("INSERT OR IGNORE INTO observations VALUES(?,?,?)",
                                  (trial["id"], row["id"], json.dumps(receipt, separators=(",", ":"))))
            added += inserted.rowcount
    return dict(_report(db, _trial(db, thread, trial["id"]), index.now()), added=added)


def _record(state, db, thread):
    from .history_records import history_records
    from . import recall_index as index, recall_sources, recall_threads

    raw = sys.stdin.read(8193)
    if len(raw) > 8192 or recall_sources.sensitive(raw):
        raise ValueError("Supply a short research update without sensitive material.")
    data = json.loads(raw)
    required = {"topic", "ref", "action"}
    optional = {"expected_revision", "owner", "next_step", "priority", "due_at", "review_at", "dependency"}
    if (not isinstance(data, dict) or not required <= data.keys() <= required | optional
            or not isinstance(data["ref"], str)
            or any(recall_sources.sensitive(v) for v in data.values() if isinstance(v, str))):
        raise ValueError("Give a topic, action, eligible source reference and supported plan fields.")
    with history_records(state, thread) as (history, _):
        if not any(p["ref"] == data["ref"] for p in recall_sources.passages(history, thread, index.now())):
            raise ValueError("That reference does not identify eligible evidence in this room.")
        version = recall_sources.source_version(history, data["ref"])
    with db:
        revision = recall_threads.record(db, thread, at=index.now(), **data)
        db.execute("INSERT INTO plan_sources VALUES(?,?,?,?,?)",
                   (thread, data["topic"], revision, data["ref"], version))
    return {"revision": revision}


def _run(state, db, thread, args):
    from . import recall_index as index

    if args.operation == "index":
        from .history_records import history_records
        from .recall_sources import passages

        started = time.monotonic()
        cutoff = index.now()
        with history_records(state, thread) as (history, warnings):
            rows = list(passages(history, thread, cutoff))
        stats, _ = index.prepare(db, thread, rows, publish=True, lexical=args.lexical_only)
        return dict(stats, cutoff=cutoff, warnings=warnings, elapsed_ms=round((time.monotonic()-started)*1000))
    if args.operation == "replay":
        from .recall_replay import replay

        return replay(state, db, thread, args.turn, focus=args.focus,
                      show_text=args.show_text, lexical=args.lexical_only)
    if args.operation in ("start", "stop"):
        return _control(state, db, thread, args)
    if args.operation == "collect":
        return _collect(state, db, thread, args)
    if args.operation == "report":
        trial = _trial(db, thread, args.trial)
        if args.trial is not None and not trial:
            raise ValueError("No such trial for this room.")
        return _report(db, trial, index.now(), args.results)
    if args.operation == "record":
        return _record(state, db, thread)
    if args.operation == "threads":
        return [dict(r) for r in db.execute("""SELECT * FROM recall_thread_events JOIN
            (SELECT thread,topic,max(revision) AS revision FROM recall_thread_events WHERE thread=?
            GROUP BY thread,topic) USING(thread,topic,revision) ORDER BY topic""", (thread,))]
    raise ValueError("Unknown recall operation.")


def run(state, args):
    from . import recall_index as index

    try:
        thread = index.bound_thread(state)
        if args.operation == "large-index":
            from .recall_semantic import warm
            return warm(state, thread)
        if args.operation.startswith("live-"):
            from . import recall_live_trial
            return recall_live_trial.run(state, thread, args)
        if args.operation == "encounter-replay":
            from .recall_encounter_replay import run as rehearse
            return rehearse(state, thread, args)
        if args.operation == "compare":
            from .recall_compare import compare
            return compare(state, thread, args)
        with index.database(state, thread) as db:
            return _run(state, db, thread, args)
    except sqlite3.Error as exc:
        raise RuntimeError("Private recall storage is unavailable. Check the room binding and local files.") from exc
