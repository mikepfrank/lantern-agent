import json
import unittest

from lantern.rolling_trial import run_rehearsal


class RollingTrialTests(unittest.TestCase):
    def test_matched_synthetic_dispatches_resume_and_switch_back(self):
        report = run_rehearsal()
        self.assertEqual(report["provider_requests"], 0)
        self.assertIsNone(report["cache_reads"])
        self.assertNotIn("Seed 1.", json.dumps(report))
        self.assertNotIn("Reading 2.", json.dumps(report))
        modes = report["arms"]
        control = modes["compaction"]
        self.assertEqual(control["cursor_restores"], 0)
        self.assertEqual(control["evicted_items_by_dispatch"], [None] * 10)
        for mode in ("max_fit", "batched"):
            arm = modes[mode]
            self.assertEqual(arm["cursor_restores"], 3)
            self.assertEqual(arm["mismatched_inputs_rejected"], 1)
            self.assertEqual(arm["settled_fixture_receipts"], 10)
            self.assertTrue(any(n and n > 0 for n in arm["evicted_items_by_dispatch"]))
            self.assertEqual(arm["evicted_items_by_dispatch"][-2:], [None, None])
            self.assertEqual(arm["retained_items_by_dispatch"][-2:],
                             control["retained_items_by_dispatch"][-2:])
