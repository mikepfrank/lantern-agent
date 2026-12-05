"""Run a bounded hosted comparison alongside local search in the private room."""

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import queue
import re
import sqlite3
import threading
import time
import uuid

from .history_hosted import HostedEmbedder
from .history_selection import MAX_PASSAGE
from .history_vectors import search_passages


MAX_PASSAGES = 2048
_MAX_SKIPPED_DETAILS = 100
_jobs = queue.Queue(maxsize=2)
_lock = threading.Lock()
_worker = None
_owner = uuid.uuid4().hex
_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Ticket:
    state: Path
    pilot: str
    id: str


def open_metrics(state):
    directory = Path(state) / "history-shadow"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(directory / "metrics.sqlite", timeout=1)
    try:
        db.execute("""CREATE TABLE IF NOT EXISTS comparisons(
            id TEXT PRIMARY KEY, pilot TEXT NOT NULL, owner TEXT NOT NULL,
            queued_at TEXT NOT NULL, status TEXT NOT NULL, admitted INTEGER NOT NULL,
            details TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS skipped_comparisons(
            pilot TEXT, status TEXT, count INTEGER NOT NULL, PRIMARY KEY(pilot,status)) WITHOUT ROWID""")
        return db
    except Exception:
        db.close()
        raise


def _campaign(state):
    if os.environ.get("LANTERN_HISTORY_SHADOW") != "1":
        return None
    from .history_pilot import active_campaign
    return active_campaign(state)


def _ranks(matches):
    return [{k: row[k] for k in ("ref", "offset", "length", "source") if k in row}
            for row in matches]


def _agreement(local, hosted):
    def span(row):
        return (row["ref"], row["offset"], row["length"])

    refs = [span(row) for row in local]
    others = [span(row) for row in hosted]
    overlap = len(set(refs) & set(others))
    size = max(len(refs), len(others))
    return {"overlap_count": overlap, "overlap_fraction": overlap / size if size else None,
            "top1_agrees": refs[0] == others[0] if refs and others else None}


def _record(ticket, **change):
    # Merge concurrent receipts under a short write lock, released before provider I/O.
    with closing(open_metrics(ticket.state)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        status, serialized = db.execute("SELECT status,details FROM comparisons WHERE id=?",
                                        (ticket.id,)).fetchone()
        details = json.loads(serialized)
        details.update(change)
        hosted = details.get("hosted_status")
        if hosted == "complete":
            if details.get("local_status") == "complete":
                details.update(_agreement(details["local_ranks"], details["hosted_ranks"]))
                status = "complete"
            else:
                status = "local_failed" if details.get("local_status") == "failed" else "hosted_ready"
        elif hosted:
            status = hosted
        db.execute("UPDATE comparisons SET status=?,details=? WHERE id=?",
                   (status, json.dumps(details), ticket.id))


def shareable_passage(passage):
    """Exclude native archive and PDF tool calls/results even if a curated mark points there."""
    return not (passage["source"] in ("call", "result") and
                passage.get("tool") in ("read_heritage", "view_pdf_page"))


def _eligibility(query, passages):
    if not passages:
        return "no_candidates"
    if len(passages) > MAX_PASSAGES or not 1 <= len(query) <= 512:
        return "oversize"
    for passage in passages:
        if not 1 <= len(passage["text"]) <= MAX_PASSAGE:
            return "oversize"
    return "queued"


def start_comparison(state, thread, query, passages, limit, *, original_candidate_count=None, call_id=None):
    """Start before local inference. The queue is volatile; only non-text receipts survive a restart."""
    global _worker
    try:
        state = Path(state)
        pilot = _campaign(state)
        if not pilot:
            return None
        ticket = _Ticket(state, pilot["id"], uuid.uuid4().hex)
        original = len(passages) if original_candidate_count is None else original_candidate_count
        passages = [passage for passage in passages if shareable_passage(passage)]
        status = _eligibility(query, passages)
        with _lock:
            if status == "queued" and _jobs.full():
                status = "queue_full"
            admitted = status == "queued"
            with closing(open_metrics(state)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                # The private room has one live chat worker. No text from a prior process can be replayed.
                db.execute("""UPDATE comparisons SET status='interrupted' WHERE owner<>?
                           AND status IN ('queued','running','hosted_ready')""", (_owner,))
                accepted, total = db.execute("SELECT COALESCE(SUM(admitted),0),COUNT(*) FROM comparisons "
                                             "WHERE pilot=?", (ticket.pilot,)).fetchone()
                if accepted >= pilot["max_queries"]:
                    return None
                if not admitted and total - accepted >= _MAX_SKIPPED_DETAILS:
                    db.execute("""INSERT INTO skipped_comparisons VALUES(?,?,1) ON CONFLICT(pilot,status)
                               DO UPDATE SET count=count+1""", (ticket.pilot, status))
                    return None
                details = {"admitted": admitted, "candidate_passages": len(passages),
                           "excluded_passages": original - len(passages), "limit": limit}
                if isinstance(call_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", call_id):
                    details["call_id"] = call_id
                db.execute("INSERT INTO comparisons(id,pilot,owner,queued_at,status,admitted,details) "
                           "VALUES(?,?,?,?,?,?,?)", (ticket.id, ticket.pilot, _owner,
                           datetime.now(timezone.utc).isoformat(), status, admitted, json.dumps(details)))
            if admitted:
                if _worker is None or not _worker.is_alive():
                    _worker = threading.Thread(target=_consume, daemon=True, name="history-shadow")
                    _worker.start()
                _jobs.put_nowait((ticket, thread, query, passages, limit, time.monotonic()))
            return ticket
    except Exception:
        _log.warning("Could not start the hosted history comparison.")
        return None


def finish_comparison(ticket, local_result, local_elapsed_seconds):
    """Publish local timing and ranks without joining the hosted operation."""
    if ticket is None:
        return
    try:
        data = {"local_seconds": local_elapsed_seconds, "local_status": "failed"}
        if local_result is not None:
            semantic = local_result["semantic"]
            data.update(local_status="complete", local_model=semantic["model"],
                        local_ranks=_ranks(local_result["matches"]), local_new_vectors=semantic["new_vectors"])
        _record(ticket, **data)
    except Exception:
        _log.warning("Could not record the local side of a hosted history comparison.")


class _TimedEncoder:
    """The common ranking path always encodes the query first, then just uncached documents."""

    def __init__(self, ticket, provider):
        self.ticket = ticket
        self.provider = provider
        self.identity = provider.identity
        self.query_seconds = self.index_seconds = 0.0
        self.is_query = True
        self.stopped = False

    def encode(self, texts):
        pilot = _campaign(self.ticket.state)
        if not pilot or pilot["id"] != self.ticket.pilot:
            self.stopped = True
            raise ValueError("The comparison campaign has ended.")
        # search_passages passes at most 16 texts, the hosted provider's HTTP batch size.
        # A process exit between these writes leaves exactly one potentially unreceipted call.
        _record(self.ticket, pending_call=True)
        started = time.monotonic()
        try:
            return self.provider.encode(texts)
        finally:
            seconds = time.monotonic() - started
            usage = self.provider.usage()
            measurement = {}
            if self.is_query:
                self.query_seconds = seconds
                self.is_query = False
                measurement["query_usage"] = usage
            else:
                self.index_seconds += seconds
            _record(self.ticket, pending_call=False, usage=usage, hosted_query_seconds=self.query_seconds,
                    hosted_index_seconds=self.index_seconds, **measurement)


def _compare(ticket, thread, query, passages, limit, queued):
    started = time.monotonic()
    data = {"hosted_status": "running", "queue_seconds": started - queued,
            "hosted_model": HostedEmbedder.identity}
    _record(ticket, **data)
    encoder = None
    try:
        pilot = _campaign(ticket.state)
        if not pilot or pilot["id"] != ticket.pilot:
            data["hosted_status"] = "stopped"
            return
        encoder = _TimedEncoder(ticket, HostedEmbedder())
        result = search_passages(ticket.state / "history-shadow" / "vectors", thread, query,
                                 passages, limit, embedder=encoder)
        data.update(hosted_status="complete", hosted_new_vectors=result["semantic"]["new_vectors"],
                    hosted_ranks=_ranks(result["matches"]))
    except Exception:
        data["hosted_status"] = "stopped" if encoder and encoder.stopped else "failed"
        data["failure_stage"] = "embedding_or_retrieval" if encoder else "provider_configuration"
        # The adapter sets a controlled diagnostic code. Exception messages can contain private text.
        if encoder and (code := getattr(encoder.provider, "last_failure", None)):
            data["failure_code"] = code
    finally:
        data["hosted_seconds"] = time.monotonic() - started
        data["pending_call"] = False
        if encoder:
            data.update(hosted_query_seconds=encoder.query_seconds, hosted_index_seconds=encoder.index_seconds,
                        usage=encoder.provider.usage())
        _record(ticket, **data)


def _consume():
    global _worker
    while True:
        # Use the submission lock so work enqueued as this thread exits gets a consumer.
        with _lock:
            try:
                job = _jobs.get_nowait()
            except queue.Empty:
                _worker = None
                return
        try:
            _compare(*job)
        except Exception:
            _log.warning("Could not record a hosted history comparison.")
        finally:
            del job
            _jobs.task_done()


def is_idle():
    with _lock:
        return _worker is None and _jobs.empty()
