"""Explicit research plans. The caller owns the transaction and validates authority and history refs."""

from datetime import datetime, timedelta, timezone
import re

from .recall_rank import terms


_REF = re.compile(r"(?:(?:room|annotation|file-grant):[1-9][0-9]*|ruling:[1-9][0-9]*:[1-9][0-9]*|"
                  r"(?:call|result):\S{1,512})")
_GENERIC = frozenset("mike lantern study approve approval decide decision grant pending request import".split())


def setup(db):
    # Each event appends the resulting state. A replay can select the last revision
    # known at the historical cutoff without consulting a current-state cache.
    db.execute("""CREATE TABLE IF NOT EXISTS recall_thread_events(
        thread TEXT NOT NULL, topic TEXT NOT NULL, revision INTEGER NOT NULL,
        action TEXT NOT NULL, ref TEXT NOT NULL, at TEXT NOT NULL,
        owner TEXT NOT NULL, status TEXT NOT NULL, next_step TEXT, step_ref TEXT, step_at TEXT,
        priority INTEGER NOT NULL, due_at TEXT, review_at TEXT, dependency TEXT, waiting_since TEXT,
        created_at TEXT NOT NULL, last_attempted TEXT, last_advanced TEXT,
        PRIMARY KEY(thread,topic,revision)) WITHOUT ROWID""")


def _line(text, limit):
    return isinstance(text, str) and 0 < len(text) <= limit and text.isprintable() and text == text.strip()


def _stamp(value):
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError("Expected a dated event with a time zone.")
    instant = datetime.fromisoformat(value)
    if instant.utcoffset() is None:
        raise ValueError("Expected a dated event with a time zone.")
    return instant.astimezone(timezone.utc).isoformat(timespec="microseconds")


def record(db, thread, *, topic, action, ref, at, expected_revision=0, owner=None, next_step=None,
           priority=None, due_at=None, review_at=None, dependency=None):
    """Append an admitted event and return its revision. Supply the time it became known.

    The caller must resolve the cited record in the same room and admit only explicit
    updates. A successful step can advance work but only an explicit close ends it.
    """
    if not _line(thread, 256) or not _line(topic, 72) or not _line(ref, 520) or not _REF.fullmatch(ref):
        raise ValueError("Give a room, short topic and original history reference.")
    if type(expected_revision) is not int or not 0 <= expected_revision < 2**63 - 1:
        raise ValueError("Invalid research thread revision.")
    at = _stamp(at)
    prior = db.execute("""SELECT * FROM recall_thread_events
        WHERE thread=? AND topic=? ORDER BY revision DESC LIMIT 1""", (thread, topic)).fetchone()
    if (prior["revision"] if prior else 0) != expected_revision:
        raise ValueError("Stale research thread revision.")
    if prior and at < prior["at"]:
        raise ValueError("Cannot backdate a research update.")
    state = dict(prior) if prior else dict(created_at=at, last_advanced=None, last_attempted=None, priority=0)
    if action not in ("open", "wait", "reopen", "seen", "attempt", "advance", "complete_step",
                      "block", "pause", "close", "amend"):
        raise ValueError("Unknown research action.")
    if (not prior and action not in ("open", "wait")) or (prior and action == "open"):
        raise ValueError("Create a new research topic with open or wait.")
    if prior and prior["status"] == "closed" and action != "reopen":
        raise ValueError("A closed topic requires an explicit reopen.")
    if action in ("open", "reopen", "wait"):
        waiting = action == "wait"
        if owner != ("mike" if waiting else "lantern") or next_step is None:
            raise ValueError("Supply an explicit owner and next step appropriate to the action.")
        if prior and prior["owner"] == owner and prior["status"] in ("open", "waiting"):
            raise ValueError("Amend an existing plan without resetting its age.")
        state.update(owner=owner, status="waiting" if waiting else "open", waiting_since=at if waiting else None,
                     dependency=None, review_at=None, due_at=None)
    elif owner is not None:
        raise ValueError("Owner changes require an explicit wait or reopen.")
    if action in ("attempt", "advance", "complete_step") and state["status"] != "open":
        raise ValueError("Only active research can advance.")
    if action == "attempt":
        state["last_attempted"] = at
    if action in ("advance", "complete_step"):
        state["last_advanced"] = at
    if action == "complete_step":
        if not state["next_step"]:
            raise ValueError("No step is pending.")
        state.update(next_step=None, step_ref=None, step_at=None, due_at=None, review_at=None)
    if action in ("block", "pause", "close"):
        if action == "block" and not _line(dependency, 120):
            raise ValueError("Name the unresolved dependency.")
        state.update(status={"block": "blocked", "pause": "paused", "close": "closed"}[action],
                     dependency=dependency, waiting_since=None, review_at=None)
    if dependency is not None and action != "block":
        raise ValueError("Only a block can set a dependency.")
    if any(item is not None for item in (next_step, due_at, priority)) and action not in (
            "open", "wait", "reopen", "amend", "complete_step"):
        raise ValueError("Use a plan update to change a step or its priority.")
    if next_step is not None:
        if not _line(next_step, 120):
            raise ValueError("Supply a single next step of up to 120 characters.")
        state.update(next_step=next_step, step_ref=ref, step_at=at)
    if priority is not None:
        if type(priority) is not int or not 0 <= priority <= 5:
            raise ValueError("Choose a priority from 0 through 5.")
        state["priority"] = priority
    if due_at is not None:
        state["due_at"] = _stamp(due_at)
    if review_at is not None:
        if action not in ("open", "wait", "reopen", "block", "pause", "amend", "complete_step"):
            raise ValueError("Review dates belong to plan updates.")
        state["review_at"] = _stamp(review_at)
    state.update(thread=thread, topic=topic, action=action, ref=ref, at=at, revision=expected_revision + 1)
    # The unique key also catches two writers racing after reading the same revision.
    inserted = db.execute("""INSERT INTO recall_thread_events
        VALUES (:thread,:topic,:revision,:action,:ref,:at,:owner,:status,:next_step,:step_ref,:step_at,
                :priority,:due_at,:review_at,:dependency,:waiting_since,:created_at,:last_attempted,:last_advanced)
        ON CONFLICT(thread,topic,revision) DO NOTHING""", state)
    if not inserted.rowcount:
        raise ValueError("Stale research thread revision.")
    return state["revision"]


def candidates(db, thread, cutoff, trigger, query):
    """Offer at most one aged Lantern step or one relevant decision for Mike."""
    if trigger not in ("heartbeat", "operator"):
        return []
    human = trigger == "operator"
    words = terms(query) - _GENERIC if human and query else set()
    if human and not words:
        return []
    cutoff = _stamp(cutoff)
    now = datetime.fromisoformat(cutoff)
    # Apply status filters *after* finding each topic's latest revision.
    rows = db.execute("""SELECT e.* FROM recall_thread_events e JOIN (
            SELECT thread,topic,max(revision) AS revision FROM recall_thread_events
            WHERE thread=? AND at<=? GROUP BY thread,topic) USING(thread,topic,revision)
        WHERE owner=? AND status=? AND next_step IS NOT NULL AND (review_at IS NULL OR review_at<=?)""",
                      (thread, cutoff, "mike" if human else "lantern", "waiting" if human else "open", cutoff))
    ranked = []
    for row in rows:
        since = row["waiting_since"] if human else row["last_advanced"] or row["created_at"]
        age = now - datetime.fromisoformat(since)
        due = row["due_at"] is not None and row["due_at"] <= cutoff
        matches = len(words & terms(row["topic"])) if human else 0
        if human and not matches:
            continue
        if not human and not due and age < timedelta(days=1):
            continue
        rank = (-matches, not due, -row["priority"], row["due_at"] or "9999", since, row["topic"])
        ranked.append((rank, row, age))
    if not ranked:
        return []
    _, row, age = min(ranked, key=lambda item: item[0])
    duration = f"{age.days}d" if age.days else f"{age.seconds // 3600}h"
    if duration == "0h":
        duration = "<1h"
    anchor = "last advance" if row["last_advanced"] else "opening"
    label = f"Waiting on Mike {duration}" if human else f"Lantern · {duration} since {anchor}"
    text = f"{row['topic']} · {label} · {row['next_step']}"
    # A later attempt or mention cannot become the source of the actual plan.
    return [dict(ref=row["step_ref"], at=row["step_at"], kind="thread", source="thread", key=row["topic"],
                 text=text, **{k: row[k] for k in ("owner", "status", "revision", "next_step", "priority",
                                                  "last_advanced", "last_attempted", "waiting_since", "created_at")})]
