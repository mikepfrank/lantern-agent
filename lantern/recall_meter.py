"""Separate, opt-in UTC budget for Large embedding and Luna relevance requests."""

from contextlib import contextmanager
from time import monotonic
import sqlite3
from threading import Lock

from .history_vectors import SemanticUnavailable
from . import recall_live_trial as trial


# Nanodollars per token, standard short-context prices.
_PRICES = {"embedding": (130, 0), "judge": (100, 500)}
_DAILY = 1_000_000_000
_lock = Lock()
_pending = 0


def idle():
    with _lock:
        return _pending == 0


def _open(db, thread, now):
    window = trial._window(db, thread) if db is not None else None
    if window and window.get("large") and trial._status(window, now) == "open":
        return window["id"]


def enabled(state, thread):
    try:
        with trial._ledger(state, thread) as db:
            return bool(_open(db, thread, trial.now()))
    except (ValueError, OSError, sqlite3.Error):
        raise SemanticUnavailable("Could not verify the hosted recall window.") from None


class _Usage:
    counts = None
    adjustment = 0

    def usage(self, inputs, outputs, *, reads=0, writes=0):
        if (type(inputs) is not int or inputs <= 0 or type(outputs) is not int or outputs < 0
                or type(reads) is not int or type(writes) is not int or min(reads, writes) < 0
                or reads + writes > inputs):
            raise SemanticUnavailable("Invalid recall usage.")
        self.adjustment = 25 * writes - 90 * reads
        self.counts = inputs, outputs


def _reserve(state, thread, purpose, kind, estimate, deadline):
    with trial._ledger(state, thread, write=True) as db:
        now = trial.now()
        window = _open(db, thread, now)
        if not window or deadline is not None and monotonic() >= deadline:
            raise SemanticUnavailable("The hosted recall trial or request is closed.")
        db.execute("""CREATE TABLE IF NOT EXISTS hosted_usage(
                    id INTEGER PRIMARY KEY, trial INTEGER, at TEXT, purpose TEXT, kind TEXT,
                    amount INTEGER NOT NULL, inputs INTEGER, outputs INTEGER, failed INTEGER)""")
        db.execute("CREATE INDEX IF NOT EXISTS hosted_usage_day ON hosted_usage(substr(at,1,10))")
        # Share the ceiling across restarts and even multiple windows on one day.
        spent, = db.execute("SELECT coalesce(sum(amount),0) FROM hosted_usage WHERE substr(at,1,10)=?",
                            (now[:10],)).fetchone()
        if spent + estimate > _DAILY:
            raise SemanticUnavailable("The UTC recall allowance cannot cover this request.")
        return db.execute("INSERT INTO hosted_usage(trial,at,purpose,kind,amount) VALUES(?,?,?,?,?)",
                          (window, now, purpose, kind, estimate)).lastrowid


@contextmanager
def spend(state, thread, purpose, kind, *, input_bytes, max_output, deadline=None):
    """Charge before dispatch. Unknown or interrupted calls retain their reservation."""
    global _pending
    if (purpose not in ("manual", "automatic", "index", "benchmark") or kind not in _PRICES
            or type(input_bytes) is not int or not 0 < input_bytes <= 300_000
            or type(max_output) is not int or not 0 <= max_output <= 2048):
        raise SemanticUnavailable("Invalid hosted recall request.")
    cost_in, cost_out = _PRICES[kind]
    # Upper bound plain UTF-8 input by bytes. Allow extra API/schema framing for Luna.
    if kind == "judge" and input_bytes > 128 * 1024:
        raise SemanticUnavailable("Invalid relevance packet size.")
    # Reserve at the higher cache-write rate, then settle the actual split.
    estimate = ((input_bytes + 4096) * 125 if kind == "judge" else input_bytes * cost_in) + max_output * cost_out
    with _lock:
        _pending += 1
    try:
        try:
            number = _reserve(state, thread, purpose, kind, estimate, deadline)
        except (ValueError, OSError, sqlite3.Error):
            raise SemanticUnavailable("Hosted recall is unavailable or its allowance is exhausted.") from None
        receipt = _Usage()
        failed = 1
        try:
            yield receipt
            failed = 0
        finally:
            inputs, outputs = receipt.counts or (None, None)
            amount = inputs * cost_in + outputs * cost_out + receipt.adjustment if inputs else estimate
            with trial._ledger(state, thread, write=True) as db:
                db.execute("UPDATE hosted_usage SET amount=?,inputs=?,outputs=?,failed=? WHERE id=?",
                           (amount, inputs, outputs, failed, number))
    finally:
        with _lock:
            _pending -= 1


def report(db, window):
    result = {"daily_limit_usd": _DAILY / 1e9, "days": []}
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='hosted_usage'").fetchone():
        result["days"] = [dict(r) for r in db.execute("""SELECT substr(at,1,10) utc, purpose, kind,
            count(*) calls, sum(coalesce(failed,0)) failed, sum(inputs IS NULL) unpriced,
            sum(coalesce(inputs,0)) input_tokens, sum(coalesce(outputs,0)) output_tokens,
            sum(amount)/1e9 charged_or_reserved_usd FROM hosted_usage WHERE trial=?
            GROUP BY utc,purpose,kind ORDER BY utc,purpose,kind""", (window["id"],))]
    return result
