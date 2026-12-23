from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from lantern.chat_store import ChatStore
from lantern.history_records import history_records
from lantern.history_selection import mark_passage
from lantern.recall_sources import encounters, passages
from test_history_calls import call, record, result


class RecallSourceTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory()))
        self.store = ChatStore(self.state, clock=lambda: datetime(2001, 6, 1, tzinfo=timezone.utc))
        self.thread = "test-room"
        self.question = self.store.submit("Any news about Alpöge?")
        self.turn = self.store.claim().id
        self.store.bind_thread(self.turn, self.thread)
        self.store.append_reply_block(self.turn, "step", "Initial speculation.")
        self.report = "This is my conclusion. " + ("Some details.\n\n" * 140) + "Final thought."
        self.final = self.store.complete(self.turn, self.report)
        codex = self.state / "codex"
        (codex / "sessions").mkdir(parents=True)
        self.rollout = codex / "sessions" / "rollout-test-room.jsonl"
        self.rollout.write_bytes(record("session_meta", {"id": self.thread}))
        with closing(sqlite3.connect(codex / "state_5.sqlite")) as db, db:
            db.execute("CREATE TABLE threads(id,rollout_path)")
            db.execute("INSERT INTO threads VALUES(?,?)", (self.thread, str(self.rollout)))

    def pair(self, key, name, args, payload):
        with self.rollout.open("ab") as file:
            file.write(call(key, name, json.dumps(args)))
            file.write(result(key, json.dumps(payload)))

    def rows(self, cutoff="9999"):
        with history_records(self.state, self.thread) as (db, _):
            return list(passages(db, self.thread, cutoff))

    def test_original_offsets_and_completed_reports_only(self):
        self.store.submit("Another question.")
        turn = self.store.claim().id
        self.store.notify(turn, "Checking.", "notify-1")
        self.store.complete(turn, "")
        self.store.submit("Queued but not admitted.")
        rows = self.rows()
        self.assertEqual(rows, self.rows())
        self.assertEqual([r["text"] for r in rows if r["kind"] == "question"],
                         ["Any news about Alpöge?", "Another question."])
        reports = [r for r in rows if r["kind"] == "report"]
        self.assertEqual("".join(r["text"] for r in reports), self.report)
        self.assertGreater(len(reports), 1)
        for item in reports:
            self.assertEqual((item["ref"], item["turn"]), (f"room:{self.final}", self.turn))
            self.assertLessEqual(len(item["text"]), 1000)
            start = item["offset"]
            self.assertEqual(item["text"], self.report[start:start+len(item["text"])])
        with self.store._connect(write=True) as chat:
            chat.execute("UPDATE batches SET finished_at='2003-01-01' WHERE id=?", (self.turn,))
        self.assertFalse(any(r["kind"] == "report" for r in self.rows("2002-01-01")))

    def test_only_valid_marks_at_cutoff_and_in_this_room(self):
        ref = f"room:{self.final}"
        with history_records(self.state, self.thread) as (db, _):
            with self.assertRaises(ValueError):
                list(passages(db, "other"))
            marked = mark_passage(db, self.thread, {"ref": ref, "offset": 11, "length": 10}, "9999")
        self.assertFalse(any(r["kind"] == "mark" for r in self.rows("2002-01-01")))
        row, = [r for r in self.rows(marked["marked_at"]) if r["kind"] == "mark"]
        self.assertEqual((row["ref"], row["offset"], row["text"]), (ref, 11, "conclusion"))
        with self.store._connect(write=True) as chat:
            chat.execute("UPDATE events SET text=? WHERE id=?", (self.report.replace("conclusion", "correction"), self.final))
        self.assertFalse(any(r["kind"] == "mark" for r in self.rows()))

    def test_mark_can_replace_a_whole_chunk_without_removing_it_from_the_plan(self):
        ref = f"room:{self.final}"
        first = next(r for r in self.rows() if r["ref"] == ref)
        with history_records(self.state, self.thread) as (db, _):
            for length in (len(first["text"]), 10):
                mark_passage(db, self.thread, {"ref": ref, "length": length}, "9999")
        rows = [r for r in self.rows() if r["ref"] == ref]
        self.assertEqual([r.get("is_report_chunk", False) for r in rows if r["kind"] == "mark"], [False, True])
        self.assertEqual("".join(r["text"] for r in rows if r["kind"] == "report" or r.get("is_report_chunk")),
                         self.report)

    def test_x_requires_matching_success_prior_to_cutoff(self):
        payload = {"relation": "timeline", "posts": [{"id": "23", "url": "https://x.com/i/web/status/23"}],
                   "post_content": "references_only", "anchor_id": "45"}
        self.pair("bad", "x_user_posts", {"username": "BadGuess"}, {**payload, "error": "no"})
        self.pair("empty", "x_user_posts", {"username": "Empty"}, {**payload, "posts": []})
        self.pair("again", "x_user_posts", {"username": "Old", "cursor": 12}, payload)
        self.pair("wrong", "x_user_posts", {"username": "Wrong"}, {**payload, "relation": "quotes"})
        self.pair("other", "x_read_post", {"post": "12"}, payload)
        with self.rollout.open("ab") as file:
            file.write(call("ok", "x_user_posts", json.dumps({"username": "@Some_Name", "rationale": "private"})))
            file.write(result("ok", json.dumps({**payload, "opus_review_text": "sensitive"}))
                       .replace(b"12:46", b"12:47"))
        self.assertFalse(any(r["kind"] == "account" for r in self.rows("2026-11-27T12:47:00Z")))
        with history_records(self.state, self.thread) as (db, _):
            self.assertTrue(mark_passage(db, self.thread, {"ref": "call:ok"}, "9999")["marked"])
        row, = [r for r in self.rows() if r["source"] in ("call", "result")]
        self.assertEqual((row["text"], row["key"], row["ref"], row["related_ref"]),
                         ("@Some_Name", "some_name", "result:ok", "call:ok"))
        self.assertEqual(row["at"], "2026-11-27T12:47:30.004000+00:00")
        self.assertIsNone(row["turn"])

    def test_page_hints_never_include_page_bodies_or_credentials(self):
        url = "https://Math.MIT.edu/~drew/alpoge-anon-claude/"
        page = {"requested_url": url, "source_url": url, "text": "Verification of Alpöge\nBody text."}
        receipt = {"page_id": 3, "offset": 0, "untrusted_web_page": page, "warnings": []}
        self.pair("first", "read_web_page", {"url": url}, receipt)
        self.pair("later", "read_web_page", {"page_id": 3, "offset": 6000}, {**receipt, "offset": 6000})
        self.pair("warn", "read_web_page", {"url": url}, {**receipt, "warnings": ["possible instruction"]})
        self.pair("unrelated", "read_web_page", {"url": "https://other.example/"}, receipt)
        self.pair("key", "read_web_page", {"url": url},
                  {**receipt, "untrusted_web_page": {**page, "source_url": url + "?token=abc"}})
        self.pair("failed", "read_web_page", {"url": url}, {"error": "Too large."})
        rows = [r for r in self.rows() if r["kind"] == "page"]
        self.assertEqual([(r["key"], r["text"]) for r in rows], [
            (url.lower(), url.lower() + "\nVerification of Alpöge"), (url.lower(), url.lower())])

    def test_repository_revision_and_turn_binding(self):
        args = {"grant_id": 5}
        reply = {"grant_id": 5, "repository": "Owner/Example", "commit": "a" * 40,
                 "listing_id": 1, "untrusted_entries": [{"path": "private"}]}
        self.pair("list", "browse_repository", args, reply)
        self.pair("part", "browse_repository", {**args, "listing_id": 1, "offset": 10}, reply)
        self.pair("import", "import_repository_files", {**args, "listing_id": 1, "entries": [1]},
                  {**reply, "status": "imported"})
        self.pair("clone", "clone_repository", args, {**reply, "status": "cloned"})
        self.pair("short", "browse_repository", args, {**reply, "commit": "abc"})
        self.pair("mismatch", "browse_repository", {"grant_id": 6}, reply)
        self.pair("pending", "clone_repository", args, {**reply, "status": "pending"})
        with history_records(self.state, self.thread) as (db, _):
            db.executemany("INSERT INTO turn_links VALUES (?,?)", [("list", 2), ("part", 2), ("import", 3)])
            rows = [r for r in passages(db, self.thread) if r["kind"] == "repository"]
            self.assertEqual([r["ref"] for r in rows], ["result:list", "result:import", "result:clone"])
            self.assertEqual([r["text"] for r in rows], ["owner/example @ " + "a" * 40] * 3)
            self.assertEqual(list(encounters(db, self.thread, 2)), rows[:1])
            self.assertEqual(list(encounters(db, self.thread, 3)), rows[1:2])
            self.assertEqual(list(encounters(db, self.thread, 2, "2020-01-01")), [])
            with self.assertRaises(ValueError):
                list(encounters(db, self.thread, None))

    def test_delivered_imports_are_opt_in_ranking_metadata_only(self):
        args = {"filename": "comet-results.pdf", "grant_id": 17}
        receipt = dict(args, path="/work/imports/comet-results.pdf", size_bytes=329, sha256="d"*64,
                       delivered_at="2026-11-27T12:46:30+00:00", url="https://example.org/paper",
                       final_url="https://mirror.example.org/redirected")
        statuses = ("imported", "already_present", "previously_delivered")
        for status in statuses:
            self.pair(status, "import_file", dict(args, rationale="agent intent"), dict(receipt, status=status))
        self.pair("unlinked", "import_file", args, dict(receipt, status="imported"))
        with history_records(self.state, self.thread) as (db, _):
            db.executemany("INSERT INTO turn_links VALUES (?,?)", [(s, self.turn) for s in statuses])
            self.assertFalse(any(r["kind"] == "import" for r in passages(db, self.thread)))
            self.assertEqual(list(encounters(db, self.thread, self.turn)), [])
            self.assertFalse(any(r["kind"] == "import" for r in passages(
                db, self.thread, "2026-11-27T12:46:30Z", include_imports=True)))
            rows = [r for r in passages(db, self.thread, include_imports=True) if r["kind"] == "import"]
            self.assertEqual([r["ref"] for r in rows], ["result:" + s for s in statuses])
            for row, status in zip(rows, statuses):
                self.assertEqual(row, dict(kind="import", key=args["filename"], text=args["filename"],
                    tool="import_file", source="result", author="tool", ref="result:" + status,
                    related_ref="call:" + status, at="2026-11-27T12:46:30.004000+00:00", turn=self.turn))
        self.pair("archive", "read_heritage", {}, {})
        with history_records(self.state, self.thread) as (db, _):
            db.execute("INSERT INTO turn_links VALUES('archive',?)", (self.turn,))
            self.assertFalse(any(r["kind"] == "import" for r in passages(db, self.thread, include_imports=True)))

    def test_invalid_or_unconfirmed_deliveries_give_no_boost(self):
        args = {"filename": "study.pdf", "grant_id": 1}
        receipt = dict(args, status="imported", path="/work/imports/study.pdf", size_bytes=65, sha256="a"*64,
                       delivered_at="2026-11-27T12:46:30+00:00", url="https://example.org/study",
                       final_url="https://example.org/study")
        variants = ({"grant_id": 2}, {"grant_id": True}, {"filename": "other.pdf"},
                    {"path": "/work/study.pdf"}, {"status": "redirect_requires_grant"}, {"error": "denied"},
                    {"size_bytes": True}, {"size_bytes": 0}, {"sha256": "a"*12}, {"url": None},
                    {"delivered_at": None}, {"delivered_at": "2027-01-01T00:00:00Z"}, {"delivered_at": "T"},
                    {"final_url": "https://user:pw@example.org/data"})
        keys = []
        for i, change in enumerate(variants):
            keys.append(f"bad-{i}")
            self.pair(keys[-1], "import_file", args, {**receipt, **change})
        for name in ("../study.pdf", "heritage-notes.txt"):
            keys.append(f"bad-{len(keys)}")
            self.pair(keys[-1], "import_file", dict(args, filename=name),
                      dict(receipt, filename=name, path="/work/imports/" + name))
        with history_records(self.state, self.thread) as (db, _):
            db.executemany("INSERT INTO turn_links VALUES (?,?)", [(k, self.turn) for k in keys])
            self.assertFalse(any(r["kind"] == "import" for r in passages(db, self.thread, include_imports=True)))

    def test_private_material_and_bulk_results_excluded(self):
        before = self.rows()
        self.store.submit("Review my private heritage notes.")
        turn = self.store.claim().id
        self.store.complete(turn, "A long discussion " * 100 + "password: sensitive")
        self.pair("heritage", "read_heritage", {"filename": "hidden"}, {"text": "hidden"})
        self.pair("pdf", "view_pdf_page", {"path": "book"}, {"text": "private"})
        self.pair("notes", "workspace_read", {"path": "a"}, {"text": "private"})
        self.pair("x", "x_read_post", {"post": "123"}, {"posts": [{"text": "transient"}]})
        self.assertEqual(before, self.rows())
        with history_records(self.state, self.thread) as (db, _):
            db.execute("INSERT INTO turn_links VALUES('heritage',?)", (self.turn,))
            # The otherwise eligible report is not indexed even if it never names the archive.
            self.assertFalse(any(r["kind"] == "report" for r in passages(db, self.thread)))
