from contextlib import closing
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from lantern.history_vectors import SemanticUnavailable, search_passages


class TestEncoder:
    identity = "test-geometry-v1"

    def __init__(self):
        self.encoded = []

    def encode(self, texts):
        self.encoded.extend(texts)
        values = {"question": [0, 4], "mended": [0, 1], "unrelated": [1, 0], "incorrect": [0, -2]}
        return [values[t] for t in texts]


def passage(ref, text, offset=0):
    return {"ref": ref, "offset": offset, "text": text, "author": "operator"}


class HistoryVectorTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name)
        self.mock = TestEncoder()
        self.docs = [passage("room:1", "unrelated"), passage("room:2", "mended", 345)]

    def search(self, docs=None, thread="test", limit=8):
        return search_passages(self.path, thread, "question", self.docs if docs is None else docs,
                               limit, embedder=self.mock)

    def test_ranks_only_current_originals_with_exact_offsets(self):
        first = self.search(limit=1)
        self.assertEqual(first["semantic"]["new_vectors"], 2)
        self.assertEqual(first["matches"], [{"ref": "room:2", "author": "operator", "offset": 345,
                                             "length": 6, "excerpt": "mended", "score": 1}])
        # Restart, narrower filters and an earlier cutoff can all yield a different candidate set.
        self.mock = TestEncoder()
        second = self.search(self.docs[:1])
        self.assertEqual(second["matches"][0]["ref"], "room:1")
        self.assertEqual(second["semantic"]["reused_passages"], 1)
        self.assertEqual(self.mock.encoded, ["question"])
        self.assertEqual(self.search([])["matches"], [])
        self.assertEqual(self.search([passage("room:2", "incorrect", 345)])["matches"][0]["score"], -1)

    def test_weights_threads_and_equal_passages(self):
        duplicate = self.docs + [passage("room:3", "mended")]
        result = self.search(duplicate)
        self.assertEqual(result["semantic"]["new_vectors"], 2)
        self.assertEqual([r["ref"] for r in result["matches"]], ["room:2", "room:3", "room:1"])
        self.assertEqual(self.search(thread="other")["semantic"]["new_vectors"], 2)
        self.mock.identity = "test-geometry-v2"
        self.assertEqual(self.search()["semantic"]["new_vectors"], 2)
        with closing(sqlite3.connect(self.path / "vectors-v1.sqlite")) as db:
            row, = db.execute("SELECT group_concat(name) FROM pragma_table_info('vectors')")
            self.assertEqual(row[0], "thread,model,digest,vector")
        self.assertNotIn(b"mended", (self.path / "vectors-v1.sqlite").read_bytes())

    def test_invalid_model_output_does_not_poison_cache(self):
        original = self.mock.encode
        for invalid in ([], [[1, 2, 3]], [[float("nan"), 1]], [[0, 0]]):
            self.mock.encode = lambda texts: original(texts) if texts == ["question"] else invalid
            with self.assertRaises(SemanticUnavailable):
                self.search(self.docs[:1])
        self.mock.encode = original
        self.assertEqual(self.search()["semantic"]["new_vectors"], 2)

    def test_identical_errors_from_different_tools_retain_provenance(self):
        diagnostic = "Invalid tool arguments."
        docs = [{**passage("result:" + name, diagnostic), "tool": name}
                for name in ("chess_analyze", "import_file")]
        self.mock.encode = lambda texts: [[1, 0] if t.startswith("import_file") else [0, 1] for t in texts]
        found = self.search(docs)
        self.assertEqual(found["semantic"]["new_vectors"], 2)
        self.assertEqual(found["matches"][0]["tool"], "chess_analyze")
        self.assertEqual(found["matches"][0]["excerpt"], diagnostic)

    def test_absent_or_unconfigured_backend(self):
        with patch.dict(os.environ, {"LANTERN_HISTORY_EMBEDDING_MODEL": ""}):
            with self.assertRaisesRegex(SemanticUnavailable, "absolute local"):
                search_passages(self.path, "thread", "q", [])
        with patch.dict(os.environ, {"LANTERN_HISTORY_EMBEDDING_MODEL": str(self.path)}):
            with self.assertRaisesRegex(SemanticUnavailable, "model.onnx"):
                search_passages(self.path, "thread", "q", [])
        self.assertEqual(list(self.path.iterdir()), [])

    @unittest.skipUnless(os.getenv("LANTERN_HISTORY_EMBEDDING_MODEL"), "Optional local MiniLM model is not configured")
    def test_local_model_paraphrase_and_overflow(self):
        docs = [passage("room:1", "The refrigerator stopped working so the dairy spoiled."),
                passage("room:2", "The astronomer measured the brightness of a distant galaxy.")]
        found = search_passages(self.path, "test", "What made the milk go bad?", docs)
        self.assertEqual(found["matches"][0]["ref"], "room:1")
        prefix = "report " * 260
        docs = [passage("room:1", prefix + "butter cheese bread " * 60),
                passage("room:2", prefix + "planets stars galaxies " * 60)]
        found = search_passages(self.path, "test", "galaxies in outer space", docs)
        a, b = found["matches"]
        self.assertEqual(a["ref"], "room:2")
        self.assertGreater(a["score"], b["score"] + 0.05)
