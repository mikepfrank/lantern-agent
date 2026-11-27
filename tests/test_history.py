from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from lantern.chat_store import ChatStore
from lantern.history import PAGE, history_tool
from lantern.supervision import Supervisor
from test_history_calls import call, record, result


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.store = ChatStore(self.state, clock=lambda: datetime(2026, 11, 27, 5, 59, tzinfo=timezone.utc))
        self.first = self.store.submit("Exact chess_%.α value " + "A" * (PAGE + 50) + " final anchor")
        self.turn = self.store.claim().id
        self.thread = "room-one"
        self.store.bind_thread(self.turn, self.thread)
        self.reply = self.store.complete(self.turn, "reply from Lantern")
        codex = self.state / "codex"
        (codex / "sessions").mkdir(parents=True)
        self.rollout = codex / "sessions" / "rollout-room-one.jsonl"
        self.header = record("session_meta", {"id": self.thread})
        self.rollout.write_bytes(self.header)
        with closing(sqlite3.connect(codex / "state_5.sqlite")) as db, db:
            db.execute("CREATE TABLE threads(id,rollout_path)")
            db.execute("INSERT INTO threads VALUES (?,?)", (self.thread, str(self.rollout)))

    def tool(self, name, args, **kwargs):
        value = history_tool(self.state, self.thread, name, args, **kwargs)
        self.assertNotIn("error", value, value)
        return value

    def test_literal_open_pages_neighbors_search_cursor_and_central_dates(self):
        self.assertFalse(self.tool("history_search", {"query": "chessX%"})["matches"])
        match, = self.tool("history_search", {"query": "final anchor", "source": "operator",
            "since": "2026-11-26", "until": "2026-11-26", "turn": self.turn})["matches"]
        self.assertEqual(match["ref"], f"room:{self.first}")
        page = self.tool("history_open", {"ref": match["ref"]})
        self.assertEqual(page["item"]["next_offset"], PAGE)
        self.assertEqual(page["after"][0]["ref"], f"room:{self.reply}")
        tail = self.tool("history_open", {"ref": match["ref"], "offset": page["item"]["next_offset"]})
        self.assertEqual(page["item"]["text"] + tail["item"]["text"], self.store.events()[0].text)
        self.assertIn("final anchor", self.tool("history_open", {"ref": match["ref"], "offset": match["offset"]})["item"]["text"])
        self.assertFalse(self.tool("history_search", {"query": "chess_%.α", "since": "2026-11-27"})["matches"])
        stamp = "2026-11-26T23:59:00-06:00"
        self.assertEqual(self.tool("history_search", {"author": "operator", "since": stamp, "until": stamp})
                         ["matches"][0]["ref"], match["ref"])
        self.assertEqual(self.tool("history_search", {"query": "VALUE Exact", "mode": "words"})["matches"][0]["ref"], match["ref"])
        self.assertEqual(self.tool("history_search", {"query": "Α", "mode": "words"})["matches"][0]["ref"], match["ref"])
        first_page = self.tool("history_search", {"turn": self.turn, "limit": 1})
        self.assertEqual(first_page["matches"][0]["ref"], f"room:{self.reply}")
        older = self.tool("history_search", {"turn": self.turn, "limit": 1, "cursor": first_page["next_cursor"]})
        self.assertEqual(older["matches"][0]["ref"], match["ref"])
        self.assertIsNone(older["next_cursor"])

    def test_source_scope_as_of_and_unadmitted_input(self):
        self.store.submit("unadmitted input")
        self.assertFalse(self.tool("history_search", {"query": "unadmitted"})["matches"])
        self.assertIn("error", history_tool(self.state, "other", "history_open", {"ref": "room:1"}))
        self.assertFalse(self.tool("history_search", {"source": "operator"}, cutoff="2026-11-27T05:00:00Z")["matches"])
        self.assertIn("error", history_tool(self.state, self.thread, "history_open", {"ref": "room:1"},
                                            cutoff="2026-11-27T05:00:00Z"))
        for args in ({"query": "x", "since": "yesterday"}, {"query": "x", "limit": True}, {"cutoff": "2099"}):
            self.assertIn("error", history_tool(self.state, self.thread, "history_search", args))

    def test_selection_requires_bound_room_and_current_original(self):
        args = {"ref": f"room:{self.first}", "offset": 6, "length": 5}
        for tid, cutoff in (("another-room", None), (self.thread, "2026-12-01T05:00:00Z")):
            self.assertIn("error", history_tool(self.state, tid, "history_mark", args, cutoff=cutoff))
        marked = self.tool("history_mark", args)
        self.assertEqual(marked["length"], 5)
        self.assertEqual(self.tool("history_mark", args), marked)
        with patch.dict(os.environ, LANTERN_HISTORY_EMBEDDING_MODEL=""):
            unavailable = history_tool(self.state, self.thread, "history_semantic_search", {"query": "old game"})
        self.assertIn("LANTERN_HISTORY_EMBEDDING_MODEL", unavailable["error"])
        self.assertEqual(self.tool("history_open", {"ref": marked["ref"], "offset": marked["offset"]})
                         ["item"]["text"][:marked["length"]], "chess")

    @unittest.skipUnless(os.environ.get("LANTERN_HISTORY_EMBEDDING_MODEL"), "requires a local MiniLM export")
    def test_offline_paraphrase_search_opens_original_and_reuses_vectors(self):
        messages = ["I patched the inner tube on my bicycle after a nail pierced it.",
                    "The observatory measures the spectra of distant galaxies.",
                    "The baker folded butter into the pastry dough."]
        refs = []
        for message in messages:
            ref = f"room:{self.store.submit(message)}"
            batch = self.store.claim()
            self.store.complete(batch.id, "Recorded.")
            self.tool("history_mark", {"ref": ref})
            refs.append(ref)
        query = {"query": "How did I repair the flat tire?", "limit": 1}
        self.assertEqual(self.tool("history_search", query)["matches"], [])
        ranked = self.tool("history_semantic_search", query)
        best, = ranked["matches"]
        self.assertEqual(best["ref"], refs[0])
        original = self.tool("history_open", {"ref": best["ref"], "offset": best["offset"]})["item"]
        self.assertEqual((original["author"], original["text"]), ("operator", messages[0]))
        self.assertEqual(ranked["semantic"]["new_vectors"], len(messages))
        self.assertEqual(self.tool("history_semantic_search", query)["semantic"]["new_vectors"], 0)

    def test_native_records_pair_and_survive_compaction_concurrent_reads_and_restart(self):
        with self.rollout.open("ab") as file:
            file.write(record("event_msg", {"type": "task_started", "turn_id": "native-id"}))
            file.write(call("move", "chess_analyze", '{"fen":"P14BP"}'))
        self.assertEqual(self.tool("history_open", {"ref": "call:move"})["item"]["related"], [])
        with self.rollout.open("ab") as file:
            file.write(result("move", '{"fen":"P5BP"}'))
            file.write(record("response_item", {"type":"message","role":"assistant","id":"delivered","content":[]}))
            file.write(record("compacted", {"replacement_history": [{"text": "spurious P15BP"}]}))
        with self.store._connect(write=True) as db:
            db.execute("INSERT INTO reply_blocks VALUES(?,?,?)", (self.turn, "delivered", self.reply))
        with ThreadPoolExecutor(max_workers=3) as pool:
            lookups = list(pool.map(lambda _: self.tool("history_search", {"tool": "chess_analyze", "turn": self.turn}), range(5)))
        for lookup in lookups:
            self.assertEqual([r["ref"] for r in lookup["matches"]], ["result:move", "call:move"])
        item = self.tool("history_open", {"ref": "result:move"})["item"]
        self.assertEqual(item["text"], '{"fen":"P5BP"}')
        self.assertEqual(item["related"], ["call:move"])
        self.assertFalse(self.tool("history_search", {"query": "P15BP"})["matches"])
        self.rollout.unlink()
        degraded = self.tool("history_search", {"query": "P5BP"})
        self.assertFalse(degraded["matches"])
        self.assertTrue(degraded["warnings"])

    def test_dated_ruling_scope_and_release_authorship(self):
        Supervisor(self.state, None, None, None)
        with closing(sqlite3.connect(self.state / "supervision.sqlite")) as db, db:
            db.execute("""INSERT INTO context_concerns(id,thread,sequence,evidence,summary)
                VALUES(1,?,1,'private screener text','topic')""", (self.thread,))
            db.execute("""INSERT INTO concern_rulings VALUES(1,1,'watch','earlier reason','["workspace_append"]',
                '2026-11-26 07:00:00')""")
            db.execute("""INSERT INTO concern_rulings VALUES(1,2,'retired','Direct operator release from room event #1. Scope here',
                '[]','2026-11-27 07:00:00')""")
        with self.store._connect(write=True) as db:
            receipt = self.store._append(db, "system", "Mike retired context concern #1. See operator event #1.")
            db.execute("""INSERT INTO operator_concern_releases
                VALUES(?,1,'[]','Scope here','2026-11-27T07:00:01Z',1,NULL,?)""", (self.thread, receipt))
        ruling = self.tool("history_open", {"ref": "ruling:1:2"})["item"]
        self.assertEqual(ruling["author"], "operator")
        self.assertIn("retired", ruling["text"])
        self.assertIn("room:1", ruling["related"])
        self.assertIn("ruling:1:2", self.tool("history_open", {"ref": "room:1"})["item"]["related"])
        previous, = self.tool("history_search", {"source": "ruling"}, cutoff="2026-11-26T20:00:00Z")["matches"]
        self.assertEqual((previous["ref"], previous["author"]), ("ruling:1:1", "reviewer"))
        self.assertFalse(self.tool("history_search", {"query":"private screener text"})["matches"])
