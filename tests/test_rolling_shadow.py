import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from lantern.rolling_compare import compare_trial_receipts
from lantern.rolling_shadow import ARMS, run_frozen_trial
from lantern.rolling_trial import _Provider
from lantern.trial_cache_check import _assess, run_cache_isolation_check
from lantern.trial_identity import TrialIdentity


class FrozenTrialTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.cases = self.root / "cases.json"
        self.dest = self.root / "results"
        self.doc = {"turns": [{"id": "a", "items": [
            {"type": "message", "role": "user", "content": "Which reading?"},
            {"type": "function_call", "name": "trial_lookup", "arguments": "{}", "call_id": "c1"},
            {"type": "function_call_output", "call_id": "c1", "output": "A-42"},
            {"type": "message", "role": "assistant", "content": "Final text exists after both cutoffs."}]}],
            "steps": [{"step": key, "turn": "a", "through": cut, "compacted_prefix": []}
                      for key, cut in (("open", 1), ("continue", 3))]}
        self.cases.write_text(json.dumps(self.doc), encoding="utf-8")
        self.digest = hashlib.sha256(self.cases.read_bytes()).hexdigest()

    def test_offline_run_produces_comparable_refs_and_cannot_reenter(self):
        with patch("lantern.transport._open_upstream", side_effect=AssertionError("External transport invoked")):
            report = run_frozen_trial(self.cases, self.dest, bytes_per_token=3.2)
        config = json.loads((self.dest / "run.json").read_text())
        self.assertEqual(config["estimated_text_bytes_per_token"], 3.2)
        self.assertEqual(config["cases_sha256"], self.digest)
        self.assertEqual(config["admission_cap"], report["admitted_requests"])
        self.assertEqual(report["admitted_requests"], 6)
        self.assertEqual(report["sha256_prefix"], self.digest[:12])
        self.assertEqual(report["maximum_at_risk_usd"], "0")
        self.assertNotIn("Which reading", json.dumps(report))
        if os.name == "posix":
            self.assertEqual(self.dest.stat().st_mode & 0o077, 0)
        result = compare_trial_receipts(report["receipt_manifest"], {
            arm: self.dest / arm / "usage.sqlite" for arm in ARMS})
        self.assertEqual(result["matched_steps"], 2)
        for step in result["steps"]:
            for arm in ("max_fit", "batched"):
                self.assertEqual(step["arms"][arm]["estimated_text_bytes_per_token"], 3.2)
        self.assertEqual(result["source"], "offline_fixture")
        self.assertIn("Simulated", result["spend_basis"])
        with self.assertRaises(FileExistsError):
            run_frozen_trial(self.cases, self.dest)

    def test_validation_precedes_any_paid_dispatch(self):
        options = {"mode": "openrouter", "api_key": "synthetic-key", "max_requests": 6,
                   "max_usd": "7", "expected_sha256": self.digest[:12]}
        with patch("lantern.transport._open_upstream", side_effect=AssertionError("External transport invoked")):
            for bad in ({"max_requests": 5}, {"max_requests": None}, {"expected_sha256": None},
                        {"expected_sha256": "f" * 12}, {"api_key": None}, {"max_usd": "6.00"},
                        {"max_usd": "NaN"}, {"bytes_per_token": float("nan")}, {"bytes_per_token": 0}):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    run_frozen_trial(self.cases, self.dest, **{**options, **bad})
            self.assertFalse(self.dest.exists())
            self.doc["steps"][1]["through"] = 2
            self.cases.write_text(json.dumps(self.doc), encoding="utf-8")
            with self.assertRaises(ValueError):
                run_frozen_trial(self.cases, self.dest)

    def test_pinned_paid_transport_with_local_double_never_executes_model_tool_calls(self):
        simulated = _Provider()
        simulated.output = {"type": "function_call", "name": "trial_lookup", "arguments": "{}", "call_id": "fresh-call"}
        with patch("lantern.transport._open_upstream", simulated.open):
            report = run_frozen_trial(self.cases, self.dest, mode="openrouter", api_key="fixture",
                                      max_requests=6, max_usd="7", expected_sha256=self.digest[:12].upper(),
                                      endpoint="nebius/fp4")
        self.assertEqual(report["admitted_requests"], 6)
        self.assertEqual(len(simulated.requests), 6)
        self.assertNotIn("Final text exists", json.dumps(simulated.requests))
        for arm in ARMS:
            self.assertEqual(report["outcomes"][arm], ["tool_call", "tool_call"])
            saved = json.loads((self.dest / arm / "002.json").read_text())
            self.assertEqual(saved["tool_calls"], 1)
        self.assertNotIn("fresh-call", json.dumps(simulated.requests))
        scope = json.loads((self.dest / "run.json").read_text())["trial_scope"]
        for request, arm in zip(simulated.requests, ARMS + ARMS[1:] + ARMS[:1]):
            identity = TrialIdentity(scope, arm)
            self.assertTrue(request["instructions"].startswith(identity.marker + "\n"))
            self.assertEqual(request["session_id"], identity.session_id)
            self.assertEqual(request["provider"]["only"], ["nebius/fp4"])
        markers = [TrialIdentity(scope, arm).marker for arm in ARMS]
        self.assertEqual(len(set(m[0] for m in markers)), 3)
        self.assertEqual(len(set(map(len, markers))), 1)

    def test_cache_check_uses_only_synthetic_inputs_and_labels_offline_response(self):
        with patch("lantern.transport._open_upstream", side_effect=AssertionError("External transport invoked")):
            for overrides in ({"max_requests": 8}, {"max_usd": "2"}, {"endpoint": None}):
                with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                    run_cache_isolation_check(self.dest, **{"endpoint": "nebius/fp4", "mode": "openrouter",
                                              "api_key": "fixture", "max_requests": 9, "max_usd": "11", **overrides})
                self.assertFalse(self.dest.exists())
            report = run_cache_isolation_check(self.dest, endpoint="nebius/fp4")
        self.assertEqual(report["assessment"], "offline_transport_only")
        self.assertEqual(len(report["measurements"]), 9)
        self.assertEqual({r["policy"] for r in report["measurements"]}, set(ARMS))
        self.assertTrue(all(r["status"] == "completed" for r in report["measurements"]))
        self.assertEqual(json.loads((self.dest / "check.json").read_text()), report)
        rows = [{**r, "provider": "fixture", "input_tokens": 200 if r["phase"] == "template" else 6000,
                 "cache_reads": 100 if r["phase"] in ("template", "first") else 5800}
                for r in report["measurements"]]
        self.assertEqual(_assess(rows), "consistent_with_separate_prefixes_in_this_run")
        rows[3]["cache_reads"] = 5400
        self.assertEqual(_assess(rows), "reuse_beyond_shared_template")
        rows[3]["cache_reads"] = 100
        rows[4]["cache_reads"] = 0
        self.assertEqual(_assess(rows), "inconclusive_weak_warm_control")
        rows[4]["cache_reads"] = None
        self.assertEqual(_assess(rows), "inconclusive_missing_receipt_or_provider_change")
