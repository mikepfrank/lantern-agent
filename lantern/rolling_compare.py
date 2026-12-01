"""Compare named trial dispatches in independent usage ledgers without reading room history."""

from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3

from .budget import REQUEST_OUTCOMES, reported_usd, routing_receipt_sql
from .context_cost_report import _fraction, _summarize
from .routing import ROUTES, safe_provider
from .usage_report import _usd


def _steps(manifest, arms):
    with Path(manifest).open("rb") as source:
        raw = source.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError("The receipt manifest exceeds 1 MiB.")
    doc = json.loads(raw)
    if (not isinstance(doc, dict) or set(doc) - {"steps", "source", "trial_scope"} or not isinstance(doc.get("steps"), list)
            or ("source" in doc and doc["source"] not in ("offline_fixture", "openrouter"))):
        raise ValueError("Expected a JSON object containing a steps array.")
    scope = doc.get('trial_scope')
    if scope is not None and (not isinstance(scope, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', scope)):
        raise ValueError('Invalid trial scope.')
    steps = doc["steps"]
    if not 1 <= len(steps) <= 1000:
        raise ValueError("Supply 1 to 1000 named dispatch steps.")
    seen_steps = set()
    seen_ids = {arm: set() for arm in arms}
    for row in steps:
        if (not isinstance(row, dict) or set(row) - {'speaker'} != {"step", *arms} or
                ('speaker' in row and row['speaker'] not in arms)):
            raise ValueError("Each step needs a step ID and a receipt ID or null for every arm.")
        key = row["step"]
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", key) or key in seen_steps:
            raise ValueError("Supply a unique short identifier for each dispatch step.")
        seen_steps.add(key)
        for arm, seen in seen_ids.items():
            receipt = row[arm]
            if receipt is None:
                continue
            if not isinstance(receipt, str) or not re.fullmatch(r"[0-9a-f]{32}", receipt) or receipt in seen:
                raise ValueError("Each admission ID must be 32 lowercase hex digits and occur once in its arm.")
            seen.add(receipt)
    return steps, doc.get("source", "operator_supplied"), scope


def _receipts(path, ids):
    # One read transaction per ledger; include only explicitly referenced IDs.
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "request_details" in tables:
            fields, joins = routing_receipt_sql(db, tables, only={"mode", "route", "provider", "reported_cost_usd",
                "request_outcome", "first_token_ms", "request_kind", "output_budget_tokens", "trial_carrier_usage",
                "prepared_input_tokens_estimate", "estimated_text_bytes_per_token", "estimated_opaque_bytes_per_token"})
            query = f"""SELECT r.actual AS cost, d.status, d.input_tokens, d.cache_reads {fields}
                        FROM requests r LEFT JOIN request_details d ON d.id=r.id {joins} WHERE r.id=?"""
        else:
            query = "SELECT actual AS cost, NULL AS status, NULL AS input_tokens, NULL AS cache_reads FROM requests WHERE id=?"
        records = {}
        for key in ids:
            row = db.execute(query, (key,)).fetchone()
            if row is not None:
                data = dict(row)
                data["reported_cost_usd"] = reported_usd(data.get("reported_cost_usd"))
                data["provider"] = safe_provider(data.get("provider"))
                data["route"] = data.get("route") if data.get("route") in ROUTES else None
                if data.get("request_outcome") not in REQUEST_OUTCOMES:
                    data["request_outcome"] = None
                records[key] = data
        return records


def _metrics(rows, expected):
    stats = _summarize(rows)
    settled = stats["settled_calls"]
    usable = sum(r["status"] == "completed" and r["request_outcome"] == "usable" for r in rows)
    return {"expected_dispatches": expected, "verified_receipts": len(rows), "completed_usable": usable,
            "completion_coverage": _fraction(usable, expected), "outcomes": stats["request_outcomes"],
            "priced_receipts": settled, "known_spend_usd": stats["settled_qwen_usd"] if settled else None,
            "total_spend_usd": stats["settled_qwen_usd"] if settled and settled == expected else None,
            "api_reported_usd": stats["api_reported_usd"], "api_charge_samples": stats["api_charge_samples"],
            "cache_samples": stats["cache_samples"], "cache_read_tokens": stats["paired_cache_read_tokens"],
            "paired_input_tokens": stats["paired_input_tokens"], "cache_fraction": stats["token_weighted_cache_fraction"],
            "ttft_samples": stats["ttft_samples"], "median_ttft_ms": stats["median_ttft_ms"]}


def _checkpoint_receipts(path, scope):
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        fields = {r[1] for r in db.execute('PRAGMA table_info(request_context)')}
        if not {'trial_mode', 'trial_scope', 'request_kind'} <= fields:
            return []
        ids = [r[0] for r in db.execute("""SELECT request_id FROM request_context WHERE trial_scope=? AND
                        trial_mode='parallel' AND request_kind IN ('tool_free','native_compaction')""", (scope,))]
    return list(_receipts(path, ids).values())


def compare_trial_receipts(manifest, ledgers, *, room_ledger=None):
    """Match refs by manifest step, never by timestamps, turn numbers or receipt order."""
    if "compaction" not in ledgers or len(ledgers) < 2 or set(ledgers) - {"compaction", "max_fit", "batched"}:
        raise ValueError("Supply the compaction ledger and at least one named rolling arm.")
    paths = {arm: Path(p).resolve(strict=True) for arm, p in ledgers.items()}
    if len({(s.st_dev, s.st_ino) for s in (p.stat() for p in paths.values())}) != len(paths):
        raise ValueError("Each comparison arm needs a distinct usage ledger.")
    steps, source, scope = _steps(manifest, paths)
    room_path = Path(room_ledger).resolve(strict=True) if room_ledger is not None else None
    if any(s.get('speaker', 'compaction') != 'compaction' for s in steps) and room_path is None:
        raise ValueError('Provide --room-ledger for a comparison with a rolling policy answering in the room.')
    if room_path is not None and any(room_path.samefile(path) for path in paths.values()):
        raise ValueError('The room ledger must be distinct from all the private policy ledgers.')
    def location(step, arm):
        return room_path if room_path is not None and arm == step.get('speaker') else paths[arm]

    ids = {}
    for row in steps:
        for arm in paths:
            if row[arm]:
                ids.setdefault(location(row, arm), []).append(row[arm])
    records = {path: _receipts(path, values) for path, values in ids.items()}
    valid = {arm: [] for arm in paths}
    paired = {arm: [] for arm in paths}
    comparisons = []
    for s in steps:
        receipts = {}
        group = {}
        for arm in paths:
            key = s[arm]
            row = records.get(location(s, arm), {}).get(key)
            if row is None:
                receipts[arm] = {"id": key, "link": "missing_receipt" if key else "unmapped"}
                continue
            mode = row.get("mode")
            if mode == arm:
                link = "verified"
                group[arm] = row
                valid[arm].append(row)
            else:
                link = "mode_mismatch" if mode else "unknown_mode"
            receipts[arm] = {"id": key, "link": link, "mode": mode, "status": row["status"],
                             "outcome": row["request_outcome"], "route": row["route"], "provider": row["provider"],
                             "kind": row.get("request_kind"), "output_reserve": row.get("output_budget_tokens"),
                             "prepared_input_tokens_estimate": row.get("prepared_input_tokens_estimate"),
                             "estimated_text_bytes_per_token": row.get("estimated_text_bytes_per_token"),
                             "estimated_opaque_bytes_per_token": row.get("estimated_opaque_bytes_per_token"),
                             "settled_usd": _usd(row["cost"]) if row["cost"] is not None else None,
                             "input_tokens": row["input_tokens"], "cache_read_tokens": row["cache_reads"],
                             "ttft_ms": row.get("first_token_ms")}
        complete = len(group) == len(paths)
        if complete:
            for arm, row in group.items():
                paired[arm].append(row)
        speaker = s.get("speaker")
        cadence = group.get(speaker, {}).get("trial_carrier_usage")
        comparisons.append({"step": s["step"], "speaker": speaker, "arms": receipts, "all_modes_verified": complete,
                            "native_checkpoint_usage": cadence if cadence in ('measured', 'unavailable') else None})
        for field in ("route", "provider", "kind", "output_reserve"):
            values = {receipt.get(field) for receipt in receipts.values()}
            comparisons[-1]["same_" + field] = len(values) == 1 if complete and None not in values else None
    matched = sum(c["all_modes_verified"] for c in comparisons)
    checkpoint = None
    if scope is not None and room_path is not None:
        costs = []
        for path in (room_path, paths['compaction']):
            costs.extend(_checkpoint_receipts(path, scope))
        checkpoint = _metrics(costs, len(costs))
    return {"source": source,
            "spend_basis": ("Simulated zero-charge fixture receipts. These do not measure provider cost or cache use."
                            if source == "offline_fixture" else "Settled charges in the explicitly supplied ledgers."),
            "steps": comparisons, "matched_steps": matched,
            "route_agreement": _agreement(comparisons, "same_route"),
            "provider_agreement": _agreement(comparisons, "same_provider"),
            "links_by_arm": {arm: dict(Counter(c["arms"][arm]["link"] for c in comparisons)) for arm in paths},
            "all_manifest_steps": {arm: _metrics(rows, len(steps)) for arm, rows in valid.items()},
            "matched_manifest_steps": {arm: _metrics(rows, matched) for arm, rows in paired.items()},
            "parallel_compaction_summary_calls_in_scope": checkpoint,
            "scope": "Explicitly linked admissions only. A usable reply or tool call is a completed dispatch. "
                     "Failed attempts contribute their settled charges. Unpriced or unverified steps leave the total unknown. "
                     "Pairing establishes the operator's mapping; task accuracy and unlisted retries require separate checks."}


def _agreement(comparisons, key):
    measured = [row[key] for row in comparisons if row[key] is not None]
    return {"known_steps": len(measured), "agreeing_steps": sum(measured)}
