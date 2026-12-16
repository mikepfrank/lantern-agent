"""Exercise selective GitHub transfer without network or room access."""

import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from deploy.coding import receive_clone
from lantern import repository_fetch as fetch


REPO = "study/public"
ID = 777
TIP = "a" * 40
TREE = "b" * 40


def blob(path, content):
    digest = hashlib.sha1(f"blob {len(content)}\0".encode() + content).hexdigest()
    return {"path": path, "size_bytes": len(content), "sha": digest}


def response(entries, **fields):
    data = {"sha": TREE, "truncated": False, "tree": entries, **fields}
    return BytesIO(json.dumps(data).encode())


class TreeTests(TestCase):
    def test_literal_paths(self):
        for name in ("foo .git/a+b", "f/é.md", "d/" * 23 + "a", "a" * 255 + "/" + "b" * 128):
            self.assertEqual(fetch.check_path(name), name)
        for name in (None, "/bad", "", ".", "..", "a/./b", "a/b/..", "a/.GiT/config",
                     "a\\b", "x\n", "a\0", "\udfff", "a//b", "x/", "x/" * 24 + "a",
                     "é" * 128, "a" * 255 + "/" + "b" * 129):
            with self.subTest(path=name), self.assertRaises(ValueError):
                fetch.check_path(name)

    def test_list_by_numeric_identity_keeps_link_modes_and_discards_untrusted_urls(self):
        entries = [
            {"path": "p", "mode": "040000", "type": "tree", "sha": TREE},
            {"path": "p/a", "mode": "100755", "type": "blob", "size": 5, "sha": TIP},
            {"path": "s", "mode": "120000", "type": "blob", "size": 0, "sha": TREE},
            {"path": "m", "mode": "160000", "type": "commit", "sha": TIP},
        ]
        data = [{**entry, "url": "http://localhost/untrusted"} for entry in entries]
        with patch.object(fetch, "_repository", return_value={"id": ID}), \
                patch.object(fetch, "_response", return_value=response(data)) as api:
            self.assertEqual(fetch._tree(REPO, ID, TIP, True), entries)
        self.assertEqual(api.call_args.args, ("api.github.com", "GET", f"/repositories/{ID}/git/trees/{TIP}?recursive=1"))
        self.assertNotIn("Authorization", api.call_args.kwargs["headers"])

    def test_invalid_tree_or_truncation_stops_all_delivery(self):
        entry = {"path": "a", "mode": "100644", "type": "blob", "size": 1, "sha": TIP}
        nested = dict(entry, path="a/b")
        bad = [
            response([entry], truncated=True), response([entry], truncated=0),
            response([entry], sha="wrong"), response([entry, entry]), response([None]),
            response([entry, nested]), response([nested]), response([dict(entry, size=-1)]),
            response([dict(entry, size=True)]), response([dict(entry, mode="040000")]),
            response([dict(entry, type="tree")]), response([dict(entry, path=".git/info")]),
            response([dict(entry, sha="no")]), response([dict(entry, mode=[])]),
        ]
        with patch.object(fetch, "_repository", return_value={"id": ID}):
            for r in bad:
                with self.subTest(data=r.getvalue()), patch.object(fetch, "_response", return_value=r), \
                        self.assertRaises(ValueError):
                    fetch._tree(REPO, ID, TIP, True)
            with patch.object(fetch, "MAX_TREE_BYTES", 10), patch.object(fetch, "_response", return_value=response([])), \
                    self.assertRaisesRegex(ValueError, "metadata"):
                fetch._tree(REPO, ID, TIP, False)
            with patch.object(fetch, "MAX_TREE_ENTRIES", 0), \
                    patch.object(fetch, "_response", return_value=response([entry])), \
                    self.assertRaisesRegex(ValueError, "25,000"):
                fetch._tree(REPO, ID, TIP, True)
            with patch.object(fetch, "_response", return_value=response([nested])), self.assertRaises(ValueError):
                fetch._tree(REPO, ID, TIP, False)

    def test_identity_change_refuses_tree_or_payload(self):
        with patch.object(fetch, "_repository", return_value={"id": ID + 1}), patch.object(fetch, "_response") as api:
            with self.assertRaisesRegex(ValueError, "identity"):
                fetch._tree(REPO, ID, TIP, False)
            with self.assertRaisesRegex(ValueError, "identity"):
                fetch._download(REPO, ID, TIP, [blob("a", b"")], BytesIO())
            api.assert_not_called()
        with patch.object(fetch, "_repository", side_effect=[{"id": ID}, {"id": ID + 1}]), \
                patch.object(fetch, "_response", return_value=BytesIO()), self.assertRaisesRegex(ValueError, "identity"):
            fetch._download(REPO, ID, TIP, [blob("a", b"")], BytesIO())


class BlobTests(TestCase):
    def test_binary_stream_manifest_digest_and_exact_public_path(self):
        contents = [bytes(range(256)) * 520, b""]
        name = "a folder/%2f&#é.pdf"
        files = [blob(name, contents[0]), blob("empty", b"")]
        output = BytesIO()
        with patch.object(fetch, "_repository", return_value={"id": ID}), \
                patch.object(fetch, "_response", side_effect=[BytesIO(b) for b in contents]) as api:
            result = fetch._download(REPO, ID, TIP, files, output)
        self.assertEqual([c.args for c in api.call_args_list], [
            ("raw.githubusercontent.com", "GET", f"/{REPO}/{TIP}/a%20folder/%252f%26%23%C3%A9.pdf"),
            ("raw.githubusercontent.com", "GET", f"/{REPO}/{TIP}/empty")])
        header, data = output.getvalue().split(b"\n", 1)
        self.assertEqual(json.loads(header), {"repository": REPO, "commit": TIP, "files": files})
        self.assertEqual(data, b"".join(contents))
        self.assertEqual(result["size_bytes"], len(output.getvalue()))
        self.assertEqual(result["sha256"], hashlib.sha256(output.getvalue()).hexdigest())
        self.assertEqual(result["files"], [{**item, "sha256": hashlib.sha256(data).hexdigest()}
                                          for item, data in zip(files, contents)])
        with TemporaryDirectory() as tmp:
            output.seek(0)
            receive_clone.write_selection(output, Path(tmp), REPO, TIP, result["sha256"])
            for item, content in zip(files, contents):
                self.assertEqual((Path(tmp) / item["path"]).read_bytes(), content)

    def test_short_long_or_other_blob(self):
        with patch.object(fetch, "_repository", return_value={"id": ID}):
            for body in (b"ab", b"abx", b"abcd"):
                with self.subTest(body=body), patch.object(fetch, "_response", return_value=BytesIO(body)), \
                        self.assertRaisesRegex(ValueError, "Git"):
                    fetch._download(REPO, ID, TIP, [blob("x", b"abc")], BytesIO())

    def test_selection_shape_and_caps(self):
        x = blob("a", b"x")
        full = [{**x, "path": str(i), "size_bytes": 16 * 1024 * 1024} for i in range(4)]
        self.assertEqual(fetch._selection(full), full)
        for bad in ([x, x], [{**x, "path": "b"}, x], [x, dict(x, path="a/b")], [], [x] * 65,
                    [dict(x, size_bytes=16 * 1024 * 1024 + 1)], [dict(x, size_bytes=True)], [dict(x, size_bytes=-1)],
                    [dict(x, sha=TIP[:20])], [dict(x, path="../a")], [dict(x, mode="120000")], full + [x]):
            with self.subTest(bad=bad[:3]), self.assertRaises(ValueError):
                fetch._selection(bad)

    def test_child_environment_deadlines_and_cleanup(self):
        with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("child", 1)) as proc:
            with self.assertRaisesRegex(ValueError, "75-second"):
                fetch.list_tree(REPO, ID, TIP)
            for args in [(REPO, True, TIP), (REPO, ID, "../HEAD"), ("https://bad.site", ID, TIP)]:
                with self.assertRaises(ValueError):
                    fetch.list_tree(*args)
            self.assertEqual(proc.call_count, 1)

        def child(argv, *, input, stdout, stderr, env, timeout, check):
            self.assertEqual(set(env) - {"SystemRoot", "WINDIR"}, set())
            self.assertIn("-I", argv)
            self.assertEqual(json.loads(input), {"op": "fetch", "repo": REPO, "repository_id": ID,
                                                "commit": TIP, "files": [blob("file", b"data")]})
            self.assertEqual(timeout, 180)
            stdout.write(b"incomplete")
            stdout.flush()
            return subprocess.CompletedProcess(argv, 0, stderr=b'{"error":"fixture interrupted"}')

        with TemporaryDirectory() as tmp, patch.dict(os.environ, GITHUB_TOKEN="private"), \
                patch.object(subprocess, "run", child):
            path = Path(tmp, "private-staging")
            with self.assertRaisesRegex(ValueError, "fixture interrupted"):
                fetch.fetch_selection(REPO, ID, TIP, [blob("file", b"data")], path)
            self.assertEqual(path.read_bytes(), b"")
