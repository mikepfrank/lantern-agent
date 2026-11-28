"""Operator controls and aggregate receipt reports use only private fixture data."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from lantern.history_pilot import active_campaign, pilot_report, start_campaign, stop_campaign
from lantern.history_shadow import open_metrics


class HistoryPilotTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)
        self.directory = self.state / "history-shadow"

    def test_concurrent_start_preserves_finite_window_stop_and_expiry(self):
        self.assertIsNone(active_campaign(self.state))
        self.assertEqual(pilot_report(self.state)["collection"], "off")
        self.assertFalse(self.directory.exists())
        with ThreadPoolExecutor(2) as pool:
            first, second = pool.map(lambda _: start_campaign(self.state, days=1, max_queries=3), range(2))
        self.assertEqual(first, second)
        self.assertEqual(start_campaign(self.state), first)
        self.assertEqual(active_campaign(self.state), first)
        if os.name == "posix":
            self.assertEqual(self.directory.stat().st_mode & 0o777, 0o700)
            self.assertEqual((self.directory / "campaigns.sqlite").stat().st_mode & 0o777, 0o600)
        self.assertFalse(stop_campaign(self.state)["active"])
        self.assertIsNone(active_campaign(self.state))
        next_window = start_campaign(self.state)
        self.assertNotEqual(first["id"], next_window["id"])
        with closing(sqlite3.connect(self.directory / "campaigns.sqlite")) as db, db:
            db.execute("UPDATE campaigns SET until='2001-01-01T00:00:00+00:00' WHERE id=?", (next_window["id"],))
        self.assertIsNone(active_campaign(self.state))
        self.assertEqual(pilot_report(self.state)["collection"], "expired")
        self.assertEqual(pilot_report(self.state, campaign_id=first["id"])["collection"], "stopped")
        with self.assertRaises(ValueError):
            start_campaign(self.state, max_queries=101)
        with self.assertRaises(ValueError):
            start_campaign(self.state, days=8)

    def test_cli_reports_paired_receipts_and_incomplete_usage(self):
        def cli(*args):
            output = subprocess.check_output([sys.executable, "-m", "lantern", "--state", str(self.state),
                                              "history-pilot", *args], text=True, timeout=20)
            return json.loads(output)

        campaign = cli("start", "--max-queries", "2")["campaign"]
        usage = {"calls": 1, "failed_calls": 0, "unknown_cost_calls": 0, "input_tokens": 45,
                 "estimated_cost_usd": "0.0000009", "usd_per_million_input_tokens": "0.02"}
        ranks = [{"ref": "room:7", "offset": 0, "length": 23, "source": "operator"}]
        complete = {"admitted": True, "candidate_passages": 4, "top1_agrees": True, "overlap_fraction": 1,
                    "local_seconds": 0.1, "hosted_seconds": 0.3, "usage": usage, "query_usage": usage,
                    "excluded_passages": 2, "hosted_new_vectors": 0, "local_new_vectors": 3,
                    "local_ranks": ranks, "hosted_ranks": ranks, "limit": 1}
        failed = {"admitted": True, "candidate_passages": 4, "pending_call": True, "usage": {**usage, "failed_calls": 1,
                  "unknown_cost_calls": 1, "input_tokens": 0, "estimated_cost_usd": "0"}}
        with closing(open_metrics(self.state)) as db, db:
            db.execute("INSERT INTO skipped_comparisons VALUES(?,?,?)", (campaign["id"], "oversize", 25))
            for index, status, detail in [(1, "complete", complete), (2, "failed", failed),
                                          (3, "oversize", {"admitted": False, "candidate_passages": 5000})]:
                db.execute("INSERT INTO comparisons(id,pilot,owner,queued_at,status,admitted,details) VALUES(?,?,?,?,?,?,?)",
                           (str(index), campaign["id"], "worker", "2026-01-01T12:00:00Z", status,
                            int(detail["admitted"]), json.dumps(detail)))
        report = cli("results")
        self.assertEqual(report["collection"], "sample_limit_reached")
        self.assertEqual(report["paired_fraction_of_admitted"], .5)
        self.assertEqual(report["paired_latency_seconds"]["local"], {"samples": 1, "median": .1, "p95": .1})
        self.assertEqual(report["top1_agreement"], {"compared": 1, "matching": 1})
        self.assertEqual(report["top_k_overlap"]["mean_fraction"], 1)
        self.assertEqual(report["results"][0]["local_ranks"], ranks)
        self.assertEqual(report["hosted_usage"]["estimated_cost_usd"], "0.0000009")
        self.assertEqual(report["hosted_usage"]["unknown_cost_calls"], 1)
        self.assertEqual(report["hosted_usage"]["unsettled_calls"], 1)
        self.assertEqual(report["hosted_usage"]["query_only_subset"]["input_tokens"], 45)
        self.assertEqual(report["status_counts"]["oversize"], 26)
        self.assertEqual(report["observations"], 28)
        self.assertEqual(report["paired_queries_with_local_only_passages"], 1)
        self.assertEqual(report["paired_wall_seconds_by_cache"]["hosted"]["all_passages_cached"]["samples"], 1)
        self.assertNotIn("results", cli("status"))
        self.assertEqual(cli("stop")["collection"], "stopped")
