"""Rebuildable rolling suffix index. All original text stays in native logs.

The legacy room log is segment zero. Subsequent immutable logs contain one
registered turn each. Store offsets, fingerprints, identifiers and projected
costs only. Each selection reads its evidence back from the registered files.
"""

from contextlib import closing, contextmanager
from itertools import groupby
from pathlib import Path
import sqlite3

from .rolling_history import RawTurn, sealed_ranges, without_environment
from .rolling_request import _wire_item
from .rolling_sizing import DEFAULT_BYTES_PER_TOKEN, RollingSizer
from .thread_upgrade import _room_rollout


def _path(home):
    # Keep native IDs and file references inside the worker-only Codex home.
    return Path(home) / "lantern-index" / "turns-v1.sqlite"


def _stamp(path):
    stat = path.stat()
    return f"{stat.st_dev}:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}:{stat.st_ctime_ns}"


def _tables(db):
    db.execute("""CREATE TABLE IF NOT EXISTS profile(
        id INTEGER PRIMARY KEY CHECK(id=1), room TEXT NOT NULL, images INTEGER NOT NULL, rate REAL NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS files(
        batch INTEGER PRIMARY KEY, thread TEXT UNIQUE NOT NULL, expected TEXT UNIQUE, stamp TEXT NOT NULL,
        count INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS turns(
        seq INTEGER PRIMARY KEY, native TEXT UNIQUE NOT NULL, batch INTEGER NOT NULL,
        start INTEGER NOT NULL, end INTEGER NOT NULL, digest BLOB NOT NULL, tokens INTEGER NOT NULL)""")
    db.execute("CREATE TABLE IF NOT EXISTS calls (call TEXT PRIMARY KEY) WITHOUT ROWID")


def _manifest(home, room, before_batch, first=0):
    from .turn_threads import history_segments

    previous = max(0, first - 1)
    if first == 0:
        yield (0, room, None)
    for batch, native, turn in history_segments(home, room, after_batch=previous):
        if type(batch) is not int or batch <= previous or not native or not turn or native == room:
            raise ValueError("Malformed room turn registration.")
        if batch >= before_batch:
            break
        yield (batch, native, turn)
        previous = batch


def _ranges(path, thread, expected, notices, start=None):
    for record in sealed_ranges(path, thread, start_at=start, only_turn=expected,
                                notices=() if expected is not None else notices):
        turn = record.turn if expected is None else without_environment(record.turn)
        if not turn.items:
            raise ValueError("A registered native segment has no original inputs.")
        yield record, turn


def _calls(turn):
    return (i["call_id"] for i in turn.items if i.get("type") == "function_call")


def _index_file(db, home, batch, thread, expected, notices, sizer, image_tokens):
    path = _room_rollout(home, thread)
    stamp = _stamp(path)
    count = 0
    for record, turn in _ranges(path, thread, expected, notices):
        # Omit notice costs. This gives a lower bound, so we only ever
        # over-fetch. The selector will account for the notices themselves.
        tokens = sum(sizer.item_cost(_wire_item(i), image_tokens) for i in turn.model_items())
        db.execute("""INSERT INTO turns(native,batch,start,end,digest,tokens) VALUES(?,?,?,?,?,?)""",
                   (turn.key, batch, record.start, record.end, record.digest, tokens))
        db.executemany("INSERT INTO calls VALUES(?)", ((key,) for key in _calls(turn)))
        count += 1
    if (expected is not None and count != 1) or _stamp(path) != stamp:
        raise ValueError("Cannot seal an incomplete or changing native segment.")
    db.execute("INSERT INTO files VALUES(?,?,?,?,?)", (batch, thread, expected, stamp, count))


@contextmanager
def _index(home, room, before_batch, notices, image_tokens, bytes_per_token, *, incremental=False):
    if type(before_batch) is not int or before_batch <= 0:
        raise ValueError("A positive room batch cutoff is required.")
    if type(image_tokens) is not int or image_tokens <= 0:
        raise ValueError("A positive image allowance is required.")
    sizer = RollingSizer(bytes_per_token)
    filename = _path(home)
    filename.parent.mkdir(mode=0o700, exist_ok=True)
    with closing(sqlite3.connect(filename, timeout=15)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        _tables(db)
        profile = db.execute("SELECT room,images,rate FROM profile").fetchone()
        if profile and profile[0] != room:
            raise ValueError("Rolling index belongs to a different room.")
        # On startup check every binding. In a dispatch, resume at the
        # latest sealed entry and recheck the actual suffix before use.
        rebuild = profile != (room, image_tokens, bytes_per_token)
        order = "DESC LIMIT 1" if incremental and not rebuild else "ASC"
        prior = db.execute("SELECT batch,thread,expected FROM files ORDER BY batch " + order).fetchall()
        manifest = list(_manifest(home, room, before_batch, first=prior[0][0] if prior else 0))
        if prior != manifest[:len(prior)]:
            raise ValueError("Archived room segments are missing, changed or beyond this turn.")
        if prior:
            # Validate segment zero even when all its turns are off-window.
            root = db.execute("SELECT thread,stamp FROM files WHERE batch=0").fetchone()
            if not root or root != (room, _stamp(_room_rollout(home, room))):
                raise ValueError("The archived room log changed after indexing.")
        if rebuild:
            # Never apply costs computed under a different estimation policy.
            for table in ("turns", "files", "calls"):
                db.execute("DELETE FROM " + table)
            db.execute("INSERT OR REPLACE INTO profile VALUES(1,?,?,?)", (room, image_tokens, bytes_per_token))
            prior = []
        try:
            for batch, thread, expected in manifest[len(prior):]:
                _index_file(db, home, batch, thread, expected, notices, sizer, image_tokens)
        except sqlite3.IntegrityError:
            raise ValueError("Duplicate native thread, turn or tool call across archive segments.") from None
        yield db


def warm_index(codex_home, room, *, before_batch, notices=(), image_tokens=2048,
               bytes_per_token=DEFAULT_BYTES_PER_TOKEN):
    """Build the initial private index or append new sealed segments."""
    with _index(codex_home, room, before_batch, notices, image_tokens, bytes_per_token) as db:
        # Never let a restart silently accept a deleted or changed segment,
        # even if its contents lie outside today's window.
        for thread, stamp in db.execute("SELECT thread,stamp FROM files WHERE batch>0"):
            if _stamp(_room_rollout(codex_home, thread)) != stamp:
                raise ValueError("An archived native segment changed after indexing.")
        return db.execute("SELECT count(*) FROM turns").fetchone()[0]


def _check_call(db, call_id):
    if not call_id or db.execute("SELECT 1 FROM calls WHERE call=?", (call_id,)).fetchone():
        raise ValueError("Missing or previously used native tool call ID.")


def assert_new_call(codex_home, room, call_id):
    """Check ID uniqueness before a tool can act, after local admission."""
    uri = _path(codex_home).resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        if db.execute("SELECT room FROM profile").fetchone() != (room,):
            raise ValueError("Missing archive binding for this room.")
        _check_call(db, call_id)


def _suffix(db, window_tokens, refs, current):
    oldest = None
    for ref in refs:
        if not ref:
            continue
        native = ref.rsplit("/", 1)[0]
        if native == current.key:
            continue
        row = db.execute("SELECT seq FROM turns WHERE native=?", (native,)).fetchone()
        if not row:
            raise ValueError("The rolling cursor is absent from the archived history.")
        oldest = row[0] if oldest is None else min(row[0], oldest)
    # Rewind through at least one full model window and through any older
    # saved cursor. This preserves partial-turn openings, batched counts, and
    # exact eviction counts without retaining only a fragment of a tool group.
    rows, cost = [], 0
    for row in db.execute("SELECT seq,batch,native,start,end,digest,tokens FROM turns ORDER BY seq DESC"):
        rows.append(row)
        cost += row[-1]
        if cost >= window_tokens and (oldest is None or row[0] <= oldest):
            break
    return reversed(rows)


def indexed_prior(codex_home: Path, room: str, *, before_batch: int, notices: tuple, window_tokens: int,
                  previous_oldest: str | None, previous_newest: str | None, image_tokens: int,
                  bytes_per_token: float, current: RawTurn, last_scroll=None) -> tuple[RawTurn, ...]:
    """Read verified prior turns only, with sufficient padding for the selector."""
    if type(window_tokens) is not int or window_tokens <= 0:
        raise ValueError("A positive rolling window is required.")
    with _index(codex_home, room, before_batch, notices, image_tokens, bytes_per_token, incremental=True) as db:
        if db.execute("SELECT 1 FROM turns WHERE native=?", (current.key,)).fetchone():
            raise ValueError("Active turn repeats an archived native turn.")
        for call in _calls(current):
            _check_call(db, call)
        refs = (previous_oldest, previous_newest, (last_scroll or {}).get("from_ref"))
        groups = [(batch, list(rows)) for batch, rows
                  in groupby(_suffix(db, window_tokens, refs, current), key=lambda r: r[1])]
        if not groups:
            return ()
        manifest = _manifest(codex_home, room, before_batch, first=groups[0][0])
        result = []
        for (batch, indices), binding in zip(groups, manifest, strict=True):
            file = db.execute("SELECT thread,expected,stamp,count FROM files WHERE batch=?", (batch,)).fetchone()
            if file is None or (batch, file[0], file[1]) != binding:
                raise ValueError("The selected native segment differs from the room archive.")
            thread, expected, stamp, count = file
            path = _room_rollout(codex_home, thread)
            if _stamp(path) != stamp or (batch and len(indices) != count):
                raise ValueError("An archived native segment changed after indexing.")
            turns = _ranges(path, thread, expected, notices, start=indices[0][3])
            for row, (record, turn) in zip(indices, turns, strict=True):
                if (turn.key, record.start, record.end, record.digest) != row[2:6]:
                    raise ValueError("Archived turn does not match its indexed range.")
                result.append(turn)
        return tuple(result)
