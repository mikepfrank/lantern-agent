from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from lantern.chat_store import ChatStore
from lantern.compaction_annotations import ANNOTATIONS_SCHEMA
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

    def test_live_shadow_runs_alongside_local_search_and_compares_only_shared_passages(self):
        from lantern import history_shadow
        from lantern.history_hosted import DIMENSIONS, MODEL
        from lantern.history_pilot import pilot_report, start_campaign

        ref = f"room:{self.reply}"
        self.tool("history_mark", {"ref": ref})
        with self.rollout.open("ab") as stream:
            stream.write(call("private-diagnostic", "read_heritage", '{}'))
            stream.write(result("private-diagnostic", '{"error":"local-only diagnostic"}'))
        key = self.state / "fixture-key"
        key.write_text("fixture")
        hosted_started, release_hosted = Event(), Event()
        api_inputs = []

        def api_request(credential, body):
            inputs = json.loads(body)["input"]
            api_inputs.extend(inputs)
            hosted_started.set()
            if not release_hosted.wait(10):
                raise AssertionError("Foreground search waited for the hosted comparison")
            return {"model": MODEL, "usage": {"prompt_tokens": 10}, "data": [
                {"index": i, "embedding": [1.] + [0.] * (DIMENSIONS - 1)} for i in range(len(inputs))]}

        def local_encode(texts):
            self.assertTrue(hosted_started.wait(5))
            return [[0., 1.] if t == "reply from Lantern" else [1., 0.] for t in texts]

        start_campaign(self.state)
        with patch.dict(os.environ, LANTERN_HISTORY_SHADOW="1", LANTERN_HISTORY_OPENAI_KEY_FILE=str(key)), \
                patch("lantern.history_hosted._request", api_request), \
                patch("lantern.history_vectors._local_model") as model:
            model.return_value.identity = "fixture-local"
            model.return_value.encode.side_effect = local_encode
            try:
                answer = self.tool("history_semantic_search", {"query": "find an observation", "limit": 1})
                self.assertEqual(answer["matches"][0]["ref"], "result:private-diagnostic")
                self.assertNotIn("comparison_matches", answer)
            finally:
                release_hosted.set()
                history_shadow._jobs.join()
        row, = pilot_report(self.state, results=True)["results"]
        self.assertEqual((row["status"], row["top1_agrees"], row["excluded_passages"]), ("complete", True, 1))
        self.assertEqual((row["local_ranks"][0]["ref"], row["hosted_ranks"][0]["ref"]), (ref, ref))
        self.assertEqual(api_inputs, ["find an observation", "reply from Lantern"])
        self.assertNotIn("find an observation", json.dumps(row))

    def test_replay_and_comparison_corpora_never_launch_hosted_search(self):
        with patch("lantern.history.history_shadow.start_comparison") as start, \
                patch("lantern.history.search_passages", return_value={"matches": []}):
            for kwargs in ({"cutoff": "2026-12-01"}, {"index_dir": self.state / "alternative"},
                           {"include_messages": True}):
                self.tool("history_semantic_search", {"query": "earlier notes"}, **kwargs)
            start.assert_not_called()

    def test_compaction_service_event_is_discoverable_by_its_room_turn(self):
        self.store.submit("Continue.")
        batch = self.store.claim()
        self.store.record_compaction(batch.id, self.thread, "compact-1", "started")
        self.assertFalse(self.tool("history_search", {"source": "service", "turn": batch.id})["matches"])
        event_id = self.store.record_compaction(batch.id, self.thread, "compact-1", "completed")
        match, = self.tool("history_search", {"query": "compaction", "source": "service", "turn": batch.id})["matches"]
        self.assertEqual(match["ref"], f"room:{event_id}")
        item = self.tool("history_open", {"ref": match["ref"]})["item"]
        event = self.store.latest_compaction(self.thread)
        self.assertEqual((item["text"], item["author"]), (event.text, "service"))
        self.assertEqual(datetime.fromisoformat(item["at"]), datetime.fromisoformat(event.at))
        self.assertEqual(self.store.status()["queued"], 0)

    def test_retrospective_compactions_preserve_refs_chronology_and_as_of_evidence(self):
        occurred = "2026-11-27T06:00:00.000000+00:00"
        added = "2026-11-28T17:12:34.000000+00:00"
        with self.store._connect(write=True) as db:
            db.execute(ANNOTATIONS_SCHEMA)
            db.executemany("""INSERT INTO compaction_annotations(id,thread_id,occurred_at,recorded_at,
                after_event_id,checkpoint_key) VALUES(?,?,?,?,?,?)""", [
                (i, thread, occurred, added, self.reply, f"internal-key-{i}")
                for i, thread in [(1, self.thread), (2, self.thread), (3, "other-room")]])
        search = {"source": "service", "query": "compaction", "limit": 1}
        newest = self.tool("history_search", search)
        self.assertEqual(newest["next_cursor"], "annotation:2")
        older = self.tool("history_search", {**search, "cursor": newest["next_cursor"]})
        self.assertEqual(older["matches"][0]["ref"], "annotation:1")
        self.assertIsNone(older["next_cursor"])
        page = self.tool("history_open", {"ref": "annotation:1"})
        item = page["item"]
        self.assertEqual((item["at"], item["recorded_at"]), (occurred, added))
        self.assertEqual((item["source"], item["author"], item["provenance"]),
                         ("service", "service", "retrospective_checkpoint_annotation"))
        self.assertIn("checkpoint", item["text"])
        self.assertNotIn("internal-key", repr(page))
        self.assertEqual(page["before"][0]["ref"], f"room:{self.reply}")
        self.assertEqual(page["after"][0]["ref"], "annotation:2")
        self.assertIn("error", history_tool(self.state, self.thread, "history_open", {"ref": "annotation:3"}))
        before_added = "2026-11-28T17:12:33Z"
        self.assertFalse(self.tool("history_search", {**search, "until": before_added})["matches"])
        self.assertFalse(self.tool("history_search", {**search, "until": added}, cutoff=before_added)["matches"])
        self.assertIn("error", history_tool(self.state, self.thread, "history_open", {"ref": "annotation:1"},
                                            cutoff=before_added))
        replay = self.tool("history_open", {"ref": f"room:{self.reply}"}, cutoff=before_added)
        self.assertEqual(replay["after"], [])
        self.assertEqual(self.tool("history_search", {**search, "until": added}, cutoff=added)["next_cursor"],
                         "annotation:2")
        query = {"query": "When did the room shorten its context?"}
        with patch("lantern.history_vectors._local_model") as local_model:
            encoder = local_model.return_value
            encoder.identity = "fixture"
            encoder.encode.side_effect = lambda texts: [[1.0, 0.0] for _ in texts]
            self.assertEqual(self.tool("history_semantic_search", query)["matches"], [])
            self.tool("history_mark", {"ref": "annotation:1"})
            hit, = self.tool("history_semantic_search", query)["matches"]
            self.assertEqual((hit["ref"], hit["at"], hit["recorded_at"], hit["provenance"]),
                             ("annotation:1", occurred, added, "retrospective_checkpoint_annotation"))
            self.assertEqual(self.tool("history_semantic_search", {**query, "until": before_added})["matches"], [])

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
