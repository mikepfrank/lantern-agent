import sqlite3
import unittest
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from lantern.budget import Budget
from lantern.chat_store import ChatStore
from lantern.context_cost_report import _compare_requests, context_cost_report


DAY = "2026-11-28"


class ContextCostReportTests(unittest.TestCase):
    def test_rolling_opening_uses_event_identity_within_the_same_batch_policy(self):
        row = {"thread_id": "room", "mode": "batched", "batch_size": 4, "oldest_ref": "a/1", "oldest_fingerprint": "same"}
        rows = [row, {**row, "oldest_ref": "b/1"},
                {**row, "oldest_ref": "b/1", "oldest_fingerprint": "updated-image"}, {**row, "batch_size": 2},
                {**row, "batch_size": 2, "trial_scope": "second-trial"}]
        _compare_requests(rows)
        self.assertEqual([r.get("oldest_changed") for r in rows], [None, True, False, None, None])

    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory()))
        self.chat = self.state / "chat.sqlite"
        ChatStore(self.state)
        self.ledger = Budget(self.state / "usage.sqlite", Decimal("0.5"))
        with closing(sqlite3.connect(self.chat)) as db, db:
            db.execute("UPDATE room SET thread_id='room' WHERE id=1")

    def turn(self, batch, status, at, *, compacted=False):
        with closing(sqlite3.connect(self.chat)) as db, db:
            notice = db.execute("INSERT INTO events(role,text,at) VALUES('system','fixture',?)", (at,)).lastrowid
            db.execute("INSERT INTO batches(id,status,outcome) VALUES(?,?,?)", (batch, status, notice))
            if compacted:
                db.execute("INSERT INTO compaction_items VALUES(?,'room','fixture',?)", (batch, notice))

    def receipt(self, batch, at, provider, price, tokens, cache, *, mode="compaction", oldest="opening",
                kind="tool_enabled", failed=False, local=False, end_ms=120):
        key = self.ledger.reserve({"provider": {}}, thread="room")
        self.ledger.finish(key, Decimal(price) if price is not None else None,
                           status="review_blocked" if local else ("failed" if failed else "completed"),
                           ms=120, charge_source="context_review_blocked" if local else "openrouter",
                           evidence={"input_tokens": tokens, "cache_reads": cache, "provider": provider,
                                     "first_token_ms": None if failed or local else 75, "dispatch_at": None if local else at,
                                     "response_end_ms": None if local else end_ms,
                                     "request_outcome": "local" if local else ("failed" if failed else "usable")})
        with closing(sqlite3.connect(self.ledger.path)) as db, db:
            db.execute("UPDATE request_details SET batch_id=?, at=? WHERE id=?", (batch, at, key))
            db.execute("UPDATE requests SET day=? WHERE id=?", (at[:10], key))
            if mode is not None:
                db.execute("""INSERT INTO request_context(request_id,mode,oldest_fingerprint,request_kind)
                              VALUES(?,?,?,?)""", (key, mode, oldest, kind))
        return key

    def test_weighted_cache_and_linked_cost_across_rollover_provider_changes_and_failed_calls(self):
        self.turn(1, "complete", DAY + "T00:10:00Z", compacted=True)
        self.turn(2, "failed", DAY + "T00:15:00Z")
        self.receipt(1, "2026-11-27T23:59:00Z", "A", ".03", 990, 750)
        first = self.receipt(1, DAY + "T00:01:00Z", "A", ".02", 10, 0)
        second = self.receipt(1, DAY + "T00:02:00Z", "B", ".04", 90, 50, oldest="summary", kind="native_compaction")
        third = self.receipt(2, DAY + "T00:11:00Z", "B", None, 1000, None, oldest="summary", failed=True)
        result = context_cost_report(self.state, DAY, DAY, calls=True)
        requests = result["requests"]
        self.assertEqual(requests["paired_input_tokens"], 100)
        self.assertEqual(requests["token_weighted_cache_fraction"], 0.5)
        self.assertEqual(requests["cache_coverage"], round(2 / 3, 6))
        self.assertEqual((requests["admitted_requests"], requests["settled_calls"], requests["failed_calls"]), (3, 2, 1))
        self.assertEqual((requests["provider_switches"], requests["oldest_changes"]), (1, 1))
        self.assertEqual(requests["median_ttft_ms"], 75)
        self.assertEqual(result["requests_by_observed_kind"]["native_compaction"]["settled_qwen_usd"], "0.04")
        self.assertEqual(result["first_tool_dispatches_after_usable_compaction"]["unsettled_calls"], 1)
        calls = result["calls"]
        self.assertEqual([c["id"] for c in calls], [first, second, third])
        self.assertIsNone(calls[0]["seconds_since_previous_dispatch"])
        self.assertEqual((calls[1]["seconds_since_previous_dispatch"], calls[1]["oldest_changed"]), (60, True))
        self.assertIsNone(calls[2]["reported_cost_usd"])
        turns = result["room_turns"]
        self.assertEqual(turns["overall"]["minimum_usd_per_successful_turn"], "0.09")
        self.assertIsNone(turns["overall"]["usd_per_successful_turn"])
        self.assertEqual(turns["by_mode"]["compaction"], turns["overall"])
        providers = {p["provider"]: p for p in turns["by_mode_and_provider"]}
        self.assertEqual(providers["mixed"]["usd_per_successful_turn"], "0.09")
        self.assertEqual(providers["B"]["failed_turns"], 1)
        self.assertEqual(turns["compaction_notices"]["recorded_per_100_successful_turns"], 100)
        self.assertEqual(turns["by_live_compaction"]["contains_live_compaction"]["settled_qwen_usd"], "0.09")
        self.assertEqual(turns["by_live_compaction"]["first_finished_turn_after_live_compaction"]["failed_turns"], 1)

    def test_calibration_pairs_the_same_admission_within_each_mode_and_provider(self):
        samples = [
            ("max_fit", "A", 90, 100), ("max_fit", "A", 60, 100), ("max_fit", "A", 150, 100),
            ("max_fit", "A", None, 3500), ("max_fit", "A", 2500, None),
            ("max_fit", "B", 40, 0), ("batched", "A", 300, 600), ("compaction", "A", None, 900),
        ]
        for index, (mode, provider, estimate, reported) in enumerate(samples):
            receipt = self.receipt(1, DAY + f"T00:{index:02}:00Z", provider, "0", reported, None, mode=mode)
            with closing(sqlite3.connect(self.ledger.path)) as db, db:
                db.execute("UPDATE request_context SET prepared_input_tokens_estimate=? WHERE request_id=?",
                           (estimate, receipt))
        result = context_cost_report(self.state, DAY, DAY)
        by_group = {(r["mode"], r["provider"]): r["input_estimate_calibration"]
                    for r in result["requests_by_mode_and_provider"]}
        self.assertEqual(by_group["max_fit", "A"], {
            "paired_requests": 3, "unpaired_requests": 2, "coverage": 0.6, "paired_estimated_tokens": 300,
            "paired_reported_tokens": 300, "reported_to_estimated_ratio": 1.0,
            "underestimated_requests": 2, "worst_underestimate_tokens": 40,
        })
        self.assertEqual(by_group["batched", "A"]["worst_underestimate_tokens"], 300)
        self.assertEqual(by_group["max_fit", "B"]["worst_underestimate_tokens"], 0)
        self.assertEqual(by_group["max_fit", "B"]["reported_to_estimated_ratio"], 0)
        self.assertEqual(by_group["compaction", "A"]["coverage"], 0)
        self.assertIsNone(by_group["compaction", "A"]["worst_underestimate_tokens"])
        self.assertIsNone(by_group["compaction", "A"]["reported_to_estimated_ratio"])
        self.assertEqual(result["requests"]["input_estimate_calibration"]["paired_requests"], 5)

    def test_changed_sizing_is_a_separate_trial_cohort_with_no_invented_legacy_factor(self):
        for minute, (text_factor, opaque_factor) in enumerate(((None, None), (3, None), (3, 1), (3, 4), (3, 4), (3.2, 4))):
            receipt = self.receipt(1, DAY + f"T00:{minute:02}:00Z", "A", "0", 100, 0, mode="batched")
            with closing(sqlite3.connect(self.ledger.path)) as db, db:
                db.execute("""UPDATE request_context SET trial_scope='trial', trial_mode='pinned',
                              evicted_items=4, batch_size=4, oldest_ref=?, estimated_text_bytes_per_token=?,
                              estimated_opaque_bytes_per_token=? WHERE request_id=?""",
                           (str(minute), text_factor, opaque_factor, receipt))
        report = context_cost_report(self.state, DAY, DAY, calls=True)
        for name in ("room_trial_requests", "rolling_requests_by_phase"):
            self.assertEqual([(r["estimated_text_bytes_per_token"], r["estimated_opaque_bytes_per_token"],
                               r["admitted_requests"]) for r in report[name]],
                             [(None, None, 1), (3, None, 1), (3, 1, 1), (3, 4, 2), (3.2, 4, 1)])
        self.assertEqual([r["oldest_changed"] for r in report["calls"]], [None, None, None, None, True, None])

    def test_first_normal_dispatch_requires_a_completed_usable_compaction(self):
        def attempt(time, **kwargs):
            return self.receipt(1, DAY + "T00:" + time + "Z", "A", "0", 25, 10, **kwargs)

        attempt("00:00")
        attempt("01:00", kind="native_compaction", failed=True)
        after_failure = attempt("02:00")
        # The retry takes 65 seconds. A normal call dispatches while it is still running.
        attempt("03:00", kind="native_compaction", end_ms=65_000)
        overlapping = attempt("04:00")
        hold = attempt("04:10", local=True)
        attempt("04:15", kind="tool_free")
        first_dispatch = attempt("04:20")
        later_dispatch = attempt("04:30")
        # A legacy admission could itself be the next dispatch; avoid attributing its successor.
        attempt("05:00", kind="native_compaction")
        historical = attempt("05:10", mode=None)
        uncertain = attempt("05:20")
        result = context_cost_report(self.state, DAY, DAY, calls=True)
        marker = {r["id"]: r["first_tool_dispatch_after_usable_compaction"] for r in result["calls"]}
        self.assertFalse(marker[after_failure])
        self.assertFalse(marker[overlapping])
        self.assertIsNone(marker[hold])
        self.assertTrue(marker[first_dispatch])
        self.assertFalse(marker[later_dispatch])
        self.assertIsNone(marker[historical])
        self.assertIsNone(marker[uncertain])
        self.assertEqual(result["first_tool_dispatches_after_usable_compaction"]["admitted_requests"], 1)

    def test_unordered_legacy_request_prevents_a_false_post_compaction_match(self):
        self.receipt(1, DAY + "T00:01:00Z", "A", "0", 10, 5, kind="native_compaction")
        old = self.receipt(1, DAY + "T00:02:00Z", "B", "0", 10, 5)
        self.receipt(1, DAY + "T00:03:00Z", "A", "0", 10, 5)
        with closing(sqlite3.connect(self.ledger.path)) as db, db:
            db.execute("UPDATE request_details SET at=? WHERE id=?", (DAY + "T00:02:00", old))
            db.execute("UPDATE request_metrics SET dispatch_at='unparseable' WHERE request_id=?", (old,))
        report = context_cost_report(self.state, DAY, DAY, calls=True)
        self.assertEqual(report["requests"]["admitted_requests"], 3)
        self.assertEqual(report["first_tool_dispatches_after_usable_compaction"]["admitted_requests"], 0)
        self.assertTrue(all(r["first_tool_dispatch_after_usable_compaction"] is None for r in report["calls"]))

    def test_legacy_missing_and_zero_stay_distinct_and_report_is_read_only(self):
        self.turn(1, "complete", DAY + "T01:02:00Z")
        self.receipt(1, DAY + "T01:01:00Z", "A", "0", None, None, mode=None)
        with closing(sqlite3.connect(self.ledger.path)) as db, db:
            db.execute("DROP TABLE request_context")
        report = context_cost_report(self.state, DAY, DAY)
        self.assertEqual(report["requests"]["settled_calls"], 1)
        self.assertEqual(report["requests"]["api_reported_usd"], "0")
        self.assertEqual(report["requests"]["context_samples"], 0)
        self.assertIsNone(report["requests"]["paired_cache_read_tokens"])
        self.assertIsNone(report["requests"]["token_weighted_cache_fraction"])
        self.assertIsNone(report["requests_by_mode_and_provider"][0]["mode"])
        self.assertEqual(report["room_turns"]["by_mode"]["unknown"]["usd_per_successful_turn"], "0")
        self.assertNotIn("calls", report)
        with closing(sqlite3.connect(self.ledger.path)) as db:
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='request_context'").fetchone())
        with self.assertRaises(ValueError):
            context_cost_report(self.state, DAY, "2026-11-27")

    def test_interrupted_and_deferred_batches_contribute_to_the_resumed_turn_cost(self):
        for batch, status in enumerate(("interrupted", "deferred", "complete"), start=1):
            self.turn(batch, status, DAY + f"T00:0{batch}:30Z")
            self.receipt(batch, DAY + f"T00:0{batch}:00Z", "A", ".01", 30, 0)
        result = context_cost_report(self.state, DAY, DAY)["room_turns"]["by_mode"]["compaction"]
        self.assertEqual(result["usd_per_successful_turn"], "0.03")
        self.assertEqual((result["successful_turns"], result["failed_turns"],
                          result["interrupted_turns"], result["budget_deferred_turns"]), (1, 0, 1, 1))
