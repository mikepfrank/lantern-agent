"""Explain a recorded selection without persisting query, post or passage text."""

import re
import sqlite3

from .recall_index import digest
from .recall_rank import _URL, _WORD, _fold


_CUES = {"subject", "paper", "symbol", "page", "post", "repo", "project", "path", "resource"}


def validated(trace):
    """Allow only bounded numbers, positional lists and fixed labels into a receipt."""
    if not isinstance(trace, dict):
        return {}
    data = {}
    for key in ("offset", "cue_offset", "cue_length", "query_terms", "shared_terms", "required_count",
                "result_ordinal", "rank", "pool"):
        value = trace.get(key)
        if type(value) is int and 0 <= value < 2**31:
            data[key] = value
    for key in ("indices", "required"):
        values = trace.get(key)
        if (isinstance(values, list) and len(values) <= 64
                and all(type(i) is int and 0 <= i < 8192 for i in values)):
            data[key] = values
    for key in ("score", "cosine"):
        value = trace.get(key)
        if type(value) in (int, float) and -1.00001 <= value <= 1.1:
            data[key] = value
    if isinstance(trace.get("cue_type"), str) and trace["cue_type"] in _CUES:
        data["cue_type"] = trace["cue_type"]
    for key in ("excerpt", "direct_key"):
        if trace.get(key) is True:
            data[key] = True
    return data


def match_details(row, event):
    # A preview can be much shorter than the passage whose words were scored.
    trace = dict(row.get("match", {}))
    if row.get("key") and row["kind"] in ("page", "account", "repository") and not trace:
        trace["cue_type"] = "resource"
    if not trace:
        return {}
    if "indices" in trace and row.get("anchor"):
        trace["excerpt"] = True
    trace.update(offset=row.get("offset"), score=row.get("score"), cosine=row.get("similarity"),
                 direct_key=row.get("direct_key"), result_ordinal=(event or {}).get("result_ordinal"))
    return validated(trace)


def _resolve(item, row, text):
    trace = validated(item["match"])
    if "rank" in trace:
        item["match_status"] = "source_verified"
        return
    details = {}
    # Excerpts may start inside a URL. Locate private parameters before slicing.
    hidden = {word for url in _URL.findall(text) for suffix in re.split("[?#]", url, 1)[1:]
              for word in _WORD.findall(_fold(suffix))}
    if "indices" in trace:
        if trace.get("excerpt"):
            start = item["preview_offset"] - row["offset"]
            if start < 0 or start + item["preview_length"] > len(text):
                return
            text = text[start:start + item["preview_length"]]
        tokens = ["[redacted]" if t in hidden else t for t in _WORD.findall(_fold(text))]
        positions = trace["indices"]
        required = trace.get("required", [])
        if any(i >= len(tokens) for i in positions + required):
            return
        details["matched_terms"] = [tokens[i] for i in positions]
        details["required_terms"] = [tokens[i] for i in required]
        if trace["shared_terms"] > len(positions) or trace["required_count"] > len(required):
            details["terms_truncated"] = True
    if trace.get("cue_type") in _CUES:
        if trace["cue_type"] == "resource":
            cue = row.get("key", "")
        else:
            # Path and project patterns operate on folded text. Subject spans are literal.
            body = _fold(text) if trace["cue_type"] in ("path", "project") else text
            start, size = trace["cue_offset"], trace["cue_length"]
            if start + size > len(body):
                return
            cue = body[start:start+size]
        if not cue:
            return
        # Query parameters can be private, even on a previously admitted URL.
        cue = re.split("[?#]", cue, 1)[0] if "://" in cue else cue
        details["matched_cue"] = "[redacted]" if hidden.intersection(_WORD.findall(_fold(cue))) else cue
    if details:
        item.update(details, match_status="verified")


def explain(state, thread, receipts):
    """Operator only. Re-open eligible historical evidence, without re-ranking."""
    from .history_records import history_records
    from .recall_sources import passages

    pending = {}
    for receipt in receipts:
        for item in receipt["items"]:
            if not isinstance(item.get("match"), dict) or not item["match"]:
                item["match_status"] = "unrecorded"
                continue
            item["match_status"] = "unavailable"
            pending.setdefault(item["ref"], []).append(item)
    if not pending:
        return
    try:
        with history_records(state, thread, snapshot=True) as (history, _):
            for row in passages(history, thread):
                for item in pending.get(row["ref"], ()):
                    # Later marking can relabel an unchanged final report chunk.
                    kind = item.get("kind")
                    if (row["turn"] != item.get("turn")
                            or not (row["kind"] == kind or kind == "report" and row.get("is_report_chunk"))
                            or row.get("offset") != item["match"].get("offset")):
                        continue
                    # Live selection strips untrusted page headings before ranking.
                    text = row["key"] if row["kind"] == "page" else row["text"]
                    if digest(text) == item.get("version"):
                        try:
                            _resolve(item, row, text)
                        except (KeyError, TypeError, ValueError):
                            continue  # Malformed optional metadata affects only this item.
    except (OSError, sqlite3.Error, ValueError, OverflowError):
        # Diagnostics cannot require a second copy of retired or missing evidence.
        return
