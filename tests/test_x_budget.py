from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import tempfile
import threading
import unittest

from lantern.x_budget import CURSOR_SECONDS, MAX_CURSORS, XBudget, XBudgetError


class XBudgetTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now = datetime(2026, 12, 5, 23, 59, 59, tzinfo=timezone.utc)
        self.meter = self.open("0.150")

    def open(self, limit):
        return XBudget(self.state, Decimal(limit), clock=lambda: self.now)

    def test_uncertain_outcome_holds_budget_across_restart_and_late_settlement(self):
        ticket = self.meter.reserve(10)
        restored = self.open("0.150")
        self.assertEqual(restored.status(), {"day_utc": "2026-12-05", "limit_usd": "0.150",
                                             "estimated_usd": "0.000", "held_usd": "0.150", "available_usd": "0"})
        receipt = restored.hold(ticket)
        self.assertEqual((receipt["status"], receipt["estimated_usd"], receipt["held_usd"]),
                         ("unconfirmed", None, "0.150"))
        with self.assertRaisesRegex(XBudgetError, "remaining X allowance"):
            restored.reserve(1)
        self.now += timedelta(seconds=1)
        restored.reserve(10)
        final = restored.settle(ticket, 10, 1)
        self.assertEqual((final["day_utc"], final["estimated_usd"], final["held_usd"]),
                         ("2026-12-05", "0.060", "0.000"))
        self.assertEqual(final, restored.settle(ticket, 10, 1))
        self.assertEqual(final, restored.hold(ticket))
        with self.assertRaisesRegex(XBudgetError, "Conflicting"):
            restored.settle(ticket, 0, 0)
        with self.assertRaisesRegex(XBudgetError, "2026-12-06"):
            restored.reserve(1)

    def test_charge_includes_extra_resources_and_zero_results_release_reservation(self):
        self.meter.settle(self.meter.reserve(10), 0, 0)
        ticket = self.meter.reserve(10)
        self.assertEqual(self.meter.settle(ticket, 11, 12)["estimated_usd"], "0.175")
        with self.assertRaisesRegex(XBudgetError, "remaining X allowance"):
            self.meter.reserve(1)
        with self.assertRaisesRegex(XBudgetError, "Unknown X usage"):
            self.meter.hold("missing")

    def test_last_reservation_cannot_be_raced(self):
        meter = self.open("0.015")
        start = threading.Barrier(5)

        def reserve():
            start.wait(timeout=5)
            try:
                return meter.reserve(1)
            except XBudgetError:
                return None

        with ThreadPoolExecutor(max_workers=5) as pool:
            handles = list(pool.map(lambda _: reserve(), range(5)))
        self.assertEqual(1, sum(handle is not None for handle in handles))

    def test_unconfigured_paused_and_invalid_amounts(self):
        for amount in (None, "1.00", Decimal("-1"), Decimal("NaN"), Decimal("Infinity")):
            with self.subTest(amount=amount), self.assertRaises(XBudgetError):
                XBudget(self.state, amount)
        with self.assertRaises(XBudgetError):
            self.open("0").reserve(1)
        for count in (True, -1, 0, 101):
            with self.subTest(count=count), self.assertRaises(XBudgetError):
                self.meter.reserve(count)

    def test_opaque_cursor_survives_restart_scoped_to_thread_and_original_bounds(self):
        saved = dict(query="in_reply_to_tweet_id:123", relation="replies", anchor="123",
                     next_token="private-X-token", end_time="2026-12-03T00:00:00Z")
        handle = self.meter.save_cursor("room-a", **saved)
        self.assertRegex(handle, r"^[0-9a-f]{16}$")
        restored = self.open("0.150")
        self.assertEqual(restored.resolve_cursor("room-a", handle), saved)
        with self.assertRaisesRegex(XBudgetError, "unknown or expired"):
            restored.resolve_cursor("room-b", handle)
        self.now += timedelta(seconds=CURSOR_SECONDS)
        with self.assertRaisesRegex(XBudgetError, "unknown or expired"):
            restored.resolve_cursor("room-a", handle)

    def test_oldest_handle_expires_when_cache_fills(self):
        saved = dict(query="topic", relation="search", anchor="", next_token="X-next")
        handles = [self.meter.save_cursor("room", **saved) for _ in range(MAX_CURSORS + 1)]
        with self.assertRaises(XBudgetError):
            self.meter.resolve_cursor("room", handles[0])
        self.assertEqual(self.meter.resolve_cursor("room", handles[1])["query"], "topic")
        with self.assertRaises(XBudgetError):
            self.meter.save_cursor("room", **{**saved, "next_token": "bad\nvalue"})
