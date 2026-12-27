"""Operator-selected context policy for the private room."""

from dataclasses import dataclass
import re
from uuid import uuid4

from .turn_threads import PINNED, segmented


SCHEMA = """
CREATE TABLE IF NOT EXISTS room_trial_changes (
    event_id INTEGER PRIMARY KEY REFERENCES events(id), mode TEXT NOT NULL,
    epoch INTEGER NOT NULL REFERENCES events(id), scope TEXT NOT NULL, speaker TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS room_trial_batches (
    batch_id INTEGER PRIMARY KEY REFERENCES batches(id),
    change_id INTEGER NOT NULL REFERENCES room_trial_changes(event_id));
"""

USAGE = ("Use /context compaction, max-fit, or batched to choose who replies. "
         "Use /context parallel or single to change participation, /context off to end the trial, "
         "or /context status to check.")
_MODE = re.compile(r"/context(?:[ \t]+(status|off|compaction|max[-_]fit|batched|parallel|single))?[ \t]*")
SEGMENTED_USAGE = "Use /context max-fit, /context batched or /context status."


@dataclass(frozen=True)
class RoomTrialSelection:
    mode: str = "off"
    epoch: int = 0
    scope: str = ""
    speaker: str = "compaction"


def upgrade(db):
    if "speaker" not in {row["name"] for row in db.execute("PRAGMA table_info(room_trial_changes)")}:
        db.execute("ALTER TABLE room_trial_changes ADD COLUMN speaker TEXT NOT NULL DEFAULT 'compaction'")
        # Earlier comparison runs always used compaction as their room speaker.
        db.execute("UPDATE room_trial_changes SET speaker=mode WHERE mode IN ('max_fit','batched')")


def _selection(row):
    return RoomTrialSelection(row["mode"], row["epoch"], row["scope"], row["speaker"]) if row else RoomTrialSelection()


def selected(db):
    return _selection(db.execute("SELECT * FROM room_trial_changes ORDER BY event_id DESC LIMIT 1").fetchone())


def batch_selection(db, batch_id):
    row = db.execute("""SELECT c.* FROM room_trial_batches b
        JOIN room_trial_changes c ON c.event_id=b.change_id WHERE b.batch_id=?""", (batch_id,)).fetchone()
    return _selection(row)


def snapshot_batch(db, batch_id):
    # The caller holds the same write lock that admits and assigns the room messages.
    db.execute("""INSERT INTO room_trial_batches(batch_id,change_id)
        SELECT ?,event_id FROM room_trial_changes ORDER BY event_id DESC LIMIT 1""", (batch_id,))
    return batch_selection(db, batch_id)


def _description(selection):
    if selection.mode == "off":
        return "ordinary compaction (trial off)"
    speaker = {
        "compaction": "compaction",
        "max_fit": "maximum-fit rolling context",
        "batched": "batched rolling context",
    }[selection.speaker]
    if selection.mode == "parallel":
        return f"{speaker} for the room reply with the other two policies running in parallel"
    return f"{speaker} alone"


def _choice(previous, command):
    if command == "off":
        return "off", "compaction"
    if command == "parallel":
        return "parallel", previous.speaker
    if command == "single":
        return ("off" if previous.mode == "off" else previous.speaker), previous.speaker
    if command == "status":
        return previous.mode, previous.speaker
    return ("parallel" if previous.mode == "parallel" else command), command


def process_commands(store, db):
    """Consume authenticated operator commands before model admission or steering."""
    rows = db.execute("""SELECT e.id,e.text,im.event_id AS image FROM inbox i JOIN events e ON e.id=i.event_id
        LEFT JOIN message_images im ON im.event_id=e.id
        WHERE i.batch_id IS NULL AND e.role='operator' AND substr(e.text,1,8)='/context'
        ORDER BY e.id""").fetchall()
    for row in rows:
        if row["text"].split(maxsplit=1)[0] != "/context":
            continue
        restricted = segmented(db)
        usage = SEGMENTED_USAGE if restricted else USAGE
        match = _MODE.fullmatch(row["text"].rstrip("\r\n"))
        if not match or row["image"] is not None:
            notice = f"Context command at event #{row['id']} was declined. Send the command on its own line without an attachment. {usage}"
        else:
            wanted = (match[1] or "status").replace("-", "_")
            previous = selected(db)
            mode, speaker = _choice(previous, wanted)
            choice = previous
            if mode not in PINNED and restricted:
                store._append(db, "system",
                    "This room now stores a separate Codex thread per turn. Compaction and parallel mode "
                    "need a rebuilt baseline before they can resume. The current policy is unchanged. "
                    + SEGMENTED_USAGE)
                db.execute("DELETE FROM inbox WHERE event_id=? AND batch_id IS NULL", (row["id"],))
                continue
            if (mode, speaker) != (previous.mode, previous.speaker):
                epoch, scope = ((row["id"], uuid4().hex) if previous.mode == "off"
                                else (previous.epoch, previous.scope))
                choice = RoomTrialSelection(mode, epoch, scope, speaker)
                db.execute("INSERT INTO room_trial_changes(event_id,mode,epoch,scope,speaker) VALUES(?,?,?,?,?)",
                           (row["id"], mode, epoch, scope, speaker))
            notice = f"The next room turn will use {_description(choice)}."
            active = db.execute("SELECT id FROM batches WHERE status='active'").fetchone()
            if active:
                current = batch_selection(db, active["id"])
                notice += f" Turn {active['id']} is using {_description(current)}."
            if wanted == "status":
                notice += f" {usage}"
        store._append(db, "system", notice)
        db.execute("DELETE FROM inbox WHERE event_id=? AND batch_id IS NULL", (row["id"],))
