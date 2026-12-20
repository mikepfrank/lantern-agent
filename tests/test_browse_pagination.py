"""Page through a saved directory using only the returned continuation fields."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from lantern import repository_selection as selection
from lantern.clone_grants import CloneGrants


class BrowsePaginationTests(unittest.TestCase):
    def test_continue_child_listing_without_reopening_directory_or_refetching(self):
        grants = CloneGrants(Path(self.enterContext(TemporaryDirectory())))
        tip = "a" * 40
        grant = grants._request("example/repo", 42, "main", tip, "Read papers.")["id"]
        grants.decide(grant, "allow_once")
        folder = {"path": "study", "type": "tree", "mode": "040000", "sha": "b" * 40}
        files = [{"path": f"{n}.lean", "type": "blob", "mode": "100644",
                  "sha": "c" * 40, "size": 15} for n in range(51)]

        def browse(args):
            facts = selection.selection_evidence(grants, "browse_repository", args)
            self.assertEqual(facts["target_commit"], tip)
            return selection.browse_repository(grants, args, tip)

        with patch.object(selection, "list_tree", side_effect=[[folder], files]) as fetch:
            parent = browse({"grant_id": grant, "approved_revision": True})
            first = browse({"grant_id": grant, "listing_id": parent["listing_id"],
                            "directory": 1, "recursive": True, "query": ".LeAn"})
            self.assertNotEqual(first["listing_id"], parent["listing_id"])
            self.assertEqual(first["next_page_args"], {"grant_id": grant, "listing_id": first["listing_id"],
                                                       "offset": 24, "query": ".LeAn"})
            second = browse(first["next_page_args"])
            last = browse(second["next_page_args"])
            self.assertEqual([first["next_offset"], second["next_offset"], last["next_offset"]], [24, 48, None])
            self.assertNotIn("next_page_args", last)
            self.assertEqual([e["entry"] for p in (first, second, last) for e in p["untrusted_entries"]],
                             list(range(1, 52)))
            plain = browse({"grant_id": grant, "listing_id": first["listing_id"]})
            self.assertEqual(plain["next_page_args"], {"grant_id": grant, "listing_id": first["listing_id"],
                                                       "offset": 24})
            with self.assertRaisesRegex(ValueError, "52 exceeds the 51 matches"):
                browse(dict(plain["next_page_args"], offset=52))
            self.assertEqual(fetch.call_count, 2)

    def test_turn_914_incompatible_options_explain_the_correction(self):
        valid = {"grant_id": 17, "listing_id": 46, "offset": 24}
        for field, value in (("directory", 4), ("recursive", False), ("approved_revision", False)):
            with self.subTest(field=field), self.assertRaises(ValueError) as exc:
                selection._browse_args({**valid, field: value})
            message = str(exc.exception)
            self.assertIn("Omit directory, recursive and approved_revision", message)
            self.assertIn("next_offset as offset", message)
            self.assertIn("returned listing_id", message)
        selection._browse_args(valid)

    def test_offset_diagnostics_and_bounds(self):
        base = {"grant_id": 17, "listing_id": 46}
        for value in (-1, 25001, True, None, "24"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "integer offset"):
                selection._browse_args(dict(base, offset=value))
        with self.assertRaisesRegex(ValueError, "next_offset as offset"):
            selection._browse_args(dict(base, next_offset=24))
        with self.assertRaisesRegex(ValueError, "listing_id"):
            selection._browse_args({"grant_id": 17, "offset": 24})
        selection._browse_args(dict(base, offset=0, directory=4, recursive=True))
        selection._browse_args(dict(base, offset=25000))
