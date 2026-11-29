"""One bounded, independently metered Sonnet judgment on frozen host evidence."""

from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
import http.client
import json
import os
import re
import sqlite3
import time

from .budget import UNITS_PER_DOLLAR, units
from .sonnet import _contract, _payload, _unique_fields, _validate
from .review_vendors import HTTPRejection, MILLION, ReviewerVendors, SONNET_MODEL, VendorError, request_json, usage_cost


MODEL = SONNET_MODEL
PURPOSE = "shadow_review"
PILOT_CAP = Decimal("0.50")
DAILY_HEADROOM = Decimal("0.50")
MAX_CALLS = 20


def _reserve(ledger, request_id, held, deadline, thread_id, batch_id, tool, case_limit, pilot_limit):
    with closing(sqlite3.connect(ledger.path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        now = datetime.now(timezone.utc)
        if now >= deadline:
            return "expired"
        if db.execute("SELECT 1 FROM calls WHERE id=?", (request_id,)).fetchone():
            return "duplicate"
        count, pilot = db.execute("""SELECT COUNT(*),COALESCE(SUM(COALESCE(cost,reserved)),0)
            FROM calls WHERE purpose=?""", (PURPOSE,)).fetchone()
        if count >= case_limit:
            return "sample_limit"
        if pilot + held > units(pilot_limit):
            return "pilot_cap"
        day = now.date().isoformat()
        used, = db.execute("SELECT COALESCE(SUM(COALESCE(cost,reserved)),0) FROM calls WHERE day=?",
                           (day,)).fetchone()
        if used + held + units(DAILY_HEADROOM) > units(ledger._limit_for_day(db, day)):
            return "daily_headroom"
        db.execute("""INSERT INTO calls(id,at,day,vendor,purpose,reserved,status,thread_id,batch_id,tool)
                      VALUES(?,?,?,?,?,?,'pending',?,?,?)""",
                   (request_id, now.isoformat(), day, MODEL, PURPOSE, held, thread_id, batch_id, tool))
    return None


def _charge(usage):
    inputs, outputs, reads, writes, cost = usage_cost("sonnet", usage)
    return (inputs, outputs, reads, writes), units(cost)


def call_sonnet(state, *, request_id, sample, daily_limit, deadline, thread_id, batch_id, tool,
                case_limit=MAX_CALLS, pilot_limit=PILOT_CAP):
    """Called by the private pilot worker only. Never execute a review or contact the room."""
    if (not re.fullmatch(r"[0-9a-f]{32}", request_id) or deadline.tzinfo is None
            or deadline.utcoffset() is None):
        raise ValueError("Invalid shadow case identity or deadline")
    record = {"request_id": request_id, "status": "missing_key", "ms": None, "ledger_status": None,
              "cost_usd": None, "held_usd": "0"}
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return record
    contract = _contract(sample)
    payload = _payload(sample, contract)
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    if len(body) > 96 * 1024:
        return {**record, "status": "input_limit"}
    # One token per UTF-8 byte plus framework/grammar overhead. Even 1h cache
    # creation would fit the input rate, although no cache control is requested.
    held = units(((len(body) + 4096) * Decimal(6) + payload["max_tokens"] * Decimal(15)) / MILLION)
    ledger = ReviewerVendors(state, daily_limit)
    blocked = _reserve(ledger, request_id, held, deadline, thread_id, batch_id, tool, case_limit, pilot_limit)
    if blocked:
        return {**record, "status": blocked}
    start = time.monotonic()
    tokens = (None,) * 4
    charge, status = None, "ambiguous"
    try:
        response = request_json("sonnet", key, body)
        if response.get("model") != MODEL:
            record["status"] = "unexpected_model"
        else:
            tokens, charge = _charge(response["usage"])
            status = "metered"
            if response.get("stop_reason") != "end_turn":
                record["status"] = "incomplete_output"
            else:
                blocks = response["content"]
                if (not isinstance(blocks, list) or len(blocks) != 1 or blocks[0]["type"] != "text"
                        or not isinstance(blocks[0]["text"], str)):
                    raise ValueError("Unexpected response block")
                value = json.loads(blocks[0]["text"], object_pairs_hook=_unique_fields)
                verdict = _validate(value, contract)
                record.update(status="ok", verdict=verdict)
    except HTTPRejection as exc:
        status = record["status"] = f"http_{exc.status}"
        if exc.status in (400, 401, 403, 404, 413, 422, 429):
            charge = 0
    except (http.client.HTTPException, OSError):
        record["status"] = "transport_error"
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, VendorError):
        record["status"] = "invalid_output" if charge is not None else "invalid_response"
    finally:
        elapsed = round((time.monotonic() - start) * 1000)
        with closing(sqlite3.connect(ledger.path)) as db, db:
            db.execute("""UPDATE calls SET cost=?, input_tokens=?, output_tokens=?, cache_reads=?,
                cache_writes=?, ms=?, status=? WHERE id=?""", (charge, *tokens, elapsed, status, request_id))
        record.update(ms=elapsed, ledger_status=status,
                      cost_usd=str(Decimal(charge) / UNITS_PER_DOLLAR) if charge is not None else None,
                      held_usd="0" if charge is not None else str(Decimal(held) / UNITS_PER_DOLLAR))
    return record
