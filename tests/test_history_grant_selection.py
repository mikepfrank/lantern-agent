import json
import unittest

from lantern.history_selection import _eligible_ranges


class GrantSelectionTests(unittest.TestCase):
    def test_scoped_status_keeps_current_metadata_at_original_offsets(self):
        for tool in ("file_import_status", "repository_clone_status"):
            with self.subTest(tool=tool):
                text = json.dumps({
                    "id": 7, "purpose": 'Check the "receipts" field',
                    "receipts": [{"sha256": "old-delivery", "status": "approved"}],
                    "status": "approved", "mode": "standing",
                }, indent=2)
                row = {"source": "result", "tool": tool, "text": text}
                opening, closing = _eligible_ranges(row, manual=False)
                self.assertEqual(text[slice(*opening)], '"id": 7,\n  "purpose": "Check the \\"receipts\\" field"')
                self.assertEqual(text[slice(*closing)], '"status": "approved",\n  "mode": "standing"')
                self.assertGreater(closing[0], text.index("old-delivery"))
                self.assertEqual(_eligible_ranges(row, manual=True), [(0, len(text))])

    def test_status_listings_and_individual_deliveries_remain_distinct(self):
        for tool, delivery in (("file_import_status", "import_file"), ("repository_clone_status", "clone_repository")):
            with self.subTest(tool=tool):
                text = '{"recent_requests": [{"status": "approved"}]}'
                row = {"source": "result", "tool": tool, "text": text}
                self.assertEqual(_eligible_ranges(row, manual=False), [])
                self.assertEqual(_eligible_ranges(row, manual=True), [(0, len(text))])
                row["text"] = '{"receipts": [{"size_bytes": 37}]}'
                self.assertEqual(_eligible_ranges(row, manual=False), [])
                row.update(tool=delivery, text='{"grant_id": 7, "size_bytes": 37}')
                self.assertEqual(_eligible_ranges(row, manual=False), [(0, len(row["text"]))])
