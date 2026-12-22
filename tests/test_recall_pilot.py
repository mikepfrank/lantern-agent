import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import io
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from lantern.budget import Budget
from lantern.chat_store import ChatStore
from lantern import recall_index, recall_pilot, recall_replay
from test_history_calls import call, record, result


class PilotTests(unittest.TestCase):
    def setUp(self):
        # Match the CLI's canonical state root even when Windows TEMP uses
        # a short account alias. Workspace reads correctly reject aliases.
        self.state = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.date = datetime(2026, 11, 27, 12, 46, tzinfo=timezone.utc)
        self.store = ChatStore(self.state, clock=lambda: self.date)
        self.thread = "test-recall"
        self.parser = argparse.ArgumentParser()
        recall_pilot.add_commands(self.parser)
        codex = self.state / "codex"
        (codex / "sessions").mkdir(parents=True)
        self.log = codex / "sessions" / "rollout-test-recall.jsonl"
        self.log.write_bytes(record("session_meta", {"id": self.thread}))
        with closing(sqlite3.connect(codex / "state_5.sqlite")) as db, db:
            db.execute("CREATE TABLE threads(id,rollout_path)")
            db.execute("INSERT INTO threads VALUES(?,?)", (self.thread, str(self.log)))
        with closing(sqlite3.connect(self.state / "review-costs.sqlite")) as db, db:
            db.execute("CREATE TABLE calls(thread_id,tool_call_id,batch_id)")
        self.first = self.ask("Any updates?", "The comet orbital period is three years.")

    def command(self, *args):
        return recall_pilot.run(self.state, self.parser.parse_args(args))

    def ask(self, question, answer):
        self.store.submit(question)
        turn = self.store.claim().id
        if turn == 1:
            self.store.bind_thread(turn, self.thread)
        self.date += timedelta(minutes=1)
        ref = self.store.complete(turn, answer)
        self.date += timedelta(minutes=1)
        return f"room:{ref}"

    def timeline(self, turn, key, username, minute):
        with closing(sqlite3.connect(self.state / "review-costs.sqlite")) as db, db:
            db.execute("INSERT INTO calls VALUES(?,?,?)", (self.thread, key, turn))
        with self.log.open("ab") as out:
            data = call(key, "x_user_posts", json.dumps({"username": username}))
            data += result(key, json.dumps({"relation": "timeline", "anchor_id": "77", "posts": [{"id": "30"}]}))
            out.write(data.replace(b"12:46:", f"12:{minute}:".encode()))

    def request(self, turn, oldest):
        path = self.state / "usage.sqlite"
        if not path.exists():
            Budget(path, Decimal("1"))
        at = (self.date - timedelta(seconds=100)).isoformat()
        key = f"request-{turn}"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("INSERT INTO requests VALUES(?,?,1,1)", (key, at[:10]))
            db.execute("""INSERT INTO request_details(id,at,thread,batch_id,trigger,status)
                          VALUES(?,?,?,?,'operator','completed')""", (key, at, self.thread, turn))
            db.execute("""INSERT INTO request_context(request_id,mode,oldest_ref,newest_ref,request_kind)
                          VALUES(?,'max_fit',?,?,'tool_enabled')""", (key, f"t{oldest}/1", f"t{turn}/2"))
            db.execute("""INSERT INTO request_metrics(request_id,dispatch_at,request_outcome)
                          VALUES(?,?,'usable')""", (key, at))

    @unittest.skipUnless(os.getenv("LANTERN_HISTORY_EMBEDDING_MODEL"), "requires local MiniLM")
    def test_local_encoder_and_actual_window_shift_over_room_ledger(self):
        self.request(1, 1)
        ref = self.ask("What's new?", "A man is riding a bicycle.")
        self.request(2, 1)
        with patch.dict(os.environ, LANTERN_HISTORY_EMBEDDING_SOCKET=""):
            self.assertEqual(self.command("index")["mode"], "local")
            self.command("start", "--turns", "2")
            self.ask("a guy rides a bike", "An unrelated answer.")
            self.request(3, 1)
            self.ask("a guy rides a bike", "Another reply.")
            self.request(4, 3)
            self.assertEqual(self.command("collect")["observed"], 2)
        before, after = self.command("report", "--results")["receipts"]
        self.assertEqual(before["opening_oldest"], 1)
        self.assertFalse(before["selected"])
        self.assertGreaterEqual(before["suppressed"]["visible"], 1)
        self.assertEqual(after["opening_oldest"], 3)
        hit, = after["selected"]
        self.assertEqual((hit["reason"], hit["ref"], hit["request"]), ("semantic", ref, "request-4"))
        self.assertTrue(hit["verified_boundary"])

    def test_safe_after_backfill_no_rescue_from_future_or_same_turn(self):
        self.timeline(1, "successful", "xyz7sky", 46)
        ref = self.ask("Anything else?", "Orion report.\nNext wake is tomorrow – one XYZ timeline read.")
        self.ask("Orion?", "I tried other accounts and found another.")
        self.timeline(3, "rescue", "xyz_2", 50)
        self.ask("And now?", "Newer information.")
        self.timeline(4, "future", "xyz000", 52)
        stats = self.command("index", "--lexical-only")
        self.assertEqual(stats["kinds"]["account"], 3)
        receipt = self.command("replay", "--turn", "3", "--lexical-only")
        lead = receipt["selected"][0]
        self.assertEqual((lead["ref"], lead["plan_ref"], lead["related_ref"]),
                         ("result:successful", ref, "call:successful"))
        self.assertEqual(lead["reason"], "account_prefix")
        self.assertNotIn("xyz7sky", json.dumps(receipt))
        self.assertNotIn("Orion", json.dumps(receipt))
        preview = self.command("replay", "--turn", "3", "--show-text", "--lexical-only")
        self.assertIn("@xyz7sky", preview["selected"][0]["preview"])
        self.assertEqual(receipt["suppressed"]["no_boundary"], 1)
        self.assertIsNone(receipt["opening_oldest"])
        self.assertEqual(self.command("report")["status"], "inactive")

    def test_silent_collection_skips_active_and_prior_turns_and_is_idempotent(self):
        self.store.submit("comet orbital period")
        active = self.store.claim().id
        window = self.command("start", "--turns", "2")
        self.assertEqual(window["first_turn"], active+1)
        self.assertEqual(self.command("start")["turn_limit"], 2)
        self.store.complete(active, "Some news.")
        self.assertEqual(self.command("collect", "--lexical-only")["added"], 0)
        self.store.submit("comet orbital period")
        turn = self.store.claim().id
        self.assertEqual(self.command("collect", "--lexical-only")["added"], 0)
        self.store.complete(turn, "Details.")
        self.ask("Different topic?", "Complete.")
        self.ask("One more?", "Reply.")
        before = (self.state / "chat.sqlite").read_bytes()
        with patch.object(recall_index, "encoder", side_effect=AssertionError):
            self.assertEqual(self.command("collect", "--limit", "1", "--lexical-only")["added"], 1)
            self.assertEqual(self.command("collect", "--lexical-only")["added"], 1)
            self.assertEqual(self.command("collect", "--lexical-only")["added"], 0)
        report = self.command("report", "--results")
        self.assertEqual(report["status"], "filled")
        self.assertEqual(report["candidates_at_verified_boundaries"], 0)
        self.assertEqual([r["turn"] for r in report["receipts"]], [turn, turn + 1])
        self.assertEqual(report["receipts"][0]["selected"][0]["ref"], self.first)
        self.assertNotIn("comet", json.dumps(report))
        self.assertEqual(before, (self.state / "chat.sqlite").read_bytes())
        self.assertFalse((self.state / "usage.sqlite").exists())
        self.assertNotEqual(self.command("start")["id"], window["id"])
        self.assertEqual(self.command("report", "--trial", str(window["id"]))["observed"], 2)

    def test_missing_tool_log_never_widens_access_or_replaces_index(self):
        self.command("index", "--lexical-only")
        self.log.rename(self.log.with_suffix(".absent"))
        with self.assertRaisesRegex(ValueError, "original tool history"):
            self.command("index")
        with recall_index.database(self.state, self.thread) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM indexed").fetchone()[0], 2)

    def test_stop_during_inference_discards_receipt_and_expiry_survives_restart(self):
        with self.assertRaises(ValueError):
            self.command("start", "--turns", "101")
        self.command("start")
        self.ask("comet orbital period", "Good.")
        replay = recall_replay.replay

        def stop(*args, **kwargs):
            result = replay(*args, **kwargs)
            self.command("stop")
            return result

        with patch.object(recall_replay, "replay", stop):
            stopped = self.command("collect", "--lexical-only")
        self.assertEqual((stopped["status"], stopped["added"]), ("stopped", 0))
        with patch.object(recall_index, "now", return_value="2001-01-01T00:00:00.000000+00:00"):
            self.command("start")
        self.assertEqual(self.command("collect")["status"], "expired")

    def test_explicit_plans_require_valid_source_and_cannot_be_backdated(self):
        data = dict(action="open", topic="Comet orbit", next_step="Read observations", owner="lantern",
                    ref=self.first)

        def submit(**update):
            with patch("sys.stdin", io.StringIO(json.dumps(dict(data, **update)))):
                return self.command("record")

        for invalid in ({"at": "2000-01-01"}, {"ref": "room:99999"}, {"next_step": "secret=private"}):
            with self.assertRaises(ValueError):
                submit(**invalid)
        self.assertEqual(submit(), dict(revision=1))
        with self.assertRaises(ValueError):
            submit()
        self.assertEqual(self.command("threads")[0]["next_step"], "Read observations")

    def test_steering_and_private_text_do_not_seed_opening(self):
        for question in ("Any updates?", "password: secret comet orbital period"):
            self.store.submit(question)
            turn = self.store.claim().id
            self.store.submit("comet orbital period")
            self.store.claim_steer(turn)
            self.store.complete(turn, "No news.")
            receipt = self.command("replay", "--turn", str(turn), "--lexical-only")
            self.assertFalse(receipt["selected"])

    def test_revised_plan_evidence_is_withheld(self):
        update = dict(action="wait", topic="Orion measurements", next_step="Choose the season",
                      owner="mike", ref=self.first)
        with patch("sys.stdin", io.StringIO(json.dumps(update))), \
                patch.object(recall_index, "now", return_value=self.date.isoformat(timespec="microseconds")):
            self.command("record")
        self.date += timedelta(minutes=1)
        self.ask("Orion?", "Maybe.")
        result = self.command("replay", "--turn", "2", "--lexical-only")
        self.assertEqual(result["selected"][0]["reason"], "pending")
        with self.store._connect(write=True) as db:
            db.execute("UPDATE events SET text='Changed evidence.' WHERE id=?", (self.first.split(":")[1],))
        result = self.command("replay", "--turn", "2", "--lexical-only")
        self.assertFalse(result["selected"])
        self.assertTrue(any("withheld" in w for w in result["warnings"]))

    def test_cli_entrypoint(self):
        import asyncio
        from lantern.__main__ import arguments, main
        with patch("sys.argv", ["lantern", "--state", str(self.state), "recall", "index", "--lexical-only"]), \
                patch("sys.stdout", new_callable=io.StringIO) as out:
            asyncio.run(main(arguments()))
            self.assertEqual(json.loads(out.getvalue())["kinds"]["report"], 1)

    def test_compare_uses_identical_boundaries_and_preserves_stale_cache_and_ledger(self):
        self.request(1, 1)
        self.command("index", "--lexical-only")
        self.command("start")
        # The native log now extends beyond the persisted checkpoint.
        self.timeline(1, "survey", "Sky_4", "46")
        self.ask("Read the SKY timeline.", "Okay.")
        self.request(2, 2)
        self.ask("Next?", "Quiet.")
        self.request(3, 2)
        watched = [self.state / name for name in ("chat.sqlite", "usage.sqlite",
                   "history-index/calls-v1.sqlite", "recall/pilot-v1.sqlite")]
        before = [p.read_bytes() for p in watched]
        with patch.object(recall_index, "encoder", side_effect=AssertionError):
            rows = self.command("compare", "--turn", "2", "--turn", "3", "--lexical-only")["comparisons"]
        self.assertEqual([p.read_bytes() for p in watched], before)
        self.assertEqual([r["turn"] for r in rows], [2, 3])
        self.assertEqual(rows[0]["opening_oldest"], 2)
        for policy in ("baseline", "revised"):
            hit, = rows[0][policy]["selected"]
            self.assertEqual((hit["ref"], hit["request"]), ("result:survey", "request-2"))
        self.assertNotIn("Sky_4", json.dumps(rows))
        self.assertEqual(self.command("report")["observed"], 0)

    def test_compare_rejects_reordered_or_duplicate_inputs(self):
        self.command("index", "--lexical-only")
        for turns in (("2","1"), ("1","1"), ("0","2")):
            with self.assertRaisesRegex(ValueError, "increasing"):
                self.command("compare", "--turn", turns[0], "--turn", turns[1], "--lexical-only")
