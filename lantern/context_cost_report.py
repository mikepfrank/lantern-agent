"""Operator-only accounting for context experiments, joined to Qwen admission IDs."""

from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from statistics import mean, median

from .budget import CONTEXT_FIELDS, TIMING_FIELDS, dispatch_utc
from .turn_metrics import room_turn_metrics
from .usage_report import _call_detail, _read_period, _request_reliability, _usd, _utc_day


def _fraction(part, total):
    return round(part / total, 6) if total else None


def _group_order(entry):
    """Sort missing cohort fields before known values, retaining numeric order."""
    key, _ = entry
    return tuple((field is not None, field) for field in key)


def _input_estimate_calibration(rows):
    pairs = []
    for row in rows:
        estimate = row.get("prepared_input_tokens_estimate")
        reported = row.get("input_tokens")
        if type(estimate) is int and estimate > 0 and type(reported) is int and reported >= 0:
            pairs.append((estimate, reported))
    estimated_tokens = sum(estimate for estimate, _ in pairs)
    reported_tokens = sum(reported for _, reported in pairs)
    shortfalls = [max(0, reported - estimate) for estimate, reported in pairs]
    return {
        "paired_requests": len(pairs), "unpaired_requests": len(rows) - len(pairs),
        "coverage": _fraction(len(pairs), len(rows)),
        "paired_estimated_tokens": estimated_tokens if pairs else None,
        "paired_reported_tokens": reported_tokens if pairs else None,
        "reported_to_estimated_ratio": _fraction(reported_tokens, estimated_tokens),
        "underestimated_requests": sum(gap > 0 for gap in shortfalls),
        "worst_underestimate_tokens": max(shortfalls, default=None),
    }


def _summarize(rows):
    measured_cache = [r for r in rows if r.get("cache_reads") is not None and r.get("input_tokens") is not None
                      and 0 <= r["cache_reads"] <= r["input_tokens"]]
    paired_input = sum(r["input_tokens"] for r in measured_cache)
    cached = sum(r["cache_reads"] for r in measured_cache)
    settled = [r["cost"] for r in rows if r["cost"] is not None]
    billed = [Decimal(r["reported_cost_usd"]) for r in rows if r.get("reported_cost_usd") is not None]
    first_tokens = [r["first_token_ms"] for r in rows if r.get("first_token_ms") is not None]
    history_items = [r["history_items"] for r in rows if r.get("history_items") is not None]
    estimates = [r["history_tokens_estimate"] for r in rows if r.get("history_tokens_estimate") is not None]
    changes = [r["oldest_changed"] for r in rows if r.get("oldest_changed") is not None]
    switches = [r["provider_switched"] for r in rows if r.get("provider_switched") is not None]
    return {
        "admitted_requests": len(rows), "context_samples": sum(r.get("mode") is not None for r in rows),
        "input_estimate_calibration": _input_estimate_calibration(rows),
        **_request_reliability(rows),
        "cache_samples": len(measured_cache), "cache_coverage": _fraction(len(measured_cache), len(rows)),
        "paired_input_tokens": paired_input if measured_cache else None,
        "paired_cache_read_tokens": cached if measured_cache else None,
        "token_weighted_cache_fraction": _fraction(cached, paired_input),
        "settled_calls": len(settled), "settlement_coverage": _fraction(len(settled), len(rows)),
        "settled_qwen_usd": _usd(sum(settled)), "unsettled_calls": len(rows) - len(settled),
        "api_charge_samples": len(billed), "api_reported_usd": str(sum(billed)) if billed else None,
        "ttft_samples": len(first_tokens), "mean_ttft_ms": round(mean(first_tokens), 2) if first_tokens else None,
        "median_ttft_ms": median(first_tokens) if first_tokens else None,
        "history_items_samples": len(history_items), "median_history_items": median(history_items) if history_items else None,
        "history_token_estimate_samples": len(estimates), "median_history_tokens_estimate": median(estimates) if estimates else None,
        "oldest_comparisons": len(changes), "oldest_changes": sum(changes),
        "provider_comparisons": len(switches), "provider_switches": sum(switches),
    }


def _compare_requests(rows):
    """Compare consecutive room admissions within this report, including intermediate calls."""
    previous = {}
    for row in rows:
        thread = row.get("thread_id")
        if not thread:
            continue
        prior = previous.get(thread)
        previous[thread] = row
        if prior is None:
            continue
        # A rollout may be upgraded mid-period, so skip boundary comparisons across modes.
        if all(row.get(field) == prior.get(field) for field in (
                "mode", "batch_size", "trial_scope", "trial_mode",
                "estimated_text_bytes_per_token", "estimated_opaque_bytes_per_token")):
            field = "oldest_ref" if row.get("mode") in ("max_fit", "batched") else "oldest_fingerprint"
            if row.get(field) and prior.get(field):
                row["oldest_changed"] = row[field] != prior[field]
        if row.get("provider") and prior.get("provider"):
            row["provider_switched"] = row["provider"] != prior["provider"]
        current_at, previous_at = dispatch_utc(row.get("dispatch_at")), dispatch_utc(prior.get("dispatch_at"))
        if current_at and previous_at:
            gap = datetime.fromisoformat(current_at) - datetime.fromisoformat(previous_at)
            if gap.total_seconds() >= 0:
                row["seconds_since_previous_dispatch"] = round(gap.total_seconds(), 3)


def _mark_first_tool_dispatches(rows):
    """Use response/dispatch times: an earlier admission can still be in flight."""
    events = []
    undated_threads = set()
    for row in rows:
        thread, kind = row.get("thread_id"), row.get("request_kind")
        if not thread or row.get("request_outcome") == "local" or row["status"] == "review_blocked":
            continue
        dispatch = dispatch_utc(row.get("dispatch_at"))
        if not dispatch or not kind:
            # Missing telemetry could hide a normal dispatch or a completed compaction.
            at = dispatch or dispatch_utc(row.get("at"))
            if at:
                events.append((datetime.fromisoformat(at), "unknown", thread, row))
            else:
                undated_threads.add(thread)
            continue
        start = datetime.fromisoformat(dispatch)
        if kind == "tool_enabled":
            events.append((start, "dispatch", thread, row))
        elif kind == "native_compaction" and row["status"] == "completed" and row.get("request_outcome") == "usable":
            end_ms = row.get("response_end_ms")
            if type(end_ms) is int and end_ms >= 0:
                try:
                    events.append((start + timedelta(milliseconds=end_ms), "completion", thread, row))
                    continue
                except OverflowError:
                    pass
            events.append((start, "unknown", thread, row))

    awaiting = {}
    # If timestamps coincide, treat a recorded completion as available to the dispatch.
    for _, event, thread, row in sorted(events, key=lambda entry: (entry[0], entry[1])):
        if thread in undated_threads:
            continue
        if event == "unknown":
            awaiting.pop(thread, None)
        elif event == "completion":
            awaiting[thread] = True
        else:
            row["first_tool_dispatch_after_usable_compaction"] = awaiting.get(thread)
            awaiting[thread] = False


def context_cost_report(state: Path, start_day: str, end_day: str, *, calls=False):
    """Count admissions on UTC days and separately account for whole turns by their finish date."""
    if _utc_day(start_day) > _utc_day(end_day):
        raise ValueError("The start day must be on or before the end day")
    fields = {"route", "provider", "dispatch_at", "reported_cost_usd", "request_outcome", *TIMING_FIELDS, *CONTEXT_FIELDS}
    rows = _read_period(state / "usage.sqlite", start_day, end_day, reviews=False, receipt_fields=fields)
    rows.sort(key=lambda r: (r.get("at") is None, r.get("at") or "", r["id"]))
    _compare_requests(rows)
    _mark_first_tool_dispatches(rows)
    groups, kinds, rolling, trials = defaultdict(list), defaultdict(list), defaultdict(list), defaultdict(list)
    for row in rows:
        groups[row.get("mode"), row.get("provider")].append(row)
        text_factor = row.get("estimated_text_bytes_per_token")
        opaque_factor = row.get("estimated_opaque_bytes_per_token")
        if row.get("trial_scope"):
            trials[row["trial_scope"], row["trial_mode"], row["mode"], row.get("provider"),
                   text_factor, opaque_factor].append(row)
        if row.get("request_kind"):
            kinds[row["request_kind"]].append(row)
        if row.get("mode") in ("max_fit", "batched"):
            evicted = row.get("evicted_items")
            phase = "initial" if evicted is None else ("scroll" if evicted else "steady")
            rolling[row["mode"], row["batch_size"], phase, text_factor, opaque_factor].append(row)
    report = {
        "start_day": start_day, "end_day": end_day, "requests": _summarize(rows),
        "requests_by_mode_and_provider": [{"mode": mode, "provider": provider, **_summarize(group)}
            for (mode, provider), group in sorted(groups.items(), key=_group_order)],
        "requests_by_observed_kind": {kind: _summarize(group) for kind, group in sorted(kinds.items())},
        "room_trial_requests": [
            {"scope": scope, "selection": selection, "speaker": speaker, "provider": provider,
             "estimated_text_bytes_per_token": text_factor, "estimated_opaque_bytes_per_token": opaque_factor,
             "native_clock_measured": sum(r.get("trial_carrier_usage") == "measured" for r in group),
             "native_clock_unavailable": sum(r.get("trial_carrier_usage") == "unavailable" for r in group),
             **_summarize(group)}
            for (scope, selection, speaker, provider, text_factor, opaque_factor), group in
            sorted(trials.items(), key=_group_order)],
        "rolling_requests_by_phase": [
            {"mode": mode, "batch_size": size, "phase": phase, "estimated_text_bytes_per_token": text_factor,
             "estimated_opaque_bytes_per_token": opaque_factor, **_summarize(group)}
            for (mode, size, phase, text_factor, opaque_factor), group in
            sorted(rolling.items(), key=_group_order)],
        "first_tool_dispatches_after_usable_compaction":
            _summarize([r for r in rows if r.get("first_tool_dispatch_after_usable_compaction")]),
        "room_turns": room_turn_metrics(state, start_day, end_day, context=True),
        "basis": (
            "Requests use UTC admission days across the Qwen ledger. Null mode indicates missing context telemetry. "
            "Cache fractions pool tokens only on requests with valid reported input and cache reads. "
            "Input estimate calibration pairs a positive full-request estimate with the provider's total "
            "input tokens on the same admission, including cached input. The ratio divides paired reported "
            "tokens by paired estimated tokens. The worst underestimate is the largest positive shortfall "
            "in tokens, zero if every paired estimate covered usage, or null if no pairs exist. "
            "Settled spend includes confirmed zero charges and is a lower bound while any charge is outstanding. "
            "TTFT includes the first generated delta on every request with observed timing. "
            "Opening comparisons use adjacent admissions with the same thread, mode, batch size, trial selection, "
            "text sizing and opaque reasoning sizing. Trial and rolling phase groups retain missing sizing factors as null. "
            "Room trial requests cover the visible policy. Separate hidden-arm ledgers join through the trial manifest. "
            "Rolling tracks the original event reference. Compaction uses a fingerprint of the first visible item. "
            "The post-compaction request sample starts at an observed usable, completed native compaction "
            "response and counts the first subsequent tool-enabled upstream dispatch in that thread and interval. "
            "Local review holds are skipped. A live room notice separately records when Codex installed a checkpoint. "
            "Room costs cover completed, failed, interrupted and budget-deferred turns by UTC finish date, "
            "including linked calls across midnight. Mixed-provider turns count once under mixed. Compactions are dated by occurrence. "
            "Only live notices link to specific turns. Cost groups cover the entire turn containing a compaction "
            "or the next finished turn, with the former taking precedence if both apply. "
            "Evidence accuracy is scored separately on the matched retrieval tasks."
        ),
    }
    if calls:
        report["calls"] = [{**_call_detail(r), **{key: r.get(key) for key in CONTEXT_FIELDS},
                            "oldest_changed": r.get("oldest_changed"), "provider_switched": r.get("provider_switched"),
                            "first_tool_dispatch_after_usable_compaction": r.get("first_tool_dispatch_after_usable_compaction"),
                            "seconds_since_previous_dispatch": r.get("seconds_since_previous_dispatch")} for r in rows]
    return report
