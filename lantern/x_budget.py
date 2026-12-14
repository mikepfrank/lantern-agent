"""UTC spending estimates and private continuation handles for X reads."""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
from decimal import Decimal
import os
from pathlib import Path
import re
import secrets
import sqlite3


# X list rates, in thousandths of a dollar per resource returned.
POST_MILLS = 5
USER_MILLS = 10
CURSOR_SECONDS = 3600
MAX_CURSORS = 128


class XBudgetError(ValueError):
    """A usage or continuation error safe to report in the room."""


def _usd(mills):
    return str(Decimal(mills).scaleb(-3))


class XBudget:
    def __init__(self, state: Path, daily_usd: Decimal, *, clock=None):
        if not isinstance(daily_usd, Decimal) or not daily_usd.is_finite() or daily_usd < 0:
            raise XBudgetError("Configure a finite, nonnegative daily X allowance in USD.")
        self.limit = daily_usd
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        directory = Path(state) / "x-browsing"
        self.path = directory / "usage.sqlite"
        try:
            directory.mkdir(parents=True, mode=0o700, exist_ok=True)
            os.close(os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600))
        except OSError as exc:
            raise XBudgetError("The private X usage ledger is unavailable.") from exc
        with self._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS reads (
                    id TEXT PRIMARY KEY, day TEXT NOT NULL, reserved INTEGER NOT NULL,
                    estimate INTEGER, posts INTEGER, users INTEGER);
                CREATE INDEX IF NOT EXISTS reads_by_day ON reads(day);
                CREATE TABLE IF NOT EXISTS continuations (
                    id TEXT PRIMARY KEY, thread TEXT NOT NULL, expires INTEGER NOT NULL,
                    query TEXT NOT NULL, relation TEXT NOT NULL, anchor TEXT NOT NULL,
                    next_token TEXT NOT NULL, end_time TEXT NOT NULL);
            """)

    @contextmanager
    def _db(self, *, write=False):
        try:
            with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
                db.row_factory = sqlite3.Row
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        except sqlite3.Error as exc:
            raise XBudgetError("The private X usage ledger is unavailable. Try again later.") from exc

    @staticmethod
    def _totals(db, day):
        return db.execute("""SELECT COALESCE(SUM(estimate),0),
                             COALESCE(SUM(CASE WHEN estimate IS NULL THEN reserved ELSE 0 END),0)
                             FROM reads WHERE day=?""", (day,)).fetchone()

    def status(self):
        day = self.clock().astimezone(timezone.utc).date().isoformat()
        with self._db() as db:
            estimated, held = self._totals(db, day)
        available = max(Decimal(0), self.limit - Decimal(estimated + held).scaleb(-3))
        return {"day_utc": day, "limit_usd": str(self.limit), "estimated_usd": _usd(estimated),
                "held_usd": _usd(held), "available_usd": str(available)}

    def reserve(self, max_posts: int, *, lookup_user=False) -> str:
        """Cover every result, expanded author and any initial username lookup."""
        if type(max_posts) is not int or not 1 <= max_posts <= 100:
            raise XBudgetError("Invalid maximum number of X resources for this request.")
        cost = (POST_MILLS + USER_MILLS) * max_posts
        if lookup_user:
            cost += USER_MILLS
        with self._db(write=True) as db:
            now = self.clock().astimezone(timezone.utc)
            day = now.date().isoformat()
            used = sum(self._totals(db, day))
            if Decimal(used + cost).scaleb(-3) > self.limit:
                available = max(Decimal(0), self.limit - Decimal(used).scaleb(-3))
                raise XBudgetError(f"This X read needs a ${_usd(cost)} reservation. "
                                   f"The remaining X allowance for {day} UTC is ${available:f}.")
            ticket = secrets.token_hex(12)
            db.execute("INSERT INTO reads(id,day,reserved) VALUES(?,?,?)", (ticket, day, cost))
            db.execute("DELETE FROM continuations WHERE expires<=?", (int(now.timestamp()),))
        return ticket

    @staticmethod
    def _receipt(db, ticket):
        row = db.execute("SELECT * FROM reads WHERE id=?", (ticket,)).fetchone()
        if row is None:
            raise XBudgetError("Unknown X usage reservation.")
        cost = row["estimate"]
        return {"request_id": ticket, "day_utc": row["day"],
                "status": "unconfirmed" if cost is None else "estimated",
                "posts": row["posts"], "users": row["users"],
                "estimated_usd": None if cost is None else _usd(cost),
                "reserved_usd": _usd(row["reserved"]),
                "held_usd": _usd(row["reserved"] if cost is None else 0)}

    def hold(self, ticket: str) -> dict:
        """A failed or interrupted request keeps its pre-dispatch reservation."""
        with self._db() as db:
            return self._receipt(db, ticket)

    def settle(self, ticket: str, post_count: int, user_count: int) -> dict:
        """Count the raw resources returned, including any extra or repeated ones."""
        if any(type(count) is not int or not 0 <= count <= 1_000_000 for count in (post_count, user_count)):
            raise XBudgetError("Invalid X usage counts. The reservation remains in place.")
        cost = POST_MILLS * post_count + USER_MILLS * user_count
        with self._db(write=True) as db:
            db.execute("""UPDATE reads SET estimate=?,posts=?,users=?
                          WHERE id=? AND estimate IS NULL""", (cost, post_count, user_count, ticket))
            receipt = self._receipt(db, ticket)
            if (receipt["posts"], receipt["users"]) != (post_count, user_count):
                raise XBudgetError("Conflicting estimates for the same X usage reservation.")
            return receipt

    def save_cursor(self, thread: str, *, query: str, relation: str, anchor: str, next_token: str,
                    end_time: str = "") -> str:
        """Keep only the request coordinates needed to resume an already fetched page."""
        if (not isinstance(thread, str) or not 1 <= len(thread) <= 256
                or relation not in ("search", "replies", "quotes", "timeline")
                or not isinstance(query, str) or len(query) > 512
                or not isinstance(anchor, str) or (anchor and not re.fullmatch(r"[0-9]{1,19}", anchor))
                or not isinstance(next_token, str) or not 1 <= len(next_token) <= 2048
                or not next_token.isascii() or not next_token.isprintable()
                or not isinstance(end_time, str) or len(end_time) > 40):
            raise XBudgetError("X returned unusable pagination information.")
        handle = secrets.token_hex(8)
        with self._db(write=True) as db:
            now = int(self.clock().timestamp())
            db.execute("DELETE FROM continuations WHERE expires<=?", (now,))
            db.execute("""INSERT INTO continuations(id,thread,expires,query,relation,anchor,next_token,end_time)
                          VALUES(?,?,?,?,?,?,?,?)""",
                       (handle, thread, now + CURSOR_SECONDS, query, relation, anchor, next_token, end_time))
            db.execute("""DELETE FROM continuations WHERE rowid IN
                          (SELECT rowid FROM continuations ORDER BY rowid DESC LIMIT -1 OFFSET ?)""", (MAX_CURSORS,))
        return handle

    def resolve_cursor(self, thread: str, handle: str) -> dict:
        if isinstance(handle, str) and re.fullmatch(r"[0-9a-f]{16}", handle) and isinstance(thread, str):
            with self._db() as db:
                row = db.execute("""SELECT query,relation,anchor,next_token,end_time FROM continuations
                                    WHERE id=? AND thread=? AND expires>?""",
                                 (handle, thread, int(self.clock().timestamp()))).fetchone()
                if row is not None:
                    return dict(row)
        raise XBudgetError("This X page handle is unknown or expired in this room. Start a fresh browse.")
