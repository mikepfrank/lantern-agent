"""Operator controls and receipts for a finite history-embedding comparison."""

from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import math
import os
from pathlib import Path
import sqlite3
from statistics import median
from uuid import uuid4


MAX_DAYS = 7
MAX_QUERIES = 100


def _directory(state):
    return Path(state) / "history-shadow"


def _read_only(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)


def _campaign(db, campaign_id=None):
    db.row_factory = sqlite3.Row
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='campaigns'").fetchone():
        return None
    if campaign_id is None:
        row = db.execute("SELECT * FROM campaigns ORDER BY rowid DESC LIMIT 1").fetchone()
    else:
        row = db.execute("SELECT * FROM campaigns WHERE id=?", (campaign_id,)).fetchone()
    if row is None:
        return None
    campaign = dict(row)
    campaign["active"] = campaign["stopped_at"] is None and (
        datetime.now(timezone.utc) < datetime.fromisoformat(campaign["until"]))
    return campaign


def read_campaign(state, campaign_id=None):
    path = _directory(state) / "campaigns.sqlite"
    if not path.is_file():
        return None
    with closing(_read_only(path)) as db:
        return _campaign(db, campaign_id)


def active_campaign(state):
    """The worker can issue a comparison only for an explicitly opened window."""
    try:
        campaign = read_campaign(state)
        if campaign and campaign["active"]:
            return campaign
    except (OSError, sqlite3.Error, TypeError, ValueError):
        pass  # Missing or unreadable operator controls close admission.
    return None


def start_campaign(state, *, days=MAX_DAYS, max_queries=MAX_QUERIES):
    if type(days) is not int or not 1 <= days <= MAX_DAYS:
        raise ValueError(f"Choose a whole number of days from 1 to {MAX_DAYS}.")
    if type(max_queries) is not int or not 1 <= max_queries <= MAX_QUERIES:
        raise ValueError(f"Choose a query limit from 1 to {MAX_QUERIES}.")
    directory = _directory(state)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / "campaigns.sqlite"
    os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS campaigns (
            id TEXT PRIMARY KEY, started_at TEXT NOT NULL, until TEXT NOT NULL,
            max_queries INTEGER NOT NULL, stopped_at TEXT)""")
        current = _campaign(db)
        if current and current["active"]:
            return current
        now = datetime.now(timezone.utc)
        db.execute("INSERT INTO campaigns VALUES(?,?,?,?,NULL)", (
            str(uuid4()), now.isoformat(), (now + timedelta(days=days)).isoformat(), max_queries))
        return _campaign(db)


def stop_campaign(state):
    path = _directory(state) / "campaigns.sqlite"
    if not path.exists():
        return None
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        current = _campaign(db)
        if current and current["active"]:
            db.execute("UPDATE campaigns SET stopped_at=? WHERE id=?",
                       (datetime.now(timezone.utc).isoformat(), current["id"]))
        return _campaign(db)


def _latency(rows, key):
    times = sorted(r[key] for r in rows if r.get(key) is not None)
    return {"samples": len(times), "median": median(times) if times else None,
            "p95": times[math.ceil(len(times) * .95) - 1] if times else None}


def _comparison_rows(state, campaign):
    path = _directory(state) / "metrics.sqlite"
    if campaign is None or not path.is_file():
        return [], {}
    with closing(_read_only(path)) as db:
        db.execute("BEGIN")
        tables = {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "comparisons" not in tables:
            return [], {}
        rows = [{**json.loads(details), "id": row_id, "queued_at": when, "status": status}
                for row_id, when, status, details in db.execute("""SELECT id,queued_at,status,details
                    FROM comparisons WHERE pilot=? ORDER BY queued_at,id""", (campaign["id"],))]
        skipped = dict(db.execute("SELECT status,count FROM skipped_comparisons WHERE pilot=?", (campaign["id"],))) \
            if "skipped_comparisons" in tables else {}
        return rows, skipped


def _sum_usage(receipts):
    usage = {key: sum(u.get(key, 0) for u in receipts)
             for key in ("calls", "failed_calls", "unknown_cost_calls", "input_tokens")}
    usage["estimated_cost_usd"] = format(sum((Decimal(str(u["estimated_cost_usd"])) for u in receipts
                                              if u.get("estimated_cost_usd") is not None), Decimal(0)), "f")
    return usage


def pilot_report(state, *, campaign_id=None, results=False):
    campaign = read_campaign(state, campaign_id)
    if campaign_id is not None and campaign is None:
        raise ValueError("Unknown history pilot campaign ID.")
    rows, skipped = _comparison_rows(state, campaign)
    counts = Counter(r["status"] for r in rows)
    counts.update(skipped)
    complete = [r for r in rows if r["status"] == "complete"]
    admitted = sum(bool(r.get("admitted")) for r in rows)
    pairs = [r for r in complete if r.get("top1_agrees") is not None]
    fractions = [r["overlap_fraction"] for r in complete if r.get("overlap_fraction") is not None]
    receipts = [r["usage"] for r in rows if r.get("usage")]
    usage = _sum_usage(receipts)
    usage["unsettled_calls"] = sum(bool(r.get("pending_call")) for r in rows)
    usage["query_only_subset"] = _sum_usage([r["query_usage"] for r in rows if r.get("query_usage")])
    usage["usd_per_million_input_tokens"] = sorted({str(u["usd_per_million_input_tokens"]) for u in receipts
                                                    if u.get("usd_per_million_input_tokens") is not None})
    usage["basis"] = "Provider-reported embedding input tokens priced at the recorded rate. Unreceipted usage can add cost."
    if campaign is None:
        collection = "off"
    elif campaign["stopped_at"]:
        collection = "stopped"
    elif not campaign["active"]:
        collection = "expired"
    elif admitted >= campaign["max_queries"]:
        collection = "sample_limit_reached"
    else:
        collection = "window_open"
    report = {
        "collection": collection, "campaign": campaign,
        "observations": counts.total(), "skips_without_detail": skipped, "admitted": admitted,
        "status_counts": dict(counts), "failure_codes": dict(Counter(
            r.get("failure_code") or r["failure_stage"] for r in rows if r.get("failure_code") or r.get("failure_stage"))),
        "paired_rankings": len(complete), "paired_fraction_of_admitted": len(complete) / admitted if admitted else None,
        "top1_agreement": {"matching": sum(r["top1_agrees"] for r in pairs), "compared": len(pairs)},
        "top_k_overlap": {"mean_fraction": sum(fractions) / len(fractions) if fractions else None,
                          "compared": len(fractions)},
        "paired_latency_seconds": {name: _latency(complete, name + "_seconds")
                                   for name in ("local", "hosted", "hosted_query", "hosted_index", "queue")},
        "paired_wall_seconds_by_cache": {side: {
            "all_passages_cached": _latency([r for r in complete if r.get(side + "_new_vectors") == 0], side + "_seconds"),
            "with_new_passages": _latency([r for r in complete if r.get(side + "_new_vectors", 0) > 0], side + "_seconds"),
        } for side in ("local", "hosted")},
        "paired_queries_with_local_only_passages": sum(r.get("excluded_passages", 0) > 0 for r in complete),
        "hosted_usage": usage,
    }
    if results:
        report["results"] = rows
    return report
