from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from lantern.workspace import MAX_BYTES, MAX_TEXT, workspace_edit_evidence, workspace_tool


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "files"
        self.root.mkdir()
        self.private = self.root.parent / "private.txt"
        self.private.write_text("private", encoding="utf-8")

    def call(self, name, **args):
        return workspace_tool(self.root, "workspace_" + name, args)

    def test_new_file_unicode_pages_and_conflict_checked_replace(self):
        path = "projects/lantern/notes.md"
        first = self.call("write", path=path, text="🕯\nfirst")
        self.assertEqual((self.root / path).read_bytes(), "🕯\nfirst".encode())
        part = self.call("read", path=path, length=2)
        self.assertEqual(part["text"], "🕯\n")
        self.assertEqual((part["size_chars"], part["size_bytes"], part["next_offset"]), (7, 10, 2))
        self.assertEqual(self.call("read", path=path, offset=part["next_offset"])["text"], "first")
        end = self.call("read", path=path, offset=part["size_chars"])
        self.assertEqual((end["text"], end["next_offset"]), ("", None))
        self.assertEqual(part["sha256"], first["sha256"])
        self.assertIn("error", self.call("write", path=path, text="overwrite"))
        second = self.call("write", path=path, text="second", expected_sha256=part["sha256"])
        self.assertNotEqual(second["sha256"], first["sha256"])
        self.assertIn("error", self.call("write", path=path, text="stale", expected_sha256=part["sha256"]))
        self.assertEqual(self.call("read", path=path)["text"], "second")

    def test_paginated_sorted_listing(self):
        for path in ("z", "a/k", "b"):
            self.call("write", path=path, text="")
        a = self.call("list", limit=2)
        self.assertEqual(a["entries"], [{"name": "a", "directory": True, "size_bytes": None},
                                        {"name": "b", "directory": False, "size_bytes": 0}])
        b = self.call("list", path=".", offset=a["next_offset"])
        self.assertEqual(b["entries"], [{"name": "z", "directory": False, "size_bytes": 0}])
        self.assertIsNone(b["next_offset"])
        self.assertEqual(self.call("list", path="a")["entries"],
                         [{"name": "k", "directory": False, "size_bytes": 0}])

    def test_copy_read_prefix_to_replace_and_reject_inexact_or_stale_prefixes(self):
        path = "note"
        saved = self.call("write", path=path, text="multiple pages")
        read = self.call("read", path=path, offset=3, length=2)
        self.assertEqual(read["sha256_prefix"], saved["sha256"][:12])
        self.assertEqual(saved["sha256_prefix"], read["sha256_prefix"])
        for invalid in (read["sha256"][:11], "g" * 12, " " + read["sha256_prefix"], read["sha256"] + "0"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.call("write", path=path, text="invalid", expected_sha256=invalid)
        wrong_suffix = read["sha256_prefix"] + ("0" if read["sha256"][12] != "0" else "1")
        self.assertIn("error", self.call("write", path=path, text="invalid", expected_sha256=wrong_suffix))
        updated = self.call("write", path=path, text="new", expected_sha256=read["sha256_prefix"].upper())
        self.assertEqual(updated["sha256_prefix"], updated["sha256"][:12])
        self.assertIn("error", self.call("write", path=path, text="stale", expected_sha256=read["sha256_prefix"]))
        self.assertIn("error", self.call("write", path="absent", text="stale", expected_sha256=read["sha256_prefix"]))
        self.assertFalse((self.root / "absent").exists())
        self.assertEqual(self.call("read", path=path)["text"], "new")

    def test_listing_reports_file_sizes(self):
        self.call("write", path="notes/big.md", text="\U0001F56F" * 100)
        self.call("write", path="notes/empty.md", text="")
        sizes = {e["name"]: e["size_bytes"] for e in self.call("list", path="notes")["entries"]}
        self.assertEqual(sizes, {"big.md": 400, "empty.md": 0})
        top = self.call("list", path=".")["entries"]
        self.assertEqual(top, [{"name": "notes", "directory": True, "size_bytes": None}])

    def test_targeted_edits_preserve_utf8_line_endings_and_can_delete(self):
        original = "\ufeffStart\r\nrepeat\nrepeat\r\nlast 🕯"
        version = self.call("write", path="note", text=original)
        saved = self.call("append", path="note", text=" next\n", expected_suffix="last 🕯",
                          expected_sha256=version["sha256_prefix"])
        self.assertEqual((self.root / "note").read_bytes(), (original + " next\n").encode())
        self.assertIn("error", self.call("append", path="note", text="again", expected_suffix="last 🕯"))
        self.assertIn("error", self.call("append", path="note", text="again", expected_sha256=version["sha256"]))
        self.call("replace", path="note", find="\nrepeat\r\n", replace="\nnew\r\n", expected_sha256=saved["sha256"])
        self.call("replace", path="note", find=" 🕯", replace="")
        self.assertEqual((self.root / "note").read_bytes(), "\ufeffStart\r\nrepeat\nnew\r\nlast next\n".encode())

    def test_reject_missing_ambiguous_overlapping_or_empty_match(self):
        self.call("write", path="note", text="aaaa")
        for find in ("z", "aa", "aaa"):
            with self.subTest(find=find):
                self.assertIn("error", self.call("replace", path="note", find=find, replace="new"))
        with self.assertRaises(ValueError):
            self.call("replace", path="note", find="", replace="new")
        with self.assertRaises(ValueError):
            self.call("append", path="note", expected_suffix="", text="new")
        self.assertEqual((self.root / "note").read_bytes(), b"aaaa")
        for path in ("absent", "missing/note"):
            for tool, change in (("append", {"text": "x"}), ("replace", {"find": "x", "replace": ""})):
                self.assertIn("error", self.call(tool, path=path, **change))
        self.assertEqual([p.name for p in self.root.iterdir()], ["note"])

    def test_edits_bound_total_bytes_and_require_valid_utf8(self):
        file = self.root / "log"
        file.write_bytes(b"Z" + b"A" * (MAX_BYTES - 5))
        self.call("append", path="log", text="🕯")
        full = file.read_bytes()
        self.assertEqual(len(full), MAX_BYTES)
        self.assertIn("error", self.call("append", path="log", text="X"))
        self.assertIn("error", self.call("replace", path="log", find="Z", replace="ZZ"))
        self.assertEqual(file.read_bytes(), full)
        file.write_bytes(b"Z\xff")
        self.assertIn("error", self.call("append", path="log", text="X"))
        self.assertIn("error", self.call("replace", path="log", find="Z", replace="X"))
        self.assertEqual(file.read_bytes(), b"Z\xff")

    def test_reject_traversal_device_names_and_invalid_inputs(self):
        for path in ("../private.txt", "/a", "a/../x", r"..\x", "a:stream", "aux.txt", "foo/CON", "a//b",
                     "NUL", "./x", "dir./x", ".lantern-tmp-0", "x\0"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.call("write", path=path, text="")
        for args in ({"length": False}, {"length": 8001}, {"offset": -1}, {"offset": 1.5}):
            with self.subTest(args=args):
                self.assertIn("integer offset", self.call("read", path="a", **args)["error"])
        for args in ({"path": []}, {"offset": 0, "other": ""}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.call("read", **{"path": "a", **args})
        with self.assertRaises(ValueError):
            self.call("write", path="a", text="." * (MAX_TEXT + 1))
        with self.assertRaises(ValueError):
            self.call("write", path="a", text="x", expected_sha256=None)
        self.assertIn("error", self.call("read", path="absent"))
        self.assertEqual(list(self.root.iterdir()), [])

    def test_hardlinked_private_file_is_rejected(self):
        try:
            os.link(self.private, self.root / "link")
        except PermissionError:
            if os.name == "nt":
                self.skipTest("The Windows sandbox disallows creating hard links.")
            raise
        for operation, args in (("read", {}), ("write", {"text": "changed"}), ("append", {"text": "extra"}),
                                ("replace", {"find": "private", "replace": "new"})):
            with self.subTest(operation=operation):
                result = self.call(operation, path="link", **args)
                self.assertEqual(set(result), {"path", "error"})
                self.assertIn("singly linked, regular", result["error"])
        listed = {e["name"]: e["size_bytes"] for e in self.call("list", path=".")["entries"]}
        self.assertIsNone(listed["link"])
        self.assertEqual(self.private.read_text(), "private")

    def test_symlink_target_and_symlink_directory_are_rejected(self):
        try:
            (self.root / "link").symlink_to(self.private)
            (self.root / "folder").symlink_to(self.root.parent, target_is_directory=True)
        except OSError as exc:
            if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
                self.skipTest("Creating Windows symlinks requires developer mode or local privilege.")
            raise
        for name, args in (("read", {"path": "link"}), ("write", {"path": "link", "text": "x"}),
                           ("read", {"path": "folder"})):
            with self.subTest(name=name, args=args):
                self.assertIn("singly linked, regular", self.call(name, **args)["error"])
        for name, args in (("read", {"path": "folder/private.txt"}), ("list", {"path": "folder"}),
                           ("write", {"path": "folder/new.txt", "text": "x"})):
            with self.subTest(name=name, args=args), self.assertRaises(ValueError):
                self.call(name, **args)
        self.assertEqual(self.private.read_text(), "private")
        self.assertFalse((self.root.parent / "new.txt").exists())

    def test_directory_diagnostic_reaches_reads_edits_and_previews(self):
        (self.root / "notes").mkdir()
        result = self.call("read", path="notes")
        self.assertEqual(set(result), {"path", "error"})
        self.assertIn("directory", result["error"])
        self.assertIn("workspace_list", result["error"])
        self.assertEqual(self.call("read", path="."), {"path": ".", "error": result["error"]})
        for tool, args in (("write", {"text": "x"}), ("append", {"text": "x"}),
                           ("replace", {"find": "x", "replace": ""})):
            with self.subTest(tool=tool):
                self.assertEqual(self.call(tool, path="notes", **args), result)
                preview = workspace_edit_evidence(self.root, {"path": "notes", **args}, "workspace_" + tool)
                self.assertEqual(preview, {"status": "unavailable", "complete": False, "reason": result["error"]})
        self.assertTrue((self.root / "notes").is_dir())

    def test_oversize_and_changed_files_return_only_vetted_diagnostics(self):
        path = self.root / "sample"
        path.write_bytes(b"small")
        with patch("lantern.workspace.os.path.samestat", return_value=False):
            changed = self.call("read", path="sample")
        self.assertEqual(set(changed), {"path", "error"})
        self.assertIn("changed while opening", changed["error"])

        before_growth = path.stat()
        path.write_bytes(b"X" * (MAX_BYTES + 1))
        oversized = self.call("read", path="sample", length=1)
        self.assertEqual(set(oversized), {"path", "error"})
        self.assertIn(str(MAX_BYTES), oversized["error"])
        with patch("lantern.workspace.os.fstat", return_value=before_growth):
            self.assertEqual(self.call("read", path="sample", length=1), oversized)

    def test_failed_replacement_retains_original_and_removes_temporary(self):
        old = self.call("write", path="note", text="original")
        with patch("lantern.workspace.os.replace", side_effect=OSError("test")), self.assertRaises(ValueError):
            self.call("write", path="note", text="new", expected_sha256=old["sha256"])
        self.assertEqual(self.call("read", path="note")["text"], "original")
        self.assertEqual([p.name for p in self.root.iterdir()], ["note"])

    def test_concurrent_edits_can_commit_only_one_revision(self):
        initial = self.call("write", path="note", text="original")
        with ThreadPoolExecutor(max_workers=2) as pool:
            changes = [pool.submit(self.call, "write", path="note", text=value, expected_sha256=initial["sha256_prefix"])
                       for value in ("first", "second")]
            results = [call.result() for call in changes]
        self.assertEqual(sum("sha256" in result for result in results), 1)
        self.assertEqual(sum("error" in result for result in results), 1)
        self.assertIn(self.call("read", path="note")["text"], ("first", "second"))
