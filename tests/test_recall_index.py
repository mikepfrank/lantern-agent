from contextlib import closing
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from lantern import recall_index as index
from lantern.recall_rank import rank, terms


REPORT = "A man is riding a bicycle."
QUERY = "a guy rides a bike"
OTHER = "Rainfall increased during winter."


def passage(number, text, kind="report"):
    return {"ref": f"room:{number}", "at": f"2026-12-01T00:00:{number:02d}.000000+00:00",
            "kind": kind, "text": text, "turn": number, "offset": 0}


class FixtureEncoder:
    identity = "fixture-v1"

    def __init__(self):
        self.encoded = []

    def encode(self, texts):
        self.encoded.extend(texts)
        return [[3, 0] if text in (REPORT, QUERY) else [0, 2] for text in texts]


class RecallIndexTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory()))
        with closing(sqlite3.connect(self.state / "chat.sqlite")) as db, db:
            db.execute("CREATE TABLE room(id INTEGER PRIMARY KEY, thread_id TEXT)")
            db.execute("INSERT INTO room VALUES(1,'private')")
        self.model = FixtureEncoder()
        self.rows = [passage(1, OTHER), passage(2, REPORT)]

    def test_room_binding_and_private_storage(self):
        with self.assertRaises(ValueError), index.database(self.state, "wrong"):
            self.fail("Opened a different room")
        self.assertFalse((self.state / "recall").exists())
        with index.database(self.state, "private") as db:
            path = Path(db.execute("PRAGMA database_list").fetchone()["file"])
            rows = self.rows + [passage(3, "Embedded page title", "page")]
            index.prepare(db, "private", rows, publish=True, model=self.model)
            index.similarities(db, "private", self.model, QUERY, rows)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM indexed").fetchone()[0], 3)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM vectors").fetchone()[0], 3)
        if os.name == "posix":
            self.assertEqual(path.parent.stat().st_mode & 0o077, 0)
            self.assertEqual(path.stat().st_mode & 0o077, 0)
        data = path.read_bytes()
        for text in (REPORT, OTHER, "Embedded page title", QUERY, index.digest(QUERY)):
            self.assertNotIn(text.encode(), data)

    def test_cache_reuses_text_without_confusing_kinds_or_merging_provenance(self):
        rows = self.rows + [passage(3, REPORT, "mark"), passage(4, REPORT, "account"),
                            passage(5, "owner/repository", "repository"),
                            passage(6, "A private X post body", "post")]
        with index.database(self.state, "private") as db:
            stats, _ = index.prepare(db, "private", rows, model=self.model, publish=True)
            self.assertEqual(stats["new_vectors"], 2)
            self.assertCountEqual(self.model.encoded, [REPORT, OTHER])
        fresh = FixtureEncoder()
        with index.database(self.state, "private") as db:
            stats, _ = index.prepare(db, "private", rows, model=fresh)
            self.assertEqual(stats["new_vectors"], 0)
            scored = index.similarities(db, "private", fresh, QUERY, rows)
            self.assertEqual(fresh.encoded, [QUERY])
            self.assertEqual([p["ref"] for p in scored], [p["ref"] for p in rows])
            self.assertEqual([p.get("similarity") for p in scored], [0, 1, 1, None, None, None])
            self.assertTrue(all("similarity" not in p for p in rows))

    def test_replay_cannot_reintroduce_future_evidence_or_replace_the_manifest(self):
        with index.database(self.state, "private") as db:
            index.prepare(db, "private", self.rows, model=self.model, publish=True)
            earlier = self.rows[:1]
            index.prepare(db, "private", earlier, model=self.model)
            scored = index.similarities(db, "private", self.model, QUERY, earlier)
            self.assertEqual([p["ref"] for p in scored], ["room:1"])
            self.assertFalse(rank(QUERY, scored))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM indexed").fetchone()[0], 2)
            # A correction at the same reference gets fresh evidence and evicts obsolete vectors.
            changed = [passage(2, "A revised weather bulletin.")]
            stats, _ = index.prepare(db, "private", changed, model=self.model, publish=True)
            self.assertEqual(stats["new_vectors"], 1)
            self.assertEqual([r[0] for r in db.execute("SELECT ref FROM indexed")], ["room:2"])
            self.assertEqual([r[0] for r in db.execute("SELECT digest FROM vectors")],
                             [index.digest(changed[0]["text"])])
            self.assertFalse(rank(QUERY, index.similarities(db, "private", self.model, QUERY, changed)))

    def test_cache_partitioned_by_room_and_model_identity(self):
        with index.database(self.state, "private") as db:
            index.prepare(db, "private", self.rows, model=self.model, publish=True)
            self.model.identity = "fixture-v2"
            self.assertEqual(index.similarities(db, "private", self.model, QUERY, self.rows), self.rows)
            stats, _ = index.prepare(db, "private", self.rows, model=self.model)
            self.assertEqual(stats["new_vectors"], 2)
        with closing(sqlite3.connect(self.state / "chat.sqlite")) as chat, chat:
            chat.execute("UPDATE room SET thread_id='another'")
        with index.database(self.state, "another") as db:
            self.assertEqual(index.similarities(db, "another", self.model, QUERY, self.rows), self.rows)
            stats, _ = index.prepare(db, "another", self.rows, model=self.model, publish=True)
            self.assertEqual(stats["new_vectors"], 2)

    def test_lexical_mode_skips_inference_and_bad_vectors_allow_recovery(self):
        with index.database(self.state, "private") as db:
            with patch.object(index, "encoder", side_effect=AssertionError("unexpected inference")):
                stats, model = index.prepare(db, "private", self.rows, lexical=True)
            self.assertEqual(stats["mode"], "lexical")
            self.assertIsNone(model)
            with patch.object(self.model, "encode", return_value=[[1, 0], [float("nan"), 0]]):
                stats, model = index.prepare(db, "private", self.rows, model=self.model)
            self.assertEqual(stats["mode"], "lexical_fallback")
            self.assertIsNone(model)
            self.assertEqual(rank("winter rainfall", self.rows)[0]["ref"], "room:1")
            stats, _ = index.prepare(db, "private", self.rows, model=self.model)
            self.assertEqual(stats["new_vectors"], 2)
            with db:
                db.execute("UPDATE vectors SET data=? WHERE digest=?", (b"broken", index.digest(REPORT)))
            self.assertFalse(rank(QUERY, index.similarities(db, "private", self.model, QUERY, self.rows)))
            stats, _ = index.prepare(db, "private", self.rows, model=self.model)
            self.assertEqual(stats["new_vectors"], 1)

    def check_paraphrase(self, model):
        self.assertFalse(terms(REPORT) & terms(QUERY))
        self.assertFalse(rank(QUERY, self.rows))
        with index.database(self.state, "private") as db:
            stats, model = index.prepare(db, "private", self.rows, model=model)
            self.assertEqual(stats["mode"], "local")
            scored = index.similarities(db, "private", model, QUERY, self.rows)
            hits = rank(QUERY, scored)
            self.assertEqual([(p["ref"], p["reason"]) for p in hits], [("room:2", "semantic")])

    def test_semantic_rank_for_nonlexical_paraphrase(self):
        self.check_paraphrase(self.model)

    @unittest.skipUnless(os.getenv("LANTERN_HISTORY_EMBEDDING_MODEL"), "requires a local MiniLM export")
    def test_local_minilm_rank_for_nonlexical_paraphrase(self):
        with patch.dict(os.environ, LANTERN_HISTORY_EMBEDDING_SOCKET=""):
            self.check_paraphrase(index.encoder())
