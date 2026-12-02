from contextlib import closing
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from lantern.budget import Budget
from lantern.rolling_compare import compare_trial_receipts


class MatchedReceiptTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.manifest = self.root / "steps.json"
        self.ledgers = {arm: self.root / arm / "usage.sqlite" for arm in ("compaction", "batched")}
        self.budgets = {arm: Budget(path, Decimal("0.1")) for arm, path in self.ledgers.items()}

    def receipt(self, arm, price, tokens, cached, ttft, provider="Fixture A", outcome="usable", *, mode=None):
        budget = self.budgets[arm]
        key = budget.reserve({"provider": {}, "input": "fixture private content", "tools": [],
                              "max_output_tokens": 10}, thread="test", batch_id=1)
        with closing(sqlite3.connect(budget.path)) as db, db:
            db.execute("UPDATE request_context SET mode=? WHERE request_id=?", (mode or arm, key))
        budget.finish(key, Decimal(price) if price is not None else None,
                      status="completed" if outcome == "usable" else "failed", ms=400, charge_source="openrouter",
                      evidence={"provider": provider, "input_tokens": tokens, "cache_reads": cached,
                                "first_token_ms": ttft, "request_outcome": outcome})
        return key

    def compare(self, pairs):
        self.manifest.write_text(json.dumps({"steps": pairs}), encoding="utf-8")
        return compare_trial_receipts(self.manifest, self.ledgers)

    def test_explicit_pairs_include_failed_calls_and_handle_provider_switch_and_partial_receipts(self):
        a = self.receipt("compaction", ".12", 20, 10, 180)
        b = self.receipt("compaction", ".07", 80, 80, 90, outcome="timeout")
        # In the opposite order in the independent ledger.
        y = self.receipt("batched", None, 25, None, None, provider="Fixture B", outcome="failed")
        x = self.receipt("batched", "0", 15, 0, 110)
        with closing(sqlite3.connect(self.ledgers["batched"])) as db, db:
            db.execute("UPDATE request_context SET estimated_opaque_bytes_per_token=4 WHERE request_id=?", (x,))
        wrong = self.receipt("batched", ".04", 55, 2, 120, mode="compaction")
        result = self.compare([{"step": "trial.1", "compaction": a, "batched": x},
                               {"step": "trial.2", "compaction": b, "batched": y},
                               {"step": "trial.3", "compaction": None, "batched": wrong},
                               {"step": "trial.4", "compaction": "0" * 32, "batched": None}])
        self.assertEqual(result["matched_steps"], 2)
        self.assertEqual(result["steps"][0]["arms"]["batched"]["estimated_opaque_bytes_per_token"], 4)
        self.assertIsNone(result["steps"][1]["arms"]["batched"]["estimated_opaque_bytes_per_token"])
        self.assertEqual(result["provider_agreement"], {"known_steps": 2, "agreeing_steps": 1})
        self.assertEqual(result["route_agreement"]["agreeing_steps"], 2)
        control = result["matched_manifest_steps"]["compaction"]
        self.assertEqual(control["total_spend_usd"], "0.19")
        self.assertEqual(control["completion_coverage"], 0.5)
        self.assertEqual(control["outcomes"], {"usable": 1, "timeout": 1})
        self.assertEqual(control["cache_fraction"], .9)
        self.assertEqual(control["median_ttft_ms"], 135)
        rolling = result["matched_manifest_steps"]["batched"]
        self.assertEqual(rolling["known_spend_usd"], "0")
        self.assertIsNone(rolling["total_spend_usd"])
        self.assertEqual(rolling["cache_samples"], 1)
        self.assertEqual(result["all_manifest_steps"]["compaction"]["completion_coverage"], .25)
        self.assertIsNone(result["all_manifest_steps"]["compaction"]["total_spend_usd"])
        self.assertEqual(result["steps"][2]["arms"]["batched"]["link"], "mode_mismatch")
        self.assertIsNone(result["steps"][3]["same_provider"])
        self.assertNotIn("fixture private content", json.dumps(result))

    def test_old_unattributed_receipt_is_visible_but_cannot_enter_matched_spend(self):
        legacy = self.root / "legacy.sqlite"
        key = "f" * 32
        with closing(sqlite3.connect(legacy)) as db, db:
            db.execute("CREATE TABLE requests (id TEXT PRIMARY KEY, day TEXT, reserved INTEGER, actual INTEGER)")
            db.execute("INSERT INTO requests VALUES (?, '2026-01-01', 100, 5)", (key,))
        self.ledgers["compaction"] = legacy
        report = self.compare([{"step": "one", "compaction": key, "batched": None}])
        self.assertEqual(report["steps"][0]["arms"]["compaction"]["link"], "unknown_mode")
        self.assertEqual(report["matched_steps"], 0)
        self.assertIsNone(report["all_manifest_steps"]["compaction"]["total_spend_usd"])
        with closing(sqlite3.connect(legacy)) as db:
            self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(), [("requests",)])

    def test_refuse_duplicate_ids_steps_unexpected_keys_and_shared_ledger(self):
        key = "c" * 32
        step = {"step": "turn1", "compaction": key, "batched": None}
        for data in ([step, step], [step, {**step, "step": "turn2"}], [dict(step, extra="content")],
                     [{**step, "compaction": "not-an-id"}], []):
            with self.subTest(data=data), self.assertRaises(ValueError):
                self.compare(data)
        self.ledgers["batched"] = self.ledgers["compaction"]
        with self.assertRaisesRegex(ValueError, "distinct"):
            self.compare([step])
