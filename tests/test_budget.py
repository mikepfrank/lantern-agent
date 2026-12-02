from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal
from pathlib import Path
import sqlite3
import tempfile
import unittest

from lantern.budget import Budget, BudgetUnavailable, routing_receipt_sql
from lantern.diagnostics import read_diagnostics
from lantern.usage_report import usage_report


class BudgetTests(unittest.TestCase):
    def test_rolling_cursor_and_charge_reservation_advance_atomically_across_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "usage.sqlite"
            ledger = Budget(path, Decimal(".1"))
            wire = {"max_output_tokens": 32768, "tools": [{"name": "fixture"}],
                    "input": [{"role": "user", "content": "fixture"}]}
            context = {"mode": "batched", "batch_size": 4, "native_context_window": 258400,
                       "prepared_input_tokens_estimate": 250, "oldest_ref": "a/1", "newest_ref": "b/2",
                       "previous_oldest": None, "previous_newest": None, "evicted_items": None}
            ledger.reserve(wire, thread="trial", batch_id=1, rolling_context=context)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("ALTER TABLE request_context DROP COLUMN estimated_opaque_bytes_per_token")
            restarted = Budget(path, Decimal(".1"))
            self.assertEqual(restarted.latest_rolling_cursor("trial", "batched", 4), ("a/1", "b/2"))
            self.assertEqual(restarted.latest_rolling_cursor("trial", "batched", 2), (None, None))
            with self.assertRaisesRegex(ValueError, "cursor changed"):
                restarted.reserve(wire, thread="trial", batch_id=2, rolling_context=context)
            next_window = {**context, "previous_oldest": "a/1", "previous_newest": "b/2",
                           "oldest_ref": "b/1", "newest_ref": "c/3", "evicted_items": 1,
                           "estimated_opaque_bytes_per_token": 4}
            restarted.reserve(wire, thread="trial", batch_id=2, rolling_context=next_window)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM requests").fetchone(), (2,))
                self.assertEqual(db.execute("SELECT estimated_opaque_bytes_per_token FROM request_context ORDER BY rowid")
                                 .fetchall(), [(None,), (4,)])
                self.assertEqual(db.execute("""SELECT oldest_ref,newest_ref,evicted_items,prepared_input_tokens_estimate
                    FROM request_context ORDER BY rowid DESC LIMIT 1""").fetchone(), ("b/1", "c/3", 1, 250))
            restarted.reserve(wire, thread="trial", batch_id=3, rolling_context=context,
                              trial_scope="new-epoch", trial_mode="batched")
            self.assertEqual(restarted.latest_rolling_cursor("trial", "batched", 4, "new-epoch"), ("a/1", "b/2"))
            self.assertEqual(restarted.latest_rolling_cursor("trial", "batched", 4), ("b/1", "c/3"))

    def test_context_is_durable_on_admission_and_legacy_receipts_remain_unknown(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "usage.sqlite"
            ledger = Budget(path, Decimal(".1"))
            native_id = "msg_01234567-89ab-cdef-0123-456789abcdef"
            payload = {"model": "qwen/qwen3.8-27b", "max_output_tokens": 32768, "tools": [],
                       "input": [{"role": "user", "id": native_id,
                                  "content": [{"type": "input_text", "text": "sensitive sample"}]}]}
            # Start with an actual pre-instrumentation shape; opening it adds an empty table.
            historical = ledger.reserve({})
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("DROP TABLE request_context")
                self.assertEqual(("", ""), routing_receipt_sql(db, set(), only={"mode"}))
            ledger = Budget(path, Decimal(".1"))
            outside_room = ledger.reserve(payload)
            attempt = ledger.reserve(payload, thread="room", batch_id=4, native_context_window=258400,
                                     compaction_in_progress=True)
            ledger.finish(attempt, None, status="interrupted", evidence={"request_outcome": "timeout"},
                          ms=100, charge_source=None)
            retry = Budget(path, Decimal(".1")).reserve(payload, thread="room", batch_id=4)
            with closing(sqlite3.connect(path)) as db:
                fields, joins = routing_receipt_sql(db, {"request_context"}, only={"mode", "request_kind"})
                rows = db.execute(f"SELECT d.id, d.status {fields} FROM request_details d {joins}")
                self.assertEqual({key: tuple(data) for key, *data in rows}, {
                    historical: ("pending", None, None), outside_room: ("pending", None, None),
                    attempt: ("interrupted", "compaction", "native_compaction"),
                    retry: ("pending", "compaction", "tool_free"),
                })
                self.assertEqual((258400, 225632, 32768), db.execute("""SELECT native_context_window,
                    input_budget_tokens,output_budget_tokens FROM request_context WHERE request_id=?""",
                    (attempt,)).fetchone())
                self.assertEqual((None, "native:" + native_id), db.execute(
                    "SELECT native_context_window,oldest_ref FROM request_context WHERE request_id=?", (retry,)).fetchone())
                self.assertNotIn("sensitive sample", str(db.execute("SELECT * FROM request_context").fetchall()))
                self.assertEqual(("", ""), routing_receipt_sql(db, {"request_context"}))

    def test_delayed_zero_receipt_keeps_missing_counters_and_original_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "usage.sqlite"
            ledger = Budget(path, Decimal(".1"))
            attempt = ledger.reserve({})
            ledger.finish(attempt, None, status="interrupted", evidence={"request_outcome": "timeout"},
                          ms=100, charge_source=None)
            ledger.finish(attempt, Decimal("0"), status="completed", evidence={"cache_reads": 9},
                          ms=50, charge_source="openrouter")
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual((0, "0", "openrouter", "interrupted", "timeout", 100, None), db.execute("""
                    SELECT r.actual,m.reported_cost_usd,d.charge_source,d.status,m.request_outcome,d.ms,d.cache_reads
                    FROM requests r JOIN request_details d USING(id) JOIN request_metrics m ON m.request_id=r.id
                    WHERE r.id=?""", (attempt,)).fetchone())

    def test_request_outcome_survives_late_billing_and_legacy_migration(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "usage.sqlite"
            ledger = Budget(path, Decimal(".1"))
            old = ledger.reserve({})
            ledger.finish(old, Decimal(".01"), status="completed", evidence={}, ms=100, charge_source="openrouter")
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("ALTER TABLE request_metrics DROP COLUMN request_outcome")
                fields, _ = routing_receipt_sql(db, {"request_metrics"})
                self.assertNotIn("m.request_outcome", fields)
                fields, joins = routing_receipt_sql(db, {"request_metrics", "request_routes"},
                                                    only={"route", "request_outcome"})
                self.assertEqual(fields, ", p.route")
                self.assertIn("request_routes", joins)
                self.assertNotIn("request_metrics", joins)

            ledger = Budget(path, Decimal(".1"))
            timed_out = ledger.reserve({})
            ledger.finish(timed_out, None, status="interrupted", evidence={"request_outcome": "timeout"},
                          ms=300_000, charge_source=None)
            ledger.finish(timed_out, Decimal(".04"), status="completed", evidence={"request_outcome": "usable"},
                          ms=12, charge_source="openrouter")
            unknown = ledger.reserve({})
            ledger.finish(unknown, Decimal("0"), status="completed", evidence={"request_outcome": "provider text"},
                          ms=35, charge_source="openrouter")
            with closing(sqlite3.connect(path)) as db:
                fields, _ = routing_receipt_sql(db, {"request_metrics"})
                self.assertIn("m.request_outcome", fields)
                self.assertEqual(dict(db.execute("SELECT request_id,request_outcome FROM request_metrics")),
                                 {old: None, timed_out: "timeout", unknown: None})
                self.assertEqual(db.execute("SELECT actual FROM requests WHERE id=?", (timed_out,)).fetchone(),
                                 (40_000_000,))

    def test_routing_measurements_distinguish_missing_terminal_and_unbilled_requests(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "usage.sqlite"
            ledger = Budget(path, Decimal("3"))
            evidence = {"dispatch_at": "2026-11-21T03:04:05.123456+00:00", "response_start_ms": 30,
                        "first_token_ms": 100, "first_output_ms": 200, "response_end_ms": 1000,
                        "input_tokens": 80, "output_tokens": 20, "provider": "Host A"}
            billed = ledger.reserve({"provider": {"sort": "price"}})
            ledger.finish(billed, Decimal("0.0010000004"), status="completed", evidence={**evidence, "cache_reads": 60},
                          ms=2001, charge_source="openrouter")
            free = ledger.reserve({"provider": {"sort": "price"}})
            ledger.finish(free, Decimal("0"), status="completed",
                          evidence={**evidence, "first_token_ms": 2000, "response_end_ms": 3000, "first_output_ms": None},
                          ms=4000, charge_source="openrouter")
            held = ledger.reserve({"provider": {"sort": "price"}})
            ledger.finish(held, None, status="interrupted", evidence={
                "dispatch_at": evidence["dispatch_at"], "provider": "private\ncontent", "response_start_ms": 11},
                ms=40, charge_source=None)
            rejected = ledger.reserve({"provider": {"sort": "throughput"}})
            ledger.finish(rejected, Decimal("0"), status="upstream_http_error", evidence={},
                          ms=27, charge_source="router_no_eligible_endpoint")
            # A duplicate finalization cannot replace the first stream measurements.
            ledger.finish(billed, Decimal("0.0010000004"), status="completed", evidence={**evidence, "response_end_ms": 1},
                          ms=1, charge_source="openrouter")
            # Different provider amounts can round up to the same nanodollar in the budget ledger.
            with self.assertRaisesRegex(ValueError, "[Cc]onflicting"):
                ledger.finish(billed, Decimal("0.0010000009"), status="completed", evidence={},
                              ms=1, charge_source="openrouter")
            with closing(sqlite3.connect(path)) as db:
                day, = db.execute("SELECT day FROM requests WHERE id=?", (billed,)).fetchone()
                self.assertEqual(db.execute("SELECT actual FROM requests WHERE id=?", (held,)).fetchone(), (None,))
                self.assertEqual(db.execute("SELECT actual FROM requests WHERE id=?", (billed,)).fetchone(), (1_000_001,))
            report = usage_report(path.parent, day, calls=True)
            calls = {r["id"]: r for r in report["calls"]}
            self.assertEqual(calls[billed]["reported_cost_usd"], "0.0010000004")
            self.assertEqual(calls[free]["reported_cost_usd"], "0")
            self.assertIsNone(calls[held]["reported_cost_usd"])
            self.assertIsNone(calls[rejected]["reported_cost_usd"])
            self.assertIsNone(calls[held]["response_end_ms"])
            self.assertIsNone(calls[held]["provider"])
            self.assertEqual(calls[held]["held_usd"], "3")
            cheap = report["qwen_by_route"]["cheapest"]
            self.assertEqual((cheap["calls"], cheap["completed_calls"], cheap["reported_cost_calls"],
                              cheap["reported_cost_usd"]), (3, 2, 2, "0.0010000004"))
            self.assertEqual(cheap["completed_timings"]["response_end_ms"],
                             {"samples": 2, "mean_ms": 2000, "median_ms": 2000})
            self.assertEqual(cheap["completed_timings"]["first_output_ms"]["samples"], 1)
            self.assertEqual(cheap["completed_timings"]["first_token_ms"], {"samples": 2, "mean_ms": 1050, "median_ms": 1050})
            self.assertEqual((cheap["decoding_samples"], cheap["decoding_output_tokens_per_second"]), (2, 20))
            self.assertEqual((cheap["priced_token_samples"], cheap["priced_tokens"],
                              cheap["calls_without_paired_cost_and_tokens"]), (2, 200, 1))
            self.assertEqual(Decimal(cheap["usd_per_token"]), Decimal("0.0010000004") / 200)
            self.assertEqual((cheap["priced_input_tokens"], cheap["priced_output_tokens"],
                              cheap["priced_cached_input_tokens"], cheap["priced_cache_read_samples"]), (160, 40, 60, 1))
            self.assertEqual(Decimal(cheap["usd_per_million_tokens"]), Decimal("5.000002"))
            self.assertEqual((cheap["throughput_samples"], cheap["effective_output_tokens_per_second"]), (2, 10))
            fast = report["qwen_by_route"]["fastest"]
            self.assertEqual(fast["completed_timings"]["response_start_ms"]["samples"], 0)
            self.assertIsNone(fast["reported_cost_usd"])
            logs = {r["ref"]: r for r in read_diagnostics(path.parent, {})["records"]}
            for key in ("dispatch_at", "response_start_ms", "first_token_ms", "first_output_ms", "response_end_ms", "provider"):
                self.assertEqual(logs["qwen:" + billed][key], evidence[key])
            self.assertEqual(logs["qwen:" + free]["reported_cost_usd"], "0")
            self.assertNotIn("response_end_ms", logs["qwen:" + held])
            self.assertNotIn("provider", logs["qwen:" + held])

    def test_route_receipts_share_one_cap_and_keep_only_known_sorts(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "usage.sqlite"
            ledger = Budget(path, Decimal("1.6"))
            ids = [ledger.reserve(payload, trigger="heartbeat") for payload in (
                {"provider": {"sort": "price"}}, {"provider": {"sort": "throughput"}},
                {"provider": {"sort": "unknown provider text"}}, {"provider": {"max_price": {"request": 0}}},
                {"provider": {"sort": None}}, {},
            )]
            with self.assertRaises(BudgetUnavailable):
                ledger.reserve({"provider": {"sort": "price"}})
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(dict(db.execute("SELECT request_id,route FROM request_routes")),
                                 {ids[0]: "cheapest", ids[1]: "fastest", ids[3]: "default"})
                day, = db.execute("SELECT day FROM requests WHERE id=?", (ids[0],)).fetchone()
            report = usage_report(path.parent, day, calls=True)
            self.assertEqual({row["id"]: row["route"] for row in report["calls"]},
                             dict(zip(ids, ("cheapest", "fastest", None, "default", None, None))))
            self.assertEqual(report["qwen_by_route"]["default"]["calls"], 1)
            self.assertEqual(report["qwen_calls_without_route"], 3)

    def test_handoff_reminder_survives_restart_and_rearms_for_new_context(self):
        with tempfile.TemporaryDirectory() as folder:
            ledger = Budget(Path(folder) / "usage.sqlite", Decimal(".1"))

            def record(inputs, outputs=0, *, mark=None, status="completed", **delivery):
                receipt = ledger.reserve({}, thread="room")
                evidence = {"input_tokens": inputs, "output_tokens": outputs, "handoff_event": mark, **delivery}
                ledger.finish(receipt, Decimal(0), status=status, evidence=evidence, ms=1, charge_source=None)

            record(179_990, 9)
            record(179_990, 9)
            self.assertFalse(ledger.handoff_reminder_due("room"))
            record(179_990, 10)
            with closing(sqlite3.connect(ledger.path)) as db, db:
                db.execute("UPDATE requests SET day='2020-01-01'")
                db.execute("UPDATE request_details SET at='2020-01-01T12:30:00+00:00'")
            ledger = Budget(ledger.path, Decimal(".1"))
            self.assertTrue(ledger.handoff_reminder_due("room"))
            self.assertFalse(ledger.handoff_reminder_due("different"))

            record(None, mark="reminded", status="review_blocked")
            self.assertTrue(ledger.handoff_reminder_due("room"))
            record(180_001, mark="reminded", steer_acknowledged=True)
            self.assertTrue(ledger.handoff_reminder_due("room"))
            record(180_001, mark="reminded", client_disconnected=True)
            self.assertTrue(ledger.handoff_reminder_due("room"))
            record(181_000, mark="reminded")
            record(182_000)
            self.assertFalse(ledger.handoff_reminder_due("room"))
            record(190_000, mark="tool_free")
            self.assertFalse(ledger.handoff_reminder_due("room"))
            record(180_001)
            self.assertTrue(ledger.handoff_reminder_due("room"))
            record(180_001, mark="reminded")
            record(70_000)
            self.assertFalse(ledger.handoff_reminder_due("room"))
            record(180_001)
            self.assertTrue(ledger.handoff_reminder_due("room"))
            record(70_000, mark="reminded")
            self.assertFalse(ledger.handoff_reminder_due("room"))
            record(180_001)
            self.assertTrue(ledger.handoff_reminder_due("room"))

    def test_late_completion_cannot_revive_an_old_context(self):
        with tempfile.TemporaryDirectory() as folder:
            ledger = Budget(Path(folder) / "usage.sqlite", Decimal(".1"))
            earlier = ledger.reserve({}, thread="room")
            later = ledger.reserve({}, thread="room")
            for receipt, tokens in [(later, 40_000), (earlier, 190_000)]:
                ledger.finish(receipt, Decimal(0), status="completed", evidence={"input_tokens": tokens},
                              ms=5, charge_source=None)
            self.assertFalse(ledger.handoff_reminder_due("room"))

    def test_detailed_accounting_preserves_legacy_charges_and_unreported_fields(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "legacy.sqlite"
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("CREATE TABLE requests(id TEXT PRIMARY KEY,day TEXT,reserved INTEGER,actual INTEGER)")
                db.execute("INSERT INTO requests VALUES('old','2026-11-19',1000,5)")
            ledger = Budget(path, Decimal("1"))
            request = ledger.reserve({"input": "a private prompt"}, thread="native", batch_id=17, trigger="alarm")
            ledger.finish(request, Decimal(".005"), status="completed", evidence={"input_tokens": 390,
                          "output_tokens": 88, "cache_reads": 310, "reasoning_tokens": 20},
                          ms=512, charge_source="openrouter")
            ledger.settle(request, Decimal(".005"))
            with self.assertRaisesRegex(ValueError, "conflicting"):
                ledger.settle(request, Decimal(".5"))
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(("old", 5, None), db.execute("""SELECT r.id,r.actual,d.at FROM requests r
                    LEFT JOIN request_details d USING(id) WHERE r.id='old'""").fetchone())
                self.assertEqual((5000000, "native", 17, "alarm", "completed", 390, 88, 310, None, 20, 512, "openrouter"),
                                 db.execute("""SELECT actual,thread,batch_id,trigger,status,input_tokens,
                    output_tokens,cache_reads,cache_writes,reasoning_tokens,ms,charge_source
                    FROM requests JOIN request_details USING(id) WHERE id=?""", (request,)).fetchone())

    def test_concurrent_reservations_cannot_exceed_daily_limit(self):
        with tempfile.TemporaryDirectory() as folder:
            ledger = Budget(Path(folder) / "usage.db", Decimal("3"))

            def attempt(_):
                try:
                    return ledger.reserve({})
                except ValueError:
                    return None

            with ThreadPoolExecutor(max_workers=5) as pool:
                successes = list(filter(None, pool.map(attempt, range(5))))
            self.assertEqual(3, len(successes))
            ledger.settle(successes[0], Decimal("0.0123456789"))
            ledger.settle(successes[0], Decimal("0.0123456789"))
            recovered = Budget(ledger.path, Decimal("3"))
            self.assertEqual("6", recovered.today()["reserved_usd"])
            self.assertEqual("0.012345679", recovered.today()["spent_usd"])
            self.assertTrue(recovered.reserve({}))
