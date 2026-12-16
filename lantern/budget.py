"""Reserve before dispatch and settle against OpenRouter's reported USD cost."""

from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from pathlib import Path
import sqlite3
from uuid import uuid4

from .context_measurement import measure_context
from .room_context_boundary import record_boundary
from .rolling_window import StaleRollingCursor
from .routing import ROUTES, safe_provider


UNITS_PER_DOLLAR = 1_000_000_000
MODEL_CONTEXT_TOKENS = 1_024_000
HANDOFF_REMINDER_TOKENS = 180_000
DAILY_USD = Decimal("10")
TIMING_FIELDS = ("response_start_ms", "first_token_ms", "first_output_ms", "response_end_ms")
CONTEXT_FIELDS = ("mode", "batch_size", "native_context_window", "input_budget_tokens", "output_budget_tokens",
                  "history_items", "history_bytes", "history_tokens_estimate", "image_parts", "oldest_ref", "oldest_fingerprint",
                  "evicted_items", "request_kind", "newest_ref", "prepared_input_tokens_estimate",
                  "trial_scope", "trial_mode", "trial_carrier_usage", "estimated_text_bytes_per_token", "rolling_refill",
                  "estimated_opaque_bytes_per_token")
REQUEST_OUTCOMES = ("usable", "empty_output", "timeout", "interrupted", "failed", "incomplete", "local", "superseded")


def reported_usd(value):
    """Validate a serialized provider charge before showing it or summing samples."""
    if not isinstance(value, str) or len(value) > 80:
        return None
    try:
        amount = Decimal(value)
    except InvalidOperation:
        return None
    if amount.is_finite() and amount >= 0:
        return str(amount)


def dispatch_utc(value):
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is not None:
            return stamp.astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError):
        return None


def routing_receipt_sql(db, tables, prefix="", *, only=None):
    """Read the receipt fields that exist in this ledger version without upgrading it."""
    fields, joins = [], []
    for table, alias, names in (
        ("request_routes", "p", ("route",)),
        ("request_metrics", "m", ("dispatch_at", *TIMING_FIELDS, "provider", "reported_cost_usd", "request_outcome")),
        ("request_context", "x", CONTEXT_FIELDS if only is not None else ()),
    ):
        wanted = [name for name in names if only is None or name in only]
        if not wanted or prefix + table not in tables:
            continue
        columns = {r[1] for r in db.execute(f"PRAGMA {prefix}table_info({table})")}
        selected = [f"{alias}.{name}" for name in wanted if name in columns]
        if selected:
            fields.extend(selected)
            joins.append(f"LEFT JOIN {prefix}{table} {alias} ON {alias}.request_id=d.id")
    return "".join(", " + field for field in fields), " ".join(joins)


class BudgetUnavailable(ValueError):
    """The OpenRouter reservation would exceed the named UTC day's allowance."""

    def __init__(self, day: str):
        super().__init__("OpenRouter daily budget has insufficient unreserved funds")
        self.day = day


def units(amount: Decimal) -> int:
    if not amount.is_finite() or amount < 0:
        raise ValueError("Expected a finite, nonnegative cost")
    return int((amount * UNITS_PER_DOLLAR).to_integral_value(rounding=ROUND_CEILING))


class Budget:
    def __init__(self, path: Path, reservation_usd: Decimal, *, daily_usd: Decimal = DAILY_USD):
        if not daily_usd.is_finite() or not 0 <= daily_usd <= 1_000_000:
            raise ValueError("The daily Qwen allowance must be between 0 and 1000000 USD.")
        self.daily_usd = daily_usd
        self.path = path
        self.reservation = units(reservation_usd)
        if self.reservation <= 0:
            raise ValueError("A request needs a positive reservation")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS requests (
                id TEXT PRIMARY KEY, day TEXT NOT NULL, reserved INTEGER NOT NULL,
                actual INTEGER CHECK(actual >= 0))""")
            # Older releases and existing databases use the four-column ledger.
            # Keep their charges intact and leave unobserved historical detail unknown.
            db.execute("""CREATE TABLE IF NOT EXISTS request_details (
                id TEXT PRIMARY KEY REFERENCES requests(id), at TEXT NOT NULL, thread TEXT,
                batch_id INTEGER, trigger TEXT, status TEXT NOT NULL, input_tokens INTEGER,
                output_tokens INTEGER, cache_reads INTEGER, cache_writes INTEGER,
                reasoning_tokens INTEGER, ms INTEGER, charge_source TEXT)""")
            db.execute("CREATE INDEX IF NOT EXISTS details_by_thread ON request_details(thread)")
            db.execute("""CREATE TABLE IF NOT EXISTS request_routes (
                request_id TEXT PRIMARY KEY REFERENCES request_details(id), route TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS request_metrics (
                request_id TEXT PRIMARY KEY REFERENCES request_details(id), dispatch_at TEXT,
                response_start_ms INTEGER, first_token_ms INTEGER, first_output_ms INTEGER, response_end_ms INTEGER,
                provider TEXT, reported_cost_usd TEXT, request_outcome TEXT)""")
            columns = {r[1] for r in db.execute("PRAGMA table_info(request_metrics)")}
            if "first_token_ms" not in columns:
                db.execute("ALTER TABLE request_metrics ADD COLUMN first_token_ms INTEGER")
            if "request_outcome" not in columns:
                db.execute("ALTER TABLE request_metrics ADD COLUMN request_outcome TEXT")
            # Capture the context at admission, independent of whether the stream settles.
            # Older receipts have no measurement and remain absent from this table.
            db.execute("""CREATE TABLE IF NOT EXISTS request_context (
                request_id TEXT PRIMARY KEY REFERENCES request_details(id), mode TEXT NOT NULL,
                batch_size INTEGER, native_context_window INTEGER, input_budget_tokens INTEGER, output_budget_tokens INTEGER,
                history_items INTEGER, history_bytes INTEGER, history_tokens_estimate INTEGER,
                image_parts INTEGER, oldest_ref TEXT, oldest_fingerprint TEXT, evicted_items INTEGER, request_kind TEXT,
                newest_ref TEXT, prepared_input_tokens_estimate INTEGER)""")
            columns = {r[1] for r in db.execute("PRAGMA table_info(request_context)")}
            for key, kind in (("newest_ref", "TEXT"), ("prepared_input_tokens_estimate", "INTEGER"),
                              ("trial_scope", "TEXT"), ("trial_mode", "TEXT"), ("trial_carrier_usage", "TEXT"),
                              ("estimated_text_bytes_per_token", "REAL"), ("rolling_refill", "INTEGER"),
                              ("estimated_opaque_bytes_per_token", "REAL")):
                if key not in columns:
                    db.execute(f"ALTER TABLE request_context ADD COLUMN {key} {kind}")
            db.execute("""CREATE TABLE IF NOT EXISTS handoff_events (
                request_id TEXT PRIMARY KEY REFERENCES request_details(id), event TEXT NOT NULL)""")

    def handoff_reminder_due(self, thread: str | None) -> bool:
        """Use this thread's reported context sizes, even across UTC days and worker restarts."""
        if not thread:
            return False
        with closing(sqlite3.connect(self.path)) as db:
            # Admission order is stable even when a superseded stream settles late.
            rows = db.execute("""SELECT d.input_tokens + COALESCE(d.output_tokens, 0), h.event
                                 FROM request_details AS d
                                 LEFT JOIN handoff_events AS h ON h.request_id=d.id
                                 WHERE d.thread=? AND d.status IN ('completed','incomplete')
                                 ORDER BY d.rowid DESC""", (thread,))
            reached_threshold = False
            for tokens, event in rows:
                if event == "tool_free" or (tokens is not None and tokens < HANDOFF_REMINDER_TOKENS):
                    break
                if event == "reminded":
                    return False
                if tokens is not None:
                    reached_threshold = True
            return reached_threshold

    @staticmethod
    def _rolling_cursor(db, thread, mode, batch_size, trial_scope=None):
        row = db.execute("""SELECT c.oldest_ref, c.newest_ref FROM request_details d
                            JOIN request_context c ON c.request_id=d.id
                            WHERE d.thread=? AND c.mode=? AND c.batch_size=? AND c.trial_scope IS ?
                            ORDER BY d.rowid DESC LIMIT 1""",
                         (thread, mode, batch_size, trial_scope)).fetchone()
        return row if row else (None, None)

    @staticmethod
    def _attach_cursor(db, path):
        # The speaker uses the room ledger and observers use private ledgers.
        # Advance their shared rolling cursor atomically with the paid admission.
        path = Path(path)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        db.execute("ATTACH DATABASE ? AS trial", (str(path),))
        db.execute("""CREATE TABLE IF NOT EXISTS trial.cursors (
            scope TEXT, thread TEXT, policy TEXT, batch INTEGER, oldest TEXT, newest TEXT,
            PRIMARY KEY(scope, thread, policy, batch))""")
        db.execute("""CREATE TABLE IF NOT EXISTS trial.refills (
            scope TEXT, thread TEXT, policy TEXT, batch INTEGER, expected_oldest TEXT NOT NULL,
            expected_newest TEXT NOT NULL, receipt_id TEXT, PRIMARY KEY(scope, thread, policy, batch))""")

    @staticmethod
    def _shared_rolling_state(db, key):
        row = db.execute("""SELECT c.oldest,c.newest,r.scope IS NOT NULL AND r.receipt_id IS NULL
                            FROM trial.cursors c LEFT JOIN trial.refills r USING (scope,thread,policy,batch)
                            WHERE c.scope=? AND c.thread=? AND c.policy=? AND c.batch=?""", key).fetchone()
        return (row[0], row[1], bool(row[2])) if row else (None, None, False)

    def shared_rolling_state(self, thread, mode, batch_size, trial_scope, *, cursor_db):
        if not trial_scope:
            raise ValueError("Shared rolling cursors require a trial scope.")
        with closing(sqlite3.connect(self.path)) as db:
            self._attach_cursor(db, cursor_db)
            return self._shared_rolling_state(db, (trial_scope, thread, mode, batch_size))

    def latest_rolling_cursor(self, thread, mode, batch_size, trial_scope=None, *, cursor_db=None):
        if cursor_db is not None:
            return self.shared_rolling_state(thread, mode, batch_size, trial_scope, cursor_db=cursor_db)[:2]
        with closing(sqlite3.connect(self.path)) as db:
            return self._rolling_cursor(db, thread, mode, batch_size, trial_scope)

    def request_rolling_refill(self, thread, batch_size, trial_scope, *, cursor_db, expected_oldest, expected_newest):
        """Arm the next batched admission for this exact window, or acknowledge an earlier identical request."""
        if (not all(isinstance(v, str) and v for v in (thread, trial_scope, expected_oldest, expected_newest))
                or type(batch_size) is not int or not 1 <= batch_size <= 256):
            raise ValueError("A refill needs the trial scope, thread, batch size and both recorded cursor references.")
        key = (trial_scope, thread, "batched", batch_size)
        expected = (expected_oldest, expected_newest)
        with closing(sqlite3.connect(self.path)) as db, db:
            self._attach_cursor(db, cursor_db)
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute("""SELECT expected_oldest,expected_newest,receipt_id FROM trial.refills
                                  WHERE scope=? AND thread=? AND policy=? AND batch=?""", key).fetchone()
            if prior and prior[:2] == expected:
                return {"status": "applied" if prior[2] else "pending", "receipt_id": prior[2]}
            oldest, newest, pending = self._shared_rolling_state(db, key)
            if pending or (oldest, newest) != expected:
                raise StaleRollingCursor("The batched window changed before the refill request; inspect its current cursor.")
            db.execute("INSERT OR REPLACE INTO trial.refills VALUES (?,?,?,?,?,?,NULL)", (*key, *expected))
        return {"status": "armed", "receipt_id": None}

    def needs_carrier_check(self, thread):
        """A pinned rolling receipt measures its selected input, not the native resident history."""
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("""SELECT c.mode,c.trial_mode,c.trial_carrier_usage FROM request_details d
                JOIN request_context c ON c.request_id=d.id WHERE d.thread=?
                AND d.status='completed' ORDER BY d.rowid DESC LIMIT 1""", (thread,)).fetchone()
        return bool(row and row[0] in ("max_fit", "batched") and row[2] != "measured")

    def reserve(self, payload: dict, *, thread=None, batch_id=None, trigger=None, native_context_window=None,
                compaction_in_progress=False, rolling_context=None, trial_scope=None, trial_mode=None, cursor_db=None,
                room_path=None) -> str:
        # The worker supplies a batch ID for every admission from the managed room.
        # Measure the prepared request before taking the shared budget writer lock.
        if rolling_context is not None:
            if batch_id is None or not thread or rolling_context["mode"] not in ("max_fit", "batched"):
                raise ValueError("Rolling measurements require a trial mode and a bound room turn.")
            native_context_window = rolling_context["native_context_window"]
        context = (measure_context(payload, native_context_window=native_context_window,
                                   compaction_in_progress=compaction_in_progress)
                   if batch_id is not None else None)
        if context is not None:
            context.update(trial_scope=trial_scope, trial_mode=trial_mode)
        if rolling_context is not None:
            if context is None or context["request_kind"] != "tool_enabled":
                raise ValueError("Missing rolling request measurement.")
            for key in ("mode", "batch_size", "oldest_ref", "newest_ref", "evicted_items", "prepared_input_tokens_estimate"):
                context[key] = rolling_context[key]
            context["estimated_text_bytes_per_token"] = rolling_context.get("estimated_text_bytes_per_token")
            context["estimated_opaque_bytes_per_token"] = rolling_context.get("estimated_opaque_bytes_per_token")
            context["rolling_refill"] = int(rolling_context.get("refill", False))
        # Independent of token estimates: reserve for the model's full context
        # at the per-token price ceilings applied by the gateway.
        with closing(sqlite3.connect(self.path)) as db, db:
            shared_cursor = rolling_context is not None and cursor_db is not None
            if room_path is not None:
                db.execute("ATTACH DATABASE ? AS room_chat", (str(room_path),))
            if shared_cursor:
                if not trial_scope:
                    raise ValueError("Shared rolling cursors require a trial scope.")
                self._attach_cursor(db, cursor_db)
                key = (trial_scope, thread, context["mode"], context["batch_size"])
            db.execute("BEGIN IMMEDIATE")
            if rolling_context is not None:
                if shared_cursor:
                    oldest, newest, refill = self._shared_rolling_state(db, key)
                else:
                    oldest, newest = self._rolling_cursor(db, thread, context["mode"], context["batch_size"], trial_scope)
                    refill = False
                if ((oldest, newest) != (rolling_context["previous_oldest"], rolling_context["previous_newest"])
                        or rolling_context.get("refill", False) is not refill):
                    raise StaleRollingCursor("The trial cursor changed before admission; reload the last recorded window.")
                if shared_cursor:
                    db.execute("INSERT OR REPLACE INTO trial.cursors VALUES (?,?,?,?,?,?)",
                               (*key, context["oldest_ref"], context["newest_ref"]))
            now = datetime.now(timezone.utc)
            day = now.date().isoformat()
            used, = db.execute(
                "SELECT COALESCE(SUM(COALESCE(actual, reserved)), 0) FROM requests WHERE day=?",
                (day,),
            ).fetchone()
            if used + self.reservation > units(self.daily_usd):
                raise BudgetUnavailable(day)
            request_id = uuid4().hex
            if shared_cursor and refill:
                db.execute("""UPDATE trial.refills SET receipt_id=?
                              WHERE scope=? AND thread=? AND policy=? AND batch=?""", (request_id, *key))
            db.execute("INSERT INTO requests VALUES (?, ?, ?, NULL)", (request_id, day, self.reservation))
            db.execute("""INSERT INTO request_details(id,at,thread,batch_id,trigger,status)
                VALUES (?,?,?,?,?,'pending')""", (request_id, now.isoformat(), thread, batch_id, trigger))
            if context is not None:
                db.execute(f"INSERT INTO request_context (request_id, {', '.join(CONTEXT_FIELDS)}) "
                           f"VALUES (?, {', '.join('?' for _ in CONTEXT_FIELDS)})",
                           (request_id, *(context.get(name) for name in CONTEXT_FIELDS)))
            if room_path is not None:
                boundary = (rolling_context or {}).get("room_boundary") or {}
                record_boundary(db, thread=thread, turn=boundary.get("turn"), record=boundary.get("record"),
                                request_id=request_id)
            # An absent sort in the prepared preferences selects default routing.
            # An explicit null, an unrecognized value or missing preferences are unknown.
            provider = payload.get("provider")
            if isinstance(provider, dict):
                for route, sort in ROUTES.items():
                    if sort == provider.get("sort") and (sort is not None or "sort" not in provider):
                        db.execute("INSERT INTO request_routes VALUES (?,?)", (request_id, route))
                        break
        return request_id

    def settle(self, request_id: str, cost: Decimal) -> None:
        self.finish(request_id, cost, status="settled", evidence={}, ms=None, charge_source=None)

    def finish(self, request_id: str, cost: Decimal | None, *, status: str, evidence: dict,
               ms: int | None, charge_source: str | None) -> None:
        """Record observed usage with a confirmed cost, or keep the reservation if unknown."""
        actual = units(cost) if cost is not None else None
        counters = [evidence.get(key) for key in
                    ("input_tokens", "output_tokens", "cache_reads", "cache_writes", "reasoning_tokens")]
        with closing(sqlite3.connect(self.path)) as db, db:
            if actual is not None:
                row = db.execute("UPDATE requests SET actual=? WHERE id=? AND (actual IS NULL OR actual=?)",
                                 (actual, request_id, actual))
                if not row.rowcount:
                    raise ValueError("Unknown or conflicting OpenRouter settlement")
            # Only the first terminal observation owns the token counts and timing.
            # An explicit later settlement can independently resolve a retained hold.
            updated = db.execute("""UPDATE request_details SET status=?,input_tokens=?,output_tokens=?,cache_reads=?,
                cache_writes=?,reasoning_tokens=?,ms=?,charge_source=? WHERE id=? AND status='pending'""",
                       (status, *counters, ms, charge_source, request_id))
            # Explicit OpenRouter charges (including zero) retain the provider's precision.
            reported = str(cost) if cost is not None and charge_source == "openrouter" else None
            if updated.rowcount:
                carrier = evidence.get("trial_carrier_usage")
                if carrier in ("measured", "unavailable"):
                    db.execute("UPDATE request_context SET trial_carrier_usage=? WHERE request_id=?", (carrier, request_id))
                timings = [evidence.get(key) for key in TIMING_FIELDS]
                timings = [t if type(t) is int and 0 <= t < 2**63 else None for t in timings]
                outcome = evidence.get("request_outcome")
                observations = (dispatch_utc(evidence.get("dispatch_at")), *timings,
                                safe_provider(evidence.get("provider")), reported,
                                outcome if outcome in REQUEST_OUTCOMES else None)
                if any(v is not None for v in observations):
                    db.execute("""INSERT INTO request_metrics(request_id, dispatch_at, response_start_ms,
                                  first_token_ms, first_output_ms, response_end_ms, provider, reported_cost_usd,
                                  request_outcome) VALUES(?,?,?,?,?,?,?,?,?)""", (request_id, *observations))
            elif reported is not None:
                # A delayed provider receipt can price an interrupted request. Leave the
                # first terminal status, timing and token observations as they were.
                prior = db.execute("SELECT reported_cost_usd FROM request_metrics WHERE request_id=?",
                                   (request_id,)).fetchone()
                if prior and prior[0] is not None and Decimal(prior[0]) != cost:
                    # Different sub-nanodollar amounts can round to the same budget unit.
                    raise ValueError("Conflicting OpenRouter settlement")
                db.execute("UPDATE request_details SET charge_source='openrouter' WHERE id=? AND charge_source IS NULL",
                           (request_id,))
                db.execute("""INSERT INTO request_metrics(request_id, reported_cost_usd)
                              SELECT id, ? FROM request_details WHERE id=? AND charge_source='openrouter'
                              ON CONFLICT(request_id) DO UPDATE SET reported_cost_usd=excluded.reported_cost_usd
                              WHERE request_metrics.reported_cost_usd IS NULL""", (reported, request_id))
            event = evidence.get("handoff_event")
            superseded = evidence.get("steer_acknowledged") or evidence.get("client_disconnected")
            if updated.rowcount and status == "completed" and not superseded and event in ("reminded", "tool_free"):
                db.execute("INSERT INTO handoff_events(request_id,event) VALUES (?,?)", (request_id, event))

    def today(self, *, day: str | None = None) -> dict:
        day = day or datetime.now(timezone.utc).date().isoformat()
        with closing(sqlite3.connect(self.path)) as db:
            spent, held, count = db.execute("""
                SELECT COALESCE(SUM(actual), 0),
                       COALESCE(SUM(CASE WHEN actual IS NULL THEN reserved ELSE 0 END), 0),
                       COUNT(*) FROM requests WHERE day=?""", (day,)
            ).fetchone()
        return {"utc_day": day, "requests": count,
                "spent_usd": str(Decimal(spent) / UNITS_PER_DOLLAR),
                "reserved_usd": str(Decimal(held) / UNITS_PER_DOLLAR)}
