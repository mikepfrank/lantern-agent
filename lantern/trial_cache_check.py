"""Check cache reuse with invented text, separate policy markers and a pinned endpoint."""

from pathlib import Path
from uuid import uuid4

from .budget import Budget
from .rolling_shadow import _RESERVATION, _TOOL, _dispatch, _write, validate_trial_limits
from .rolling_trial import _Provider, _message
from .transport import OpenRouterGateway
from .trial_identity import POLICIES, TrialIdentity


# The short request measures an upper bound on shared template and tool tokens.
# Each first long request changes the opening marker. Revisits check that other
# arms' intervening requests did not evict previously warmed prefixes.
_ORDER = ((0, "template"), (0, "first"), (0, "repeat"), (1, "first"), (1, "repeat"),
          (0, "revisit"), (2, "first"), (2, "repeat"), (1, "revisit"))


def _assess(rows):
    if (len(rows) != len(_ORDER) or any(r.get("status") != "completed" or not r.get("provider")
            or type(r.get("input_tokens")) is not int or type(r.get("cache_reads")) is not int
            or not 0 <= r["cache_reads"] <= r["input_tokens"] for r in rows)
            or len({r["provider"] for r in rows}) != 1):
        return "inconclusive_missing_receipt_or_provider_change"
    floor = rows[0]["input_tokens"]
    if any(r["cache_reads"] > floor for r in rows[1:] if r["phase"] == "first"):
        return "reuse_beyond_shared_template"
    if any(r["cache_reads"] < 0.8 * r["input_tokens"] or r["cache_reads"] <= floor
           for r in rows if r["phase"] in ("repeat", "revisit")):
        return "inconclusive_weak_warm_control"
    return "consistent_with_separate_prefixes_in_this_run"


def run_cache_isolation_check(output_dir, *, endpoint, mode="offline", api_key=None,
                              max_requests=None, max_usd=None):
    """Measure actual billed reads only in explicitly enabled OpenRouter mode."""
    if not endpoint:
        raise ValueError("Pin an endpoint for the cache check.")
    scope = uuid4().hex
    identities = {p: TrialIdentity(scope, p, endpoint) for p in POLICIES}
    cap = validate_trial_limits(mode, len(_ORDER), max_requests, max_usd, api_key)
    dest = Path(output_dir)
    dest.mkdir(mode=0o700, exist_ok=False)
    ledgers = {p: Budget(dest / p / "usage.sqlite", _RESERVATION) for p in POLICIES}
    shift = int(scope[:4], 16) % len(POLICIES)
    order = POLICIES[shift:] + POLICIES[:shift]
    # Same synthetic document for every arm. The scope prevents prior runs
    # or an unrelated public prompt from warming this experiment's passage.
    intro = f"Calibration log {scope}. Answer each question with one word."
    passage = "\n".join(f"Reading {n:04d}. The synthetic sample weighed {n % 149 + 1} grams."
                        for n in range(512))
    rows = []
    report = {"source": "openrouter" if mode == "openrouter" else "offline_fixture",
              "scope": scope, "endpoint": endpoint, "schema": "synthetic trial_lookup",
              "admission_cap": cap, "planned_calls": len(_ORDER),
              "maximum_at_risk_usd": str(_RESERVATION * len(_ORDER)) if mode == "openrouter" else "0",
              "assessment": "incomplete", "measurements": rows}
    path = dest / "check.json"
    _write(path, report)
    fixture = _Provider()
    fixture.output = _message("assistant", "Ready")
    for number, (slot, phase) in enumerate(_ORDER, 1):
        policy = order[slot]
        row = {"policy": policy, "phase": phase, "step": number}
        rows.append(row)
        ledger = ledgers[policy]

        def reserve(payload):
            receipt = ledger.reserve(payload, thread=scope, batch_id=number, trigger="cache_check")
            row["receipt"] = receipt
            _write(path, report)
            return receipt

        with OpenRouterGateway(api_key if mode == "openrouter" else "fixture", route="default",
                               tools=[_TOOL], reserve=reserve, finish=ledger.finish, settle=ledger.settle,
                               observe=lambda _: None, unregistered=lambda *_: None,
                               trial_identity=identities[policy],
                               open_upstream=fixture.open if mode == "offline" else None) as gateway:
            result = _dispatch(gateway, [_message("user", f"Check {number}. Reply ready.")],
                               instructions=intro if phase == "template" else intro + "\n" + passage)
        evidence = gateway.evidence[-1] if gateway.evidence else {}
        row.update(outcome=result["outcome"], **{k: evidence.get(k) for k in (
            "status", "provider", "input_tokens", "cache_reads", "cost_usd", "first_token_ms", "dispatch_at")})
        _write(path, report)
    report["assessment"] = "offline_transport_only" if mode == "offline" else _assess(rows)
    _write(path, report)
    return report
